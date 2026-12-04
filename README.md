<h1 align="center">Cloudera Query Engines MCP</h1>

<p align="center">
  Query Hive, Impala and Trino, including Iceberg tables, on Cloudera from your coding agent.
</p>

<p align="center">
  <img alt="Cloudera" src="https://img.shields.io/badge/Cloudera-F96702?style=flat-square&logo=cloudera&logoColor=white">
  <img alt="Apache Hive" src="https://img.shields.io/badge/Apache%20Hive-FDEE21?style=flat-square&logo=apachehive&logoColor=black">
  <img alt="Apache Impala" src="https://img.shields.io/badge/Apache%20Impala-0E76BD?style=flat-square&logo=apache&logoColor=white">
  <img alt="Trino" src="https://img.shields.io/badge/Trino-DD00A1?style=flat-square&logo=trino&logoColor=white">
  <img alt="Apache Iceberg" src="https://img.shields.io/badge/Apache%20Iceberg-3C8DBC?style=flat-square&logo=apache&logoColor=white">
</p>

<p align="center">
  <img alt="Model Context Protocol" src="https://img.shields.io/badge/MCP-server-000000?style=flat-square&logo=modelcontextprotocol&logoColor=white">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white">
  <img alt="Auth: Knox JWT or Kerberos" src="https://img.shields.io/badge/Auth-Knox%20JWT%20%7C%20Kerberos-4B5563?style=flat-square">
  <img alt="Read-only by default" src="https://img.shields.io/badge/Read--only-by%20default-2E7D32?style=flat-square">
</p>

MCP server for querying Hive, Impala and Trino, including Iceberg tables, on Cloudera from
coding agents such as Claude Code, GitHub Copilot, Claude Desktop and Cursor.

- Clusters with Knox: each caller sends their own Knox JWT and queries run as that user.
- Clusters without Knox: Kerberos, with the user's own keytab (local) or one service keytab (shared).
- Works with CDW Virtual Warehouses, Data Hub and Base clusters.
- Read-only by default.

A server uses one auth mode: `AUTH=knox` or `AUTH=kerberos`.

## Deployment options

| Cluster | `AUTH` | Where the server runs | Queries run as |
|---|---|---|---|
| CDW Virtual Warehouses (Hive, Impala, Trino) | `knox` | Workbench Application | The caller (Knox JWT) |
| Data Hub or Base with Knox (Hive, Impala) | `knox` | Workbench Application | The caller (Knox JWT) |
| Data Hub or Base without Knox (Hive, Impala) | `kerberos` | The user's machine | The user's own keytab |
| Data Hub or Base without Knox (Hive, Impala) | `kerberos` | Workbench Application | One service keytab, shared by all callers |

## Quick start: CDW on Workbench

