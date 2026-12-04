"""The MCP server: a handful of tools over Hive and Impala (and the Iceberg tables in them).

Start it with the auth you want:

    cloudera-query-engines-mcp --auth kerberos                           # local, your Kerberos ticket
    cloudera-query-engines-mcp --auth knox --transport streamable-http   # shared, each caller's Knox token

On Cloudera AI Workbench it is started by app/server.py instead.
"""

import argparse
import asyncio
import base64
import dataclasses
import functools
import json
import logging
import os
import re
import sys
import time
from typing import Literal

import anyio.to_thread
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import connection, dialect, identity, sql
from .config import AUTH_MODES, ConfigError, EngineConfig, Settings, load_settings

Engine = Literal["hive", "impala", "trino"]
IcebergMetadata = Literal["snapshots", "history", "files", "manifests", "partitions", "entries", "refs"]

mcp = MCPServer(
    "cloudera-query-engines",
    instructions=(
        "Query Hive, Impala, Trino and Iceberg tables on a Cloudera cluster. "
        "Call list_engines first to see which engines are available. "
        "Explore with list_databases, list_tables, describe_table and preview_table before writing SQL "
        "with run_query; use explain_query to check an expensive query first and profile_table to "
        "understand a table's data. "
        "Iceberg tables are queried like any other table; use iceberg_metadata for snapshots and history. "
        "On Trino, write table names in SQL as catalog.schema.table: iceberg.<schema>.<table> for Iceberg "
        "tables and hive.<schema>.<table> for the rest (describe_table tells you which), and quote names "
        "with double quotes, not backticks."
    ),
)

settings: Settings  # set in main(), before the server starts

# One line per statement: who ran what, where, how long it took. Never the token.
audit = logging.getLogger("cloudera_query_engines_mcp.audit")


def tool(read_only: bool = True):
    """Register a tool. Any failure (bad SQL, engine error, connection problem) is sent
    back to the agent as a readable message, so it can fix the query and try again."""

    def register(function):
        if asyncio.iscoroutinefunction(function):  # no engine involved: answer on the event loop

            @functools.wraps(function)
            async def wrapper(*args, **kwargs):
                return await function(*args, **kwargs)
        else:  # talks to an engine: the SDK runs it in a worker thread

            @functools.wraps(function)
            def wrapper(*args, **kwargs):
                try:
                    return function(*args, **kwargs)
                except Exception as error:
                    raise ToolError(f"{type(error).__name__}: {error}") from error

        return mcp.tool(annotations=ToolAnnotations(readOnlyHint=read_only))(wrapper)

    return register


def _caller_token(ctx: Context) -> str:
    """The Knox token the caller sent: `X-Knox-Token`, or else `Authorization: Bearer <token>`.

    X-Knox-Token wins, because it exists for setups where a proxy in front of the server
    uses the Authorization header for its own login.
    """
    headers = ctx.headers or {}
    token = headers.get("x-knox-token", "").strip()
    authorization = headers.get("authorization", "")
    if not token and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    return token


_knox_verifier: identity.KnoxVerifier | None = None


def _verifier() -> identity.KnoxVerifier:
    global _knox_verifier
    if _knox_verifier is None:
        _knox_verifier = identity.KnoxVerifier(settings.knox_jwks_url, settings.knox_issuer, settings.ca_cert)
    return _knox_verifier


