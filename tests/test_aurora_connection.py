"""Tests for AuroraConnectionBuilder — all boto3 calls are mocked."""

import hashlib
import inspect
import json
import types
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fake_boto3_client(service, region_name=None):
    """Return a mock client that handles rds and secretsmanager."""
    client = MagicMock()
    if service == "rds":
        client.generate_db_auth_token.return_value = "iam-token-abc123"
    elif service == "secretsmanager":
        client.get_secret_value.return_value = {
            "SecretString": json.dumps({"password": "s3cret-from-sm"}),
        }
    return client


@pytest.fixture(autouse=True)
def _mock_boto3(monkeypatch):
    """Patch boto3.client globally for all tests in this module."""
    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = _fake_boto3_client
    monkeypatch.setitem(__import__("sys").modules, "boto3", fake_boto3)


@pytest.fixture(autouse=True)
def _clear_iam_cache():
    """Clear IAM token cache between tests."""
    from daylily_tapdb.aurora import connection as mod

    mod._iam_token_cache.clear()
    yield
    mod._iam_token_cache.clear()


@pytest.fixture()
def _ca_bundle(tmp_path, monkeypatch):
    """Point the CA bundle path to a temp file so no download occurs."""
    from daylily_tapdb.aurora import connection as mod

    bundle = tmp_path / "rds-ca-bundle.pem"
    bundle.write_text("--- FAKE CA ---")
    monkeypatch.setattr(mod, "_CA_BUNDLE_PATH", bundle)
    monkeypatch.setattr(mod, "_CA_BUNDLE_DIR", tmp_path)
    return bundle


# ---------------------------------------------------------------------------
# get_iam_auth_token
# ---------------------------------------------------------------------------


def test_get_iam_auth_token():
    from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

    token = AuroraConnectionBuilder.get_iam_auth_token(
        region="us-east-1",
        host="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
        port=5432,
        user="tapdb_admin",
    )
    assert token == "iam-token-abc123"


# ---------------------------------------------------------------------------
# get_secret_password
# ---------------------------------------------------------------------------


def test_get_secret_password_with_explicit_region():
    from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

    pw = AuroraConnectionBuilder.get_secret_password(
        "arn:aws:secretsmanager:us-east-1:123456:secret:mydb",
        region="us-east-1",
    )
    assert pw == "s3cret-from-sm"


def test_get_secret_password_infers_region_from_arn():
    from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

    pw = AuroraConnectionBuilder.get_secret_password(
        "arn:aws:secretsmanager:eu-west-1:123456:secret:mydb",
    )
    assert pw == "s3cret-from-sm"


# ---------------------------------------------------------------------------
# ensure_ca_bundle
# ---------------------------------------------------------------------------


def test_ensure_ca_bundle_returns_existing(tmp_path, monkeypatch):
    from daylily_tapdb.aurora import connection as mod

    bundle = tmp_path / "rds-ca-bundle.pem"
    bundle.write_text("EXISTING")
    monkeypatch.setattr(mod, "_CA_BUNDLE_PATH", bundle)
    monkeypatch.setattr(mod, "_CA_BUNDLE_DIR", tmp_path)

    result = mod.AuroraConnectionBuilder.ensure_ca_bundle()
    assert result == bundle


