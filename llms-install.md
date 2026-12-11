# Installing Google Workspace MCP

Instructions for an AI agent setting up this server for a user.

## 1. Prerequisites

- `uv` must be installed (`uv --version`). If it is missing, install it from https://docs.astral.sh/uv/getting-started/installation/.
- The user needs a Google OAuth 2.0 client. Ask whether they already have a Client ID and Client Secret. If not, walk them through:
  1. Open https://console.cloud.google.com/ and create or select a project.
  2. Enable the APIs for the services they want (Gmail, Drive, Calendar, Docs, Sheets, Slides, Forms, Tasks, People, Chat, Apps Script). The full list with one-click links is at https://workspacemcp.com/docs#authentication.
  3. Configure the OAuth consent screen at https://console.cloud.google.com/auth/overview. Use Internal for a Google Workspace organization, otherwise External with their own email added as a test user.
  4. Create an OAuth client of type **Desktop app** at https://console.cloud.google.com/auth/clients/create and copy the Client ID and Client Secret.

Never echo the Client Secret back to the user or write it anywhere except the MCP configuration below.

## 2. Configure the MCP client

Add this server to the MCP settings file:

```json
{
  "mcpServers": {
    "workspace-mcp": {
      "command": "uvx",
      "args": ["workspace-mcp", "--tool-tier", "core"],
      "env": {
        "GOOGLE_OAUTH_CLIENT_ID": "<client id>",
        "GOOGLE_OAUTH_CLIENT_SECRET": "<client secret>"
      }
    }
  }
}
```

Optional arguments, appended to `args`:

- `--tools gmail drive calendar` loads only the listed services.
- `--tool-tier extended` or `--tool-tier complete` loads more tools. `core` keeps the context small.
- `--read-only` requests read-only scopes.

## 3. Verify

Call any tool, for example `search_gmail_messages` with the query `newer_than:1d` and the user's Google address as `user_google_email`. The first call returns a Google authorization link: have the user open it and approve access. Repeat the call after they confirm, and it should return results.

