# Installing Google Workspace MCP

Instructions for an AI agent setting up this server for a user.

## 1. Prerequisites

- `uv` must be installed (`uv --version`). If it is missing, install it from https://docs.astral.sh/uv/getting-started/installation/.
- Ask which Google services the user wants: `gmail`, `drive`, `calendar`, `docs`, `sheets`, `slides`, `forms`, `tasks`, `contacts`, `chat`, `appscript`, `search`. The server only requests OAuth scopes for the services it is started with.
- The user needs a Google OAuth 2.0 client. Ask whether they already have one. If not, walk them through:
  1. Open https://console.cloud.google.com/ and create or select a project.
  2. Enable the APIs for the services they chose. One-click links for each are at https://workspacemcp.com/docs#authentication.
  3. Configure the OAuth consent screen at https://console.cloud.google.com/auth/overview. Use Internal for a Google Workspace organization, otherwise External with their own email added as a test user.
  4. Create an OAuth client of type **Desktop app** at https://console.cloud.google.com/auth/clients/create.

Ask the user for the Client ID only. Never ask for the Client Secret, and never read it back or repeat it: the user enters it themselves in step 2.

## 2. Configure the MCP client

Add this server to the MCP settings file, with the user's services after `--tools` and their Client ID filled in:

```json
{
  "mcpServers": {
    "workspace-mcp": {
      "command": "uvx",
      "args": ["workspace-mcp", "--tool-tier", "core", "--tools", "gmail", "drive", "calendar"],
      "env": {
        "GOOGLE_OAUTH_CLIENT_ID": "<client id>",
        "GOOGLE_OAUTH_CLIENT_SECRET": "<client secret>"
      }
    }
  }
}
```

Leave `<client secret>` as written, then tell the user which file you edited and ask them to replace the placeholder with their Client Secret and tell you when it is saved.

Optional arguments, appended to `args`:

- `--tool-tier extended` or `--tool-tier complete` loads more tools. `core` keeps the context small.
- `--read-only` requests read-only scopes.

## 3. Verify

Call a tool from one of the chosen services, for example `search_gmail_messages` with the query `newer_than:1d` and the user's Google address as `user_google_email`. The first call returns a Google authorization link: have the user open it and approve access. Repeat the call after they confirm, and it should return results.
