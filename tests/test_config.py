import dataclasses

import pytest

from cloudera_query_engines_mcp.config import ConfigError, load_settings
from cloudera_query_engines_mcp.connection import _connect_args

VARS = [
    "AUTH", "HIVE_AUTH", "IMPALA_AUTH", "HIVE_HOST", "IMPALA_HOST", "HIVE_HTTP_PATH", "KNOX_HOST",
    "KNOX_TOPOLOGY", "KERBEROS_PRINCIPAL", "KERBEROS_KEYTAB",
]  # fmt: skip


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in VARS:
        monkeypatch.delenv(name, raising=False)


def test_no_engine_is_an_error():
    with pytest.raises(ConfigError):
        load_settings()


def test_kerberos_for_both_engines(monkeypatch):
    monkeypatch.setenv("HIVE_HOST", "hs2.example.com")
    monkeypatch.setenv("IMPALA_HOST", "impala.example.com")
    settings = load_settings({"hive": "kerberos", "impala": "kerberos"})

    args = _connect_args(settings.engine("impala"))
    assert (args["host"], args["port"]) == ("impala.example.com", 21050)
    assert args["auth_mechanism"] == "GSSAPI" and args["kerberos_service_name"] == "impala"
    assert args["use_http_transport"] is False
    assert settings.engine(None).name == "hive"  # first enabled engine is the default


def test_knox_goes_through_the_gateway_with_a_token(monkeypatch):
    monkeypatch.setenv("AUTH", "knox")
    monkeypatch.setenv("KNOX_HOST", "knox.example.com")
    engine = dataclasses.replace(load_settings().engine("impala"), token="eyJ...")
    args = _connect_args(engine)
    assert (args["host"], args["port"]) == ("knox.example.com", 8443)
    assert args["http_path"] == "gateway/cdp-proxy-token/impala"
    assert args["auth_mechanism"] == "JWT" and args["jwt"] == "eyJ..."
    assert args["use_http_transport"] and args["use_ssl"]


def test_knox_token_straight_to_cdw_virtual_warehouses(monkeypatch):
    monkeypatch.setenv("AUTH", "knox")
    monkeypatch.setenv("HIVE_HOST", "hs2-vw.dw.example.site")
    monkeypatch.setenv("IMPALA_HOST", "coordinator-vw.dw.example.site")
    settings = load_settings()
    args = _connect_args(dataclasses.replace(settings.engine("impala"), token="eyJ..."))
    assert (args["host"], args["port"], args["http_path"]) == (
        "coordinator-vw.dw.example.site",
        443,
        "cliservice",
    )
    assert args["auth_mechanism"] == "JWT" and args["use_http_transport"] and args["use_ssl"]
    assert settings.engine("hive").host == "hs2-vw.dw.example.site"


def test_one_engine_each(monkeypatch):
    monkeypatch.setenv("HIVE_AUTH", "kerberos")
    monkeypatch.setenv("HIVE_HOST", "hs2.example.com")
    monkeypatch.setenv("IMPALA_AUTH", "knox")
    monkeypatch.setenv("KNOX_HOST", "knox.example.com")
    settings = load_settings()
    assert settings.engine("hive").auth == "kerberos" and settings.engine("impala").auth == "knox"


def test_missing_pieces_are_reported():
    with pytest.raises(ConfigError, match="HIVE_HOST"):
        load_settings({"hive": "kerberos"})
    with pytest.raises(ConfigError, match="IMPALA_HOST.*KNOX_HOST"):
        load_settings({"impala": "knox"})
