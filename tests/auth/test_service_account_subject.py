"""Service-account credentials only carry a DWD subject for other users."""

import json
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import auth.service_decorator as service_decorator

SERVICE_ACCOUNT_EMAIL = "mcp-bot@example-project.iam.gserviceaccount.com"


@pytest.fixture
def service_account_key(monkeypatch: pytest.MonkeyPatch) -> None:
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
    monkeypatch.setattr(
        service_decorator,
        "get_oauth_config",
        lambda: SimpleNamespace(
            service_account_key_file=None,
            service_account_key_json=json.dumps(info),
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
