"""Trino: its own SQL forms, catalogs and client, against fakes (no cluster needed)."""

from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from cloudera_query_engines_mcp import connection, dialect, server
from cloudera_query_engines_mcp.config import ConfigError, EngineConfig, Settings, load_settings

CTX = SimpleNamespace(headers={"authorization": "Bearer caller-token"})


def test_trino_spells_things_its_own_way():
    trino = dialect.for_engine("trino", "hive")
    assert trino.databases() == 'SHOW SCHEMAS FROM "hive"'
    assert trino.tables("sales", "order*") == 'SHOW TABLES FROM "hive"."sales" LIKE \'order%\''
    assert trino.tables("iceberg.sales", "") == 'SHOW TABLES FROM "iceberg"."sales"'
    assert trino.preview("iceberg.sales", "orders", 5) == 'SELECT * FROM "iceberg"."sales"."orders" LIMIT 5'
    assert trino.iceberg("iceberg.sales", "orders", "snapshots") == (
        'SELECT * FROM "iceberg"."sales"."orders$snapshots"'
    )
    assert trino.places("sales") == ["iceberg.sales", "hive.sales"]
    assert trino.places("hive.sales") == ["hive.sales"]


def test_hive_and_impala_keep_backticks():
    assert (
        dialect.for_engine("hive").preview("sales", "orders", 5) == "SELECT * FROM `sales`.`orders` LIMIT 5"
    )
    assert dialect.for_engine("impala").distinct == "NDV({c})"


class FakeTrino:
    """Stands in for the trino client: answers by statement, remembers how it was called."""

    def __init__(self, answers):
        self.answers, self.statements, self.connect_args = answers, [], None

    def connect(self, **args):
        self.connect_args = args
        fake = self

        class Cursor:
            description = None

            def execute(self, statement):
                fake.statements.append(statement)
                answer = fake.answers(statement)
                if isinstance(answer, Exception):
                    raise answer
                self.description, self.rows = [(c,) for c in answer[0]], answer[1]

            def fetchmany(self, size):
                return self.rows[:size]

            def cancel(self):
                pass

        return SimpleNamespace(cursor=Cursor, close=lambda: None)


@pytest.fixture
def trino(monkeypatch):
    def answers(statement):
        if '"iceberg"."sales"."customers"' in statement:
            return RuntimeError("Not an Iceberg table: sales.customers")
        return ["c"], [["x"]]

    fake = FakeTrino(answers)
    monkeypatch.setattr(connection.trino.dbapi, "connect", fake.connect)
    monkeypatch.setattr(connection, "_running", None)
    monkeypatch.setattr(connection, "_make_sure_awake", lambda settings, engine: None)
    config = EngineConfig(name="trino", auth="knox", host="trino.example.com", port=443)
    monkeypatch.setattr(server, "settings", Settings(engines={"trino": config}), raising=False)
    return fake


def test_trino_connects_with_the_callers_token_and_a_time_limit(trino):
    server.run_query(CTX, "select 1")
    args = trino.connect_args
    assert (args["host"], args["port"], args["http_scheme"]) == ("trino.example.com", 443, "https")
    assert isinstance(args["auth"], connection.trino.auth.JWTAuthentication)
    assert args["session_properties"] == {"query_max_execution_time": "300s"}


def test_a_plain_hive_table_is_found_in_the_hive_catalog(trino):
    result = server.describe_table(CTX, "sales", "customers")
    assert result["table"] == "hive.sales.customers" and result["is_iceberg"] is False
    assert trino.statements == [
        'DESCRIBE "iceberg"."sales"."customers"',
        'DESCRIBE "hive"."sales"."customers"',
    ]


def test_an_iceberg_table_is_found_first_try(trino):
    result = server.describe_table(CTX, "sales", "orders")
    assert result["table"] == "iceberg.sales.orders" and result["is_iceberg"] is True
    assert len(trino.statements) == 1


def test_other_trino_errors_are_not_retried_in_the_other_catalog(trino, monkeypatch):
    trino.answers = lambda statement: RuntimeError(
        "TABLE_NOT_FOUND: Table 'iceberg.sales.nope' does not exist"
    )
    with pytest.raises(ToolError, match="TABLE_NOT_FOUND"):
        server.preview_table(CTX, "sales", "nope")
    assert len(trino.statements) == 1


def test_nested_values_become_json_text():
    row = type("Row", (tuple,), {"_names": ("a", "b")})((1, "x"))
    assert connection._plain([1, 2], 100) == "[1, 2]"
    assert connection._plain({"k": 1}, 100) == '{"k": 1}'
    assert connection._plain(row, 100) == '{"a": 1, "b": "x"}'
    assert connection._plain(float("nan"), 100) == "nan"


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("AUTH", "HIVE_AUTH", "IMPALA_AUTH", "TRINO_AUTH", "HIVE_HOST", "IMPALA_HOST", "TRINO_HOST",
                 "KNOX_HOST"):  # fmt: skip
        monkeypatch.delenv(name, raising=False)


def test_one_auth_switches_on_every_engine_that_has_a_host(clean_env, monkeypatch):
    monkeypatch.setenv("AUTH", "knox")
    monkeypatch.setenv("IMPALA_HOST", "impala.example.com")
    monkeypatch.setenv("TRINO_HOST", "trino.example.com")
    settings = load_settings()
    assert list(settings.engines) == ["impala", "trino"]  # no HIVE_HOST, so no hive, and no error
    assert settings.engine("trino").port == 443 and settings.engine("trino").catalog == "hive"


def test_trino_needs_a_host_and_only_does_knox(clean_env, monkeypatch):
    monkeypatch.setenv("TRINO_AUTH", "knox")
    with pytest.raises(ConfigError, match="TRINO_HOST"):
        load_settings()
    monkeypatch.setenv("TRINO_HOST", "trino.example.com")
    monkeypatch.setenv("TRINO_AUTH", "kerberos")
    with pytest.raises(ConfigError, match="only knox"):
        load_settings()
