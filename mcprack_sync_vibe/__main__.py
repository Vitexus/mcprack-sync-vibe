"""mcprack-sync-vibe: Mistral Vibe's MCP servers from mcprack.

This tool synchronizes MCP server configurations from a mcprack catalog
to Mistral Vibe's config.toml file. Supports both API tokens and OAuth 2.1.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import tomli
import tomli_w

from mcprack_client.api import McprackApiError, fetch_client_config
from mcprack_client.config import (
    ClientSettings,
    default_user_config_path,
    load_settings,
)

from .oauth_utils import (
    OAuthError,
    authorize_with_oauth,
    refresh_token,
    save_tokens,
    load_tokens,
    is_token_valid,
    discover_oauth_metadata,
)

# Client type for Vibe
VIBE_CLIENT = "vibe"

# Key names that the user configured in Vibe itself
# (tool permissions, disabled tools) - never overridden by a sync.
KEEP_LOCAL = frozenset({"disabled_tools", "permission", "disabled"})

# Allowed transport types
TRANSPORTS = frozenset({"stdio", "http", "streamable-http", "sse"})


def vibe_config_path() -> Path:
    """Return the canonical Mistral Vibe config path."""
    return Path.home() / ".vibe" / "config.toml"


def _shareable_transport(transport: str) -> str:
    """Map a mcprack transport string to one Vibe understands."""
    return {
        "stdio": "stdio",
        "http": "http",
        "streamable-http": "streamable-http",
        "sse": "sse",
    }.get(transport, transport)


def _server_entry(name: str, server: dict[str, Any]) -> dict[str, Any]:
    """Turn one server from a rendered config into a Vibe MCP server dict."""
    entry: dict[str, Any] = {"name": name}
    transport = server.get("transport", "http")
    entry["transport"] = _shareable_transport(transport)

    if transport == "stdio":
        entry["command"] = server.get("command")
        entry["args"] = server.get("args", [])
    url = server.get("url")
    if url:
        entry["url"] = url

    # auth block (headers) and env block
    headers = server.get("headers")
    env = server.get("env")

    if headers:
        entry["auth"] = {"type": "static", "headers": headers}
    if env:
        entry["env"] = env

    return entry


def _load_vibe_config() -> dict[str, Any]:
    """Load the current Vibe config, or an empty dict when the file is missing."""
    path = vibe_config_path()
    if not path.exists():
        return {}
    with path.open("rb") as fp:
        return tomli.load(fp)


def _existing_server_map(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index the config's [[mcp_servers]] list by server.name."""
    servers = config.get("mcp_servers") or []
    result = {}
    for server in servers:
        if not isinstance(server, dict):
            continue
        name = server.get("name")
        if isinstance(name, str) and name:
            result[name] = server
    return result


