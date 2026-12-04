"""Configuration: which engines are on, and how each one authenticates.

Everything comes from environment variables, so an MCP client can set it in its
"env" block. The auth choice can also be given on the command line (see server.py).

An engine is enabled by giving it an auth mode and a host:

    AUTH=knox  HIVE_HOST=...  IMPALA_HOST=...  TRINO_HOST=...     (one auth for all)
    HIVE_AUTH=kerberos  IMPALA_AUTH=knox                          (or one per engine)

kerberos -> connect straight to HiveServer2 / Impala with a Kerberos ticket: your own
            (a local server), or a service keytab the server holds. With IMPERSONATE=true
            the server then runs each query as the caller (doAs).
knox     -> connect over HTTPS with the Knox token each caller sends in their request.
            The server keeps no Knox credentials, so this needs the HTTP transport.
            Where it connects depends on what is set:
              HIVE_HOST / IMPALA_HOST -> straight to that CDW Virtual Warehouse
              KNOX_HOST               -> through the Knox gateway (Data Hub, Base)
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
    impersonate: bool = False  # run each query as the caller (doAs) instead of as that identity
    do_as: str = ""  # the caller, filled in per request when impersonating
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
    # Impersonation: where Knox publishes the keys that prove a caller's token is genuine.
    knox_jwks_url: str = ""
    knox_issuer: str = "KNOXSSO"
    ca_cert: str = ""
    verify_cert: bool = True
    shared_identity: bool = False  # accept that every HTTP caller uses the server's Kerberos identity

    def engine(self, name: str | None) -> EngineConfig:
        """Look up an engine by name; with no name, use the only (or first) enabled one."""
        name = (name or next(iter(self.engines))).lower()
        if name not in self.engines:
            raise ConfigError(f"Engine '{name}' is not enabled. Enabled engines: {', '.join(self.engines)}")
        return self.engines[name]


def _kerberos_engine(name: str, common: dict) -> EngineConfig:
    prefix = name.upper()
    host = _env(f"{prefix}_HOST")
    if not host:
        raise ConfigError(f"{prefix}_AUTH=kerberos needs {prefix}_HOST")
    # One identity, from one keytab, for every Kerberos engine on this server.
    principal, keytab = _env("KERBEROS_PRINCIPAL"), _env("KERBEROS_KEYTAB")
    if bool(principal) != bool(keytab):
        raise ConfigError("Set both KERBEROS_PRINCIPAL and KERBEROS_KEYTAB, or neither")
    if keytab and not os.path.isfile(keytab):
        raise ConfigError(f"Keytab file not found: {keytab}")
    http_path, impersonate = _env(f"{prefix}_HTTP_PATH"), _flag("IMPERSONATE", False)
    if impersonate and not http_path:
        raise ConfigError(
            f"IMPERSONATE needs {name} on the HTTP transport: set {prefix}_HTTP_PATH (usually "
            f"'cliservice') and {prefix}_PORT (Hive 10001, Impala 28000)"
        )
    return EngineConfig(
        name=name,
        auth="kerberos",
        host=host,
        port=_int(f"{prefix}_PORT", DEFAULT_PORT[name]),
        http_path=http_path,
        kerberos_service_name=_env(f"{prefix}_KERBEROS_SERVICE_NAME", DEFAULT_SERVICE_NAME[name]),
        krb_host=_env(f"{prefix}_KRB_HOST"),
        kerberos_principal=principal,
        kerberos_keytab=keytab,
        impersonate=impersonate,
        use_ssl=_flag("USE_SSL", True),
        **common,
    )


def _trino_engine(common: dict) -> EngineConfig:
    """Trino on a CDW Virtual Warehouse: its own HTTPS protocol, the caller's Knox token."""
    host = _env("TRINO_HOST")
    if not host:
        raise ConfigError("TRINO_AUTH=knox needs TRINO_HOST (a CDW Trino Virtual Warehouse)")
    return EngineConfig(
        name="trino",
        auth="knox",
        host=host,
        port=_int("TRINO_PORT", 443),
        catalog=_env("TRINO_CATALOG", "hive"),
        use_ssl=True,
        **common,
    )