def test_ensure_ca_bundle_downloads_when_missing(tmp_path, monkeypatch):
    from daylily_tapdb.aurora import connection as mod

    bundle = tmp_path / "subdir" / "rds-ca-bundle.pem"
    monkeypatch.setattr(mod, "_CA_BUNDLE_PATH", bundle)
    monkeypatch.setattr(mod, "_CA_BUNDLE_DIR", tmp_path / "subdir")

    content = b"DOWNLOADED"
    sha256 = hashlib.sha256(content).hexdigest()
    monkeypatch.setattr(mod, "_RDS_CA_BUNDLE_SHA256", sha256)

    # Mock urllib.request.urlretrieve
    def fake_urlretrieve(url, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(content)

    with patch("urllib.request.urlretrieve", fake_urlretrieve):
        result = mod.AuroraConnectionBuilder.ensure_ca_bundle()

    assert result == bundle
    assert bundle.read_bytes() == content


def test_ensure_ca_bundle_checksum_mismatch(tmp_path, monkeypatch):
    """Downloaded CA bundle with wrong checksum is removed and raises."""
    from daylily_tapdb.aurora import connection as mod

    bundle = tmp_path / "rds-ca-bundle.pem"
    monkeypatch.setattr(mod, "_CA_BUNDLE_PATH", bundle)
    monkeypatch.setattr(mod, "_CA_BUNDLE_DIR", tmp_path)
    monkeypatch.setattr(mod, "_RDS_CA_BUNDLE_SHA256", "0" * 64)

    def fake_urlretrieve(url, path):
        Path(path).write_text("BAD CONTENT")

    with patch("urllib.request.urlretrieve", fake_urlretrieve):
        with pytest.raises(RuntimeError, match="checksum mismatch"):
            mod.AuroraConnectionBuilder.ensure_ca_bundle()

    # File should be removed
    assert not bundle.exists()


# ---------------------------------------------------------------------------
# build_connection_url
# ---------------------------------------------------------------------------


def test_build_connection_url_iam(_ca_bundle):
    from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

    url = AuroraConnectionBuilder.build_connection_url(
        host="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
        port=5432,
        database="tapdb_dev",
        user="tapdb_admin",
        region="us-east-1",
        iam_auth=True,
    )
    assert url.startswith("postgresql+psycopg2://")
    assert "tapdb_dev" in url
    assert "sslmode=verify-full" in url
    assert "sslrootcert=" in url


def test_build_connection_url_secret_arn(_ca_bundle):
    from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

    url = AuroraConnectionBuilder.build_connection_url(
        host="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
        port=5432,
        database="tapdb_dev",
        user="tapdb_admin",
        region="us-east-1",
        iam_auth=False,
        secret_arn="arn:aws:secretsmanager:us-east-1:123456:secret:mydb",
    )
    assert "s3cret-from-sm" in url or "s3cret" in url  # URL-encoded
    assert "sslmode=verify-full" in url


def test_build_connection_url_explicit_password(_ca_bundle):
    from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

    url = AuroraConnectionBuilder.build_connection_url(
        host="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
        port=5432,
        database="tapdb_dev",
        user="tapdb_admin",
        region="us-east-1",
        iam_auth=False,
        password="plain-pw",
    )
    assert "plain-pw" in url
    assert "sslmode=verify-full" in url


def test_build_connection_url_hostaddr_preserves_tls_host(_ca_bundle):
    from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

    url = AuroraConnectionBuilder.build_connection_url(
        host="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
        hostaddr="127.0.0.1",
        port=15432,
        database="tapdb_dev",
        user="tapdb_admin",
        region="us-east-1",
        iam_auth=False,
        password="plain-pw",
    )

    assert "@mydb.cluster-xyz.us-east-1.rds.amazonaws.com:15432/tapdb_dev" in url
    assert "hostaddr=127.0.0.1" in url
    assert "sslmode=verify-full" in url


@pytest.mark.parametrize("iam_auth", [True, False])
def test_build_connection_url_uses_explicit_profile_and_ca(
    iam_auth, tmp_path, monkeypatch
):
    from daylily_tapdb.aurora import connection as mod

    sdk = MagicMock()
    sdk.session.Session.return_value.client.side_effect = _fake_boto3_client
    monkeypatch.setattr(mod, "_ensure_boto3", lambda: sdk)
    default_ca = MagicMock(side_effect=AssertionError("must use explicit CA"))
    monkeypatch.setattr(mod.AuroraConnectionBuilder, "ensure_ca_bundle", default_ca)
    ca_path = tmp_path / "reviewed CA.pem"
    ca_path.write_text("--- FAKE EXPLICIT CA ---")

    url = mod.AuroraConnectionBuilder.build_connection_url(
        host="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
        hostaddr="127.0.0.1",
        port=15432,
        database="tapdb_dev",
        user="tapdb_runtime",
        region="us-east-1",
        iam_auth=iam_auth,
        secret_arn="arn:aws:secretsmanager:us-east-1:123456:secret:mydb",
        profile="reviewed-profile",
        sslrootcert=str(ca_path),
    )

    sdk.session.Session.assert_called_once_with(profile_name="reviewed-profile")
    sdk.session.Session.return_value.client.assert_called_once_with(
        "rds" if iam_auth else "secretsmanager", region_name="us-east-1"
    )
    sdk.client.assert_not_called()
    default_ca.assert_not_called()
    parsed = urlsplit(url)
    assert parsed.hostname == "mydb.cluster-xyz.us-east-1.rds.amazonaws.com"
    assert parsed.port == 15432
    assert parse_qs(parsed.query) == {
        "sslmode": ["verify-full"],
        "sslrootcert": [str(ca_path)],
        "hostaddr": ["127.0.0.1"],
    }


@pytest.mark.parametrize("invalid_ca", ["", " ", "relative", "missing", "directory"])
def test_build_connection_url_invalid_explicit_ca_fails_without_network(
    invalid_ca, tmp_path, monkeypatch
):
    from daylily_tapdb.aurora import connection as mod

    sdk = MagicMock(side_effect=AssertionError("must validate before AWS"))
    default_ca = MagicMock(side_effect=AssertionError("must not replace explicit CA"))
    monkeypatch.setattr(mod, "_ensure_boto3", sdk)
    monkeypatch.setattr(mod.AuroraConnectionBuilder, "ensure_ca_bundle", default_ca)
    ca_paths = {
        "": "",
        " ": " ",
        "relative": "relative.pem",
        "missing": str(tmp_path / "missing.pem"),
        "directory": str(tmp_path),
    }

    with pytest.raises(ValueError, match="sslrootcert.*existing absolute file"):
        mod.AuroraConnectionBuilder.build_connection_url(
            host="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
            database="tapdb_dev",
            user="tapdb_runtime",
            region="us-east-1",
            iam_auth=True,
            profile="reviewed-profile",
            sslrootcert=ca_paths[invalid_ca],
        )

    sdk.assert_not_called()
    default_ca.assert_not_called()


@pytest.mark.parametrize("profile", ["", " ", " reviewed-profile "])
def test_build_connection_url_invalid_explicit_profile_fails_without_network(
    profile, monkeypatch
):
    from daylily_tapdb.aurora import connection as mod

    sdk = MagicMock(side_effect=AssertionError("must not use ambient credentials"))
    default_ca = MagicMock(side_effect=AssertionError("must validate before download"))
    monkeypatch.setattr(mod, "_ensure_boto3", sdk)
    monkeypatch.setattr(mod.AuroraConnectionBuilder, "ensure_ca_bundle", default_ca)

    with pytest.raises(ValueError, match="profile.*nonempty exact"):
        mod.AuroraConnectionBuilder.build_connection_url(
            host="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
            database="tapdb_dev",
            user="tapdb_runtime",
            region="us-east-1",
            iam_auth=True,
            profile=profile,
        )

    sdk.assert_not_called()
    default_ca.assert_not_called()


@pytest.mark.parametrize("server_port", [None, 5432])
def test_iam_signing_port_is_explicit_and_separate_from_transport(
    _ca_bundle, monkeypatch, server_port
):
    from daylily_tapdb.aurora import connection as mod

    signer = MagicMock(return_value="unit-iam-token")
    monkeypatch.setattr(mod.AuroraConnectionBuilder, "get_iam_auth_token", signer)
    url = mod.AuroraConnectionBuilder.build_connection_url(
        host="database.example.invalid",
        port=55434,
        database="tapdb_test",
        user="runtime",
        region="us-east-1",
        iam_auth=True,
        hostaddr="127.0.0.1",
        profile="reviewed-profile",
        sslrootcert=str(_ca_bundle),
        server_port=server_port,
    )
    signer.assert_called_once_with(
        "us-east-1",
        "database.example.invalid",
        55434 if server_port is None else 5432,
        "runtime",
        profile="reviewed-profile",
    )
    assert urlsplit(url).port == 55434
    assert parse_qs(urlsplit(url).query)["hostaddr"] == ["127.0.0.1"]


@pytest.mark.parametrize("server_port", [0, 65536, True, "5432", 5432.0])
def test_invalid_signing_port_fails_before_network(server_port, monkeypatch):
    from daylily_tapdb.aurora import connection as mod

    sdk = MagicMock(side_effect=AssertionError("must validate before credentials"))
    default_ca = MagicMock(side_effect=AssertionError("must validate before download"))
    monkeypatch.setattr(mod, "_ensure_boto3", sdk)
    monkeypatch.setattr(mod.AuroraConnectionBuilder, "ensure_ca_bundle", default_ca)
    with pytest.raises(ValueError, match="server_port.*integer"):
        mod.AuroraConnectionBuilder.build_connection_url(
            host="database.example.invalid",
            port=55434,
            database="tapdb_test",
            user="runtime",
            region="us-east-1",
            iam_auth=True,
            server_port=server_port,
        )
    sdk.assert_not_called()
    default_ca.assert_not_called()


# ---------------------------------------------------------------------------
# TAPDBConnection with engine_type="aurora"
# ---------------------------------------------------------------------------


@pytest.fixture
def physical_connect(monkeypatch):
    """Capture only callbacks installed on the unit engine double."""
    from daylily_tapdb import connection as core
    from daylily_tapdb.aurora import connection as aurora

    callbacks = {}
    monkeypatch.setattr(core, "install_engine_profile", MagicMock())
    monkeypatch.setattr(
        aurora.event, "listen", lambda engine, name, fn: callbacks.update({name: fn})
    )

    def connect():
        params = {}
        callbacks["do_connect"](None, None, [], params)
        return params["password"]

    return connect


def test_tapdb_connection_aurora_delegates_to_builder(
    _ca_bundle, monkeypatch, physical_connect
):
    """TAPDBConnection(engine_type='aurora') uses AuroraConnectionBuilder."""
    from daylily_tapdb import connection as m

    class FakeEngine:
        def dispose(self):
            return None

    monkeypatch.setattr(m, "create_engine", lambda url, **kw: FakeEngine())
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)

    conn = m.TAPDBConnection(
        engine_type="aurora",
        db_hostname="mydb.cluster-xyz.us-east-1.rds.amazonaws.com:5432",
        db_user="tapdb_admin",
        db_name="tapdb_dev",
        app_username="test-admin",
        echo_sql=False,
        region="us-east-1",
        iam_auth=True,
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name="tapdb_test",
        config_identity="/abs/tapdb-config.yaml",
    )
    assert "sslmode=verify-full" in conn._db_url
    assert "tapdb_dev" in conn._db_url
    assert urlsplit(conn._db_url).password is None
    from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

    tokens = MagicMock(side_effect=["first-token", "next-token"])
    monkeypatch.setattr(AuroraConnectionBuilder, "get_iam_auth_token", tokens)
    assert physical_connect() == "first-token"
    assert physical_connect() == "next-token"