def _token_claims(token: str) -> dict:
    """Read the token's claims (who, expiry) without verifying it; Knox or the warehouse
    does the real check. Used only for a clear "expired" message and for the audit log."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, IndexError):  # not a JWT we can read
        return {}
    return claims if isinstance(claims, dict) else {}


def _engine_for_caller(ctx: Context, name: str | None) -> tuple[EngineConfig, str]:
    """Pick the engine and say who is calling. For Knox, connect with the caller's own token."""
    engine = settings.engine(name)
    if engine.auth != "knox":
        if not engine.impersonate:
            return engine, engine.kerberos_principal or "kerberos-ticket"
        # The server logs in with its own keytab and runs the query as the caller. Who the
        # caller is comes from their Knox token, and only after Knox's signature checks out.
        token = _caller_token(ctx)
        if not token:
            raise ConfigError("Send your Knox token in the request header 'Authorization: Bearer <token>'")
        user = _verifier().user(token)
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", user):
            raise ConfigError(f"The Knox token names an unusable user: {user[:64]!r}")
        return dataclasses.replace(engine, do_as=user), user
    token = _caller_token(ctx)
    if not token:
        raise ConfigError("Send your Knox token in the request header 'Authorization: Bearer <token>'")
    claims = _token_claims(token)
    expires = claims.get("exp")
    if isinstance(expires, (int, float)) and expires < time.time():
        raise ConfigError("Your Knox token has expired. Generate a new JWT token and update the header.")
    # The name is the token's own claim: genuine once the engine accepted the token, but
    # cleaned up either way so it cannot break or fake a line in the audit log.
    user = re.sub(r"[^\w.@-]", "_", str(claims.get("sub", "unknown")))[:64]
    return dataclasses.replace(engine, token=token), user


def _run(ctx: Context, engine: str | None, statement: str, max_rows: int | None = None) -> dict:
    """Run one statement as the caller, and record it in the audit log."""
    limit = max(1, min(max_rows or settings.max_rows, settings.max_rows))
    target, user = _engine_for_caller(ctx, engine)
    started, outcome = time.monotonic(), "failed"
    try:
        result = connection.run(settings, target, statement, limit)
        outcome = f"ok rows={result['row_count']}"
        return result
    finally:
        audit.info(
            "user=%s engine=%s %s seconds=%.1f sql=%s",
            user,
            target.name,
            outcome,
            time.monotonic() - started,
            re.sub(r"\s+", " ", statement)[:300],
        )


def _text(result: dict) -> str:
    """Join a one-column result (a plan, a CREATE statement) into one block of text."""
    return "\n".join(str(row[0]) for row in result["rows"])


@tool()
async def list_engines() -> list[dict]:
    """List the query engines this server can reach, and how it connects to each."""
    return [
        {"engine": e.name, "auth": e.auth, "host": e.host, "port": e.port, "default_database": e.database}
        | ({"catalogs": "iceberg (Iceberg tables), hive (other tables)"} if e.name == "trino" else {})
        for e in settings.engines.values()
    ]


def _dialect(engine: str | None) -> dialect.Dialect:
    config = settings.engine(engine)
    return dialect.for_engine(config.name, config.catalog)


def _on_table(ctx: Context, engine: str | None, database: str, statement, max_rows: int | None = None):
    """Run a statement about one table; `statement(place)` builds the SQL.

    Returns the result and the place the table was found. On Trino a table lives in the
    "iceberg" or the "hive" catalog, so try the next one if the first says "not mine".
    """
    engine_dialect = _dialect(engine)
    places = engine_dialect.places(database)
    for place in places:
        try:
            return _run(ctx, engine, statement(place), max_rows), place
        except Exception as error:
            if place == places[-1] or not engine_dialect.is_wrong_place(error):
                raise
    raise AssertionError("unreachable")


@tool()
def list_databases(ctx: Context, engine: Engine | None = None) -> list[str]:
    """List the databases (schemas, on Trino) visible to the connected user."""
    return [row[0] for row in _run(ctx, engine, _dialect(engine).databases())["rows"]]


@tool()
def list_tables(ctx: Context, database: str, pattern: str = "", engine: Engine | None = None) -> list[str]:
    """List the tables and views in a database.

    `pattern` narrows it down by name; `*` matches anything, e.g. `order*`.
    """
    if pattern and not re.fullmatch(r"[A-Za-z0-9_*|]+", pattern):
        raise sql.SqlError("Pattern may only contain letters, digits, underscores, * and |")
    rows = _run(ctx, engine, _dialect(engine).tables(database, pattern))["rows"]
    return [row[-1] for row in rows]  # the table name is the last column on every engine


