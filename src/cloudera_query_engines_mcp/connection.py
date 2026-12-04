"""Run one statement on Hive, Impala or Trino.

Hive and Impala speak the HiveServer2 protocol, so one client library (impyla) covers
both; Trino has its own protocol and client. For Hive and Impala the only thing that
differs is how we authenticate:

    kerberos -> GSSAPI, straight to the engine
    knox     -> HTTPS to a CDW Virtual Warehouse or the Knox gateway, with the caller's Knox (JWT) token

Sessions are kept open for a few minutes and reused by the same caller, because
opening one costs about as much as a small query.
"""

import contextlib
import json
import math
import operator
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import quote as url_quote

import trino
from impala import hiveserver2
from impala.dbapi import connect

from .config import EngineConfig, Settings

TICKET_LIFETIME_SECONDS = 4 * 3600  # re-run kinit this often when a keytab is configured

# impyla does not know three Hive-only column types and fails on any result that has one
# (Iceberg's snapshot timestamps are TIMESTAMP WITH LOCAL TIME ZONE). Hive sends them as
# text, so teach impyla to read them as strings.
for _type_id, _name in {20: "INTERVAL_YEAR_MONTH", 21: "INTERVAL_DAY_TIME", 22: "TIMESTAMPLOCALTZ"}.items():
    hiveserver2.TTypeId._VALUES_TO_NAMES.setdefault(_type_id, f"{_name}_TYPE")
    hiveserver2._TTypeId_to_TColumnValue_getters.setdefault(
        _name.split("_")[0], operator.attrgetter("stringVal")
    )

# No single network call to an engine should hang forever and hold a worker thread.
# impyla cannot set a timeout on its HTTP transport, so set the default for new sockets.
socket.setdefaulttimeout(120)

_kinit_lock = threading.Lock()
_last_kinit = 0.0


