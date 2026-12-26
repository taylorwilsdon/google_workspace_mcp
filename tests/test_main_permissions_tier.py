import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Keep these tests independent of a developer's local .env. Importing main loads
# .env, and OAuth 2.1 mode changes tool schemas at decoration time.
os.environ["MCP_ENABLE_OAUTH21"] = "false"
os.environ["WORKSPACE_MCP_STATELESS_MODE"] = "false"

import main


def test_main_rejects_invalid_max_file_bytes_at_startup(monkeypatch, capsys):
    monkeypatch.setenv("WORKSPACE_MCP_MAX_FILE_BYTES", "5MB")
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr(main, "configure_safe_logging", lambda: None)
    monkeypatch.setattr("core.telemetry.configure_telemetry", lambda: None)

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == 2
    assert "WORKSPACE_MCP_MAX_FILE_BYTES" in capsys.readouterr().err


def test_main_rejects_invalid_max_office_xml_bytes_at_startup(monkeypatch, capsys):
    monkeypatch.delenv("WORKSPACE_MCP_MAX_FILE_BYTES", raising=False)
    monkeypatch.setenv("WORKSPACE_MCP_MAX_OFFICE_XML_BYTES", "5MB")
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr(main, "configure_safe_logging", lambda: None)
    monkeypatch.setattr("core.telemetry.configure_telemetry", lambda: None)

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == 2
    assert "WORKSPACE_MCP_MAX_OFFICE_XML_BYTES" in capsys.readouterr().err


def test_main_rejects_invalid_stateless_http_at_startup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WORKSPACE_MCP_STATELESS_HTTP", "1")
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr(main, "configure_safe_logging", lambda: None)
    monkeypatch.setattr("core.telemetry.configure_telemetry", lambda: None)

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == 2
    assert "WORKSPACE_MCP_STATELESS_HTTP" in capsys.readouterr().err


