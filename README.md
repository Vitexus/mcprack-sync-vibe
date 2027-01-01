# mcprack-sync-vibe

Keep **Mistral Vibe's** MCP server configuration up to date from a [mcprack](https://github.com/VitexSoftware/mcprack) catalog.
Supports both **API tokens** and **OAuth 2.1** authentication.

## Install

```bash
# From PyPI (future)
pip install mcprack-sync-vibe

# Or from source (with mcprack-client on PYTHONPATH / installed):
pip install .

# Debian package (future)
sudo apt install mcprack-sync-vibe
```

## Quick Start

### 1. Create a configuration file

```bash
# Option A: Interactive setup (recommended)
mcprack-sync-vibe --url https://mcprack.example.com configure

This will guide you through authentication options:
- API token (classic)
- OAuth 2.1 (browser-based, if supported by your mcprack instance)
```

### 2. Sync your MCP servers

```bash
# With API token (from config file or environment)
mcprack-sync-vibe sync

# With OAuth
mcprack-sync-vibe sync --oauth --url https://mcprack.example.com

# Preview changes (dry run)
mcprack-sync-vibe sync --dry-run

# Sync and remove servers no longer in mcprack
mcprack-sync-vibe sync --remove-missing
```

A sync keeps your own servers and settings (`disabled`, `disabled_tools`,
`permission`, timeouts, and a hand-made `auth` block when mcprack sends none),
writes `config.toml` atomically with a `.bak`, and on an OAuth-enabled instance
adds your API token to the proxy entries (not with `--oauth`). An answer with a
local command or a foreign URL is refused and nothing is written.

## Authentication Methods

mcprack-sync-vibe supports **two authentication methods**.

### Method 1: API Token (Classic)

**Steps:**

1. In mcprack, go to **Account → API tokens**
2. Create a new token with scopes:
   - `config:read` (required - fetches your MCP server configuration)
   - `proxy:access` (required - allows access through the proxy when OAuth is enabled)
   - Optionally: `servers:read`, `selections:manage` for full access

3. Store the token:

   ```bash
   # Option A: In configuration file
   mcprack-sync-vibe --url https://mcprack.example.com configure
   # (pastes token when prompted)
   
   # Option B: Export environment variables
   export MCPRACK_URL=https://mcprack.example.com
   export MCPRACK_TOKEN=your-api-token-here
   
   # Option C: Use command-line arguments
   mcprack-sync-vibe sync --url https://mcprack.example.com --token your-token
   ```

### Method 2: OAuth 2.1 (Recommended for most users)

**Benefits:**
- More secure (short-lived tokens, refresh tokens)
- No need to manually copy tokens
- Automatic token refresh (if refresh token is provided)
- Familiar browser-based login flow

**Requirements:**
- Your mcprack instance must have `OAUTH_ENABLED=true`
- You must have a modern web browser available

**Steps:**

1. Run OAuth login:
   ```bash
   mcprack-sync-vibe oauth-login --url https://mcprack.example.com
   ```
   This will:
   - Check if OAuth is available on your mcprack instance
   - Open your browser to the authorization page
   - Exchange the authorization code for access/refresh tokens
   - Save tokens to `~/.config/mcprack/oauth-tokens.json`

2. Sync your servers:
   ```bash
   mcprack-sync-vibe sync --url https://mcprack.example.com --oauth
   ```

   Or simply:
   ```bash
   mcprack-sync-vibe sync --oauth
   ```
   (if URL is already in your config file)

**OAuth Scopes:**
By default, the following scopes are requested:
- `config:read` - Read your MCP server configuration
- `proxy:access` - Access MCP servers through the proxy

You can customize scopes with `--scopes`:
```bash
mcprack-sync-vibe sync --oauth --scopes "config:read proxy:access mcprack:read"
```

**Token Storage:**
OAuth tokens are saved to `~/.config/mcprack/oauth-tokens.json` and are:
- Encrypted at rest (access token hash only)
- Automatically refreshed when expired
- Tied to the specific mcprack instance URL

## Commands

### `sync`
Synchronize MCP servers from mcprack to Mistral Vibe.

```bash
mcprack-sync-vibe sync [OPTIONS]

Options:
  --dry-run              Preview changes without writing
  --remove-missing       Remove servers that are no longer in mcprack
  --oauth                Use OAuth 2.1 authentication
  --scopes SCOPES        OAuth scopes to request (default: "config:read proxy:access")
  --url URL              mcprack base URL
  --token TOKEN          API token
  --token-file PATH      File containing API token
  --allow-insecure       Allow plain http:// (trusted networks only)
  --config PATH          Settings file (default: ~/.config/mcprack/client.env)
```

### `status`
Show current synchronization status.

```bash
mcprack-sync-vibe status [OPTIONS]
```

Shows:
- Number of servers in mcprack
- Number of servers in Vibe config
- Servers only in mcprack
- Servers only in Vibe
- Servers in both

### `configure`
Interactive setup of configuration file.

```bash
mcprack-sync-vibe configure [OPTIONS]

Options:
  --url URL              mcprack base URL (skip prompt)
  --token TOKEN          API token (skip prompt)
  --oauth                Use OAuth authentication
  --allow-insecure       Allow plain http://
```

### `oauth-login`
Perform OAuth login and save tokens.

```bash
mcprack-sync-vibe oauth-login --url https://mcprack.example.com [--scopes SCOPES]
```

This command:
1. Opens your browser to the mcprack authorization page
2. Waits for you to authenticate and authorize
3. Saves the OAuth tokens for future use

## Configuration