def _ensure_kerberos_ticket(engine: EngineConfig) -> None:
    """With a keytab configured, keep a fresh ticket for it in a private cache.

    The server has one Kerberos identity, so the cache is set once for the whole process.
    Without a keytab we do nothing and GSSAPI uses whatever ticket `kinit` left in the
    default credential cache.
    """
    global _last_kinit
    if not engine.kerberos_keytab:
        return
    with _kinit_lock:
        if _last_kinit and time.monotonic() - _last_kinit < TICKET_LIFETIME_SECONDS:
            return
        # A private cache, so we never overwrite the user's own tickets.
        cache = os.path.join(tempfile.gettempdir(), f"krb5cc_cqe_mcp_{os.getuid()}")
        os.environ["KRB5CCNAME"] = f"FILE:{cache}"
        result = subprocess.run(
            ["kinit", "-kt", engine.kerberos_keytab, engine.kerberos_principal],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            raise RuntimeError(f"kinit failed for {engine.kerberos_principal}: {result.stderr.strip()}")
        _last_kinit = time.monotonic()


def _connect_args(engine: EngineConfig) -> dict:
    """Translate our config into impyla's connect() arguments."""
    args = {
        "host": engine.host,
        "port": engine.port,
        "use_ssl": engine.use_ssl,
        "verify_cert": engine.verify_cert,
        "ca_cert": engine.ca_cert or None,
        "use_http_transport": bool(engine.http_path),
        "http_path": engine.http_path,
    }
    if engine.do_as:  # run the session as this user; the engine checks we are allowed to
        separator = "&" if "?" in engine.http_path else "?"
        args["http_path"] = f"{engine.http_path}{separator}doAs={url_quote(engine.do_as, safe='')}"
    if engine.database != "default":  # naming it costs an extra "USE" round trip per session
        args["database"] = engine.database
    if engine.auth == "kerberos":
        args["auth_mechanism"] = "GSSAPI"
        args["kerberos_service_name"] = engine.kerberos_service_name
        args["krb_host"] = engine.krb_host or None
    else:
        args["auth_mechanism"] = "JWT"
        args["jwt"] = engine.token
    return args


def _nested(value):
    """Arrays, maps and structs as plain lists and dicts (Trino returns them as objects)."""
    if isinstance(value, tuple) and hasattr(value, "_names"):  # a Trino row: keep the field names
        return {name: _nested(item) for name, item in zip(value._names, value)}
    if isinstance(value, (list, tuple)):
        return [_nested(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _nested(item) for key, item in value.items()}
    return value


def _plain(value, max_chars: int):
    """Make a cell JSON-friendly (dates, decimals and bytes become strings) and not too long."""
    if value is None or isinstance(value, (int, bool)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)  # NaN and Infinity are not valid JSON
    if isinstance(value, (list, tuple, dict)):
        text = json.dumps(_nested(value), default=str)  # the same shape Hive and Impala send
    else:
        text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
    if len(text) > max_chars:
        return f"{text[:max_chars]}... [cut, {len(text)} characters in total]"
    return text


class Busy(RuntimeError):
    """Too many statements are running already."""


class _Sessions:
    """Idle engine sessions, kept for reuse by the same caller on the same engine."""

    IDLE_SECONDS = 240  # engines drop idle sessions themselves; stay well under that
    PER_CALLER = 2
    TOTAL = 100

    def __init__(self):
        self._lock = threading.Lock()
        self._idle: dict[tuple, list] = {}  # key -> [(connection, cursor, since), ...]

    def take(self, key):
        """An idle session for this caller, or None. Expired ones are closed on the way."""
        with self._lock:
            expired = self._pop_expired()
            session = self._idle.get(key, []).pop() if self._idle.get(key) else None
        for connection, cursor, _ in expired:
            _close(connection, cursor)
        return session[:2] if session else None

    def give(self, key, connection, cursor) -> None:
        """Keep a healthy session for the next call, unless we already hold enough."""
        with self._lock:
            held = self._idle.setdefault(key, [])
            room = len(held) < self.PER_CALLER and sum(map(len, self._idle.values())) < self.TOTAL
            if room:
                held.append((connection, cursor, time.monotonic()))
        if not room:
            _close(connection, cursor)

    def _pop_expired(self) -> list:
        cutoff, expired = time.monotonic() - self.IDLE_SECONDS, []
        for key in list(self._idle):
            expired += [entry for entry in self._idle[key] if entry[2] < cutoff]
            self._idle[key] = [entry for entry in self._idle[key] if entry[2] >= cutoff]
            if not self._idle[key]:
                del self._idle[key]
        return expired


_sessions = _Sessions()
_running: dict[str, threading.BoundedSemaphore] | None = None
_running_lock = threading.Lock()


def _slots(settings: Settings, engine: str) -> threading.BoundedSemaphore:
    """The limit is per engine, so one engine that is stuck cannot use up the others' share."""
    global _running
    with _running_lock:
        if _running is None:
            _running = {}
        if engine not in _running:
            _running[engine] = threading.BoundedSemaphore(settings.max_concurrent_queries)
        return _running[engine]


def _connect(engine: EngineConfig):
    if engine.auth == "kerberos":
        _ensure_kerberos_ticket(engine)
    connection = connect(**_connect_args(engine))
    return connection, connection.cursor()  # over HTTP, the session is only opened here


def _open(engine: EngineConfig):
    """Open a session. A network hiccup (DNS, reset connection) gets one more try."""
    for attempt in (1, 2):
        try:
            return _connect(engine)
        except Exception as error:
            if attempt == 1 and isinstance(error, OSError):
                time.sleep(0.5)
                continue
            raise ConnectionError(_connect_problem(engine, error)) from error
    raise AssertionError("unreachable")


def _session_is_gone(error: Exception) -> bool:
    """Did the engine say the session no longer exists (as opposed to refusing the SQL, or
    timing out with the statement possibly already running)?"""
    if isinstance(error, TimeoutError):
        return False
    return isinstance(error, (ConnectionError, EOFError)) or bool(
        re.search(
            r"invalid session|sessionhandle|session (is |was )?(closed|expired|not found)", str(error).lower()
        )
    )


def _start(engine: EngineConfig, key, sql: str):
    """Start the statement on a reused session if there is one, else on a new one."""
    reused = _sessions.take(key)
    connection, cursor = reused or _open(engine)
    try:
        cursor.execute_async(sql)
    except Exception as error:
        _close(connection, cursor)
        if not (reused and _session_is_gone(error)):
            raise
        # The engine dropped that idle session before the statement reached it: use a new one.
        connection, cursor = _open(engine)
        try:
            cursor.execute_async(sql)
        except Exception:
            _close(connection, cursor)
            raise
    return connection, cursor


def _wait(cursor, timeout: int) -> None:
    """Wait for the running statement; cancel it on the engine if it takes too long."""
    deadline = time.monotonic() + timeout
    pause = 0.05
    while cursor.is_executing():
        if time.monotonic() > deadline:
            with contextlib.suppress(Exception):
                cursor.cancel_operation()
            raise TimeoutError(
                f"Query cancelled after {timeout} seconds. Narrow it down (filters, LIMIT, "
                "fewer partitions) or ask an admin to raise QUERY_TIMEOUT_SECONDS."
            )
        time.sleep(pause)
        pause = min(pause * 2, 2.0)
    cursor._wait_to_finish()  # already finished; this raises the engine's error if it failed


def _result(settings: Settings, engine: EngineConfig, cursor, max_rows: int) -> dict:
    if not cursor.description:  # a statement with no result set (DDL / DML)
        return {"engine": engine.name, "columns": [], "rows": [], "row_count": 0, "truncated": False}
    fetched = cursor.fetchmany(max_rows + 1)  # one extra row tells us if there was more
    rows, size = [], 0
    for row in fetched[:max_rows]:
        row = [_plain(cell, settings.max_cell_chars) for cell in row]
        size += sum(len(str(cell)) for cell in row)
        if rows and size > settings.max_result_chars:  # keep the answer a readable size
            break
        rows.append(row)
    return {
        "engine": engine.name,
        "columns": [column[0] for column in cursor.description],
        "rows": rows,
        "row_count": len(rows),
        "truncated": len(fetched) > len(rows),
    }


def _run_trino(settings: Settings, engine: EngineConfig, sql: str, max_rows: int) -> dict:
    """Trino has its own HTTPS protocol and no sessions to keep: connect, run, done."""
    connection = trino.dbapi.connect(
        host=engine.host,
        port=engine.port,
        http_scheme="https",
        auth=trino.auth.JWTAuthentication(engine.token),
        catalog=engine.catalog,  # where a name without a catalog (schema.table) is looked up
        verify=engine.ca_cert or engine.verify_cert,
        timezone="UTC",  # so timestamps in SQL mean the same for every caller
        # Trino stops the query itself when it runs too long.
        session_properties={"query_max_execution_time": f"{settings.query_timeout}s"},
    )
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        return _result(settings, engine, cursor, max_rows)
    except trino.exceptions.HttpError as error:
        raise ConnectionError(_connect_problem(engine, error)) from error
    finally:
        with contextlib.suppress(Exception):
            cursor.cancel()  # stops a query we did not read to the end; harmless otherwise
        with contextlib.suppress(Exception):
            connection.close()


def _execute(settings: Settings, engine: EngineConfig, sql: str, max_rows: int) -> dict:
    if engine.name == "trino":
        return _run_trino(settings, engine, sql, max_rows)
    # Sessions are reused only by the same caller: same token, or same impersonated user.
    key = (engine.name, engine.host, engine.port, engine.token, engine.do_as)
    connection, cursor = _start(engine, key, sql)
    try:
        _wait(cursor, settings.query_timeout)
        result = _result(settings, engine, cursor, max_rows)
        cursor.close_operation()  # the statement is done; the session stays usable
    except Exception:
        _close(connection, cursor)  # ends the statement and the session on the engine
        raise
    if settings.allow_writes:
        _close(connection, cursor)  # a statement may have changed the session (USE, SET): do not reuse it
    else:
        _sessions.give(key, connection, cursor)
    return result


class Starting(RuntimeError):
    """The engine is not answering yet, most likely because it is starting up."""


AWAKE_FOR_SECONDS = 300  # after an answer, take the engine to be up for this long

_last_answer: dict[tuple, float] = {}  # (engine, host) -> when it last answered
_waking: dict[tuple, tuple[threading.Thread, float]] = {}  # (engine, host) -> wake-up call, start time
_wake_lock = threading.Lock()


def _make_sure_awake(settings: Settings, engine: EngineConfig) -> None:
    """Tell the caller quickly when an engine is asleep, instead of hanging for minutes.

    A CDW Virtual Warehouse that stopped itself after being idle starts again on the next
    request, and that request waits until it is up. So when an engine has not answered
    lately, send it a trivial query in the background: that is the wake-up call, and it
    keeps running. Callers wait for it only briefly, then get a clear "starting" message.
    """
    place = (engine.name, engine.host)

    def wake() -> None:
        with contextlib.suppress(Exception):  # a real problem will show on the caller's own statement
            _execute(settings, engine, "SELECT 1", 1)
            _last_answer[place] = time.monotonic()

    with _wake_lock:
        if (
            not settings.startup_wait
            or time.monotonic() - _last_answer.get(place, -AWAKE_FOR_SECONDS) < AWAKE_FOR_SECONDS
        ):
            return
        call = _waking.get(place)
        if call is None or not call[0].is_alive():
            call = (threading.Thread(target=wake, daemon=True), time.monotonic())
            call[0].start()
            _waking[place] = call
    thread, started = call
    thread.join(max(0.0, settings.startup_wait - (time.monotonic() - started)))
    if thread.is_alive():
        raise Starting(
            f"The {engine.name} warehouse is not answering yet. It is probably starting after being "
            f"idle, which usually takes a few minutes ({int(time.monotonic() - started)} seconds so far). "
            "The wake-up is under way; try again shortly."
        )


def run(settings: Settings, engine: EngineConfig, sql: str, max_rows: int) -> dict:
    """Run one statement and return its columns and up to `max_rows` rows."""
    _make_sure_awake(settings, engine)
    slots = _slots(settings, engine.name)
    if not slots.acquire(timeout=30):
        raise Busy(
            f"The server is already running {settings.max_concurrent_queries} statements on {engine.name}. "
            "Try again in a moment."
        )
    try:
        result = _execute(settings, engine, sql, max_rows)
        _last_answer[(engine.name, engine.host)] = time.monotonic()
        return result
    finally:
        slots.release()


def _connect_problem(engine: EngineConfig, error: Exception) -> str:
    """A message the user can act on, for the usual ways a connection fails."""
    where, text = f"{engine.name} at {engine.host}:{engine.port}", str(error)
    if engine.auth == "knox" and "401" in text:
        return (
            f"{where} rejected the Knox token. It is expired, revoked, or was generated in a "
            "different environment than this warehouse. Generate a new JWT token and update the "
            "Authorization header."
        )
    if "authorized to delegate" in text or "proxy privilege" in text:
        return (
            f"{where} does not allow {engine.kerberos_principal or 'this server'} to run queries as "
            f"'{engine.do_as}' ({text}). An administrator has to allow that identity to impersonate "
            "users on this engine."
        )
    if any(code in text for code in ("502", "503", "504")):
        return (
            f"{where} is not ready ({text}). The warehouse may be stopped, starting up or "
            "overloaded. Wait a minute and try again."
        )
    return f"Could not connect to {where} using {engine.auth} auth: {type(error).__name__}: {error}"


def _close(connection, cursor) -> None:
    """Release everything on the engine, without letting a cleanup error hide the real one.

    Closing the cursor ends the statement (stopping it if it is still running or only
    partly fetched) and the session; closing the connection only drops the network link.
    """
    for resource in (cursor, connection):
        if resource is not None:
            with contextlib.suppress(Exception):
                resource.close()
