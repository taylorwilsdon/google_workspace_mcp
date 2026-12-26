"""Service-account credentials only carry a DWD subject for other users."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import auth.service_decorator as service_decorator

SERVICE_ACCOUNT_EMAIL = "MCP-Bot@example-project.iam.gserviceaccount.com"


@pytest.fixture(params=["key_json", "key_file"])
def service_account_key(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    info = {
        "type": "service_account",
        "client_email": SERVICE_ACCOUNT_EMAIL,
        "private_key": pem,
        "private_key_id": "key-id",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    key_json = json.dumps(info)
    key_file = tmp_path / "key.json"
    key_file.write_text(key_json)
    from_file = request.param == "key_file"
    monkeypatch.setattr(
        service_decorator,
        "get_oauth_config",
        lambda: SimpleNamespace(
            service_account_key_file=str(key_file) if from_file else None,
            service_account_key_json=None if from_file else key_json,
        ),
    )


@pytest.mark.usefixtures("service_account_key")
def test_own_client_email_subject_skips_delegation() -> None:
    credentials = service_decorator._get_service_account_credentials(
        ["scope-a"], SERVICE_ACCOUNT_EMAIL.upper()
    )

    assert credentials._subject is None
    assert credentials.service_account_email == SERVICE_ACCOUNT_EMAIL


@pytest.mark.usefixtures("service_account_key")
def test_other_subject_uses_delegation() -> None:
    credentials = service_decorator._get_service_account_credentials(
        ["scope-a"], "user@example.com"
    )

    assert credentials._subject == "user@example.com"
    assert credentials.scopes == ["scope-a"]