def test_tapdb_connection_aurora_passes_hostaddr(
    _ca_bundle, monkeypatch, physical_connect
):
    from daylily_tapdb import connection as m

    class FakeEngine:
        def dispose(self):
            return None

    monkeypatch.setattr(m, "create_engine", lambda url, **kw: FakeEngine())
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)

    conn = m.TAPDBConnection(
        engine_type="aurora",
        db_hostname="mydb.cluster-xyz.us-east-1.rds.amazonaws.com:15432",
        db_hostaddr="127.0.0.1",
        db_user="tapdb_admin",
        db_pass="plain-pw",
        db_name="tapdb_dev",
        app_username="test-admin",
        echo_sql=False,
        region="us-east-1",
        iam_auth=False,
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name="tapdb_test",
        config_identity="/abs/tapdb-config.yaml",
    )

    assert "hostaddr=127.0.0.1" in conn._db_url


@pytest.mark.parametrize("iam_auth", [True, False])
def test_tapdb_connection_aurora_passes_profile_and_ca(
    iam_auth, tmp_path, monkeypatch, physical_connect
):
    from daylily_tapdb import connection as m
    from daylily_tapdb.aurora import connection as mod

    sdk = MagicMock()
    client = _fake_boto3_client("rds" if iam_auth else "secretsmanager")
    sdk.session.Session.return_value.client.return_value = client
    monkeypatch.setattr(mod, "_ensure_boto3", lambda: sdk)
    default_ca = MagicMock(side_effect=AssertionError("must use explicit CA"))
    monkeypatch.setattr(mod.AuroraConnectionBuilder, "ensure_ca_bundle", default_ca)
    monkeypatch.setattr(m, "create_engine", lambda url, **kw: MagicMock())
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)
    ca_path = tmp_path / "runtime CA.pem"
    ca_path.write_text("--- FAKE EXPLICIT CA ---")

    conn = m.TAPDBConnection(
        engine_type="aurora",
        db_hostname="mydb.cluster-xyz.us-east-1.rds.amazonaws.com:15432",
        db_hostaddr="127.0.0.1",
        db_user="tapdb_runtime",
        db_name="tapdb_dev",
        app_username="test-runtime",
        region="us-east-1",
        iam_auth=iam_auth,
        secret_arn="arn:aws:secretsmanager:us-east-1:123456:secret:mydb",
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name="tapdb_test",
        config_identity="/abs/tapdb-config.yaml",
        aws_profile="reviewed-profile",
        sslrootcert=str(ca_path),
        server_port=5432,
    )

    sdk.session.Session.assert_not_called()
    physical_connect()
    sdk.session.Session.assert_called_once_with(profile_name="reviewed-profile")
    sdk.session.Session.return_value.client.assert_called_once_with(
        "rds" if iam_auth else "secretsmanager", region_name="us-east-1"
    )
    sdk.client.assert_not_called()
    default_ca.assert_not_called()
    assert urlsplit(conn._db_url).port == 15432
    if iam_auth:
        client.generate_db_auth_token.assert_called_once_with(
            DBHostname="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
            Port=5432,
            DBUsername="tapdb_runtime",
            Region="us-east-1",
        )
    assert parse_qs(urlsplit(conn._db_url).query) == {
        "sslmode": ["verify-full"],
        "sslrootcert": [str(ca_path)],
        "hostaddr": ["127.0.0.1"],
    }


