"""The tools and the query runner, against a fake engine (no cluster needed)."""

import logging
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from cloudera_query_engines_mcp import connection, server
from cloudera_query_engines_mcp.config import EngineConfig, Settings


class FakeCursor:
    """Stands in for an impyla cursor: remembers the SQL and hands back canned rows."""

    def __init__(self, engine):
        self.engine = engine
        self.description = None
        self.cancelled = self.used = False

    def execute_async(self, statement):
        if self.engine.stale and self.used:
            raise RuntimeError("Invalid SessionHandle")
        self.used = True
        self.engine.statements.append(statement)
        if self.engine.error:
            raise self.engine.error
        if self.engine.rows is not None:
            self.description = [(name,) for name in self.engine.columns]

    def is_executing(self):
        return self.engine.never_finishes

    def cancel_operation(self):
        self.cancelled = self.engine.cancelled = True

    def _wait_to_finish(self):
        pass

    def fetchmany(self, size):
        return self.engine.rows[:size]

    def close_operation(self):
        self.engine.operations_closed += 1

    def close(self):
        self.engine.cursors_closed += 1


class FakeEngine:
    def __init__(self):
        self.statements, self.columns, self.rows = [], ["c"], [("x",)]
        self.error, self.never_finishes, self.cancelled, self.closed = None, False, False, 0
        self.cursors_closed = self.operations_closed = self.sessions_opened = 0
        self.stale = False  # the next statement on an already-open session fails

    def connect(self, **args):
        self.connect_args = args
        self.sessions_opened += 1
        return SimpleNamespace(cursor=lambda: FakeCursor(self), close=self.close)

    def close(self):
        self.closed += 1


@pytest.fixture
def engine(monkeypatch):
    fake = FakeEngine()
    monkeypatch.setattr(connection, "connect", fake.connect)
    monkeypatch.setattr(connection, "_sessions", connection._Sessions())  # no leftovers between tests
    monkeypatch.setattr(connection, "_running", None)
    monkeypatch.setattr(connection, "_make_sure_awake", lambda settings, engine: None)
    config = EngineConfig(name="impala", auth="kerberos", host="impala.example.com", port=21050)
    monkeypatch.setattr(server, "settings", Settings(engines={"impala": config}, max_rows=5), raising=False)
    return fake


CTX = SimpleNamespace(headers=None)


def test_rows_are_capped_and_flagged(engine):
    engine.columns, engine.rows = ["id"], [(i,) for i in range(10)]
    result = server.run_query(CTX, "select id from t", max_rows=3)
    assert result["rows"] == [[0], [1], [2]]
    assert result["row_count"] == 3 and result["truncated"] is True
    # The statement is closed on the engine; the session is kept for the next call.
    assert engine.operations_closed == 1 and engine.cursors_closed == 0


def test_max_rows_cannot_exceed_the_server_cap(engine):
    engine.rows = [(i,) for i in range(10)]
    assert server.run_query(CTX, "select 1", max_rows=1000)["row_count"] == 5


def test_values_become_json_friendly_and_long_cells_are_cut(engine, monkeypatch):
    import datetime
    import decimal

    monkeypatch.setattr(server, "settings", Settings(engines=server.settings.engines, max_cell_chars=10))
    engine.columns = ["a", "b", "c", "d", "e"]
    engine.rows = [(decimal.Decimal("1.50"), datetime.date(2026, 1, 2), b"bytes", None, "x" * 50)]
    row = server.run_query(CTX, "select 1")["rows"][0]
    assert row[:4] == ["1.50", "2026-01-02", "bytes", None]
    assert row[4].startswith("x" * 10 + "...") and "50 characters" in row[4]


def test_statement_without_a_result_set(engine, monkeypatch):
    monkeypatch.setattr(server, "settings", Settings(engines=server.settings.engines, allow_writes=True))
    engine.rows = None
    assert server.run_query(CTX, "create table t (i int)") == {
        "engine": "impala", "columns": [], "rows": [], "row_count": 0, "truncated": False,
    }  # fmt: skip


