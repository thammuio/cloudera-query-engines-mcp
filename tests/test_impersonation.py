"""Service keytab + doAs: the caller is whoever a verified Knox token says, nobody else."""

import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from cloudera_query_engines_mcp import connection, identity, server
from cloudera_query_engines_mcp.config import ConfigError, EngineConfig, Settings, load_settings

KNOX_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def token(key=KNOX_KEY, **claims) -> str:
    claims = {"sub": "alice", "iss": "KNOXSSO", "exp": time.time() + 600} | claims
    return jwt.encode(claims, key, algorithm="RS256")


@pytest.fixture
def verifier(monkeypatch):
    """A verifier that trusts KNOX_KEY, as if fetched from Knox's published keys."""
    knox = identity.KnoxVerifier("https://knox.example.com/jwks.json")
    monkeypatch.setattr(knox, "_candidate_keys", lambda token: [KNOX_KEY.public_key()])
    return knox


def test_a_genuine_token_names_its_user(verifier):
    assert verifier.user(token()) == "alice"


@pytest.mark.parametrize(
    "bad",
    [
        token(key=OTHER_KEY),  # signed by someone else
        token(exp=time.time() - 60),  # expired
        token(iss="not-knox"),  # issued elsewhere
        jwt.encode({"iss": "KNOXSSO", "exp": time.time() + 600}, KNOX_KEY, algorithm="RS256"),  # no user
        "not-a-token",
    ],
)
def test_anything_else_is_refused(verifier, bad):
    with pytest.raises(identity.TokenRejected):
        verifier.user(bad)


def test_a_token_claiming_no_signature_is_refused(verifier):
    unsigned = jwt.encode(
        {"sub": "admin", "iss": "KNOXSSO", "exp": time.time() + 600}, None, algorithm="none"
    )
    with pytest.raises(identity.TokenRejected):
        verifier.user(unsigned)


@pytest.fixture
def impersonating(monkeypatch, verifier):
    engine = EngineConfig(
        name="hive", auth="kerberos", host="hs2.example.com", port=10001, http_path="cliservice",
        kerberos_principal="hive@EXAMPLE.COM", impersonate=True,
    )  # fmt: skip
    monkeypatch.setattr(server, "settings", Settings(engines={"hive": engine}), raising=False)
    monkeypatch.setattr(server, "_knox_verifier", verifier)
    return engine


def ctx(headers):
    return SimpleNamespace(headers=headers)


def test_queries_run_as_the_verified_caller(impersonating):
    engine, user = server._engine_for_caller(ctx({"authorization": f"Bearer {token(sub='bob')}"}), "hive")
    assert user == "bob" and engine.do_as == "bob"
    assert connection._connect_args(engine)["http_path"] == "cliservice?doAs=bob"


def test_no_token_or_a_forged_one_gets_nothing(impersonating):
    with pytest.raises(ConfigError, match="Authorization: Bearer"):
        server._engine_for_caller(ctx({}), "hive")
    with pytest.raises(identity.TokenRejected):
        server._engine_for_caller(
            ctx({"authorization": f"Bearer {token(key=OTHER_KEY, sub='hive')}"}), "hive"
        )


def test_a_user_name_cannot_smuggle_extra_parameters(impersonating):
    with pytest.raises(ConfigError, match="unusable user"):
        server._engine_for_caller(ctx({"authorization": f"Bearer {token(sub='bob&doAs=hive')}"}), "hive")


def test_each_impersonated_user_gets_their_own_session(impersonating):
    import dataclasses

    keys = {
        (e.name, e.host, e.port, e.token, e.do_as)
        for e in (dataclasses.replace(impersonating, do_as=user) for user in ("alice", "bob"))
    }
    assert len(keys) == 2


