"""draft_gmail_message through the real service-account path, with scopes enforced."""

import base64
import json
import os
import sys
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from types import SimpleNamespace

import httplib2
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth.exceptions import RefreshError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build_from_document
from googleapiclient.discovery_cache import get_static_doc
from googleapiclient.errors import HttpError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

import auth.permissions as permissions
import auth.service_decorator as service_decorator
from auth.google_auth import GoogleAuthenticationError
from auth.oauth_config import reload_oauth_config
from auth.scopes import GMAIL_COMPOSE_SCOPE, GMAIL_READONLY_SCOPE
from gmail.gmail_tools import draft_gmail_message

USER = "sloane@example.com"
SIGNATURE = "Zoë Voss | Example"
GMAIL_DOC = json.loads(get_static_doc("gmail", "v1"))
ORIGINAL = {
    "id": "m1",
    "threadId": "t1",
    "labelIds": ["INBOX"],
    "payload": {
        "mimeType": "text/plain",
        "body": {"data": base64.urlsafe_b64encode(b"original text").decode()},
        "headers": [
            {"name": "From", "value": "Al <al@example.com>"},
            {"name": "To", "value": USER},
            {"name": "Subject", "value": "Budget"},
            {"name": "Message-ID", "value": "<1@example.com>"},
            {"name": "Date", "value": "Mon, 1 Jun 2026 10:00:00 +0000"},
        ],
    },
}
RESPONSES = {
    "gmail.users.settings.sendAs.list": {
        "sendAs": [
            {
                "sendAsEmail": USER,
                "displayName": "Zoë Voss",
                "isPrimary": True,
                "signature": f"<div>{SIGNATURE}</div>",
            }
        ]
    },
    "gmail.users.threads.get": {"id": "t1", "messages": [ORIGINAL]},
    "gmail.users.messages.get": ORIGINAL,
    "gmail.users.drafts.create": {"id": "d1"},
}


def _accepted_scopes(resource: dict) -> dict[str, set[str]]:
    accepted = {m["id"]: set(m["scopes"]) for m in resource.get("methods", {}).values()}
    for child in resource.get("resources", {}).values():
        accepted.update(_accepted_scopes(child))
    return accepted


ACCEPTED_SCOPES = _accepted_scopes(GMAIL_DOC)


class FakeGmail:
    """Gmail that answers 403 when the token holds no scope the method accepts."""

    def __init__(self):
        self.token_scopes: list[str] = []
        self.forbidden: list[str] = []
        self.drafts: list[EmailMessage] = []

    def build(self, _service_name, _version, credentials):
        self.token_scopes = list(credentials.scopes)
        return build_from_document(
            GMAIL_DOC,
            http=AuthorizedHttp(credentials, http=httplib2.Http()),
            requestBuilder=self._request,
        )

    def _request(self, _http, _postproc, uri, body=None, methodId=None, **_kwargs):
        return SimpleNamespace(
            execute=lambda *_args, **_kw: self._execute(methodId, uri, body)
        )

    def _execute(self, method_id, uri, body):
        if not ACCEPTED_SCOPES[method_id].intersection(self.token_scopes):
            self.forbidden.append(method_id)
            raise HttpError(
                httplib2.Response({"status": 403}),
                b'{"error": {"message": "Insufficient authentication scopes."}}',
                uri=uri,
            )
        if method_id == "gmail.users.drafts.create":
            raw = base64.urlsafe_b64decode(json.loads(body)["message"]["raw"])
            self.drafts.append(BytesParser(policy=policy.default).parsebytes(raw))
        return RESPONSES[method_id]


@pytest.fixture(scope="module")
def service_account_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return json.dumps(
        {
            "type": "service_account",
            "client_email": "sa@project.iam.gserviceaccount.com",
            "token_uri": "https://oauth2.googleapis.com/token",
            "private_key": key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
        }
    )


