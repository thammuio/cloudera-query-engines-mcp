"""An engine that is asleep: callers hear "starting" quickly, and the wake-up goes on behind them."""

import threading
from types import SimpleNamespace

import pytest

from cloudera_query_engines_mcp import connection
from cloudera_query_engines_mcp.config import EngineConfig, Settings

ENGINE = EngineConfig(name="impala", auth="knox", host="impala.example.com", port=443, token="t")


class SleepyEngine:
    """Answers nothing until `awake` is set, like a warehouse that is still starting."""

    def __init__(self):
        self.awake, self.statements = threading.Event(), []

    def connect(self, **args):
        engine = self

        class Cursor:
            def __init__(self):
                self.description = [("c",)]

            def execute_async(self, statement):
                engine.awake.wait(10)
                engine.statements.append(statement)

            def is_executing(self):
                return False

            def _wait_to_finish(self):
                pass

            def fetchmany(self, size):
                return [(1,)]

            def close_operation(self):
                pass

            def close(self):
                pass

        return SimpleNamespace(cursor=Cursor, close=lambda: None)


@pytest.fixture
def sleepy(monkeypatch):
    engine = SleepyEngine()
    monkeypatch.setattr(connection, "connect", engine.connect)
    for name, fresh in (
        ("_sessions", connection._Sessions()),
        ("_running", None),
        ("_last_answer", {}),
        ("_waking", {}),
    ):
        monkeypatch.setattr(connection, name, fresh)
    yield engine
    engine.awake.set()  # let any background wake-up finish before the next test starts
    for thread, _ in list(connection._waking.values()):
        thread.join(5)


def settings(wait: int = 1) -> Settings:
    return Settings(engines={"impala": ENGINE}, startup_wait=wait)


def test_a_sleeping_engine_is_reported_instead_of_hanging(sleepy):
    with pytest.raises(connection.Starting, match="probably starting"):
        connection.run(settings(), ENGINE, "select * from t", 5)
    assert sleepy.statements == []  # the caller's own statement was never sent


def test_later_callers_are_told_straight_away_and_share_one_wake_up(sleepy):
    with pytest.raises(connection.Starting):
        connection.run(settings(), ENGINE, "select 1", 5)
    first = connection._waking[("impala", "impala.example.com")][0]
    with pytest.raises(connection.Starting):
        connection.run(settings(), ENGINE, "select 2", 5)
    assert connection._waking[("impala", "impala.example.com")][0] is first


def test_once_it_is_up_queries_run_and_there_are_no_more_wake_ups(sleepy):
    with pytest.raises(connection.Starting):
        connection.run(settings(), ENGINE, "select * from t", 5)
    sleepy.awake.set()
    connection._waking[("impala", "impala.example.com")][0].join(5)
    assert connection.run(settings(), ENGINE, "select * from t", 5)["row_count"] == 1
    connection.run(settings(), ENGINE, "select * from u", 5)
    assert sleepy.statements == ["SELECT 1", "select * from t", "select * from u"]


def test_an_engine_that_answers_adds_no_message(sleepy):
    sleepy.awake.set()
    assert connection.run(settings(), ENGINE, "select * from t", 5)["row_count"] == 1


def test_the_check_can_be_switched_off(sleepy):
    sleepy.awake.set()
    connection.run(settings(wait=0), ENGINE, "select * from t", 5)
    assert sleepy.statements == ["select * from t"]


def test_a_long_outage_says_to_check_the_warehouse(sleepy, monkeypatch):
    with pytest.raises(connection.Starting):
        connection.run(settings(), ENGINE, "select 1", 5)
    place = ("impala", "impala.example.com")
    thread, since = connection._waking[place]
    connection._waking[place] = (thread, since - 1000)  # as if it has been asleep for a long time
    with pytest.raises(connection.Starting, match="check that the warehouse is running"):
        connection.run(settings(), ENGINE, "select 1", 5)
