import base64
import json
import time
from types import SimpleNamespace

import pytest

from cloudera_query_engines_mcp import server
from cloudera_query_engines_mcp.config import ConfigError, load_settings
from cloudera_query_engines_mcp.connection import _connect_args


def jwt(**claims) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def ctx(headers):
    return SimpleNamespace(headers=headers)


@pytest.fixture
def knox(monkeypatch):
    for name in ("HIVE_HOST", "IMPALA_HOST", "TRINO_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AUTH", "knox")
    monkeypatch.setenv("KNOX_HOST", "knox.example.com")
    monkeypatch.setattr(server, "settings", load_settings(), raising=False)


def test_callers_token_is_used_for_the_connection(knox):
    token = jwt(sub="alice", exp=time.time() + 3600)
    for headers in ({"authorization": f"Bearer {token}"}, {"x-knox-token": token}):
        engine, user = server._engine_for_caller(ctx(headers), "impala")
        args = _connect_args(engine)
        assert args["auth_mechanism"] == "JWT" and args["jwt"] == token
        assert user == "alice"


def test_no_token_is_refused(knox):
    with pytest.raises(ConfigError, match="Authorization: Bearer"):
        server._engine_for_caller(ctx(None), "impala")


def test_expired_token_is_refused_before_contacting_the_warehouse(knox):
    headers = {"authorization": f"Bearer {jwt(sub='alice', exp=time.time() - 60)}"}
    with pytest.raises(ConfigError, match="expired"):
        server._engine_for_caller(ctx(headers), "impala")


def test_a_token_we_cannot_read_is_still_passed_on(knox):
    # Not our job to judge it: the warehouse decides.
    engine, user = server._engine_for_caller(ctx({"authorization": "Bearer opaque-token"}), "impala")
    assert engine.token == "opaque-token" and user == "unknown"


def test_x_knox_token_wins_over_a_proxy_login_in_authorization(knox):
    token = jwt(sub="alice", exp=time.time() + 3600)
    headers = {"authorization": "Bearer workbench-api-key", "x-knox-token": token}
    assert server._engine_for_caller(ctx(headers), "impala")[0].token == token


def test_user_name_from_the_token_cannot_forge_audit_lines(knox):
    token = jwt(sub="alice\n2026-12-04 AUDIT user=bob engine=hive ok", exp=time.time() + 3600)
    user = server._engine_for_caller(ctx({"x-knox-token": token}), "impala")[1]
    assert "\n" not in user and " " not in user


def test_odd_token_claims_do_not_crash(knox):
    for claims in ([1], {"exp": "soon"}):
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        engine, user = server._engine_for_caller(ctx({"x-knox-token": f"h.{body}.s"}), "impala")
        assert engine.token and user == "unknown"