@tool()
def describe_table(ctx: Context, database: str, table: str, engine: Engine | None = None) -> dict:
    """Describe a table: its columns and, on Hive and Impala, partitioning, location, format
    and properties (on Trino, show_create_table has those).

    `is_iceberg` tells you whether it is an Iceberg table. `table` is the full name to use in SQL.
    """
    engine_dialect = _dialect(engine)
    result, place = _on_table(ctx, engine, database, lambda place: engine_dialect.describe(place, table))
    # DESCRIBE pads its output with blank cells and blank rows; drop them.
    rows = [[str(cell or "").strip() for cell in row] for row in result["rows"]]
    rows = [row for row in rows if any(row)]
    return {
        "engine": result["engine"],
        "table": f"{place}.{table}",
        "is_iceberg": engine_dialect.is_iceberg(place, rows),
        "details": rows,
    }


@tool()
def show_create_table(ctx: Context, database: str, table: str, engine: Engine | None = None) -> str:
    """Return the CREATE TABLE statement for a table or view (its exact definition)."""
    engine_dialect = _dialect(engine)
    return _text(_on_table(ctx, engine, database, lambda place: engine_dialect.create(place, table))[0])


@tool()
def preview_table(
    ctx: Context, database: str, table: str, engine: Engine | None = None, max_rows: int = 10
) -> dict:
    """Return a few rows of a table, to see what the data looks like."""
    limit = max(1, min(max_rows, settings.max_rows))
    engine_dialect = _dialect(engine)
    return _on_table(ctx, engine, database, lambda place: engine_dialect.preview(place, table, limit), limit)[
        0
    ]


@tool()
def list_partitions(
    ctx: Context, database: str, table: str, engine: Engine | None = None, max_rows: int = 100
) -> dict:
    """List a partitioned table's partitions (for Iceberg tables, iceberg_metadata "partitions"
    gives more detail)."""
    engine_dialect = _dialect(engine)
    return _on_table(ctx, engine, database, lambda place: engine_dialect.partitions(place, table), max_rows)[
        0
    ]


@tool()
def profile_table(ctx: Context, database: str, table: str, engine: Engine | None = None) -> dict:
    """Summarise a table's data: row count and, per column, nulls, distinct values, min and max.

    This reads the whole table, so use it on tables of a reasonable size (or check
    explain_query first). Covers the first 25 columns of simple types; nested columns are skipped.
    """
    d = _dialect(engine)
    described, place = _on_table(ctx, engine, database, lambda place: d.columns(place, table))
    columns = []
    for row in described["rows"]:
        column, kind = str(row[0] or "").strip(), str(row[1] or "").strip().lower()
        if not column or column.startswith("#"):
            break  # the column list is over; partition details follow
        if kind.startswith(d.simple_types) and len(columns) < 25:
            columns.append((column, kind))

    parts = ["COUNT(*)"]
    for column, kind in columns:
        c = d.column(column)
        low_high = ["NULL", "NULL"] if kind == "boolean" else [f"MIN({c})", f"MAX({c})"]
        parts += [f"COUNT({c})", d.distinct.format(c=c), *low_high]
    values = _run(ctx, engine, f"SELECT {', '.join(parts)} FROM {d.name(place, table)}", 1)["rows"][0]

    rows = values[0]
    return {
        "table": f"{place}.{table}",
        "row_count": rows,
        "columns": [
            {
                "column": column,
                "type": kind,
                "nulls": rows - values[1 + 4 * i],
                "distinct": values[2 + 4 * i],  # an estimate on Impala and Trino
                "min": values[3 + 4 * i],
                "max": values[4 + 4 * i],
            }
            for i, (column, kind) in enumerate(columns)
        ],
    }