def test_slow_query_is_cancelled(engine, monkeypatch):
    monkeypatch.setattr(server, "settings", Settings(engines=server.settings.engines, query_timeout=0))
    engine.never_finishes = True
    with pytest.raises(ToolError, match="cancelled after 0 seconds"):
        server.run_query(CTX, "select * from huge")
    assert engine.cancelled and engine.closed == 1


def test_engine_errors_reach_the_agent_and_the_connection_is_closed(engine):
    engine.error = RuntimeError("AnalysisException: Could not resolve table reference: 'nope'")
    with pytest.raises(ToolError, match="Could not resolve table reference"):
        server.run_query(CTX, "select * from nope")
    assert engine.cursors_closed == 1 and engine.closed == 1


def test_read_only_blocks_writes_before_reaching_the_engine(engine):
    with pytest.raises(ToolError, match="read-only"):
        server.run_query(CTX, "drop table t")
    assert engine.statements == []


def test_rejected_token_gets_an_actionable_message(monkeypatch):
    def refuse(**args):
        raise RuntimeError("HTTP code 401: Unauthorized")

    monkeypatch.setattr(connection, "connect", refuse)
    config = EngineConfig(name="hive", auth="knox", host="hs2.example.com", port=443, token="t")
    with pytest.raises(ConnectionError, match="rejected the Knox token"):
        connection.run(Settings(engines={"hive": config}), config, "select 1", 5)


def test_metadata_tools_build_safe_sql(engine):
    engine.rows = [("orders",), ("order_items",)]
    assert server.list_tables(CTX, "sales", pattern="order*") == ["orders", "order_items"]
    server.describe_table(CTX, "sales", "orders")
    server.preview_table(CTX, "sales", "orders", max_rows=2)
    server.iceberg_metadata(CTX, "sales", "orders", metadata="history")
    assert engine.statements == [
        "SHOW TABLES IN `sales` LIKE 'order*'",
        "DESCRIBE FORMATTED `sales`.`orders`",
        "SELECT * FROM `sales`.`orders` LIMIT 2",
        "SELECT * FROM `sales`.`orders`.history",
    ]
    for bad in ({"database": "a;b"}, {"database": "sales", "pattern": "x' or '1"}):
        with pytest.raises(ToolError):
            server.list_tables(CTX, **bad)


def test_describe_table_spots_iceberg(engine):
    engine.columns = ["col_name", "data_type", "comment"]
    engine.rows = [("id", "int", ""), ("", None, None), ("table_type", "ICEBERG ", None)]
    result = server.describe_table(CTX, "sales", "orders")
    assert result["is_iceberg"] is True
    assert result["details"] == [["id", "int", ""], ["table_type", "ICEBERG", ""]]


def test_explain_and_show_create_return_text(engine):
    engine.rows = [("PLAN-ROOT SINK",), ("00:SCAN HDFS",)]
    assert server.explain_query(CTX, "select * from t") == "PLAN-ROOT SINK\n00:SCAN HDFS"
    assert engine.statements[-1] == "EXPLAIN select * from t"
    with pytest.raises(ToolError, match="read-only"):
        server.explain_query(CTX, "insert into t values (1)")
    engine.rows = [("CREATE TABLE sales.orders (",), ("  id INT)",)]
    assert server.show_create_table(CTX, "sales", "orders") == "CREATE TABLE sales.orders (\n  id INT)"


def test_audit_log_records_who_ran_what_but_never_the_token(engine, caplog):
    with caplog.at_level(logging.INFO, logger="cloudera_query_engines_mcp.audit"):
        server.run_query(CTX, "select   1\n from t")
    line = caplog.records[-1].getMessage()
    assert "engine=impala" in line and "ok rows=1" in line and "sql=select 1 from t" in line