@pytest.fixture
def oauth20_env(monkeypatch):
    for name in (
        "GOOGLE_SERVICE_ACCOUNT_KEY_FILE",
        "GOOGLE_SERVICE_ACCOUNT_KEY_JSON",
        "DWD_ALLOWED_DOMAINS",
        "MCP_ENABLE_OAUTH21",
        "TRUST_GATEWAY_IDENTITY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("USER_GOOGLE_EMAIL", USER)
    monkeypatch.setattr(permissions, "_PERMISSIONS", None)
    reload_oauth_config()
    yield
    monkeypatch.undo()
    reload_oauth_config()


@pytest.fixture
def gmail(oauth20_env, monkeypatch, service_account_key):
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_KEY_JSON", service_account_key)
    reload_oauth_config()
    fake = FakeGmail()
    monkeypatch.setattr(service_decorator, "build_google_service", fake.build)
    return fake


def _text(message: EmailMessage) -> str:
    return message.get_body(("html", "plain")).get_content()


@pytest.mark.asyncio
async def test_draft_has_display_name_and_signature(gmail):
    await draft_gmail_message(
        user_google_email=USER, to="r@example.com", subject="Hello", body="Hi"
    )

    [draft] = gmail.drafts
    assert draft["From"] == f"Zoë Voss <{USER}>"
    assert SIGNATURE in _text(draft)
    assert gmail.forbidden == []


@pytest.mark.asyncio
async def test_reply_draft_inherits_the_thread_subject(gmail):
    await draft_gmail_message(
        user_google_email=USER, to="al@example.com", body="Hi", thread_id="t1"
    )

    [draft] = gmail.drafts
    assert draft["Subject"] == "Re: Budget"
    assert draft["In-Reply-To"] == "<1@example.com>"
    assert SIGNATURE in _text(draft)
    assert gmail.forbidden == []


@pytest.mark.asyncio
async def test_forward_draft_quotes_the_original(gmail):
    await draft_gmail_message(
        user_google_email=USER, to="r@example.com", forward_message_id="m1"
    )

    [draft] = gmail.drafts
    assert draft["Subject"] == "Fwd: Budget"
    assert draft["From"] == f"Zoë Voss <{USER}>"
    assert "original text" in _text(draft)
    assert gmail.forbidden == []


@pytest.mark.asyncio
async def test_permissions_excluding_read_still_draft_without_it(gmail, monkeypatch):
    monkeypatch.setattr(permissions, "_PERMISSIONS", {"gmail": "drafts+send"})

    await draft_gmail_message(
        user_google_email=USER, to="r@example.com", subject="Hello", body="Hi"
    )

    assert gmail.token_scopes == [GMAIL_COMPOSE_SCOPE]
    [draft] = gmail.drafts
    assert draft["From"] == USER


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["unauthorized_client", "invalid_grant"])
async def test_refused_token_points_at_the_admin_console(gmail, monkeypatch, reason):
    def refuse(*_args):
        raise RefreshError(reason)

    monkeypatch.setattr(gmail, "_execute", refuse)

    with pytest.raises(GoogleAuthenticationError) as excinfo:
        await draft_gmail_message(
            user_google_email=USER, to="r@example.com", subject="Hello", body="Hi"
        )

    message = str(excinfo.value)
    assert reason in message
    assert "domain-wide delegation" in message
    assert "start_google_auth" not in message


@pytest.mark.asyncio
async def test_oauth_draft_still_requires_only_compose(oauth20_env, monkeypatch):
    fake = FakeGmail()
    required = []

    async def authenticate(*, required_scopes, service_name, version, **_kwargs):
        required.append(required_scopes)
        credentials = SimpleNamespace(scopes=required_scopes)
        return fake.build(service_name, version, credentials), USER

    monkeypatch.setattr(
        service_decorator, "get_authenticated_google_service", authenticate
    )

    await draft_gmail_message(
        user_google_email=USER, to="r@example.com", subject="Hello", body="Hi"
    )

    assert required == [[GMAIL_COMPOSE_SCOPE]]
    assert GMAIL_READONLY_SCOPE not in draft_gmail_message._required_google_scopes
    assert len(fake.drafts) == 1