@tool()
def explain_query(ctx: Context, query: str, engine: Engine | None = None) -> str:
    """Return the execution plan for a query without running it.

    Use it before an expensive query to check partitions scanned, join order and row estimates.
    """
    return _text(_run(ctx, engine, "EXPLAIN " + sql.check_statement(query, allow_writes=False)))


@tool(read_only=False)
def run_query(ctx: Context, query: str, engine: Engine | None = None, max_rows: int = 100) -> dict:
    """Run one SQL statement and return the rows.

    Read-only unless the server was started with --allow-writes. Results are cut
    off at `max_rows` (`truncated` says if there was more), so aggregate or add a
    LIMIT rather than pulling whole tables. A statement that runs too long is cancelled.

    The engines have slightly different SQL dialects; pick one with `engine`.
    Iceberg time travel, on Hive and Impala:
        SELECT ... FROM db.tbl FOR SYSTEM_TIME AS OF '2026-01-31 10:00:00'
        SELECT ... FROM db.tbl FOR SYSTEM_VERSION AS OF <snapshot_id>
    On Trino (names are catalog.schema.table, quoted with double quotes if needed):
        SELECT ... FROM iceberg.db.tbl FOR TIMESTAMP AS OF TIMESTAMP '2026-01-31 10:00:00 UTC'
        SELECT ... FROM iceberg.db.tbl FOR VERSION AS OF <snapshot_id>
    """
    return _run(ctx, engine, sql.check_statement(query, settings.allow_writes), max_rows)


@tool()
def iceberg_metadata(
    ctx: Context,
    database: str,
    table: str,
    metadata: IcebergMetadata = "snapshots",
    engine: Engine | None = None,
    max_rows: int = 100,
) -> dict:
    """Read an Iceberg table's metadata table, e.g. its snapshots, history or data files.

    Snapshot ids from here can be used for time travel in run_query.
    Not every metadata table exists on every engine version; on older Impala releases only
    snapshots and history are available.
    """
    engine_dialect = _dialect(engine)
    try:
        return _on_table(
            ctx, engine, database, lambda place: engine_dialect.iceberg(place, table, metadata), max_rows
        )[0]
    except Exception as error:
        # Older Impala releases have no metadata tables, but DESCRIBE HISTORY lists the snapshots.
        older_impala = settings.engine(engine).name == "impala" and "not supported" in str(error)
        if not (older_impala and metadata in ("snapshots", "history")):
            raise
        return _run(ctx, engine, f"DESCRIBE HISTORY {engine_dialect.name(database, table)}", max_rows)


@mcp.prompt()
def explore_database(database: str, engine: str = "") -> str:
    """Get to know a database: its tables, how they relate, and what the data looks like."""
    on = f" on the {engine} engine" if engine else ""
    return (
        f"Explore the database `{database}`{on}. List its tables, then for each of the most important "
        "ones use describe_table and preview_table. Summarise what each table holds, which are "
        "Iceberg tables, how the tables join together, and suggest three questions this data can answer."
    )


@mcp.prompt()
def iceberg_table_report(database: str, table: str, engine: str = "") -> str:
    """Report on an Iceberg table: its history, partitions and file layout."""
    on = f" on the {engine} engine" if engine else ""
    return (
        f"Report on the Iceberg table `{database}.{table}`{on}. Use describe_table, then iceberg_metadata "
        "for snapshots, history, partitions and files. Describe how the table has changed over time, "
        "how the data is spread across partitions, and whether there are many small files that would "
        "benefit from compaction. Show one time-travel query against an older snapshot."
    )


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    """For load balancers and monitoring: the server is up. It does not contact the engines."""
    return JSONResponse({"status": "ok", "engines": list(settings.engines)})