def test_tapdb_connection_preserves_aurora_and_identity_option_order():
    from daylily_tapdb.connection import TAPDBConnection

    parameters = inspect.signature(TAPDBConnection).parameters
    positional = [
        name
        for name, parameter in parameters.items()
        if parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    ]
    assert positional[-7:] == [
        "connection_role",
        "aws_profile",
        "sslrootcert",
        "server_port",
        "additional_tenant_ids",
        "attribution",
        "issuance_profile",
    ]
    for option in ("execution", "mp_context", "tuning", "query_cache_size"):
        assert parameters[option].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters[option].default is None


def test_tapdb_connection_aurora_defaults_to_explicit_password_auth(
    _ca_bundle, monkeypatch, physical_connect
):
    from daylily_tapdb import connection as m

    class FakeEngine:
        def dispose(self):
            return None

    monkeypatch.setattr(m, "create_engine", lambda url, **kw: FakeEngine())
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)

    conn = m.TAPDBConnection(
        engine_type="aurora",
        db_hostname="mydb.cluster-xyz.us-east-1.rds.amazonaws.com:15432",
        db_user="tapdb_admin",
        db_pass="plain-pw",
        db_name="tapdb_dev",
        app_username="test-admin",
        echo_sql=False,
        region="us-east-1",
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name="tapdb_test",
        config_identity="/abs/tapdb-config.yaml",
    )

    assert urlsplit(conn._db_url).password is None
    assert physical_connect() == "plain-pw"


