# Cloudera Query Engines MCP

An MCP server that lets coding agents (Claude Code, Claude Desktop, Cursor, ...) explore and
query **Hive**, **Impala** and **Trino**, and the **Iceberg** tables in them, on Cloudera.

You choose how it authenticates when you start it:

| Mode       | How it connects                                                              | Engines             | Runs as                         |
|------------|------------------------------------------------------------------------------|---------------------|---------------------------------|
| `knox`     | Over HTTPS with the Knox token (JWT) **each caller sends**: straight to CDW Virtual Warehouses, or through the Knox gateway | Hive, Impala, Trino | A shared HTTP server (Workbench app) |
| `kerberos` | Straight to HiveServer2 / Impala with Kerberos (GSSAPI)                      | Hive, Impala        | A local server with your own keytab, or a shared server with one service keytab that runs each query as the caller |

With `knox` the server never holds credentials: every request carries the caller's own token,
so the engines see the real user and Ranger applies that user's policies. A shared Kerberos
server gets the same result by impersonation: it checks the caller's Knox token, then runs the
query as that user (see [Kerberos on Workbench](docs/kerberos-on-workbench.md)).

The server is **read-only** unless you set `ALLOW_WRITES=true` (or pass `--allow-writes`).

## Tools

| Tool                | What it does                                                             |
|---------------------|--------------------------------------------------------------------------|
| `list_engines`      | Which engines are enabled, their hosts and how they connect              |
| `list_databases`    | Databases (schemas, on Trino)                                            |
| `list_tables`       | Tables and views in a database, optionally filtered by a name pattern    |
| `describe_table`    | Columns and `is_iceberg`; on Hive and Impala also partitions, location, format and properties |
| `show_create_table` | The table's exact `CREATE TABLE` statement                               |
| `preview_table`     | A few rows of a table (default 10)                                       |
| `profile_table`     | Row count and, per column, nulls, distinct values, min and max           |
| `list_partitions`   | A partitioned table's partitions                                         |
| `explain_query`     | The execution plan for a query, without running it                       |
| `run_query`         | Run one SQL statement; rows are capped (`max_rows`, default 100)         |
| `iceberg_metadata`  | An Iceberg table's `snapshots`, `history`, `files`, `manifests`, `partitions`, `entries` or `refs` |

Every tool except `list_engines` takes an optional `engine` (`hive`, `impala` or `trino`); if
omitted, the first enabled engine is used. Two prompts are included: `explore_database` and `iceberg_table_report`.

Iceberg tables are queried like any other table, including time travel:

| Engine       | By time                                                       | By snapshot                          |
|--------------|---------------------------------------------------------------|--------------------------------------|
| Hive, Impala | `FROM db.t FOR SYSTEM_TIME AS OF '2026-01-31 10:00:00'`       | `FOR SYSTEM_VERSION AS OF <id>`      |
| Trino        | `FROM iceberg.db.t FOR TIMESTAMP AS OF TIMESTAMP '2026-01-31 10:00:00 UTC'` | `FOR VERSION AS OF <id>` |

What works depends on the engine version. Tested live: CDW Hive, Impala and Trino (all tools);
a 7.1.9 Base cluster with Kerberos, with a service keytab and impersonation, and through its Knox
gateway (Impala reads, writes and time-travels Iceberg tables, with snapshots shown through
`DESCRIBE HISTORY`; Hive there cannot create or read Iceberg tables).

**Trino names.** On Trino a table name in SQL is `catalog.schema.table`: Iceberg tables are in the
`iceberg` catalog and all other tables in the `hive` catalog (`describe_table` returns the full
name). The tools that take a `database` find the right catalog themselves.

## Connect your coding agent

### Knox token (JWT): a shared server over HTTP

