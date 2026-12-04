"""Configuration: which engines are on, and how the server authenticates.

Everything comes from environment variables, so an MCP client can set it in its
"env" block. One server uses one auth mode, for every engine that has a host:

    AUTH=knox      HIVE_HOST=...  IMPALA_HOST=...  TRINO_HOST=...   (or KNOX_HOST for a gateway)
    AUTH=kerberos  HIVE_HOST=...  IMPALA_HOST=...

knox     -> the cluster has Knox. Connect over HTTPS with the Knox token each caller sends
            in their request: straight to a CDW Virtual Warehouse, or through the Knox
            gateway. The server keeps no credentials, so this needs the HTTP transport.
kerberos -> the cluster has no Knox. Connect straight to HiveServer2 / Impala with a
            Kerberos ticket: your own (a local server) or one service keytab (a shared server).
"""

import os
from dataclasses import dataclass

ENGINES = ("hive", "impala", "trino")
AUTH_MODES = ("kerberos", "knox")

# Direct (Kerberos) defaults per engine: HiveServer2 protocol port and service principal name.
DEFAULT_PORT = {"hive": 10000, "impala": 21050}
DEFAULT_SERVICE_NAME = {"hive": "hive", "impala": "impala"}


class ConfigError(ValueError):
    """The configuration is missing something or contradicts itself."""


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _int(name: str, default: int) -> int:
    value = _env(name, str(default))
    if not value.isdigit():
        raise ConfigError(f"{name} must be a whole number, got '{value}'")
    return int(value)


def _flag(name: str, default: bool) -> bool:
    return _env(name, str(default)).lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class EngineConfig:
    """Everything needed to open a connection to one engine."""

    name: str  # "hive", "impala" or "trino"
    auth: str  # "kerberos" or "knox"
    host: str
    port: int
    http_path: str = ""  # empty = binary transport; set = HTTP transport
    database: str = "default"
    use_ssl: bool = True
    verify_cert: bool = True
    ca_cert: str = ""  # PEM file; empty = system trust store
    # kerberos
    kerberos_service_name: str = ""
    krb_host: str = ""  # host part of the service principal, when it differs from `host`
    kerberos_principal: str = ""  # who the server logs in as, from this keytab; empty = the
    kerberos_keytab: str = ""  #     ticket already in the default cache (your own `kinit`)
    # knox: the caller's token, filled in per request (never from configuration)
    token: str = ""
    # trino: the catalog used when listing schemas and tables
    catalog: str = "hive"


@dataclass(frozen=True)
class Settings:
    engines: dict[str, EngineConfig]
    allow_writes: bool = False
    max_rows: int = 1000  # hard cap on rows returned by one call
    max_cell_chars: int = 4000  # longer values are cut, so one huge cell cannot flood the agent
    max_result_chars: int = 200_000  # total size of one result; rows beyond it are left out
    query_timeout: int = 300  # seconds; a statement still running after this is cancelled
    max_concurrent_queries: int = 30  # statements running at once on each engine, across all callers
    startup_wait: int = 20  # seconds a caller waits for an engine that is not answering (0 = no check)
    shared_identity: bool = False  # Kerberos over HTTP: every caller uses the server's identity

    def engine(self, name: str | None) -> EngineConfig:
        """Look up an engine by name; with no name, use the only (or first) enabled one."""
        name = (name or next(iter(self.engines))).lower()
        if name not in self.engines:
            raise ConfigError(f"Engine '{name}' is not enabled. Enabled engines: {', '.join(self.engines)}")
        return self.engines[name]