1. Enable JWT authentication on each Virtual Warehouse ([how](#enable-jwt-on-a-virtual-warehouse)).
2. Create a Workbench project from this repository.
3. Create an Application:
   - Script: `app/server.py`
   - Enable Unauthenticated Access: on
   - Environment variables (set only the engines you have):

     ```
     AUTH=knox
     HIVE_HOST=hs2-<warehouse>.<env>.cloudera.site
     IMPALA_HOST=coordinator-<warehouse>.<env>.cloudera.site
     TRINO_HOST=<warehouse>.<env>.cloudera.site
     ```

4. Check `https://<app>.<workbench-domain>/health` returns `{"status": "ok", ...}`.
5. Each user [generates a Knox JWT](#generate-a-knox-jwt) and [connects their agent](#connect-an-agent).

One Application serves one warehouse per engine. For more warehouses, deploy more Applications.

## Connect an agent

### Shared server (Knox JWT)

```bash
claude mcp add --transport http cloudera-query-engines-mcp https://<app>.<workbench-domain>/mcp \
  --header "Authorization: Bearer <knox-jwt>"
```

```json
{
  "mcpServers": {
    "cloudera-query-engines-mcp": {
      "type": "http",
      "url": "https://<app>.<workbench-domain>/mcp",
      "headers": { "Authorization": "Bearer <knox-jwt>" }
    }
  }
}
```

`X-Knox-Token: <knox-jwt>` is accepted instead of `Authorization`. When the token expires,
generate a new one and update the header.

### Local server (Kerberos, your own keytab)

For clusters without Knox.

```bash
uv sync --extra kerberos
```

```json
{
  "mcpServers": {
    "cloudera-query-engines-mcp": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/cloudera-query-engines-mcp", "--extra", "kerberos",
               "cloudera-query-engines-mcp", "--auth", "kerberos"],
      "env": {
        "HIVE_HOST": "hs2.example.com",
        "HIVE_PORT": "10001",
        "HIVE_HTTP_PATH": "cliservice",
        "IMPALA_HOST": "impala.example.com",
        "KERBEROS_PRINCIPAL": "alice@EXAMPLE.COM",
        "KERBEROS_KEYTAB": "/path/to/alice.keytab",
        "KRB5_CONFIG": "/path/to/krb5.conf",
        "CA_CERT": "/path/to/cluster-ca.pem"
      }
    }
  }
}
```

- Omit `KERBEROS_PRINCIPAL` and `KERBEROS_KEYTAB` to use the ticket from your own `kinit`.
- Omit `HIVE_PORT` and `HIVE_HTTP_PATH` for the binary transport (port 10000).
- Omit `KRB5_CONFIG` if `/etc/krb5.conf` already has the realm.

### Both

Add two servers, one per cluster:

```json
{
  "mcpServers": {
    "cloudera-query-engines-mcp-cdw": {
      "type": "http",
      "url": "https://<app>.<workbench-domain>/mcp",
      "headers": { "Authorization": "Bearer <knox-jwt>" }
    },
    "cloudera-query-engines-mcp-base": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/cloudera-query-engines-mcp", "--extra", "kerberos",
               "cloudera-query-engines-mcp", "--auth", "kerberos"],
      "env": { "HIVE_HOST": "hs2.example.com", "IMPALA_HOST": "impala.example.com" }
    }
  }
}
```

### GitHub Copilot (VS Code)

Add the server to your user configuration (Command Palette > `MCP: Open User Configuration`) or
to `.vscode/mcp.json` in a workspace. Do not commit a file that contains a token.

Shared server (Knox JWT):

```json
{
  "servers": {
    "cloudera-query-engines-mcp": {
      "type": "http",
      "url": "https://<app>.<workbench-domain>/mcp",
      "headers": { "Authorization": "Bearer <knox-jwt>" }
    }
  }
}
```

Local server (Kerberos):

```json
{
  "servers": {
    "cloudera-query-engines-mcp": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--directory", "/path/to/cloudera-query-engines-mcp", "--extra", "kerberos",
               "cloudera-query-engines-mcp", "--auth", "kerberos"],
      "env": {
        "HIVE_HOST": "hs2.example.com",
        "IMPALA_HOST": "impala.example.com",
        "KERBEROS_PRINCIPAL": "alice@EXAMPLE.COM",
        "KERBEROS_KEYTAB": "/path/to/alice.keytab",
        "KRB5_CONFIG": "/path/to/krb5.conf",
        "CA_CERT": "/path/to/cluster-ca.pem"
      }
    }
  }
}
```

Start the server from the file (Start above the entry) and use Copilot Chat in Agent mode.

## Other deployments

### Data Hub or Base with Knox

Same as the quick start, with these variables. Hive and Impala go through the Knox gateway.

```
AUTH=knox
KNOX_HOST=<gateway-host>
KNOX_PORT=8443
KNOX_GATEWAY_PATH=gateway
```

On Data Hub use `KNOX_PORT=443` and the cluster name as `KNOX_GATEWAY_PATH`.

### Data Hub or Base without Knox, shared server

One service keytab, all callers query as that user. See
[docs/kerberos-on-workbench.md](docs/kerberos-on-workbench.md).

### Outside Workbench

```bash
cloudera-query-engines-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

## Tools

| Tool | Description |
|---|---|
| `list_engines` | Enabled engines, hosts and auth mode |
| `list_databases` | Databases (schemas on Trino) |
| `list_tables` | Tables and views, optional name pattern (`order*`) |
| `describe_table` | Columns and `is_iceberg`; on Hive and Impala also partitions, location, format, properties |
| `show_create_table` | `CREATE TABLE` statement |
| `preview_table` | First rows (default 10) |
| `profile_table` | Row count; per column nulls, distinct, min, max |
| `list_partitions` | Partitions of a table |
| `explain_query` | Execution plan, without running the query |
| `run_query` | Run one SQL statement (`max_rows` default 100) |
| `iceberg_metadata` | `snapshots`, `history`, `files`, `manifests`, `partitions`, `entries`, `refs` |

All tools except `list_engines` take an optional `engine` (`hive`, `impala`, `trino`); the default is
the first enabled engine. Prompts: `explore_database`, `iceberg_table_report`.

### Iceberg time travel

| Engine | By time | By snapshot |
|---|---|---|
| Hive, Impala | `FROM db.t FOR SYSTEM_TIME AS OF '2026-01-31 10:00:00'` | `FOR SYSTEM_VERSION AS OF <id>` |
| Trino | `FROM iceberg.db.t FOR TIMESTAMP AS OF TIMESTAMP '2026-01-31 10:00:00 UTC'` | `FOR VERSION AS OF <id>` |

### Trino table names

In SQL, Trino tables are `catalog.schema.table`: `iceberg.<schema>.<table>` for Iceberg tables,
`hive.<schema>.<table>` for the rest. `describe_table` returns the full name. Tools that take a
`database` resolve the catalog themselves.

## Configuration

Environment variables. Examples in [.env.example](.env.example).

### Engines

| Variable | Default | Description |
|---|---|---|
| `AUTH` | | `knox` or `kerberos` (`--auth`). Required |
| `HIVE_HOST`, `IMPALA_HOST`, `TRINO_HOST` | | Engine host. An engine is enabled when its host is set. Trino is `knox` only |
| `HIVE_PORT`, `IMPALA_PORT`, `TRINO_PORT` | knox: `443`; kerberos: `10000`, `21050` | Engine port |
| `HIVE_HTTP_PATH`, `IMPALA_HTTP_PATH` | knox: `cliservice`; kerberos: unset | HTTP transport path. Kerberos: set to `cliservice` with port `10001` (Hive) or `28000` (Impala) |
| `TRINO_CATALOG` | `hive` | Catalog used to list schemas and tables |
| `DATABASE` | `default` | Initial database (Hive, Impala) |

### Knox gateway

| Variable | Default | Description |
|---|---|---|
| `KNOX_HOST` | | Gateway host. Enables Hive and Impala through the gateway when they have no host of their own |
| `KNOX_PORT` | `8443` | |
| `KNOX_GATEWAY_PATH` | `gateway` | First path segment; the cluster name on Data Hub |
| `KNOX_TOPOLOGY` | `cdp-proxy-token` | Path is `<gateway path>/<topology>/<engine>` |
| `HIVE_KNOX_PATH`, `IMPALA_KNOX_PATH` | | Full path override |

### Kerberos

| Variable | Default | Description |
|---|---|---|
| `KERBEROS_PRINCIPAL`, `KERBEROS_KEYTAB` | | The server's identity, used for every engine. Unset: use the existing ticket cache |
| `KRB5_CONFIG` | `/etc/krb5.conf` | krb5.conf for the cluster's realm |
| `HIVE_KRB_HOST`, `IMPALA_KRB_HOST` | engine host | Host in the engine's service principal, if different from the host you connect to |
| `HIVE_KERBEROS_SERVICE_NAME`, `IMPALA_KERBEROS_SERVICE_NAME` | `hive`, `impala` | Service name in the engine's principal |
| `USE_SSL` | `true` | TLS to the engine |
| `SHARED_IDENTITY` | `false` | Required to run `AUTH=kerberos` over HTTP: confirms all callers query as the server's identity |

### TLS and limits

| Variable | Default | Description |
|---|---|---|
| `CA_CERT` | system trust store | CA certificate (PEM) |
| `VERIFY_CERT` | `true` | Verify engine certificates |
| `ALLOW_WRITES` | `false` | Allow DML and DDL (`--allow-writes`) |
| `MAX_ROWS` | `1000` | Row cap per call |
| `MAX_CELL_CHARS` | `4000` | Longer values are truncated |
| `MAX_RESULT_CHARS` | `200000` | Result size cap; further rows are dropped and `truncated` is set |
| `QUERY_TIMEOUT_SECONDS` | `300` | Longer statements are cancelled |
| `MAX_CONCURRENT_QUERIES` | `30` | Running statements per engine; callers wait up to 30 s, then get a busy error |
| `STARTUP_WAIT_SECONDS` | `20` | Wait for an engine that is not answering before reporting it as starting; `0` disables |

## CDW console steps

### Warehouse host

Virtual Warehouse > Actions:

| Engine | Menu item | Variable |
|---|---|---|
| Hive | Copy JDBC URL | `HIVE_HOST` (the `hs2-...` host) |
| Impala | Copy JWT Auth Connection String | `IMPALA_HOST` (the `coordinator-...` host) |
| Trino | Copy Trino URL | `TRINO_HOST` |

![Hive Virtual Warehouse actions](images/hive_cdw.png)
![Impala Virtual Warehouse actions](images/impala_cdw.png)
![Trino Virtual Warehouse actions](images/trino_cdw.png)

### Enable JWT on a Virtual Warehouse

Existing warehouse: Permissions > Authentication > Enable JWT Authentication, then apply.

![Enable JWT Authentication on an existing warehouse](images/enable_jwt_auth_cdw.png)

New warehouse: tick Enable JWT Authentication in the create form.

![Enable JWT Authentication when creating a warehouse](images/create_vw_enable_jwt.png)

### Generate a Knox JWT

1. Virtual Warehouse > Actions > JWT Auth Token Generator, or Management Console > Environments >
   your environment > Data Lake > Token Integration.

   ![Token Integration on the Data Lake page](images/token1.png)

2. Token Generation: set a lifetime, generate, copy the JWT Token (not the Passcode Token).
   It is shown once.

   ![Knox home page](images/token1_2.png)
   ![Generated token](images/use_JWT_token_generated.png)

3. Token Management lists and revokes tokens.

   ![Token Management](images/token1_3.png)

A token is valid for all warehouses in the environment it was generated in, up to the configured
maximum lifetime (1 day by default).

## Operations

- Health: `GET /health` returns `{"status": "ok", "engines": [...]}`. It does not contact the engines.
- Audit log: one line per statement sent to an engine, in the server log.

  ```
  2026-12-04 10:02:11,512 AUDIT user=alice engine=impala ok rows=4 seconds=1.3 sql=select ...
  ```

  SQL is cut at 300 characters. Tokens are never logged.
- Timeouts: statements over `QUERY_TIMEOUT_SECONDS` are cancelled on the engine.
- Sessions: Hive and Impala sessions are reused per caller for up to 4 minutes, never across
  callers, and not when writes are allowed.
- Suspended warehouses: if an engine has not answered in the last 5 minutes, the server sends
  `SELECT 1` first. If there is no answer within `STARTUP_WAIT_SECONDS`, the caller gets a
  "warehouse is starting" error and the wake-up continues in the background.
- Retries: a failed connection attempt is retried once. A statement is never sent twice.
- Restarts: the server keeps no state that needs to survive a restart.

## Security

- Ranger is the access control. The read-only check blocks writes from the agent but is not a
  security boundary.
- `knox`: the engine validates the caller's token on every query. Without a token, a caller sees
  only the tool list and `list_engines`.
- `kerberos`, local: queries run as the keytab's user.
- `kerberos`, shared (`SHARED_IDENTITY=true`): no per-caller check. Anyone who can reach the URL
  queries as the service user. Use a read-only, least-privilege service user and control who can
  reach the server.
- Never commit keytabs, `krb5.conf` or certificates. `.gitignore` excludes them.

## Compatibility

| Environment | Tested |
|---|---|
| CDW Hive, Impala, Trino (Knox JWT) | All tools, Iceberg metadata and time travel |
| Base 7.1.9, Kerberos, own keytab | All tools. Iceberg on Impala only; snapshots through `DESCRIBE HISTORY` |
| Base 7.1.9, Kerberos, service keytab over HTTP | Hive, Impala |
| Base 7.1.9, Knox gateway | Hive, Impala |

## Development

```bash
uv sync --extra kerberos
uv run pytest
uv run ruff check .
```

Live tests against a running server (read-only):

```bash
CQE_LIVE_URL=http://127.0.0.1:8000/mcp CQE_LIVE_TOKEN=<knox-jwt> uv run pytest tests/test_live.py -v
```

```
src/cloudera_query_engines_mcp/
  config.py      settings
  connection.py  run a statement (impyla for Hive and Impala, trino client for Trino)
  dialect.py     per-engine SQL
  sql.py         read-only check, identifier quoting
  server.py      tools, CLI, HTTP server
app/server.py    Workbench Application entry point
```