Settings are stored in multiple locations with the following precedence:
1. Command-line arguments
2. Environment variables (`MCPRACK_URL`, `MCPRACK_TOKEN`)
3. Configuration file (`~/.config/mcprack/client.env`)

### Configuration File Format

```toml
# ~/.config/mcprack/client.env
MCPRACK_URL=https://mcprack.example.com
MCPRACK_TOKEN=your-api-token
MCPRACK_ALLOW_INSECURE=false  # Only for trusted private networks
```

**Note:** The file is automatically created with 0600 permissions.

### OAuth Tokens File

```json
// ~/.config/mcprack/oauth-tokens.json
{
  "base_url": "https://mcprack.example.com",
  "access_token_hash": "sha256-hash-of-access-token",
  "refresh_token": "actual-refresh-token",
  "expires_in": 3600,
  "token_type": "Bearer",
  "scope": "config:read proxy:access",
  "issued_at": 1703456789.123,
  "client_id": "mcprack-sync-vibe-cli"
}
```

## What Gets Synced

- `[[mcp_servers]]` list in `~/.vibe/config.toml`
- Each server: name, transport, command/args or url, env, auth.headers

### Format Examples

**Stdio Server:**
```toml
[[mcp_servers]]
name = "my-cli-tool"
transport = "stdio"
command = "/usr/bin/my-mcp-server"
args = ["--config", "/etc/my-server/config.yaml"]

[mcp_servers.env]
API_KEY = "secret-key"
DEBUG = "false"
```

**HTTP Server:**
```toml
[[mcp_servers]]
name = "my-http-tool"
transport = "http"
url = "https://my-server.example.com/mcp"

[mcp_servers.auth]
type = "static"

[mcp_servers.auth.headers]
Authorization = "Bearer my-token"
```

## Preserved Settings

Server-specific settings that you configured in Vibe are **preserved**:
- `disabled_tools` - List of disabled tools
- `permission` - Tool permission level
- `disabled` - Whether the server is disabled

## Agent Skills

`sync` also writes the skills you selected in mcprack into `$VIBE_HOME/skills` (`~/.vibe/skills`).
A skill directory you made yourself is never overwritten or removed; only the
skills mcprack put there are. Skip skills with `sync --no-skills`.

Scripts inside skills are programs your agent may run, so they are synced only
after `mcprack-sync-vibe configure --allow-skill-scripts` on that machine.

## Server groups

Only the mcprack server groups you choose are registered, one entry
`mcprack-<group>` per group (create groups at `<mcprack>/groups`).

```bash
mcprack-sync-vibe sync                 # asks which groups, then for confirmation
mcprack-sync-vibe sync --group NAME    # no questions; repeatable
```

The choice is remembered. Unattended runs use it and never add a group by
themselves; without a confirmed choice they change nothing. After a sync in a
terminal you are offered the hourly systemd user timer.

## Automatic Updates

Enable the systemd user timer to keep your MCP servers in sync:

```bash
# Copy the timer and service files
mkdir -p ~/.config/systemd/user/
cp /usr/lib/systemd/user/mcprack-sync-vibe.timer ~/.config/systemd/user/
cp /usr/lib/systemd/user/mcprack-sync-vibe.service ~/.config/systemd/user/

# Enable and start
systemctl --user daemon-reload
systemctl --user enable --now mcprack-sync-vibe.timer
```

By default, it syncs every 30 minutes. The actual message is:

```ini
# /usr/lib/systemd/user/mcprack-sync-vibe.timer
[Timer]
OnCalendar=*-*-* *:00:00
OnCalendar=*-*-* *:30:00
RandomizedDelaySec=5m
Persistent=false
```

## Troubleshooting

### "OAuth not configured on this mcprack instance"
Your mcprack administrator needs to enable OAuth by setting `OAUTH_ENABLED=true` in the mcprack configuration.

### "Invalid OAuth scopes"
Check that the scopes you're requesting are valid for your mcprack instance. The default scopes (`config:read proxy:access`) should work for most users.

### "Browser doesn't open"
If the browser doesn't open automatically, the URL will be printed to the console. Copy and paste it into your browser manually.

### Token refresh fails
If token refresh fails, the old token will be used until it expires. You can force a new OAuth flow with:
```bash
rm ~/.config/mcprack/oauth-tokens.json
mcprack-sync-vibe oauth-login --url https://mcprack.example.com
```

### "No mcpServers in config"
This means your account doesn't have any MCP servers selected in mcprack. Go to the mcprack web interface, browse to **MCP servers**, and select the servers you want to use.

## Security Notes

- Configuration files are stored with restrictive permissions (0600)
- OAuth access tokens are hashed before storage (refresh tokens are stored in plaintext but are only usable with the corresponding client)
- API tokens and OAuth tokens are never logged or displayed
- plain http:// is **not allowed** by default for security reasons
- For trusted private networks, use `--allow-insecure` or `MCPRACK_ALLOW_INSECURE=true`

## Windows

In PowerShell:

```powershell
winget install --id astral-sh.uv -e
```

Then in a new PowerShell window, where `uv` is on `PATH`:

```powershell
uv tool install mcprack-sync-vibe
uvx mcprack-sync-vibe --url https://mcprack.example.com configure
uvx mcprack-sync-vibe sync
```

`configure` asks for your personal API token; do not put it on the command line.
A `sync` in a terminal offers an hourly scheduled task. To remove it:

```powershell
schtasks /Delete /TN mcprack-sync-vibe /F
```

- Synced configuration: `%USERPROFILE%\.vibe\config.toml` (or `%VIBE_HOME%`)
- Tool settings, including the token: `%USERPROFILE%\.config\mcprack\client.env`

These files are protected by the permissions of your user profile; there are no
Unix file modes on Windows.

## License

MIT