def _kerberos_engine(name: str, common: dict) -> EngineConfig:
    prefix = name.upper()
    # One identity, from one keytab, for every engine on this server.
    principal, keytab = _env("KERBEROS_PRINCIPAL"), _env("KERBEROS_KEYTAB")
    if bool(principal) != bool(keytab):
        raise ConfigError("Set both KERBEROS_PRINCIPAL and KERBEROS_KEYTAB, or neither")
    if keytab and not os.path.isfile(keytab):
        raise ConfigError(f"Keytab file not found: {keytab}")
    return EngineConfig(
        name=name,
        auth="kerberos",
        host=_env(f"{prefix}_HOST"),
        port=_int(f"{prefix}_PORT", DEFAULT_PORT[name]),
        http_path=_env(f"{prefix}_HTTP_PATH"),
        kerberos_service_name=_env(f"{prefix}_KERBEROS_SERVICE_NAME", DEFAULT_SERVICE_NAME[name]),
        krb_host=_env(f"{prefix}_KRB_HOST"),
        kerberos_principal=principal,
        kerberos_keytab=keytab,
        use_ssl=_flag("USE_SSL", True),
        **common,
    )


def _knox_engine(name: str, common: dict) -> EngineConfig:
    prefix = name.upper()
    host = _env(f"{prefix}_HOST")
    if name == "trino":
        # A CDW Trino Virtual Warehouse: its own HTTPS protocol.
        return EngineConfig(
            name=name,
            auth="knox",
            host=host,
            port=_int("TRINO_PORT", 443),
            catalog=_env("TRINO_CATALOG", "hive"),
            use_ssl=True,
            **common,
        )
    if host:
        # A CDW Virtual Warehouse: it checks the Knox token itself, no gateway in between.
        port, http_path = _int(f"{prefix}_PORT", 443), _env(f"{prefix}_HTTP_PATH", "cliservice")
    else:
        # Through the Knox gateway: <gateway path>/<topology>/<engine>. The gateway path is
        # "gateway" on Base and the cluster name on Data Hub.
        host, port = _env("KNOX_HOST"), _int("KNOX_PORT", 8443)
        default_path = (
            f"{_env('KNOX_GATEWAY_PATH', 'gateway')}/{_env('KNOX_TOPOLOGY', 'cdp-proxy-token')}/{name}"
        )
        http_path = _env(f"{prefix}_KNOX_PATH", default_path)
    return EngineConfig(
        name=name,
        auth="knox",
        host=host,
        port=port,
        http_path=http_path.strip("/"),
        use_ssl=True,  # a bearer token must never travel in plain text
        **common,
    )


def load_settings(auth: str = "") -> Settings:
    """Build Settings from the environment. `auth` (--auth on the command line) wins over AUTH."""
    auth = (auth or _env("AUTH")).lower()
    if auth not in AUTH_MODES:
        raise ConfigError(f"Set AUTH to 'knox' or 'kerberos' (got '{auth}')")
    common = {
        "database": _env("DATABASE", "default"),
        "verify_cert": _flag("VERIFY_CERT", True),
        "ca_cert": _env("CA_CERT"),
    }

    engines = {}
    for name in ENGINES:
        has_host = bool(_env(f"{name.upper()}_HOST"))
        if auth == "kerberos":
            if name == "trino" and has_host:
                raise ConfigError("Trino is supported with AUTH=knox only")
            if has_host:
                engines[name] = _kerberos_engine(name, common)
        elif has_host or (name != "trino" and _env("KNOX_HOST")):
            engines[name] = _knox_engine(name, common)

    if not engines:
        hosts = "HIVE_HOST, IMPALA_HOST or TRINO_HOST" + (
            " (or KNOX_HOST for a gateway)" if auth == "knox" else ""
        )
        raise ConfigError(f"No engine enabled. Set {hosts}.")

    return Settings(
        engines=engines,
        allow_writes=_flag("ALLOW_WRITES", False),
        max_rows=_int("MAX_ROWS", 1000),
        max_cell_chars=_int("MAX_CELL_CHARS", 4000),
        max_result_chars=_int("MAX_RESULT_CHARS", 200000),
        query_timeout=_int("QUERY_TIMEOUT_SECONDS", 300),
        max_concurrent_queries=_int("MAX_CONCURRENT_QUERIES", 30),
        startup_wait=_int("STARTUP_WAIT_SECONDS", 20),
        shared_identity=_flag("SHARED_IDENTITY", False),
    )