def test_hive_only_column_types_are_known_to_the_client():
    from impala import hiveserver2

    assert hiveserver2.TTypeId._VALUES_TO_NAMES[22] == "TIMESTAMPLOCALTZ_TYPE"
    assert "TIMESTAMPLOCALTZ" in hiveserver2._TTypeId_to_TColumnValue_getters
    assert "INTERVAL" in hiveserver2._TTypeId_to_TColumnValue_getters


def test_sessions_are_reused_by_the_same_caller(engine):
    for _ in range(3):
        server.run_query(CTX, "select 1")
    assert engine.sessions_opened == 1 and engine.operations_closed == 3


def test_a_failed_statement_does_not_leave_its_session_in_the_pool(engine):
    server.run_query(CTX, "select 1")
    engine.error = RuntimeError("AnalysisException: bad column")
    with pytest.raises(ToolError):
        server.run_query(CTX, "select nope")
    engine.error = None
    server.run_query(CTX, "select 1")
    assert engine.sessions_opened == 2 and engine.cursors_closed == 1  # the failed one was closed


def test_a_session_the_engine_dropped_is_replaced_without_an_error(engine):
    server.run_query(CTX, "select 1")
    engine.stale = True
    assert server.run_query(CTX, "select 2")["row_count"] == 1
    assert engine.sessions_opened == 2


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("timed out"),  # the statement may already be running
        RuntimeError(
            "AnalysisException: Could not resolve column 'session_id'"
        ),  # a SQL error, not a lost session
    ],
)
def test_a_statement_is_never_sent_twice_unless_the_session_was_gone(engine, error):
    server.run_query(CTX, "select 1")  # leaves a session to reuse
    engine.error = error
    with pytest.raises(ToolError):
        server.run_query(CTX, "select session_id from t")
    assert engine.statements.count("select session_id from t") == 1


def test_sessions_are_not_reused_when_writes_are_allowed(engine, monkeypatch):
    monkeypatch.setattr(server, "settings", Settings(engines=server.settings.engines, allow_writes=True))
    server.run_query(CTX, "use other_db")
    server.run_query(CTX, "select 1")
    assert engine.sessions_opened == 2  # the first session, changed by USE, was closed


def test_idle_sessions_expire(engine, monkeypatch):
    server.run_query(CTX, "select 1")
    monkeypatch.setattr(connection._Sessions, "IDLE_SECONDS", -1)
    server.run_query(CTX, "select 1")
    assert engine.sessions_opened == 2 and engine.cursors_closed == 1


def test_different_callers_never_share_a_session(engine):
    config = server.settings.engines["impala"]
    import dataclasses

    for token in ("alice-token", "bob-token", "alice-token"):
        caller = dataclasses.replace(config, auth="knox", token=token)
        connection.run(server.settings, caller, "select 1", 5)
    assert engine.sessions_opened == 2  # one for alice (reused), one for bob


def test_server_says_busy_instead_of_queueing_forever(engine, monkeypatch):
    monkeypatch.setattr(
        server, "settings", Settings(engines=server.settings.engines, max_concurrent_queries=1)
    )
    slots = connection._slots(server.settings, "impala")
    slots.acquire()
    monkeypatch.setattr(slots, "acquire", lambda timeout: False)
    with pytest.raises(ToolError, match="already running 1 statements"):
        server.run_query(CTX, "select 1")


def test_a_huge_result_is_cut_to_a_readable_size(engine, monkeypatch):
    monkeypatch.setattr(server, "settings", Settings(engines=server.settings.engines, max_result_chars=250))
    engine.rows = [("x" * 100,) for _ in range(5)]
    result = server.run_query(CTX, "select big from t")
    assert result["row_count"] == 2 and result["truncated"] is True


