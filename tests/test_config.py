import dataclasses

import pytest

from cloudera_query_engines_mcp import server
from cloudera_query_engines_mcp.config import ConfigError, load_settings
from cloudera_query_engines_mcp.connection import _connect_args

VARS = [
    "AUTH", "HIVE_HOST", "IMPALA_HOST", "TRINO_HOST", "HIVE_PORT", "IMPALA_PORT", "HIVE_HTTP_PATH",
    "IMPALA_HTTP_PATH", "KNOX_HOST", "KNOX_PORT", "KNOX_TOPOLOGY", "KNOX_GATEWAY_PATH",
    "KERBEROS_PRINCIPAL", "KERBEROS_KEYTAB", "SHARED_IDENTITY",
]  # fmt: skip


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in VARS:
        monkeypatch.delenv(name, raising=False)


def test_auth_is_required():
    with pytest.raises(ConfigError, match="AUTH"):
        load_settings()


def test_an_engine_needs_a_host(monkeypatch):
    monkeypatch.setenv("AUTH", "kerberos")
    with pytest.raises(ConfigError, match="HIVE_HOST"):
        load_settings()


def test_kerberos_enables_the_engines_that_have_a_host(monkeypatch):
    monkeypatch.setenv("HIVE_HOST", "hs2.example.com")
    monkeypatch.setenv("IMPALA_HOST", "impala.example.com")
    settings = load_settings("kerberos")  # --auth on the command line

    args = _connect_args(settings.engine("impala"))
    assert (args["host"], args["port"]) == ("impala.example.com", 21050)
    assert args["auth_mechanism"] == "GSSAPI" and args["kerberos_service_name"] == "impala"
    assert args["use_http_transport"] is False
    assert settings.engine(None).name == "hive"  # first enabled engine is the default


def test_kerberos_uses_one_keytab_for_every_engine(monkeypatch, tmp_path):
    keytab = tmp_path / "svc.keytab"
    keytab.write_bytes(b"x")
    monkeypatch.setenv("AUTH", "kerberos")
    monkeypatch.setenv("HIVE_HOST", "hs2.example.com")
    monkeypatch.setenv("IMPALA_HOST", "impala.example.com")
    monkeypatch.setenv("KERBEROS_PRINCIPAL", "svc@EXAMPLE.COM")
    monkeypatch.setenv("KERBEROS_KEYTAB", str(keytab))
    settings = load_settings()
    for name in ("hive", "impala"):
        engine = settings.engine(name)
        assert (engine.kerberos_principal, engine.kerberos_keytab) == ("svc@EXAMPLE.COM", str(keytab))

    monkeypatch.setenv("KERBEROS_KEYTAB", "/nowhere/svc.keytab")
    with pytest.raises(ConfigError, match="not found"):
        load_settings()


def test_kerberos_over_http_must_be_a_deliberate_choice(monkeypatch):
    monkeypatch.setenv("AUTH", "kerberos")
    monkeypatch.setenv("HIVE_HOST", "hs2.example.com")
    monkeypatch.setattr(server, "settings", load_settings(), raising=False)
    with pytest.raises(ConfigError, match="SHARED_IDENTITY"):
        server._check_safe_over_http()
    monkeypatch.setenv("SHARED_IDENTITY", "true")
    monkeypatch.setattr(server, "settings", load_settings(), raising=False)
    server._check_safe_over_http()


def test_knox_through_the_gateway(monkeypatch):
    monkeypatch.setenv("AUTH", "knox")
    monkeypatch.setenv("KNOX_HOST", "knox.example.com")
    settings = load_settings()
    assert list(settings.engines) == ["hive", "impala"]
    args = _connect_args(dataclasses.replace(settings.engine("impala"), token="eyJ..."))
    assert (args["host"], args["port"]) == ("knox.example.com", 8443)
    assert args["http_path"] == "gateway/cdp-proxy-token/impala"
    assert args["auth_mechanism"] == "JWT" and args["jwt"] == "eyJ..."
    assert args["use_http_transport"] and args["use_ssl"]


def test_knox_straight_to_cdw_virtual_warehouses(monkeypatch):
    monkeypatch.setenv("AUTH", "knox")
    monkeypatch.setenv("IMPALA_HOST", "coordinator-vw.dw.example.site")
    monkeypatch.setenv("TRINO_HOST", "trino-vw.dw.example.site")
    settings = load_settings()
    assert list(settings.engines) == ["impala", "trino"]  # no HIVE_HOST, so no hive
    args = _connect_args(dataclasses.replace(settings.engine("impala"), token="eyJ..."))
    assert (args["host"], args["port"], args["http_path"]) == (
        "coordinator-vw.dw.example.site",
        443,
        "cliservice",
    )
    assert args["auth_mechanism"] == "JWT" and args["use_http_transport"] and args["use_ssl"]
    assert settings.engine("trino").port == 443 and settings.engine("trino").catalog == "hive"


def test_trino_is_knox_only(monkeypatch):
    monkeypatch.setenv("AUTH", "kerberos")
    monkeypatch.setenv("TRINO_HOST", "trino.example.com")
    with pytest.raises(ConfigError, match="Trino"):
        load_settings()


def test_a_number_setting_with_stray_text_is_reported_clearly(monkeypatch):
    monkeypatch.setenv("AUTH", "kerberos")
    monkeypatch.setenv("HIVE_HOST", "hs2.example.com")
    monkeypatch.setenv("HIVE_PORT", "10001  # http")
    with pytest.raises(ConfigError, match="HIVE_PORT must be a whole number"):
        load_settings()