def test_fastmcp_entrypoint_rejects_invalid_file_limits_at_startup():
    env = os.environ.copy()
    env["WORKSPACE_MCP_MAX_FILE_BYTES"] = "0"
    env["WORKSPACE_MCP_MAX_OFFICE_XML_BYTES"] = "5MB"

    result = subprocess.run(
        [sys.executable, "-c", "import fastmcp_server"],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "WORKSPACE_MCP_MAX_OFFICE_XML_BYTES" in result.stderr


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("WORKSPACE_MCP_GMAIL_TIMEZONE", "Not/AZone"),
        ("WORKSPACE_MCP_CALENDAR_MAX_SEND_UPDATES", "everyone"),
    ],
)
def test_main_rejects_invalid_setting_at_startup(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    value: str,
) -> None:
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr(main, "configure_safe_logging", lambda: None)
    monkeypatch.setattr("core.telemetry.configure_telemetry", lambda: None)

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == 2
    assert name in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("WORKSPACE_MCP_GMAIL_TIMEZONE", "Not/AZone"),
        ("WORKSPACE_MCP_CALENDAR_MAX_SEND_UPDATES", "everyone"),
    ],
)
def test_fastmcp_entrypoint_rejects_invalid_setting_at_startup(
    name: str, value: str
) -> None:
    env = os.environ.copy()
    env[name] = value

    result = subprocess.run(
        [sys.executable, "-c", "import fastmcp_server"],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert name in result.stderr


def test_resolve_permissions_mode_selection_without_tier():
    services = ["gmail", "drive"]
    resolved_services, tier_tool_filter = main.resolve_permissions_mode_selection(
        services, None
    )
    assert resolved_services == services
    assert tier_tool_filter is None


def test_resolve_permissions_mode_selection_with_tier_filters_services(monkeypatch):
    def fake_resolve_tools_from_tier(tier, services):
        assert tier == "core"
        assert services == ["gmail", "drive", "slides"]
        return ["search_gmail_messages"], ["gmail"]

    monkeypatch.setattr(main, "resolve_tools_from_tier", fake_resolve_tools_from_tier)

    resolved_services, tier_tool_filter = main.resolve_permissions_mode_selection(
        ["gmail", "drive", "slides"], "core"
    )
    assert resolved_services == ["gmail"]
    assert tier_tool_filter == {"search_gmail_messages"}


def test_narrow_permissions_to_services_keeps_selected_order():
    permissions = {"drive": "full", "gmail": "readonly", "calendar": "readonly"}
    narrowed = main.narrow_permissions_to_services(permissions, ["gmail", "drive"])
    assert narrowed == {"gmail": "readonly", "drive": "full"}


def test_narrow_permissions_to_services_drops_non_selected_services():
    permissions = {"gmail": "send", "drive": "full"}
    narrowed = main.narrow_permissions_to_services(permissions, ["gmail"])
    assert narrowed == {"gmail": "send"}


def test_resolve_stdio_callback_port_marks_resolved_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    seen_fallback: list[bool] = []
    seen_preferred: list[object] = []

    def fake_resolve_port(preferred=None, allow_fallback: bool = True) -> None:
        calls.append("resolve")
        seen_fallback.append(allow_fallback)
        seen_preferred.append(preferred)
        monkeypatch.setenv("WORKSPACE_MCP_PORT", "8123")
        monkeypatch.setenv("WORKSPACE_MCP_RESOLVED_PORT", "1")

    monkeypatch.delenv("GOOGLE_OAUTH_REDIRECT_URI", raising=False)
    monkeypatch.setattr("auth.port_resolver.resolve_port", fake_resolve_port)
    monkeypatch.setattr(main, "reload_oauth_config", lambda: calls.append("reload"))

    main.resolve_stdio_callback_port()

    assert calls == ["resolve", "reload"]
    assert seen_fallback == [True]
    assert seen_preferred == [None]
    assert os.environ["WORKSPACE_MCP_RESOLVED_PORT"] == "1"


def test_resolve_stdio_callback_port_disables_fallback_for_pinned_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_fallback: list[bool] = []
    seen_preferred: list[object] = []

    def fake_resolve_port(preferred=None, allow_fallback: bool = True) -> None:
        seen_fallback.append(allow_fallback)
        seen_preferred.append(preferred)

    monkeypatch.setenv(
        "GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:8103/oauth2callback"
    )
    monkeypatch.setattr("auth.port_resolver.resolve_port", fake_resolve_port)
    monkeypatch.setattr(main, "reload_oauth_config", lambda: None)

    main.resolve_stdio_callback_port()

    assert seen_fallback == [False]
    assert seen_preferred == [8103]


def test_loopback_redirect_port_extracts_explicit_port():
    assert main._loopback_redirect_port("http://localhost:8103/oauth2callback") == 8103
    assert main._loopback_redirect_port("http://127.0.0.1:9000/oauth2callback") == 9000
    assert main._loopback_redirect_port("http://[::1]:9100/oauth2callback") == 9100


def test_loopback_redirect_port_ignores_unusable_uris():
    assert main._loopback_redirect_port(None) is None
    assert main._loopback_redirect_port("") is None
    assert main._loopback_redirect_port("http://localhost/oauth2callback") is None
    assert (
        main._loopback_redirect_port("https://mcp.example.com:443/oauth2callback")
        is None
    )
    assert main._loopback_redirect_port("http://localhost:notaport/oauth2") is None
    assert main._loopback_redirect_port("https://localhost:8104/oauth2callback") is None
    assert main._loopback_redirect_port("https://127.0.0.1:8443/oauth2callback") is None


@pytest.mark.parametrize("port_free", [True, False])
def test_resolve_stdio_callback_port_binds_the_redirect_uris_port(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, port_free: bool
) -> None:
    monkeypatch.setattr(
        "auth.port_resolver._is_port_free", lambda host, port: port_free
    )
    monkeypatch.setenv("WORKSPACE_MCP_PORT", "8000")
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("WORKSPACE_MCP_RESOLVED_PORT", raising=False)
    monkeypatch.setenv(
        "GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:8103/oauth2callback"
    )
    monkeypatch.setattr(main, "reload_oauth_config", lambda: None)

    with caplog.at_level("WARNING", logger=main.logger.name):
        main.resolve_stdio_callback_port()

    assert os.environ["WORKSPACE_MCP_PORT"] == "8103"
    assert os.environ["WORKSPACE_MCP_RESOLVED_PORT"] == "1"
    assert ("GOOGLE_OAUTH_REDIRECT_URI" in caplog.text) is not port_free
    assert "WORKSPACE_MCP_PORT_FALLBACK_COUNT" not in caplog.text


def test_resolve_stdio_callback_port_survives_busy_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("auth.port_resolver._is_port_free", lambda host, port: False)
    monkeypatch.setenv("WORKSPACE_MCP_PORT", "8000")
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.setenv("WORKSPACE_MCP_RESOLVED_PORT", "1")
    monkeypatch.delenv("GOOGLE_OAUTH_REDIRECT_URI", raising=False)
    monkeypatch.setattr(main, "reload_oauth_config", lambda: None)

    main.resolve_stdio_callback_port()

    assert os.environ["WORKSPACE_MCP_PORT"] == "8000"
    assert "WORKSPACE_MCP_RESOLVED_PORT" not in os.environ


def test_resolve_callback_port_for_transport_skips_streamable_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_if_called() -> None:
        raise AssertionError("stdio port resolver must not run for streamable HTTP")

    monkeypatch.setattr(main, "resolve_stdio_callback_port", fail_if_called)
    monkeypatch.setenv("WORKSPACE_MCP_RESOLVED_PORT", "1")

    main.resolve_callback_port_for_transport("streamable-http")

    assert "WORKSPACE_MCP_RESOLVED_PORT" not in os.environ


def test_resolve_bind_host_defaults_legacy_streamable_http_to_loopback(monkeypatch):
    monkeypatch.setattr(
        main,
        "get_oauth_config",
        lambda: SimpleNamespace(
            is_oauth21_enabled=lambda: False,
            is_configured=lambda: True,
        ),
    )
    monkeypatch.delenv("WORKSPACE_MCP_HOST", raising=False)

    assert main.resolve_bind_host_for_transport("streamable-http") == "127.0.0.1"


def test_resolve_bind_host_preserves_explicit_legacy_streamable_http_host(
    monkeypatch,
):
    monkeypatch.setattr(
        main,
        "get_oauth_config",
        lambda: SimpleNamespace(
            is_oauth21_enabled=lambda: False,
            is_configured=lambda: True,
        ),
    )
    monkeypatch.setenv("WORKSPACE_MCP_HOST", "0.0.0.0")

    assert main.resolve_bind_host_for_transport("streamable-http") == "0.0.0.0"


def test_resolve_bind_host_preserves_oauth21_streamable_http_default(monkeypatch):
    monkeypatch.setattr(
        main,
        "get_oauth_config",
        lambda: SimpleNamespace(
            is_oauth21_enabled=lambda: True,
            is_configured=lambda: True,
        ),
    )
    monkeypatch.delenv("WORKSPACE_MCP_HOST", raising=False)

    assert main.resolve_bind_host_for_transport("streamable-http") == "0.0.0.0"


def test_validate_streamable_http_auth_rejects_unconfigured_oauth21(
    monkeypatch, capsys
):
    monkeypatch.setattr(
        main,
        "get_oauth_config",
        lambda: SimpleNamespace(
            is_oauth21_enabled=lambda: True,
            is_configured=lambda: False,
        ),
    )

    with pytest.raises(SystemExit) as exc:
        main.validate_streamable_http_auth("streamable-http")

    assert exc.value.code == 1
    assert "requires GOOGLE_OAUTH_CLIENT_ID" in capsys.readouterr().err


def test_validate_streamable_http_auth_allows_stdio(monkeypatch):
    def fail_if_called():
        raise AssertionError("stdio should not check OAuth 2.1 config")

    monkeypatch.setattr(main, "get_oauth_config", fail_if_called)

    main.validate_streamable_http_auth("stdio")


def test_permissions_and_tools_flags_are_rejected(monkeypatch, capsys):
    monkeypatch.setattr(main, "configure_safe_logging", lambda: None)
    monkeypatch.setattr(
        sys,
        "argv",
        ["main.py", "--permissions", "gmail:readonly", "--tools", "gmail"],
    )

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "--permissions and --tools cannot be combined" in captured.err


def test_main_skips_gcs_store_initialization_in_service_account_mode(monkeypatch):
    service_account_json = '{"type":"service_account","project_id":"p","private_key":"k","client_email":"svc@example.com"}'

    def fail_if_called():
        raise AssertionError("credential store should not be initialized")

    def fail_permission_check():
        raise AssertionError("local credential directory check should be skipped")

    def fake_run(*args, **kwargs):  # noqa: ARG001
        raise SystemExit(0)

    monkeypatch.setattr(main, "configure_safe_logging", lambda: None)
    monkeypatch.setattr(main, "import_module", lambda name: object())  # noqa: ARG005
    monkeypatch.setattr(main, "set_enabled_tool_names", lambda names: None)
    monkeypatch.setattr(main, "wrap_server_tool_method", lambda server: None)
    monkeypatch.setattr(main, "filter_server_tools", lambda server: None)
    monkeypatch.setattr(main, "set_transport_mode", lambda transport: None)
    monkeypatch.setattr(main, "get_selected_backend", lambda: "gcs")
    monkeypatch.setattr(main, "is_stateless_mode", lambda: False)
    monkeypatch.setattr(main, "is_service_account_enabled", lambda: True)
    monkeypatch.setattr(main, "get_credential_store", fail_if_called)
    monkeypatch.setattr(
        main, "check_credentials_directory_permissions", fail_permission_check
    )
    monkeypatch.setattr(
        main,
        "get_oauth_config",
        lambda: SimpleNamespace(
            service_account_key_file=None,
            service_account_key_json=service_account_json,
            client_secret=None,
            client_secrets_file=None,
            stateless_mode=False,
            is_oauth21_enabled=lambda: False,
        ),
    )
    monkeypatch.setattr(main.server, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["main.py", "--tools", "gmail"])
    monkeypatch.setenv("USER_GOOGLE_EMAIL", "user@example.com")

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == 0


@pytest.mark.parametrize(
    "flag, stateless_mode, expected",
    [("true", False, True), (None, False, False), (None, True, True)],
)
def test_stateless_http_flag_reaches_server_run(
    monkeypatch: pytest.MonkeyPatch,
    flag: str | None,
    stateless_mode: bool,
    expected: bool,
) -> None:
    """WORKSPACE_MCP_STATELESS_HTTP or stateless mode makes the transport sessionless."""
    seen: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> None:  # noqa: ARG001
        seen.update(kwargs)
        raise SystemExit(0)

    monkeypatch.setattr(main, "configure_safe_logging", lambda: None)
    monkeypatch.setattr(main, "import_module", lambda name: object())  # noqa: ARG005
    monkeypatch.setattr(main, "set_enabled_tool_names", lambda names: None)
    monkeypatch.setattr(main, "wrap_server_tool_method", lambda server: None)
    monkeypatch.setattr(main, "filter_server_tools", lambda server: None)
    monkeypatch.setattr(main, "set_transport_mode", lambda transport: None)
    monkeypatch.setattr(main, "configure_server_for_http", lambda: None)
    monkeypatch.setattr(main, "get_selected_backend", lambda: "local_directory")
    monkeypatch.setattr(main, "is_stateless_mode", lambda: stateless_mode)
    monkeypatch.setattr(main, "is_service_account_enabled", lambda: False)
    monkeypatch.setattr(main, "get_credential_store", lambda: object())
    monkeypatch.setattr(main, "check_credentials_directory_permissions", lambda: None)
    monkeypatch.setattr(main, "_http_port_conflict", lambda host, port: None)
    monkeypatch.setattr(
        main,
        "get_oauth_config",
        lambda: SimpleNamespace(
            service_account_key_file=None,
            service_account_key_json=None,
            client_secret="secret",
            client_secrets_file=None,
            stateless_mode=stateless_mode,
            is_oauth21_enabled=lambda: False,
            is_configured=lambda: True,
        ),
    )
    monkeypatch.setattr(main.server, "run", fake_run)
    monkeypatch.setattr(
        sys, "argv", ["main.py", "--tools", "gmail", "--transport", "streamable-http"]
    )
    monkeypatch.setenv("USER_GOOGLE_EMAIL", "user@example.com")
    if flag is None:
        monkeypatch.delenv("WORKSPACE_MCP_STATELESS_HTTP", raising=False)
    else:
        monkeypatch.setenv("WORKSPACE_MCP_STATELESS_HTTP", flag)

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == 0
    assert seen.get("transport") == "streamable-http"
    assert seen.get("stateless_http") is expected
