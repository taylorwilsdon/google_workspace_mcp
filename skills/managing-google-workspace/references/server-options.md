# Server Options Reference

These mirror the MCP server's own flags. **Default setup**: use stdio transport with OAuth 2.0 (no flags needed). Only change these for specific deployment requirements.

---

## Transport

| Option | Use case |
|--------|----------|
| `--transport streamable-http` | **Recommended.** Full MCP spec compliance, OAuth 2.1 |
| _(default: stdio)_ | Legacy fallback for clients with incomplete MCP support |

## Auth modes

| Mode | Flag / Env | Use case |
|------|-----------|----------|
| Single-user | `--single-user` | One user, cached credentials, CLI or local MCP. Cannot combine with OAuth 2.1. Note: this flag only affects credential lookup; `user_google_email` stays a tool parameter (defaulting to `USER_GOOGLE_EMAIL` when set) unless the email is pinned |
| Pinned email | `--single-user` + `USER_GOOGLE_EMAIL` + `WORKSPACE_MCP_PIN_USER_EMAIL=true` | Single-account servers (the server will not start with it outside single-user mode): `user_google_email` is removed from every tool and any value a client sends is replaced by `USER_GOOGLE_EMAIL`. Ignored with OAuth 2.1 or trusted gateway identity |
| OAuth 2.0 (default) | _(no flag)_ | Multi-user with browser OAuth flow per session |
| OAuth 2.1 | `MCP_ENABLE_OAUTH21=true` | Multi-user HTTP deployment, per-session tokens |
| External OAuth | `EXTERNAL_OAUTH21_PROVIDER=true` | External OAuth flow with bearer tokens. Requires OAuth 2.1 |
| Stateless | `WORKSPACE_MCP_STATELESS_MODE=true` | Multi-user + stateless, requires OAuth 2.1 |
| Sessionless HTTP | `WORKSPACE_MCP_STATELESS_HTTP=true` | No MCP sessions over streamable HTTP, for several instances behind a load balancer; keeps the auth mode and persistence |

## Tool filtering

| Option | Effect |
|--------|--------|
| `--read-only` | Restricts to read-only scopes (no send, create, delete) |
| `--tools gmail drive` | Load only specific services |
| `--tool-tier core` | Minimal tools (core / extended / complete) |
| `--tool-tier extended` | Balanced set -- core + management tools |
| `--permissions gmail:organize drive:readonly` | Per-service permission levels. Mutually exclusive with `--read-only` and `--tools` |
| `--disabled-tools send_gmail_message` | Block individual tools by name. Composes with every option above |

Gmail permission levels: `readonly`, `organize`, `drafts`, `send`, `full` (cumulative).
Tasks permission levels: `readonly`, `manage`, `full` (cumulative; `manage` allows create/update/move but excludes delete).
Other services: `readonly`, `full`.

Every option except `--disabled-tools` is an allowlist. `--disabled-tools` is subtractive, so it combines
with all of them and **block wins over allow** -- naming a `core` tier tool while running `--tool-tier core`
removes it. Entries that match no registered tool log a warning at startup rather than failing, since a name
is legitimately absent when its service was not loaded by `--tools` or `--tool-tier`.

Note that blocking a tool does not narrow the OAuth scopes requested at consent -- scopes are derived from
the loaded *services*, not from individual tools (the same is true of `--tool-tier`). Pair it with
`--read-only` or `--permissions` when the goal is scope reduction rather than a smaller tool list.

### Plugin users: env var overrides

Plugin users cannot pass CLI args directly. Use `WORKSPACE_MCP_TOOLS`, `WORKSPACE_MCP_TOOL_TIER`, and `WORKSPACE_MCP_DISABLED_TOOLS` in the `env` block of `~/.claude/settings.json` to filter tools without overriding the plugin MCP config:

```json
{
  "env": {
    "WORKSPACE_MCP_TOOLS": "gmail,drive",
    "WORKSPACE_MCP_TOOL_TIER": "core",
    "WORKSPACE_MCP_DISABLED_TOOLS": "send_gmail_message,create_drive_file"
  }
}
```

`WORKSPACE_MCP_TOOLS` accepts a comma-separated list of services. `WORKSPACE_MCP_TOOL_TIER` accepts `core`, `extended`, or `complete`. `WORKSPACE_MCP_DISABLED_TOOLS` accepts a comma-separated list of exact tool names. CLI args take precedence if both are provided.