def _knox_engine(name: str, common: dict) -> EngineConfig:
    prefix = name.upper()
    warehouse_host, gateway_host = _env(f"{prefix}_HOST"), _env("KNOX_HOST")

    if warehouse_host:
        # A CDW Virtual Warehouse: it checks the Knox token itself, no gateway in between.
        host, port = warehouse_host, _int(f"{prefix}_PORT", 443)
        http_path = _env(f"{prefix}_HTTP_PATH", "cliservice")
    elif gateway_host:
        # Through the Knox gateway: <gateway path>/<topology>/<engine>. The gateway path is
        # "gateway" on Base and the cluster name on Data Hub.
        host, port = gateway_host, _int("KNOX_PORT", 8443)
        default_path = (
            f"{_env('KNOX_GATEWAY_PATH', 'gateway')}/{_env('KNOX_TOPOLOGY', 'cdp-proxy-token')}/{name}"
        )
        http_path = _env(f"{prefix}_KNOX_PATH", default_path)
    else:
        raise ConfigError(
            f"{prefix}_AUTH=knox needs {prefix}_HOST (a CDW Virtual Warehouse) or KNOX_HOST (a Knox gateway)"
        )

    return EngineConfig(
        name=name,
        auth="knox",
        host=host,
        port=port,
        http_path=http_path.strip("/"),
        use_ssl=True,  # a bearer token must never travel in plain text
        **common,
    )


def load_settings(auth_overrides: dict[str, str] | None = None, default_auth: str = "") -> Settings:
    """Build Settings from the environment.

    From the command line, `auth_overrides` (--hive-auth ...) wins over HIVE_AUTH ..., and
    `default_auth` (--auth) wins over AUTH.
    """
    auth_overrides = auth_overrides or {}
    default_auth = (default_auth or _env("AUTH")).lower()
    common = {
        "database": _env("DATABASE", "default"),
        "verify_cert": _flag("VERIFY_CERT", True),
        "ca_cert": _env("CA_CERT"),
    }

    engines = {}
    for name in ENGINES:
        own = (auth_overrides.get(name) or _env(f"{name.upper()}_AUTH")).lower()
        # The auth for all engines only switches on the ones that have somewhere to connect to.
        via_gateway = name != "trino" and default_auth == "knox" and _env("KNOX_HOST")
        auth = own or (default_auth if _env(f"{name.upper()}_HOST") or via_gateway else "")
        if not auth:
            continue  # engine not enabled
        if auth not in AUTH_MODES:
            raise ConfigError(f"Auth for {name} must be one of {AUTH_MODES}, got '{auth}'")
        if name == "trino":
            if auth != "knox":
                raise ConfigError("Trino supports only knox auth (the caller's Knox token)")
            engines[name] = _trino_engine(common)
        elif auth == "kerberos":
            engines[name] = _kerberos_engine(name, common)
        else:
            engines[name] = _knox_engine(name, common)

    if not engines:
        raise ConfigError(
            "No engine enabled. Set AUTH to 'knox' or 'kerberos' together with HIVE_HOST, IMPALA_HOST "
            "and/or TRINO_HOST (or KNOX_HOST for a gateway); or set HIVE_AUTH / IMPALA_AUTH / TRINO_AUTH."
        )

    jwks_url = _env("KNOX_JWKS_URL")
    if jwks_url and not jwks_url.startswith("https://"):
        raise ConfigError("KNOX_JWKS_URL must be an https:// address")
    if any(engine.impersonate for engine in engines.values()) and not jwks_url:
        raise ConfigError(
            "IMPERSONATE needs KNOX_JWKS_URL, the address where Knox publishes its token signing keys "
            "(https://<knox-host>:8443/gateway/homepage/knoxtoken/api/v1/jwks.json), to check who is calling"
        )

    return Settings(
        engines=engines,
        allow_writes=_flag("ALLOW_WRITES", False),
        max_rows=_int("MAX_ROWS", 1000),
        max_cell_chars=_int("MAX_CELL_CHARS", 4000),
        max_result_chars=_int("MAX_RESULT_CHARS", 200000),
        query_timeout=_int("QUERY_TIMEOUT_SECONDS", 300),
        max_concurrent_queries=_int("MAX_CONCURRENT_QUERIES", 30),
        startup_wait=_int("STARTUP_WAIT_SECONDS", 20),
        knox_jwks_url=jwks_url,
        knox_issuer=_env("KNOX_ISSUER", "KNOXSSO"),
        ca_cert=common["ca_cert"],
        verify_cert=common["verify_cert"],
        shared_identity=_flag("SHARED_IDENTITY", False),
    )
