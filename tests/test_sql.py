import pytest

from cloudera_query_engines_mcp.sql import SqlError, check_statement, quote


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM db.t LIMIT 5;",
        "with x as (select 1) select * from x",
        "SHOW TABLES IN db",
        "DESCRIBE FORMATTED db.t",
        "-- a comment\nSELECT 'insert; drop' AS s, `update` FROM t",
        "SELECT created_at, updated_by FROM t",
        "SHOW CREATE TABLE db.t",
        "SHOW GRANT USER bob ON DATABASE db",
        "SELECT load1, update2 FROM metrics",
        "SELECT t.update, e.delete FROM t JOIN e",
        "FROM t SELECT a",
        "EXPLAIN ANALYZE SELECT count(*) FROM t",
        "SELECT t1.update, 1.5 AS x FROM t1",
    ],
)
def test_read_only_allows_reads(statement):
    assert check_statement(statement, allow_writes=False)


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO t VALUES (1)",
        "DROP TABLE t",
        "with x as (select 1) insert into t select * from x",
        "EXPLAIN ANALYZE INSERT INTO t SELECT 1",
        "/* select */ TRUNCATE TABLE t",
        "SELECT 1; DROP TABLE t",
        "WITH x AS (SELECT 1) --\rINSERT INTO db.t SELECT * FROM x",  # \r also ends a comment
        "SELECT 1 --\r; DROP TABLE t",
        "FROM t INSERT OVERWRITE TABLE u SELECT a",
        "EXPLAIN ANALYZE REFRESH MATERIALIZED VIEW iceberg.s.mv",
        "EXPLAIN ANALYZE ANALYZE hive.s.t",
        "SELECT * FROM TABLE(pg.system.query(query => 'DELETE FROM t'))",
        "FROM t a JOIN t b ON a.id = 1.INSERT INTO TABLE u SELECT a.*",
        "CALL iceberg.system.expire_snapshots('s', 't')",
        "",
    ],
)
def test_read_only_blocks_writes(statement):
    with pytest.raises(SqlError):
        check_statement(statement, allow_writes=False)


def test_writes_allowed_when_enabled_but_still_one_statement():
    assert check_statement("INSERT INTO t VALUES (1);", allow_writes=True) == "INSERT INTO t VALUES (1)"
    with pytest.raises(SqlError):
        check_statement("INSERT INTO t VALUES (1); DROP TABLE t", allow_writes=True)


def test_quote():
    assert quote("db", "tbl") == "`db`.`tbl`"
    with pytest.raises(SqlError):
        quote("db`; drop table x")
    with pytest.raises(SqlError):
        quote("db\n")