The server runs centrally (see [Deploy as a Workbench Application](#deploy-as-a-cloudera-ai-workbench-application-knox));
each user adds it with their own token.

Claude Code:

```bash
claude mcp add --transport http cloudera https://<app-subdomain>.<workbench-domain>/mcp \
  --header "Authorization: Bearer <knox-jwt-token>"
```

Any MCP client that takes JSON (`.mcp.json`, Claude Desktop, Cursor, ...):

```json
{
  "mcpServers": {
    "cloudera": {
      "type": "http",
      "url": "https://<app-subdomain>.<workbench-domain>/mcp",
      "headers": { "Authorization": "Bearer <knox-jwt-token>" }
    }
  }
}
```

When the token expires (see [Generating the token](#generating-the-token-step-by-step)), generate
a new one and update the header. If a proxy in front of the server uses `Authorization` for its
own login, send the token as `X-Knox-Token: <knox-jwt-token>` instead.

### Kerberos: a local server on your machine

The agent starts the server itself (stdio) and it connects with your Kerberos ticket.

Claude Code, after `kinit alice@EXAMPLE.COM`:

```bash
claude mcp add cloudera \
  -e HIVE_HOST=hs2.example.com -e HIVE_PORT=10001 -e HIVE_HTTP_PATH=cliservice \
  -e IMPALA_HOST=impala.example.com \
  -e CA_CERT=/path/to/cluster-ca.pem \
  -- uv run --directory /path/to/cloudera-query-engines-mcp --extra kerberos \
     cloudera-query-engines-mcp --auth kerberos
```

JSON form, here with a keytab so no `kinit` is needed:

```json
{
  "mcpServers": {
    "cloudera": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/cloudera-query-engines-mcp", "--extra", "kerberos",
               "cloudera-query-engines-mcp", "--auth", "kerberos"],
      "env": {
        "HIVE_HOST": "hs2.example.com",
        "HIVE_PORT": "10001",
        "HIVE_HTTP_PATH": "cliservice",
        "IMPALA_HOST": "impala.example.com",
        "CA_CERT": "/path/to/cluster-ca.pem",
        "KRB5_CONFIG": "/path/to/krb5.conf",
        "KERBEROS_PRINCIPAL": "alice@EXAMPLE.COM",
        "KERBEROS_KEYTAB": "/path/to/alice.keytab"
      }
    }
  }
}
```

Leave out `HIVE_PORT` and `HIVE_HTTP_PATH` if HiveServer2 uses the binary transport (port 10000),
and `KRB5_CONFIG` if the machine's own `/etc/krb5.conf` already knows the cluster's realm.

### Kerberos: a shared server

When the server is hosted for a team and holds a service keytab, users connect exactly as in the
Knox case, with their own Knox token; the server runs their queries as them. Setup is in
[Kerberos on Workbench](docs/kerberos-on-workbench.md).

```bash
claude mcp add --transport http cloudera https://<app-subdomain>.<workbench-domain>/mcp \
  --header "Authorization: Bearer <knox-jwt-token>"
```

### Both: Knox token and Kerberos

The simple way is two servers side by side in the agent, one per cluster; the agent sees both
sets of tools under their own names:

```json
{
  "mcpServers": {
    "cloudera-cdw": {
      "type": "http",
      "url": "https://<app-subdomain>.<workbench-domain>/mcp",
      "headers": { "Authorization": "Bearer <knox-jwt-token>" }
    },
    "cloudera-base": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/cloudera-query-engines-mcp", "--extra", "kerberos",
               "cloudera-query-engines-mcp", "--auth", "kerberos"],
      "env": { "HIVE_HOST": "hs2.example.com", "IMPALA_HOST": "impala.example.com" }
    }
  }
}
```

One server can also mix the two, for example Hive over Kerberos and Impala with Knox tokens. It
then has to run over HTTP (Knox tokens arrive in request headers). The Kerberos engine either
impersonates each caller (`IMPERSONATE=true`) or, as here, runs as the server's own identity for
every caller, which has to be switched on deliberately:

```bash
HIVE_AUTH=kerberos HIVE_HOST=hs2.example.com SHARED_IDENTITY=true \
IMPALA_AUTH=knox   IMPALA_HOST=coordinator-<warehouse>.<env>.cloudera.site \
  cloudera-query-engines-mcp --transport streamable-http --host 127.0.0.1 --port 8000

claude mcp add --transport http cloudera http://127.0.0.1:8000/mcp \
  --header "Authorization: Bearer <knox-jwt-token>"
```

## Deploy as a Cloudera AI Workbench Application (Knox)

One shared server, each user querying as themselves.

1. Create a Workbench project from this Git repo.
2. Set environment variables on the Application (host names from each warehouse, see
   [Where to find the host and the token](#where-to-find-the-host-and-the-token-cdw)). Set only
   the engines you have:

   ```
   AUTH=knox
   HIVE_HOST=hs2-<warehouse>.<env>.cloudera.site
   IMPALA_HOST=coordinator-<warehouse>.<env>.cloudera.site
   TRINO_HOST=<warehouse>.<env>.cloudera.site
   ```

   One Application serves one warehouse of each type. For a second Impala (or Hive, or Trino)
   warehouse, deploy another Application; users add each one as its own MCP server.

   Each Virtual Warehouse needs **Enable JWT Authentication** switched on (see
   [Enabling JWT authentication](#enabling-jwt-authentication-on-the-warehouse)); a Hive warehouse
   may also need the JWT settings in `hive-site` described in the
   [Cloudera docs](https://docs.cloudera.com/data-warehouse/cloud/managing-warehouses/topics/dw-jwt-configure-hive-virtual-warehouse.html).

   For a Data Hub or Base cluster, Hive and Impala go through the Knox gateway instead:

   ```
   AUTH=knox
   KNOX_HOST=<gateway-host>
   KNOX_PORT=8443
   KNOX_GATEWAY_PATH=gateway
   ```

   Those are the values for a Base cluster. On a Data Hub in Public Cloud use `KNOX_PORT=443`
   and the cluster name as `KNOX_GATEWAY_PATH`. This enables both Hive and Impala; for only one
   of them, set `HIVE_AUTH=knox` or `IMPALA_AUTH=knox` instead of `AUTH`. Knox does the
   impersonation itself, so the server needs no keytab even on a Kerberized cluster.

3. Applications -> New Application -> Script: `app/server.py`, with **Enable Unauthenticated
   Access** ticked. On first start it installs `requirements.txt`. Workbench tells the server
   which port to listen on (`CDSW_APP_PORT`); there is nothing to set for that.
4. Each user generates a token and adds the server to their agent as shown in
   [Connect your coding agent](#knox-token-jwt-a-shared-server-over-http). Without a token every
   query is refused.

The same server can be run anywhere else with
`cloudera-query-engines-mcp --auth knox --transport streamable-http --host 127.0.0.1 --port 8000`.

### Where to find the host and the token (CDW)

Both are in the Cloudera Data Warehouse console: open the Virtual Warehouse and use its
**Actions** menu.

**Hive warehouse**: **Copy JDBC URL** gives the host (the `hs2-...cloudera.site` part, for
`HIVE_HOST`); **JWT Auth Token Generator** opens the token page.

![Hive Virtual Warehouse: Copy JDBC URL and JWT Auth Token Generator](images/hive_cdw.png)

**Impala warehouse**: **Copy JWT Auth Connection String** gives the host (the
`coordinator-...cloudera.site` part, for `IMPALA_HOST`); **JWT Auth Token Generator** opens
the token page.

![Impala Virtual Warehouse: Copy JWT Auth Connection String and JWT Auth Token Generator](images/impala_cdw.png)

**Trino warehouse**: **Copy Trino URL** gives the host (for `TRINO_HOST`); **JWT Auth Token
Generator** opens the token page. JWT authentication is under **Permissions**.

![Trino Virtual Warehouse: Copy Trino URL, JWT Auth Token Generator and Enable JWT Authentication](images/trino_cdw.png)

#### Enabling JWT authentication on the warehouse

Done once per Virtual Warehouse by whoever manages it: open the warehouse, go to
**Permissions** -> **Authentication**, tick **Enable JWT Authentication** and apply the change.
Without it the warehouse rejects every token.

![Virtual Warehouse Permissions tab with Enable JWT Authentication ticked](images/enable_jwt_auth_cdw.png)

For a new warehouse, tick the same box in the **Authentication** section of the Create Virtual
Warehouse form:

![Create Virtual Warehouse form with Enable JWT Authentication ticked](images/create_vw_enable_jwt.png)

#### Generating the token, step by step

The **JWT Auth Token Generator** entry above is a shortcut to the same pages you can reach
from the Management Console:

1. Open **Environments**, pick the environment the warehouse belongs to, open its
   **Data Lake**, and click **Token Integration**.

   ![Data Lake page with Token Integration highlighted](images/token1.png)

2. On the Knox home page, under **Integration Tokens**, click **Token Generation**. Choose a
   lifetime, generate, and copy the **JWT Token** (not the Passcode Token). It is shown only once.

   ![Knox home page with Token Management and Token Generation links](images/token1_2.png)

   ![Token Generation page showing the generated JWT Token, expiration and user](images/use_JWT_token_generated.png)

   The **JWT Token** value is what goes after `Bearer ` in the `Authorization` header.

3. **Token Management** lists your tokens with their expiry. Use **Revoke** to cancel one you
   no longer need, or **Generate New Token** for a fresh one.

   ![Token Management page listing a token with Disable and Revoke actions](images/token1_3.png)

One token works for every warehouse (Hive, Impala and Trino) in the environment it was generated
in, and for no other environment. It lasts at most as long as the maximum lifetime configured
there (1 day by default). When it expires, generate a new one and update the header.

## Run locally (Kerberos)

Requires Python 3.10+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --extra kerberos        # needs the system Kerberos headers (krb5-devel / libkrb5-dev)
kinit alice@EXAMPLE.COM
```

Then add it to your agent as shown in [Connect your coding agent](#kerberos-a-local-server-on-your-machine).

If the cluster's realm is not in the machine's `/etc/krb5.conf`, point `KRB5_CONFIG` at a
`krb5.conf` that describes it.

For a shared server on Workbench with a service keytab, see
[Kerberos on Workbench](docs/kerberos-on-workbench.md).

## Configuration

All settings are environment variables (see [.env.example](.env.example)).

**Which engines**

| Variable | Meaning |
|---|---|
| `AUTH` | `knox` or `kerberos`, for every engine that has a host set below (`--auth` on the command line) |
| `HIVE_AUTH`, `IMPALA_AUTH`, `TRINO_AUTH` | The same, for one engine; overrides `AUTH` (`--hive-auth`, `--impala-auth`) |

**Knox**

| Variable | Default | Meaning |
|---|---|---|
| `HIVE_HOST` / `IMPALA_HOST` | – | CDW Virtual Warehouse host. That engine connects straight to it (port `HIVE_PORT` / `IMPALA_PORT`, default `443`; path `HIVE_HTTP_PATH` / `IMPALA_HTTP_PATH`, default `cliservice`) |
| `TRINO_HOST` | – | CDW Trino Virtual Warehouse host (port `TRINO_PORT`, default `443`) |
| `TRINO_CATALOG` | `hive` | Catalog used to list schemas and tables |
| `KNOX_HOST` | – | Knox gateway host, used for Hive or Impala when they have no host of their own |
| `KNOX_PORT` | `8443` | |
| `KNOX_TOPOLOGY` | `cdp-proxy-token` | Path becomes `gateway/<topology>/hive` and `.../impala` |
| `KNOX_GATEWAY_PATH` | `gateway` | First path segment (on Data Hub this is the cluster name) |
| `HIVE_KNOX_PATH` / `IMPALA_KNOX_PATH` | – | Override the whole gateway path for one engine |

**Kerberos**

| Variable | Default | Meaning |
|---|---|---|
| `HIVE_HOST` / `IMPALA_HOST` | – | HiveServer2 host / Impala coordinator (or load balancer) |
| `HIVE_PORT` / `IMPALA_PORT` | `10000` / `21050` | HiveServer2-protocol port |
| `HIVE_HTTP_PATH` / `IMPALA_HTTP_PATH` | – | Set (e.g. `cliservice`) when the engine runs in HTTP transport mode (Hive `10001`, Impala `28000`) |
| `HIVE_KERBEROS_SERVICE_NAME` / `IMPALA_KERBEROS_SERVICE_NAME` | `hive` / `impala` | First part of the service principal |
| `HIVE_KRB_HOST` / `IMPALA_KRB_HOST` | host | Host part of the service principal, if it differs from the host you connect to (load balancers, or a shared principal) |
| `KERBEROS_PRINCIPAL` + `KERBEROS_KEYTAB` | – | The server's one Kerberos identity, used for every Kerberos engine. If set, the server logs in from this keytab itself. If not, run `kinit` yourself first. |
| `KRB5_CONFIG` | `/etc/krb5.conf` | The `krb5.conf` that describes the cluster's realm |
| `IMPERSONATE` | `false` | Run each query as the caller (doAs). Needs the server on `--transport streamable-http` (or as a Workbench app), the HTTP transport on the engine, `KNOX_JWKS_URL`, and a keytab user the engines let impersonate (see [the cluster settings](docs/kerberos-on-workbench.md#cluster-settings-for-the-keytab-user)) |
| `KNOX_JWKS_URL` | – | The `https://` address where Knox publishes its token signing keys, to check who is calling. `KNOX_ISSUER` (default `KNOXSSO`) is checked too |
| `SHARED_IDENTITY` | `false` | Over HTTP without `IMPERSONATE`: accept that every caller queries as the server's own identity |
| `USE_SSL` | `true` | TLS on the direct connection |

**Common**

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE` | `default` | Database to start in (Hive and Impala) |
| `CA_CERT` | system trust store | PEM file with the cluster's CA |
| `VERIFY_CERT` | `true` | Set `false` only for testing |
| `ALLOW_WRITES` | `false` | Same as `--allow-writes` |
| `MAX_ROWS` | `1000` | Hard cap on rows returned by any call |
| `MAX_CELL_CHARS` | `4000` | Longer values are cut, with a note of the full length |
| `MAX_RESULT_CHARS` | `200000` | Total size of one result; rows beyond it are left out and `truncated` is set |
| `QUERY_TIMEOUT_SECONDS` | `300` | A statement still running after this is cancelled on the engine |
| `MAX_CONCURRENT_QUERIES` | `30` | Statements running at once on each engine, across all callers; beyond that a caller waits up to 30 seconds and is then told the server is busy |

## Operations

- **Health check:** `GET /health` returns `{"status": "ok", "engines": [...]}`. It does not contact
  the warehouses, so it stays cheap for load balancers and monitoring.
- **Audit log:** every statement sent to an engine writes one line to the server log (the
  Application's logs in Workbench) with the user, engine, outcome, duration and the first 300
  characters of the SQL. Requests refused before reaching an engine (no token, expired token,
  blocked by the read-only check) are not logged there. The token is never logged.

  ```
  2026-12-04 10:02:11,512 AUDIT user=alice engine=impala ok rows=4 seconds=1.3 sql=select ...
  ```

- **Runaway queries:** a statement that exceeds `QUERY_TIMEOUT_SECONDS` is stopped on the engine
  (cancelled by the server on Hive and Impala, by Trino itself on Trino).
- **Session reuse:** a caller's Hive or Impala session is kept for a few minutes and reused by
  their next calls, which roughly halves the time per call. Sessions are never shared between
  callers, one that the engine has dropped is replaced without an error, and nothing is reused
  when writes are allowed.
- **Concurrency:** engine calls run in parallel, so a slow query from one user does not block
  others. The server holds no state that matters between requests, so an Application can be
  restarted freely.
- **Network hiccups and stopped warehouses:** on Hive and Impala a connection attempt that fails
  on the network is retried once; a warehouse that is stopped or still starting is reported as
  such, with advice to retry. A statement is never sent twice.
- **Expired or wrong tokens:** an expired token is refused straight away with a clear message; a
  token the warehouse rejects (revoked, or from another environment) is reported as such.

## Security notes

- Queries run as the connecting user; **Ranger policies are the real access control**.
- A server that impersonates accepts a caller's name only from a Knox token whose signature,
  issuer and expiry check out against Knox's published keys.
- Keytabs, `krb5.conf` and certificates never belong in git; `.gitignore` excludes them.
- With `knox` the server does no authentication of its own: the engine validates the caller's
  token on every query. Anyone who can reach the URL can see the tool list and `list_engines`
  (host names), nothing more.
- With `SHARED_IDENTITY=true` there is no per-caller check at all: anyone who can reach the URL
  queries as the server's Kerberos identity.
- The read-only check (one statement, must start with `SELECT`/`WITH`/`FROM`/`SHOW`/`DESCRIBE`/
  `EXPLAIN`/`VALUES`, no write keywords) is a guard rail for the agent, not a security boundary.

## Code layout

```
src/cloudera_query_engines_mcp/
  config.py      settings from env vars: which engines, which auth
  connection.py  run one statement (Hive and Impala via impyla, Trino via its own client)
  dialect.py     how each engine spells the same request (quoting, catalogs, metadata tables)
  identity.py    check a caller's Knox token, for impersonation
  sql.py         read-only check and identifier quoting
  server.py      the MCP tools, the command line and the HTTP server
app/server.py    launch script for a Cloudera AI Workbench Application
docs/            hosting on Workbench with Kerberos and a service keytab
```

## Development

```bash
uv run pytest
uv run ruff check .
```

The unit tests need no cluster. To run the live tests against a running server and real
warehouses (they only read):

```bash
CQE_LIVE_URL=http://127.0.0.1:8000/mcp CQE_LIVE_TOKEN=<jwt-token> uv run pytest tests/test_live.py -v
```