def _check_safe_over_http() -> None:
    """Over HTTP anyone who can reach the URL can call the tools. A Kerberos engine that does not
    impersonate would let all of them query as the server's own identity, so that has to be a
    deliberate choice."""
    shared = [e.name for e in settings.engines.values() if e.auth == "kerberos" and not e.impersonate]
    if shared and not settings.shared_identity:
        raise ConfigError(
            f"Over HTTP, every caller would query {' and '.join(shared)} as the server's own Kerberos "
            "identity. Set IMPERSONATE=true to run queries as each caller, or SHARED_IDENTITY=true to "
            "accept one shared identity (only behind your own access control)."
        )


def serve_http(host: str, port: int, behind_proxy: bool = False) -> None:
    """Serve MCP over HTTP at /mcp.

    Stateless, plain JSON responses: every request stands alone, which is what works
    through a reverse proxy. `behind_proxy` turns off the localhost-only Host check,
    because the proxy forwards the public hostname.
    """
    # The audit log gets its own handler so every line carries a timestamp, whatever
    # logging setup the libraries around us have already made.
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s AUDIT %(message)s"))
    audit.addHandler(handler)
    audit.setLevel(logging.INFO)
    audit.propagate = False
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False) if behind_proxy else None
    app = mcp.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security, host=host
    )
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port))

    async def serve() -> None:
        # Engine calls run in worker threads. Allow enough of them that calls waiting for a
        # free query slot never hold up the ones that can run.
        anyio.to_thread.current_default_thread_limiter().total_tokens = (
            settings.max_concurrent_queries * 2 + 10
        )
        await server.serve()

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(serve())
        return
    # Cloudera AI Workbench runs Applications inside a Jupyter kernel, which already has an
    # event loop running: schedule the server on it. Keep a reference to the task (the loop
    # holds only a weak one) and report it if the server stops with an error.
    global _server_task
    _server_task = loop.create_task(serve())
    _server_task.add_done_callback(_report_server_stopped)


_server_task: asyncio.Task | None = None


def _report_server_stopped(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception():
        logging.getLogger(__name__).error("MCP server stopped: %r", task.exception())


def run_workbench_app() -> None:
    """Entry point for a Cloudera AI Workbench Application (see app/server.py).

    No command line there: everything comes from the project's environment variables.
    """
    global settings
    try:
        settings = load_settings()
        _check_safe_over_http()
    except ConfigError as error:
        sys.exit(f"Configuration error: {error}")  # one clear line in the Application log
    serve_http("127.0.0.1", int(os.environ["CDSW_APP_PORT"]), behind_proxy=True)


def main() -> None:
    global settings

    parser = argparse.ArgumentParser(
        description="MCP server for Hive, Impala, Trino and Iceberg tables on Cloudera"
    )
    parser.add_argument("--auth", choices=AUTH_MODES, help="auth for every engine that has a host configured")
    parser.add_argument("--hive-auth", choices=AUTH_MODES, help="auth for Hive (overrides --auth)")
    parser.add_argument("--impala-auth", choices=AUTH_MODES, help="auth for Impala (overrides --auth)")
    parser.add_argument(
        "--allow-writes", action="store_true", help="allow INSERT/DDL etc. (default: read-only)"
    )
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="bind address for streamable-http")
    parser.add_argument("--port", type=int, default=8000, help="port for streamable-http")
    args = parser.parse_args()

    try:
        settings = load_settings({"hive": args.hive_auth, "impala": args.impala_auth}, default_auth=args.auth)
    except ConfigError as error:
        sys.exit(f"Configuration error: {error}")
    http = args.transport == "streamable-http"
    if not http and any(engine.auth == "knox" or engine.impersonate for engine in settings.engines.values()):
        sys.exit(
            "Configuration error: Knox auth and IMPERSONATE need --transport streamable-http, "
            "because the caller is identified by a request header."
        )
    if args.allow_writes:
        settings = dataclasses.replace(settings, allow_writes=True)
    if http:
        try:
            _check_safe_over_http()
        except ConfigError as error:
            sys.exit(f"Configuration error: {error}")

    if http:
        serve_http(args.host, args.port)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