def test_warehouse_not_ready_gets_a_wait_and_retry_message(monkeypatch):
    def unavailable(**args):
        raise RuntimeError("HTTP code 503: Service Unavailable")

    monkeypatch.setattr(connection, "connect", unavailable)
    monkeypatch.setattr(connection, "_sessions", connection._Sessions())
    monkeypatch.setattr(connection, "_running", None)
    monkeypatch.setattr(connection, "_make_sure_awake", lambda settings, engine: None)
    config = EngineConfig(name="hive", auth="knox", host="hs2.example.com", port=443, token="t")
    with pytest.raises(ConnectionError, match="not ready.*try again"):
        connection.run(Settings(engines={"hive": config}), config, "select 1", 5)


def test_profile_table_summarises_simple_columns(engine, monkeypatch):
    answers = {
        "DESCRIBE `sales`.`orders`": [
            ("id", "int", ""),
            ("amount", "decimal(10,2)", ""),
            ("tags", "array<string>", ""),
            ("paid", "boolean", ""),
            ("", None, None),
            ("# Partition Information", None, None),
            ("region", "string", ""),
        ],
    }
    profile = [(10, 10, 10, 1, 10, 8, 4, "1.00", "9.50", 10, 2, None, None)]

    class Cursor(FakeCursor):
        def execute_async(self, statement):
            super().execute_async(statement)
            self.engine.rows = answers.get(statement, profile)

    monkeypatch.setattr(
        connection, "connect", lambda **a: SimpleNamespace(cursor=lambda: Cursor(engine), close=engine.close)
    )
    result = server.profile_table(CTX, "sales", "orders")
    assert result["row_count"] == 10
    assert [c["column"] for c in result["columns"]] == [
        "id",
        "amount",
        "paid",
    ]  # nested + partition rows skipped
    assert result["columns"][1] == {
        "column": "amount", "type": "decimal(10,2)", "nulls": 2, "distinct": 4, "min": "1.00", "max": "9.50",
    }  # fmt: skip
    assert engine.statements[-1] == (
        "SELECT COUNT(*), COUNT(`id`), NDV(`id`), MIN(`id`), MAX(`id`), "
        "COUNT(`amount`), NDV(`amount`), MIN(`amount`), MAX(`amount`), "
        "COUNT(`paid`), NDV(`paid`), NULL, NULL FROM `sales`.`orders`"
    )


def test_list_partitions(engine):
    server.list_partitions(CTX, "sales", "orders")
    assert engine.statements[-1] == "SHOW PARTITIONS `sales`.`orders`"


def test_a_network_hiccup_while_connecting_is_retried_once(engine, monkeypatch):
    attempts = []

    def flaky(**args):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("[Errno 8] nodename nor servname provided, or not known")
        return engine.connect(**args)

    monkeypatch.setattr(connection, "connect", flaky)
    monkeypatch.setattr(connection.time, "sleep", lambda seconds: None)
    assert server.run_query(CTX, "select 1")["row_count"] == 1 and len(attempts) == 2


def test_older_impala_falls_back_to_describe_history(engine, monkeypatch):
    class Cursor(FakeCursor):
        def execute_async(self, statement):
            if statement.endswith(".snapshots"):
                self.engine.statements.append(statement)
                raise RuntimeError("NotImplementedException: metadata table which is currently not supported")
            super().execute_async(statement)

    monkeypatch.setattr(
        connection, "connect", lambda **a: SimpleNamespace(cursor=lambda: Cursor(engine), close=engine.close)
    )
    engine.rows = [("2026-12-04 15:33:22", 4580382841877443728, None, "TRUE")]
    assert server.iceberg_metadata(CTX, "sales", "orders")["row_count"] == 1
    assert engine.statements[-1] == "DESCRIBE HISTORY `sales`.`orders`"
    with pytest.raises(ToolError, match="not supported"):
        engine.rows = None
        monkeypatch.setattr(
            Cursor,
            "execute_async",
            lambda self, statement: (_ for _ in ()).throw(
                RuntimeError("metadata table which is currently not supported")
            ),
        )
        server.iceberg_metadata(CTX, "sales", "orders", metadata="files")