def _merge_or_append(
    existing: list[dict[str, Any]], new_servers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Merge existing and new servers, preserving local overrides."""
    existing_by_name = {s.get("name"): s for s in existing if isinstance(s, dict) and isinstance(s.get("name"), str)}
    new_by_name = {s.get("name"): s for s in new_servers if isinstance(s, dict) and isinstance(s.get("name"), str)}

    merged = []
    seen = set()
    for server in existing:
        name = server.get("name")
        if not isinstance(name, str):
            merged.append(server)
            continue
        if name in new_by_name:
            # Merge new config with local overrides
            merged_server = {}
            merged_server.update(new_by_name[name])
            # Preserve local keys
            for key in KEEP_LOCAL:
                if key in server:
                    merged_server[key] = server[key]
            merged.append(merged_server)
            seen.add(name)
        else:
            merged.append(server)
            seen.add(name)

    # Append servers not already present
    for server in new_servers:
        name = server.get("name")
        if isinstance(name, str) and name not in seen:
            merged.append(server)
            seen.add(name)

    return merged


def _remove_missing_servers(
    existing: list[dict[str, Any]], new_servers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Remove servers from existing list that are not in new_servers."""
    new_names = {s.get("name") for s in new_servers if isinstance(s, dict) and isinstance(s.get("name"), str)}
    return [
        s for s in existing
        if s.get("name") in new_names or not isinstance(s.get("name"), str)
    ]


def _write_vibe_config(config: dict[str, Any], dry_run: bool = False) -> int:
    """Write the merged config back to ~/.vibe/config.toml."""
    path = vibe_config_path()
    if dry_run:
        print(f"dry-run:   would write {path}")
        return 0

    # Ensure parent directory exists
    path.parent.mkdir(parents=True, exist_ok=True)

    # Write with restrictive permissions (0600)
    old_umask = os.umask(0o077)
    try:
        with path.open("wb") as fp:
            tomli_w.dump(config, fp)
    finally:
        os.umask(old_umask)

    print(f"wrote:     {path}")
    return 1


def _validate_server(entry: dict[str, Any], index: int) -> list[str]:
    """Return non-empty list of issues with one server entry."""
    errors = []
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append(f"server[{index}]: missing or empty name")
    transport = entry.get("transport")
    if transport not in TRANSPORTS:
        errors.append(f"server[{index}]: unknown transport '{transport}'")
    if transport == "stdio":
        command = entry.get("command")
        if not isinstance(command, str) or not command.strip():
            errors.append(f"server[{index}]: stdio server without command")
    url = entry.get("url")
    if url:
        if not isinstance(url, str):
            errors.append(f"server[{index}]: url is not a string")
    auth = entry.get("auth")
    if auth:
        if not isinstance(auth, dict):
            errors.append(f"server[{index}]: auth is not a mapping")
        headers = (auth or {}).get("headers")
        if headers and not isinstance(headers, dict):
            errors.append(f"server[{index}]: auth.headers is not a mapping")
    env = entry.get("env")
    if env and not isinstance(env, dict):
        errors.append(f"server[{index}]: env is not a mapping")
    return errors


def _convert_to_vibe_servers(raw_config: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert mcprack config to Vibe server entries."""
    servers = raw_config.get("mcpServers", {})
    return [_server_entry(name, servers[name]) for name in sorted(servers.keys())]


def get_token_interactive(base_url: str, scopes: str = "config:read proxy:access") -> str:
    """Perform OAuth flow interactively and return the access token."""
    try:
        # Try to load existing token
        stored = load_tokens(base_url)
        if stored and is_token_valid(stored):
            print("Using existing valid OAuth token")
            return stored.get("access_token", "")
        
        # Check if OAuth is available
        try:
            metadata = discover_oauth_metadata(base_url)
            if "authorization_endpoint" not in metadata:
                raise OAuthError("OAuth not configured on this mcprack instance")
        except Exception:
            raise OAuthError("OAuth not configured on this mcprack instance")
        
        # Perform OAuth flow
        print(f"\nStarting OAuth 2.1 flow for {base_url}")
        print(f"Requested scopes: {scopes}")
        
        token_data = authorize_with_oauth(base_url, scopes)
        
        # Save tokens
        save_tokens(token_data, base_url)
        print("OAuth token saved. Future requests will use it automatically.")
        
        return token_data["access_token"]
    
    except OAuthError as e:
        print(f"OAuth error: {e}", file=sys.stderr)
        sys.exit(2)


def get_settings_with_oauth(base_url: str, args: argparse.Namespace) -> ClientSettings:
    """Get settings, attempting OAuth if needed."""
    user_path = Path(args.config) if args.config else None
    settings = load_settings(user_path=user_path)
    
    # Apply command-line overrides
    if args.mcprack_url:
        settings = ClientSettings(
            url=args.mcprack_url,
            token=settings.token if hasattr(settings, 'token') else "",
            source=settings.source if hasattr(settings, 'source') else "",
            trusted_origins=settings.trusted_origins if hasattr(settings, 'trusted_origins') else (),
            allow_insecure=settings.allow_insecure if hasattr(settings, 'allow_insecure') else False,
        )
    if args.mcprack_token:
        settings = ClientSettings(
            url=settings.url if hasattr(settings, 'url') else (args.mcprack_url or ""),
            token=args.mcprack_token,
            source=settings.source if hasattr(settings, 'source') else "",
            trusted_origins=settings.trusted_origins if hasattr(settings, 'trusted_origins') else (),
            allow_insecure=settings.allow_insecure if hasattr(settings, 'allow_insecure') else False,
        )
    if args.token_file:
        token_path = Path(args.token_file)
        if token_path.exists():
            with token_path.open() as fp:
                token = fp.read().strip()
            settings = ClientSettings(
                url=settings.url if hasattr(settings, 'url') else (args.mcprack_url or ""),
                token=token,
                source=settings.source if hasattr(settings, 'source') else "",
                trusted_origins=settings.trusted_origins if hasattr(settings, 'trusted_origins') else (),
                allow_insecure=settings.allow_insecure if hasattr(settings, 'allow_insecure') else False,
            )
    if args.allow_insecure:
        settings = ClientSettings(
            url=settings.url if hasattr(settings, 'url') else (args.mcprack_url or ""),
            token=settings.token if hasattr(settings, 'token') else "",
            source=settings.source if hasattr(settings, 'source') else "",
            trusted_origins=settings.trusted_origins if hasattr(settings, 'trusted_origins') else (),
            allow_insecure=True,
        )
    
    # Check if we need OAuth
    if args.oauth and not settings.token:
        token = get_token_interactive(args.mcprack_url or settings.url)
        settings = ClientSettings(
            url=settings.url if hasattr(settings, 'url') else (args.mcprack_url or ""),
            token=token,
            source=settings.source if hasattr(settings, 'source') else "",
            trusted_origins=settings.trusted_origins if hasattr(settings, 'trusted_origins') else (),
            allow_insecure=settings.allow_insecure if hasattr(settings, 'allow_insecure') else False,
        )
    
    if args.oauth and settings.token:
        # Check if token is valid
        stored = load_tokens(args.mcprack_url or settings.url)
        if stored and not is_token_valid(stored):
            print("Existing OAuth token is expired or invalid. Refreshing...")
            try:
                token_data = refresh_token(
                    args.mcprack_url or settings.url,
                    stored.get("refresh_token", ""),
                    stored.get("client_id", "")
                )
                save_tokens(token_data, args.mcprack_url or settings.url)
                settings = ClientSettings(
                    url=settings.url,
                    token=token_data["access_token"],
                    source=settings.source,
                    trusted_origins=settings.trusted_origins,
                    allow_insecure=settings.allow_insecure,
                )
            except OAuthError as e:
                print(f"Token refresh failed: {e}. Starting new OAuth flow...", file=sys.stderr)
                token = get_token_interactive(args.mcprack_url or settings.url)
                settings = ClientSettings(
                    url=settings.url,
                    token=token,
                    source=settings.source,
                    trusted_origins=settings.trusted_origins,
                    allow_insecure=settings.allow_insecure,
                )
    
    return settings


def build_config_and_report(
    settings: ClientSettings,
    args: argparse.Namespace,
) -> tuple[dict[str, Any], int, list[str]]:
    """Return the full Vibe config, exit code, and change reports."""
    try:
        raw_config = fetch_client_config(
            settings.url,
            settings.token,
            VIBE_CLIENT,
            allow_insecure=settings.allow_insecure,
        )
    except McprackApiError as exc:
        return {}, 2, [f"fetch failed: {exc}"]

    # Convert to Vibe format
    vibe_servers = _convert_to_vibe_servers(raw_config)

    # Load current config
    current = _load_vibe_config()

    # Apply merge/remove policy
    current_servers = current.get("mcp_servers", [])
    if getattr(args, "remove_missing", False):
        vibe_servers = _remove_missing_servers(current_servers, vibe_servers)

    # Merge with existing config
    new_servers = _merge_or_append(current_servers, vibe_servers)
    new_config = {
        **current,
        "mcp_servers": new_servers,
    }

    # Validate
    errors = []
    for idx, server in enumerate(new_servers):
        errors.extend(_validate_server(server, idx))

    # Build change report
    changes = []
    existing_names = {s.get("name") for s in current_servers if isinstance(s, dict)}
    new_names = {s.get("name") for s in new_servers if isinstance(s, dict)}

    added = new_names - existing_names
    removed = existing_names - new_names if getattr(args, "remove_missing", False) else set()
    both = existing_names & new_names

    for name in sorted(added):
        changes.append(f"mcp:       added server '{name}'")

    for name in sorted(removed):
        changes.append(f"mcp:       removed server '{name}'")

    for name in sorted(both):
        existing_server = next((s for s in current_servers if s.get("name") == name), None)
        new_server = next((s for s in new_servers if s.get("name") == name), None)
        if existing_server and new_server:
            existing_cfg = {k: v for k, v in existing_server.items() if k not in KEEP_LOCAL}
            new_cfg = {k: v for k, v in new_server.items() if k not in KEEP_LOCAL}
            if existing_cfg != new_cfg:
                changes.append(f"mcp:       updated server '{name}'")

    if not changes:
        changes.append("mcp:       configuration already up to date")

    if not errors:
        return new_config, 0, changes
    return new_config, 1, changes + errors


def check_oauth_available(base_url: str) -> bool:
    """Check if OAuth is available on the mcprack instance."""
    try:
        metadata = discover_oauth_metadata(base_url)
        return "authorization_endpoint" in metadata
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mcprack-sync-vibe",
        description=(
            "Keep Mistral Vibe's MCP servers in sync with mcprack. "
            "Fetches selected servers and writes them to ~/.vibe/config.toml. "
            "Supports API tokens and OAuth 2.1."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be done without making changes",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=str(default_user_config_path()),
        metavar="PATH",
        help=f"Client settings file (default {default_user_config_path()})",
    )
    parser.add_argument(
        "--url",
        metavar="URL",
        dest="mcprack_url",
        help="mcprack base URL (overrides MCPRACK_URL in settings)",
    )
    parser.add_argument(
        "--token",
        metavar="TOKEN",
        dest="mcprack_token",
        help="API token (overrides MCPRACK_TOKEN in settings)",
    )
    parser.add_argument(
        "--token-file",
        metavar="PATH",
        dest="token_file",
        help="File containing only the token (overrides MCPRACK_TOKEN in settings)",
    )
    parser.add_argument(
        "--allow-insecure",
        action="store_true",
        help="Allow plain http:// to mcprack (overrides MCPRACK_ALLOW_INSECURE)",
    )
    parser.add_argument(
        "--remove-missing",
        action="store_true",
        help="Remove MCP servers from ~/.vibe/config.toml that are no longer in mcprack",
    )
    parser.add_argument(
        "--oauth",
        action="store_true",
        help="Use OAuth 2.1 for authentication (opens browser)",
    )
    parser.add_argument(
        "--scopes",
        type=str,
        default="config:read proxy:access",
        help="OAuth scopes (default: config:read proxy:access)",
    )

    subparsers = parser.add_subparsers(dest="command", required=False)
    subparsers.add_parser("sync", help="Sync MCP servers with mcprack")
    subparsers.add_parser("status", help="Show current status")
    subparsers.add_parser("configure", help="Create configuration file")
    subparsers.add_parser("oauth-login", help="Authenticate using OAuth 2.1")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    # Handle subcommands
    if args.command == "oauth-login":
        if not args.mcprack_url:
            print("Error: --url is required for oauth-login", file=sys.stderr)
            return 2
        get_token_interactive(args.mcprack_url, args.scopes)
        print("\nOAuth token saved. You can now run 'mcprack-sync-vibe sync'")
        return 0

    if args.command == "configure":
        query_url = True
        query_token = True
        
        if args.mcprack_url:
            base_url = args.mcprack_url
            query_url = False
        else:
            base_url = input("mcprack URL (e.g., https://mcprack.example.com): ").strip()
        
        # Check if OAuth is available
        oauth_avail = check_oauth_available(base_url)
        
        if query_token:
            print("\nAuthentication options:")
            print("1. Use API token (manual entry)")
            if oauth_avail:
                print("2. Use OAuth 2.1 (browser-based)")
                if args.oauth:
                    choice = "2"
                else:
                    choice = input("Choose (1 or 2): ").strip()
            else:
                print("OAuth not available on this server")
                choice = "1"
            
            if choice == "2" and oauth_avail:
                token = get_token_interactive(base_url, args.scopes)
            elif choice == "1":
                import getpass
                token = getpass.getpass("API token: ").strip()
            else:
                print("Invalid choice", file=sys.stderr)
                return 2
        else:
            token = args.mcprack_token
        
        from mcprack_client.config import save_settings
        path = save_settings(base_url, token, allow_insecure=args.allow_insecure)
        print(f"Configuration saved to {path}")
        return 0

    # Default command is sync
    if args.command is None and not any(v for k, v in vars(args).items() if k not in ['command', 'oauth', 'scopes']):
        args.command = "sync"

    # Check if we have URL
    base_url = args.mcprack_url
    if not base_url:
        # Try to get from settings
        user_path = Path(args.config) if args.config else None
        settings = load_settings(user_path=user_path)
        if hasattr(settings, 'url') and settings.url:
            base_url = settings.url
    
    if not base_url:
        print("Error: mcprack URL is required. Use --url or run 'configure' first.", file=sys.stderr)
        return 2

    # Get settings (possibly with OAuth)
    try:
        settings = get_settings_with_oauth(base_url, args)
    except Exception as e:
        print(f"Failed to get settings: {e}", file=sys.stderr)
        return 2

    if not settings.token:
        if args.command == "status":
            print("Error: API token is required for status", file=sys.stderr)
            print("Use --token, set MCPRACK_TOKEN, or run 'configure' first.", file=sys.stderr)
            return 2
        elif args.command == "sync":
            if args.oauth:
                # Try OAuth again
                try:
                    token = get_token_interactive(base_url, args.scopes)
                    settings = ClientSettings(
                        url=base_url,
                        token=token,
                        source="oauth",
                        allow_insecure=args.allow_insecure,
                    )
                except OAuthError as e:
                    print(f"OAuth failed: {e}", file=sys.stderr)
                    return 2
            else:
                print("Error: API token is required.", file=sys.stderr)
                print("Use --token, set MCPRACK_TOKEN, run 'configure', or use --oauth.", file=sys.stderr)
                return 2

    if args.command == "status":
        try:
            raw_config = fetch_client_config(
                settings.url,
                settings.token,
                VIBE_CLIENT,
                allow_insecure=settings.allow_insecure,
            )
        except McprackApiError as exc:
            print(f"error:      {exc}", file=sys.stderr)
            return 1 if exc.status == 404 else 2

        vibe_servers = _convert_to_vibe_servers(raw_config)
        print(f"mcprack:    {settings.url} (client={VIBE_CLIENT})")
        print(f"selected:   {len(vibe_servers)} servers from mcprack")

        current = _load_vibe_config()
        current_servers = current.get("mcp_servers", [])
        print(f"vibe:       {len(current_servers)} servers in {vibe_config_path()}")

        # Show names
        mcprack_names = {s.get("name") for s in vibe_servers if isinstance(s, dict) and isinstance(s.get("name"), str)}
        vibe_names = {s.get("name") for s in current_servers if isinstance(s, dict) and isinstance(s.get("name"), str)}

        in_both = mcprack_names & vibe_names
        only_mcprack = mcprack_names - vibe_names
        only_vibe = vibe_names - mcprack_names

        if only_mcprack:
            print(f"only in mcprack: {', '.join(sorted(only_mcprack))}")
        if only_vibe:
            print(f"only in vibe:  {', '.join(sorted(only_vibe))}")
        if in_both:
            print(f"in both:       {', '.join(sorted(in_both))}")
        return 0

    elif args.command == "sync":
        config, exit_code, changes = build_config_and_report(settings, args)
        for change in changes:
            print(change)
        if exit_code == 0:
            written = _write_vibe_config(config, dry_run=args.dry_run)
            if written == 0 and not args.dry_run:
                print("unchanged:  config.toml unchanged")
        return exit_code
    else:
        parser.print_help()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