def test_tapdb_connection_aurora_requires_hostname(monkeypatch):
    """engine_type='aurora' without db_hostname raises ValueError."""
    from daylily_tapdb import connection as m

    monkeypatch.setattr(m, "create_engine", lambda *a, **k: None)
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)

    with pytest.raises(ValueError, match="db_hostname.*required"):
        m.TAPDBConnection(
            engine_type="aurora",
            db_user="tapdb_admin",
            db_name="tapdb_dev",
            app_username="test-admin",
            echo_sql=False,
            domain_code="Z",
            owner_repo_name="daylily-tapdb",
            issuance_profile={"version": 1, "mode": "canonical"},
            schema_name="tapdb_test",
            config_identity="/abs/tapdb-config.yaml",
        )


def test_tapdb_connection_local_unchanged(monkeypatch, physical_connect):
    """Default (no engine_type) still builds a local URL."""
    from daylily_tapdb import connection as m

    monkeypatch.setenv("USER", "alice")

    called = {}

    class FakeEngine:
        def dispose(self):
            return None

    def fake_create_engine(url, **kwargs):
        called["url"] = url
        return FakeEngine()

    monkeypatch.setattr(m, "create_engine", fake_create_engine)
    monkeypatch.setattr(m, "sessionmaker", lambda bind: lambda: None)

    m.TAPDBConnection(
        engine_type="local",
        db_hostname="localhost:5533",
        db_user="alice",
        db_pass="",
        db_name="tapdb",
        app_username="alice",
        echo_sql=False,
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name="tapdb_test",
        config_identity="/abs/tapdb-config.yaml",
    )
    assert called["url"] == "postgresql://alice:@localhost:5533/tapdb"


