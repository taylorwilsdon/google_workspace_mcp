import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client
from fastmcp.exceptions import NotFoundError, ToolError

import auth.service_decorator as service_decorator
import core.server as server_module
from core.camel_case_middleware import CamelCaseArgumentsMiddleware
from core.server import SecureFastMCP


def _sample_sig():
    def sample_tool(user_google_email: str, query: str = "default") -> str:
        return query

    return inspect.signature(sample_tool)


def _result_text(result) -> str:
    return result.content[0].text


def test_extract_oauth20_user_email_falls_back_to_env(monkeypatch):
    monkeypatch.setattr(service_decorator, "_ENV_USER_EMAIL", "configured@example.com")
    kwargs = {}

    user_google_email = service_decorator._extract_oauth20_user_email(
        (), kwargs, _sample_sig()
    )

    assert user_google_email == "configured@example.com"
    assert kwargs["user_google_email"] == "configured@example.com"


def test_extract_oauth20_user_email_raises_without_arg_or_env(monkeypatch):
    monkeypatch.setattr(service_decorator, "_ENV_USER_EMAIL", None)

    with pytest.raises(Exception, match="user_google_email"):
        service_decorator._extract_oauth20_user_email((), {}, _sample_sig())


@pytest.mark.asyncio
async def test_list_tools_marks_user_google_email_optional_when_default_configured(
    monkeypatch,
):
    monkeypatch.setattr(server_module, "USER_GOOGLE_EMAIL", "configured@example.com")
    monkeypatch.setattr(server_module, "is_oauth21_enabled", lambda: False)
    monkeypatch.setattr(server_module, "is_trust_gateway_identity", lambda: False)

    server = SecureFastMCP(name="test_server")

    def echo_email(user_google_email: str) -> str:
        return user_google_email

    server.tool()(echo_email)

    tool = next(
        t
        for t in await server.list_tools(run_middleware=False)
        if t.name == "echo_email"
    )

    assert "user_google_email" not in tool.parameters.get("required", [])
    assert (
        tool.parameters["properties"]["user_google_email"]["default"]
        == "configured@example.com"
    )


@pytest.mark.asyncio
async def test_list_tools_leaves_schema_unchanged_without_default(monkeypatch):
    monkeypatch.setattr(server_module, "USER_GOOGLE_EMAIL", None)
    monkeypatch.setattr(server_module, "is_oauth21_enabled", lambda: False)
    monkeypatch.setattr(server_module, "is_trust_gateway_identity", lambda: False)

    server = SecureFastMCP(name="test_server")

    def echo_email(user_google_email: str) -> str:
        return user_google_email

    server.tool()(echo_email)

    tool = next(
        t
        for t in await server.list_tools(run_middleware=False)
        if t.name == "echo_email"
    )

    assert "user_google_email" in tool.parameters.get("required", [])
    assert tool.parameters["properties"]["user_google_email"].get("default") is None


@pytest.mark.asyncio
async def test_call_tool_injects_default_email_before_validation(monkeypatch):
    monkeypatch.setattr(server_module, "USER_GOOGLE_EMAIL", "configured@example.com")
    monkeypatch.setattr(server_module, "is_oauth21_enabled", lambda: False)
    monkeypatch.setattr(server_module, "is_trust_gateway_identity", lambda: False)

    server = SecureFastMCP(name="test_server")

    def echo_email(user_google_email: str) -> str:
        return user_google_email

    server.tool()(echo_email)

    result = await server.call_tool("echo_email", None)

    assert _result_text(result) == "configured@example.com"


def _legacy_server(monkeypatch: pytest.MonkeyPatch) -> SecureFastMCP:
    """Build a legacy-mode server with a configured default and two sample tools."""
    monkeypatch.setattr(server_module, "USER_GOOGLE_EMAIL", "configured@example.com")
    monkeypatch.setattr(server_module, "is_oauth21_enabled", lambda: False)
    monkeypatch.setattr(server_module, "is_trust_gateway_identity", lambda: False)

    server = SecureFastMCP(name="test_server")
    server.add_middleware(CamelCaseArgumentsMiddleware())

    def echo_email(user_google_email: str) -> str:
        """Echo the email.

        Args:
            user_google_email (str): The user's Google email address. Required.
        """
        return user_google_email

    def echo_query(query: str) -> str:
        return query

    server.tool()(echo_email)
    server.tool()(echo_query)
    return server