@pytest.fixture
def kerberos_env(monkeypatch, tmp_path):
    for name in ("AUTH", "HIVE_AUTH", "IMPALA_AUTH", "TRINO_AUTH", "TRINO_HOST", "KNOX_HOST", "HIVE_HTTP_PATH",
                 "IMPALA_HTTP_PATH", "HIVE_PORT", "IMPALA_PORT",
                 "KERBEROS_PRINCIPAL", "KERBEROS_KEYTAB", "IMPERSONATE", "KNOX_JWKS_URL", "SHARED_IDENTITY"):  # fmt: skip
        monkeypatch.delenv(name, raising=False)
    keytab = tmp_path / "hive.keytab"
    keytab.write_bytes(b"x")
    monkeypatch.setenv("AUTH", "kerberos")
    monkeypatch.setenv("HIVE_HOST", "hs2.example.com")
    monkeypatch.setenv("IMPALA_HOST", "impala.example.com")
    monkeypatch.setenv("KERBEROS_PRINCIPAL", "hive@EXAMPLE.COM")
    monkeypatch.setenv("KERBEROS_KEYTAB", str(keytab))
    return keytab


def test_impersonation_needs_http_transport_and_the_knox_keys(kerberos_env, monkeypatch):
    monkeypatch.setenv("IMPERSONATE", "true")
    with pytest.raises(ConfigError, match="HIVE_HTTP_PATH"):
        load_settings()
    monkeypatch.setenv("HIVE_HTTP_PATH", "cliservice")
    with pytest.raises(ConfigError, match="IMPALA_HTTP_PATH"):
        load_settings()
    monkeypatch.setenv("IMPALA_HTTP_PATH", "cliservice")
    with pytest.raises(ConfigError, match="KNOX_JWKS_URL"):
        load_settings()
    monkeypatch.setenv("KNOX_JWKS_URL", "https://knox.example.com/jwks.json")
    monkeypatch.setenv("IMPALA_HTTP_PATH", "cliservice")
    settings = load_settings()
    # One keytab serves every engine, and both impersonate.
    for name in ("hive", "impala"):
        engine = settings.engine(name)
        assert engine.impersonate and engine.kerberos_principal == "hive@EXAMPLE.COM"
        assert engine.kerberos_keytab == str(kerberos_env)


def test_a_missing_keytab_file_is_reported_at_startup(kerberos_env, monkeypatch):
    monkeypatch.setenv("KERBEROS_KEYTAB", "/nowhere/hive.keytab")
    with pytest.raises(ConfigError, match="not found"):
        load_settings()


def test_sharing_the_servers_identity_over_http_must_be_deliberate(kerberos_env, monkeypatch):
    monkeypatch.setattr(server, "settings", load_settings(), raising=False)
    with pytest.raises(ConfigError, match="SHARED_IDENTITY"):
        server._check_safe_over_http()
    monkeypatch.setenv("SHARED_IDENTITY", "true")
    monkeypatch.setattr(server, "settings", load_settings(), raising=False)
    server._check_safe_over_http()


def test_a_realm_qualified_name_is_not_shortened_into_someone_else(impersonating):
    with pytest.raises(ConfigError, match="unusable user"):
        server._engine_for_caller(
            ctx({"authorization": f"Bearer {token(sub='alice@partner.example')}"}), "hive"
        )


def test_the_signing_keys_must_come_over_https(kerberos_env, monkeypatch):
    monkeypatch.setenv("IMPERSONATE", "true")
    monkeypatch.setenv("HIVE_HTTP_PATH", "cliservice")
    monkeypatch.setenv("IMPALA_HTTP_PATH", "cliservice")
    monkeypatch.setenv("KNOX_JWKS_URL", "http://knox.example.com/jwks.json")
    with pytest.raises(ConfigError, match="https"):
        load_settings()


def test_a_number_setting_with_stray_text_is_reported_clearly(kerberos_env, monkeypatch):
    monkeypatch.setenv("HIVE_PORT", "10001  # http")
    with pytest.raises(ConfigError, match="HIVE_PORT must be a whole number"):
        load_settings()