# ---------------------------------------------------------------------------
# _ensure_boto3 error message
# ---------------------------------------------------------------------------


def test_ensure_boto3_missing_gives_clear_error(monkeypatch):
    """When boto3 is not installed, a clear ImportError is raised."""
    import sys

    monkeypatch.delitem(sys.modules, "boto3", raising=False)

    # Temporarily make boto3 unimportable
    import builtins

    real_import = builtins.__import__

    def no_boto3(name, *args, **kwargs):
        if name == "boto3":
            raise ImportError("No module named 'boto3'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_boto3)

    from daylily_tapdb.aurora.connection import _ensure_boto3

    with pytest.raises(ImportError, match="pip install daylily-tapdb"):
        _ensure_boto3()


@pytest.mark.parametrize(
    ("defer_credentials", "reason"),
    [(False, "requires iam_auth"), (True, "explicit authentication mode")],
)
def test_build_connection_url_no_auth_raises(_ca_bundle, defer_credentials, reason):
    from daylily_tapdb.aurora.connection import AuroraConnectionBuilder

    with pytest.raises(ValueError, match=reason):
        AuroraConnectionBuilder.build_connection_url(
            host="mydb.cluster-xyz.us-east-1.rds.amazonaws.com",
            port=5432,
            database="tapdb_dev",
            user="tapdb_admin",
            region="us-east-1",
            iam_auth=False,
            defer_credentials=defer_credentials,
        )


# ---------------------------------------------------------------------------
# IAM token cache (L1)
# ---------------------------------------------------------------------------


def test_iam_token_cache_returns_cached():
    """Second call with same args returns cached token without new API call."""
    from daylily_tapdb.aurora import connection as mod

    builder = mod.AuroraConnectionBuilder

    host = "host.rds.amazonaws.com"
    token1 = builder.get_iam_auth_token("us-east-1", host, 5432, "user1")
    token2 = builder.get_iam_auth_token("us-east-1", host, 5432, "user1")
    assert token1 == token2
    assert len(mod._iam_token_cache) == 1


def test_iam_token_cache_expires(monkeypatch):
    """Expired cache entry triggers a new token generation."""
    import time as time_mod

    from daylily_tapdb.aurora import connection as mod

    builder = mod.AuroraConnectionBuilder

    # First call populates cache
    builder.get_iam_auth_token("us-east-1", "host.rds.amazonaws.com", 5432, "user1")
    assert len(mod._iam_token_cache) == 1

    # Expire the cache by manipulating the stored expiry
    cache_key = ("us-east-1", "host.rds.amazonaws.com", 5432, "user1", "")
    token, _ = mod._iam_token_cache[cache_key]
    mod._iam_token_cache[cache_key] = (token, time_mod.monotonic() - 1)

    # Next call should generate a new token
    host = "host.rds.amazonaws.com"
    token2 = builder.get_iam_auth_token("us-east-1", host, 5432, "user1")
    assert token2 == "iam-token-abc123"  # same mock value, but cache was refreshed
    # Verify expiry is now in the future
    _, new_expiry = mod._iam_token_cache[cache_key]
    assert new_expiry > time_mod.monotonic()


def test_iam_token_cache_different_keys():
    """Different (host, user) combos get separate cache entries."""
    from daylily_tapdb.aurora import connection as mod

    builder = mod.AuroraConnectionBuilder
    builder.get_iam_auth_token("us-east-1", "host1.rds.amazonaws.com", 5432, "user1")
    builder.get_iam_auth_token("us-east-1", "host2.rds.amazonaws.com", 5432, "user1")
    assert len(mod._iam_token_cache) == 2