@pytest.mark.asyncio
async def test_call_tool_skips_default_for_tool_without_email_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with Client(_legacy_server(monkeypatch)) as client:
        result = await client.call_tool("echo_query", {"query": "hello"})

    assert _result_text(result) == "hello"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["userGoogleEmail", "UserGoogleEmail"])
async def test_call_tool_keeps_camel_case_email(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    async with Client(_legacy_server(monkeypatch)) as client:
        result = await client.call_tool("echo_email", {key: "sent@example.com"})

    assert _result_text(result) == "sent@example.com"


@pytest.mark.asyncio
async def test_call_tool_keeps_explicit_different_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with Client(_legacy_server(monkeypatch)) as client:
        result = await client.call_tool(
            "echo_email", {"user_google_email": "other@example.com"}
        )

    assert _result_text(result) == "other@example.com"


@pytest.mark.asyncio
async def test_call_tool_unknown_tool_raises_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _legacy_server(monkeypatch)

    with pytest.raises(NotFoundError, match="Unknown tool: 'missing_tool'"):
        await server.call_tool("missing_tool", {})

    async with Client(server) as client:
        with pytest.raises(ToolError, match="Unknown tool: 'missing_tool'"):
            await client.call_tool("missing_tool", {})


@pytest.mark.asyncio
async def test_list_tools_describes_configured_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with Client(_legacy_server(monkeypatch)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}

    schema = tools["echo_email"].input_schema["properties"]["user_google_email"]
    assert "configured@example.com" in schema["description"]
    assert "Required" not in schema["description"]


@pytest.mark.asyncio
async def test_gateway_mode_strips_email_and_ignores_configured_default(monkeypatch):
    """In gateway mode call_tool must drop caller-supplied user_google_email and
    never inject USER_GOOGLE_EMAIL — tool signatures no longer accept the param."""
    monkeypatch.setattr(server_module, "USER_GOOGLE_EMAIL", "configured@example.com")
    monkeypatch.setattr(server_module, "is_oauth21_enabled", lambda: False)
    monkeypatch.setattr(server_module, "is_trust_gateway_identity", lambda: True)

    server = SecureFastMCP(name="test_server")

    def search_messages(query: str) -> str:
        return query

    server.tool()(search_messages)

    result = await server.call_tool(
        "search_messages",
        {"query": "hello", "user_google_email": "spoofed@example.com"},
    )

    assert _result_text(result) == "hello"


@pytest.mark.asyncio
async def test_gateway_mode_hides_start_google_auth_email(monkeypatch):
    monkeypatch.setattr(server_module, "USER_GOOGLE_EMAIL", None)
    monkeypatch.setattr(server_module, "is_oauth21_enabled", lambda: False)
    monkeypatch.setattr(server_module, "is_trust_gateway_identity", lambda: True)

    server = SecureFastMCP(name="test_server")

    def start_google_auth(
        service_name: str, user_google_email: str | None = None
    ) -> str:
        return f"{service_name}:{user_google_email}"

    server.tool()(start_google_auth)

    tool = next(
        t
        for t in await server.list_tools(run_middleware=False)
        if t.name == "start_google_auth"
    )

    assert "user_google_email" not in tool.parameters.get("properties", {})
    assert "user_google_email" not in tool.parameters.get("required", [])


def test_extract_oauth20_user_email_reads_runtime_env(monkeypatch):
    monkeypatch.setattr(service_decorator, "_ENV_USER_EMAIL", None)
    monkeypatch.setenv("USER_GOOGLE_EMAIL", "configured@example.com")
    kwargs = {}

    user_google_email = service_decorator._extract_oauth20_user_email(
        (), kwargs, _sample_sig()
    )

    assert user_google_email == "configured@example.com"
    assert kwargs["user_google_email"] == "configured@example.com"


def test_get_service_account_credentials_raises_without_key_source(monkeypatch):
    monkeypatch.setattr(
        service_decorator,
        "get_oauth_config",
        lambda: SimpleNamespace(
            service_account_key_file=None,
            service_account_key_json=None,
        ),
    )

    with pytest.raises(
        service_decorator.GoogleAuthenticationError,
        match="service_account_key_json",
    ):
        service_decorator._get_service_account_credentials(
            ["scope-a"], "configured@example.com"
        )


@pytest.mark.asyncio
async def test_authenticate_service_account_uses_verified_gateway_email(monkeypatch):
    monkeypatch.setattr(service_decorator, "_ENV_USER_EMAIL", None)
    monkeypatch.setenv("USER_GOOGLE_EMAIL", "configured@example.com")
    monkeypatch.setattr(service_decorator, "is_service_account_enabled", lambda: True)
    monkeypatch.setattr(service_decorator, "is_trust_gateway_identity", lambda: True)
    monkeypatch.setattr(
        service_decorator,
        "get_verified_gateway_principal",
        AsyncMock(return_value="caller@example.com"),
    )

    captured = {}
    fake_service = object()
    fake_credentials = object()

    def fake_get_service_account_credentials(scopes, subject):
        captured["scopes"] = scopes
        captured["subject"] = subject
        return fake_credentials

    def fake_build(service_name, service_version, credentials):
        captured["service_name"] = service_name
        captured["service_version"] = service_version
        captured["credentials"] = credentials
        return fake_service

    monkeypatch.setattr(
        service_decorator,
        "_get_service_account_credentials",
        fake_get_service_account_credentials,
    )
    monkeypatch.setattr(service_decorator, "build_google_service", fake_build)

    service, actual_user = await service_decorator._authenticate_service(
        use_oauth21=False,
        service_name="gmail",
        service_version="v1",
        tool_name="sample_tool",
        user_google_email="caller@example.com",
        resolved_scopes=["scope-a"],
        mcp_session_id=None,
        authenticated_user=None,
    )

    assert service is fake_service
    assert actual_user == "caller@example.com"
    assert captured == {
        "scopes": ["scope-a"],
        "subject": "caller@example.com",
        "service_name": "gmail",
        "service_version": "v1",
        "credentials": fake_credentials,
    }


@pytest.mark.asyncio
async def test_authenticate_service_account_raises_without_configured_user(
    monkeypatch,
):
    monkeypatch.setattr(service_decorator, "_ENV_USER_EMAIL", None)
    monkeypatch.delenv("USER_GOOGLE_EMAIL", raising=False)
    monkeypatch.setattr(service_decorator, "is_service_account_enabled", lambda: True)

    with pytest.raises(
        service_decorator.GoogleAuthenticationError,
        match="Service account mode requires USER_GOOGLE_EMAIL to be configured",
    ):
        await service_decorator._authenticate_service(
            use_oauth21=False,
            service_name="gmail",
            service_version="v1",
            tool_name="sample_tool",
            user_google_email="caller@example.com",
            resolved_scopes=["scope-a"],
            mcp_session_id=None,
            authenticated_user=None,
        )


# --- DWD per-request impersonation tests ---


def _patch_service_account(monkeypatch, *, allowed_domains=""):
    """Common monkeypatching for DWD impersonation tests."""
    monkeypatch.setattr(service_decorator, "_ENV_USER_EMAIL", None)
    monkeypatch.setenv("USER_GOOGLE_EMAIL", "canonical@corp.com")
    monkeypatch.setattr(service_decorator, "is_trust_gateway_identity", lambda: False)
    monkeypatch.setattr(service_decorator, "is_service_account_enabled", lambda: True)

    config = SimpleNamespace(
        service_account_key_file="/fake/key.json",
        service_account_key_json=None,
        dwd_allowed_domains=(
            [d.strip().lower() for d in allowed_domains.split(",") if d.strip()]
            if allowed_domains
            else []
        ),
    )
    monkeypatch.setattr(service_decorator, "get_oauth_config", lambda: config)

    captured = {}
    fake_service = object()
    fake_credentials = object()

    def fake_get_creds(scopes, subject):
        captured["subject"] = subject
        return fake_credentials

    def fake_build(service_name, service_version, credentials):
        return fake_service

    monkeypatch.setattr(
        service_decorator,
        "_get_service_account_credentials",
        fake_get_creds,
    )
    monkeypatch.setattr(service_decorator, "build_google_service", fake_build)
    return captured, fake_service


@pytest.mark.asyncio
async def test_dwd_request_impersonation_uses_verified_gateway_email(monkeypatch):
    captured, fake_service = _patch_service_account(monkeypatch)
    monkeypatch.setattr(service_decorator, "is_trust_gateway_identity", lambda: True)
    monkeypatch.setattr(
        service_decorator,
        "get_verified_gateway_principal",
        AsyncMock(return_value="other@corp.com"),
    )

    service, actual_user = await service_decorator._authenticate_service(
        use_oauth21=False,
        service_name="gmail",
        service_version="v1",
        tool_name="t",
        user_google_email="other@corp.com",
        resolved_scopes=["scope-a"],
        mcp_session_id=None,
        authenticated_user=None,
    )

    assert service is fake_service
    assert actual_user == "other@corp.com"
    assert captured["subject"] == "other@corp.com"


@pytest.mark.asyncio
async def test_dwd_request_impersonation_falls_back_to_canonical(monkeypatch):
    captured, fake_service = _patch_service_account(monkeypatch)

    service, actual_user = await service_decorator._authenticate_service(
        use_oauth21=False,
        service_name="gmail",
        service_version="v1",
        tool_name="t",
        user_google_email="",
        resolved_scopes=["scope-a"],
        mcp_session_id=None,
        authenticated_user=None,
    )

    assert actual_user == "canonical@corp.com"
    assert captured["subject"] == "canonical@corp.com"


@pytest.mark.asyncio
async def test_dwd_request_impersonation_domain_allowlist_passes(monkeypatch):
    captured, _ = _patch_service_account(
        monkeypatch, allowed_domains="corp.com,partner.io"
    )
    monkeypatch.setattr(service_decorator, "is_trust_gateway_identity", lambda: True)
    monkeypatch.setattr(
        service_decorator,
        "get_verified_gateway_principal",
        AsyncMock(return_value="alice@partner.io"),
    )

    _, actual_user = await service_decorator._authenticate_service(
        use_oauth21=False,
        service_name="gmail",
        service_version="v1",
        tool_name="t",
        user_google_email="alice@partner.io",
        resolved_scopes=["scope-a"],
        mcp_session_id=None,
        authenticated_user=None,
    )

    assert actual_user == "alice@partner.io"
    assert captured["subject"] == "alice@partner.io"


@pytest.mark.asyncio
async def test_dwd_request_impersonation_domain_allowlist_rejects(monkeypatch):
    _patch_service_account(monkeypatch, allowed_domains="corp.com")

    with pytest.raises(
        service_decorator.GoogleAuthenticationError,
        match="not in DWD_ALLOWED_DOMAINS",
    ):
        await service_decorator._authenticate_service(
            use_oauth21=False,
            service_name="gmail",
            service_version="v1",
            tool_name="t",
            user_google_email="evil@external.com",
            resolved_scopes=["scope-a"],
            mcp_session_id=None,
            authenticated_user=None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("authenticated_user", [None, "other@corp.com"])
async def test_dwd_rejects_same_domain_subject_without_trusted_gateway(
    monkeypatch, authenticated_user
):
    captured, _ = _patch_service_account(monkeypatch, allowed_domains="corp.com")
    with pytest.raises(
        service_decorator.GoogleAuthenticationError, match="trusted-gateway"
    ):
        await service_decorator._authenticate_service(
            use_oauth21=False,
            service_name="drive",
            service_version="v3",
            tool_name="copy_drive_file",
            user_google_email="other@corp.com",
            resolved_scopes=["https://www.googleapis.com/auth/drive.file"],
            mcp_session_id=None,
            authenticated_user=authenticated_user,
        )
    assert "subject" not in captured


@pytest.mark.asyncio
async def test_dwd_rejects_subject_mismatching_verified_gateway(monkeypatch):
    captured, _ = _patch_service_account(monkeypatch, allowed_domains="corp.com")
    monkeypatch.setattr(service_decorator, "is_trust_gateway_identity", lambda: True)
    monkeypatch.setattr(
        service_decorator,
        "get_verified_gateway_principal",
        AsyncMock(return_value="alice@corp.com"),
    )
    with pytest.raises(
        service_decorator.GoogleAuthenticationError, match="does not match"
    ):
        await service_decorator._authenticate_service(
            use_oauth21=False,
            service_name="gmail",
            service_version="v1",
            tool_name="t",
            user_google_email="other@corp.com",
            resolved_scopes=["scope-a"],
            mcp_session_id=None,
            authenticated_user="other@corp.com",
        )
    assert "subject" not in captured


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [None, SimpleNamespace(email="other@corp.com", via="mcp_session_binding")],
)
async def test_dwd_gateway_mode_rejects_missing_or_unverified_identity(
    monkeypatch, identity
):
    from auth import gateway_identity

    captured, _ = _patch_service_account(monkeypatch, allowed_domains="corp.com")
    monkeypatch.setattr(service_decorator, "is_trust_gateway_identity", lambda: True)
    monkeypatch.setattr(
        gateway_identity, "get_request_identity", AsyncMock(return_value=identity)
    )
    with pytest.raises(gateway_identity.GatewayIdentityError):
        await service_decorator._authenticate_service(
            use_oauth21=False,
            service_name="gmail",
            service_version="v1",
            tool_name="t",
            user_google_email="other@corp.com",
            resolved_scopes=["scope-a"],
            mcp_session_id=None,
            authenticated_user="other@corp.com",
        )
    assert "subject" not in captured


@pytest.mark.asyncio
async def test_dwd_records_delegated_subject_on_span(monkeypatch):
    _patch_service_account(monkeypatch)
    recorded = []
    monkeypatch.setattr(
        service_decorator,
        "record_google_principal",
        lambda mode, email: recorded.append((mode, email)),
    )

    await service_decorator._authenticate_service(
        use_oauth21=False,
        service_name="gmail",
        service_version="v1",
        tool_name="t",
        user_google_email=None,
        resolved_scopes=["scope-a"],
        mcp_session_id=None,
        authenticated_user=None,
    )

    assert recorded == [("service-account", "canonical@corp.com")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("use_oauth21", "flow", "mode"),
    [
        (True, "get_authenticated_google_service_oauth21", "oauth2.1"),
        (False, "get_authenticated_google_service", "oauth2.0"),
    ],
)
async def test_oauth_records_resolved_principal_on_span(
    monkeypatch, use_oauth21, flow, mode
):
    monkeypatch.setattr(service_decorator, "is_service_account_enabled", lambda: False)
    fake_service = object()
    monkeypatch.setattr(
        service_decorator,
        flow,
        AsyncMock(return_value=(fake_service, "resolved@example.com")),
    )
    recorded = []
    monkeypatch.setattr(
        service_decorator,
        "record_google_principal",
        lambda mode, email: recorded.append((mode, email)),
    )

    service, actual_user = await service_decorator._authenticate_service(
        use_oauth21=use_oauth21,
        service_name="gmail",
        service_version="v1",
        tool_name="t",
        user_google_email="resolved@example.com",
        resolved_scopes=["scope-a"],
        mcp_session_id=None,
        authenticated_user=None,
    )

    assert (service, actual_user) == (fake_service, "resolved@example.com")
    assert recorded == [(mode, "resolved@example.com")]


def _pinned(monkeypatch, *, oauth21=False, gateway=False):
    monkeypatch.setattr(server_module, "USER_GOOGLE_EMAIL", "configured@example.com")
    monkeypatch.setattr(server_module, "is_oauth21_enabled", lambda: oauth21)
    monkeypatch.setattr(server_module, "is_trust_gateway_identity", lambda: gateway)
    monkeypatch.setenv("WORKSPACE_MCP_PIN_USER_EMAIL", "true")
    monkeypatch.setenv("MCP_SINGLE_USER_MODE", "1")


def _echo_server():
    server = SecureFastMCP(name="test_server")

    def echo_email(user_google_email: str, query: str = "q") -> str:
        return f"{user_google_email}:{query}"

    def echo_query(query: str) -> str:
        return query

    server.tool()(echo_email)
    server.tool()(echo_query)
    return server


@pytest.mark.asyncio
async def test_pinned_email_is_not_a_tool_parameter(monkeypatch):
    _pinned(monkeypatch)
    server = _echo_server()

    tool = next(
        t
        for t in await server.list_tools(run_middleware=False)
        if t.name == "echo_email"
    )

    assert "user_google_email" not in tool.parameters["properties"]
    assert "user_google_email" not in tool.parameters.get("required", [])
    assert "query" in tool.parameters["properties"]


@pytest.mark.asyncio
async def test_pinned_email_replaces_caller_supplied_email(monkeypatch):
    _pinned(monkeypatch)
    server = _echo_server()

    result = await server.call_tool(
        "echo_email",
        {"query": "inbox", "user_google_email": "guessed@example.com"},
    )

    assert _result_text(result) == "configured@example.com:inbox"


@pytest.mark.asyncio
async def test_pinned_email_is_injected_when_omitted(monkeypatch):
    _pinned(monkeypatch)
    server = _echo_server()

    result = await server.call_tool("echo_email", {"query": "inbox"})

    assert _result_text(result) == "configured@example.com:inbox"


@pytest.mark.asyncio
async def test_pinning_needs_the_opt_in(monkeypatch):
    _pinned(monkeypatch)
    monkeypatch.delenv("WORKSPACE_MCP_PIN_USER_EMAIL")
    server = _echo_server()

    tool = next(
        t
        for t in await server.list_tools(run_middleware=False)
        if t.name == "echo_email"
    )
    result = await server.call_tool(
        "echo_email", {"user_google_email": "other@example.com"}
    )

    assert "user_google_email" in tool.parameters["properties"]
    assert _result_text(result) == "other@example.com:q"


@pytest.mark.parametrize(
    "configured,oauth21,gateway",
    [
        (None, False, False),
        ("configured@example.com", True, False),
        ("configured@example.com", False, True),
    ],
)
def test_pinning_is_off_without_email_or_with_managed_identity(
    monkeypatch, configured, oauth21, gateway
):
    _pinned(monkeypatch, oauth21=oauth21, gateway=gateway)
    monkeypatch.setattr(server_module, "USER_GOOGLE_EMAIL", configured)

    assert server_module._user_email_is_pinned() is False


def test_pinning_needs_single_user_mode(monkeypatch):
    _pinned(monkeypatch)
    monkeypatch.delenv("MCP_SINGLE_USER_MODE")

    assert server_module._user_email_pin_requested() is True
    assert server_module._user_email_is_pinned() is False


def test_pin_flag_tolerates_surrounding_whitespace(monkeypatch):
    _pinned(monkeypatch)
    monkeypatch.setenv("WORKSPACE_MCP_PIN_USER_EMAIL", " true ")

    assert server_module._user_email_is_pinned() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["userGoogleEmail", "UserGoogleEmail"])
async def test_pinned_email_replaces_camel_case_email(monkeypatch, key):
    _pinned(monkeypatch)
    server = _echo_server()

    result = await server.call_tool(
        "echo_email",
        {"query": "inbox", key: "guessed@example.com"},
    )

    assert _result_text(result) == "configured@example.com:inbox"


@pytest.mark.asyncio
async def test_pinned_email_is_not_injected_into_tool_without_it(monkeypatch):
    _pinned(monkeypatch)
    server = _echo_server()

    result = await server.call_tool("echo_query", {"query": "hello"})

    assert _result_text(result) == "hello"