`WORKSPACE_MCP_ALWAYS_LOAD_TOOLS` takes tool names in the same form and marks them `_meta["anthropic/alwaysLoad"]: true`, so Claude Code loads them upfront while tool search defers the rest. It has no CLI equivalent.

## MCP config examples

```json
{"command": "uvx", "args": ["workspace-mcp"], "env": {"GOOGLE_OAUTH_CLIENT_ID": "...", "GOOGLE_OAUTH_CLIENT_SECRET": "..."}}
{"command": "uvx", "args": ["workspace-mcp", "--single-user"], "env": {"GOOGLE_OAUTH_CLIENT_ID": "...", "GOOGLE_OAUTH_CLIENT_SECRET": "..."}}
{"command": "uvx", "args": ["workspace-mcp", "--single-user", "--read-only"], "env": {"GOOGLE_OAUTH_CLIENT_ID": "...", "GOOGLE_OAUTH_CLIENT_SECRET": "..."}}
{"command": "uvx", "args": ["workspace-mcp", "--single-user", "--tools", "gmail", "drive"], "env": {"GOOGLE_OAUTH_CLIENT_ID": "...", "GOOGLE_OAUTH_CLIENT_SECRET": "..."}}
{"command": "uvx", "args": ["workspace-mcp", "--single-user", "--tool-tier", "core"], "env": {"GOOGLE_OAUTH_CLIENT_ID": "...", "GOOGLE_OAUTH_CLIENT_SECRET": "..."}}
{"command": "uvx", "args": ["workspace-mcp", "--transport", "streamable-http"], "env": {"MCP_ENABLE_OAUTH21": "true", "GOOGLE_OAUTH_CLIENT_ID": "...", "GOOGLE_OAUTH_CLIENT_SECRET": "..."}}
```

## Deployment

**Claude Desktop**: Run an instance and connect via a [Connector](https://workspacemcp.com/quick-start). See the quick start guide for full setup instructions.

**Docker**:
```bash
docker build -t workspace-mcp .
docker run -p 8000:8000 -e GOOGLE_OAUTH_CLIENT_ID=... -e GOOGLE_OAUTH_CLIENT_SECRET=... workspace-mcp --transport streamable-http
```

## Auth tool

### start_google_auth
Manually start the legacy OAuth 2.0 browser flow, e.g. to re-authenticate with different credentials or retry a failed automatic flow. Disabled when OAuth 2.1 is enabled; normally just call the tool you need and auth happens automatically.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | no | `USER_GOOGLE_EMAIL` env | Not a parameter when the email is pinned (`WORKSPACE_MCP_PIN_USER_EMAIL`) |
| service_name | string | yes | | Service to authorize, e.g. `"gmail"`, `"drive"` |

## Credential loading priority

1. Environment variables (including those from `~/.claude/settings.local.json` or `~/.claude/settings.json` `env` blocks)
2. `.env` file in project root -- **will not work with `uvx`** (uvx runs outside the repo directory)
3. `client_secret.json` via `GOOGLE_CLIENT_SECRET_PATH` env var
4. Default `client_secret.json` in project root

This priority applies to both the per-user Google grant flow and OAuth 2.1 (`MCP_ENABLE_OAUTH21=true`) startup. Per-value mixing - e.g. `GOOGLE_OAUTH_CLIENT_ID` from the environment while the client secret comes from a `client_secret.json` supplied via `GOOGLE_CLIENT_SECRET_PATH`, which satisfies the OAuth 2.1 client-secret requirement - happens only at OAuth 2.1 startup, and only when the file describes the same client: a file whose `client_id` differs from `GOOGLE_OAUTH_CLIENT_ID` is ignored with a warning, since Google rejects a mismatched id/secret pair. The per-user grant flow is all-or-nothing: when `GOOGLE_OAUTH_CLIENT_ID` is set, the environment is used as-is (an unset `GOOGLE_OAUTH_CLIENT_SECRET` means a public client) and the client secrets file is not read.

A `GOOGLE_CLIENT_SECRET_PATH` that cannot be read is fatal at startup only under `MCP_ENABLE_OAUTH21=true`, which needs the credentials before serving; other modes log a warning and resolve credentials when a user authenticates. A leading `~` in the path is expanded.
