"""mcprack-sync-vibe: Mistral Vibe's MCP servers from mcprack.

This tool synchronizes MCP server configurations from a mcprack catalog
to Mistral Vibe's config.toml file. Supports both API tokens and OAuth 2.1.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import tomli
import tomli_w

from mcprack_client.api import McprackApiError, fetch_groups
from mcprack_client.cli import fetch_group_entries, managed_skills, run_skills_sync, skills_without_servers
from mcprack_client.config import (
    ClientSettings,
    default_user_config_path,
    load_settings,
)
from mcprack_client.groups import NoSelection, choose_groups, interactive, load_selection, save_selection
from mcprack_client.paths import managed_state_path
from mcprack_client.timer import offer_timer
from mcprack_client.validate import UnsafeConfigError, validate_remote_config
from mcprack_client.write import (
    ConcurrentModification,
    atomic_write_json,
    atomic_write_text,
    file_signature,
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
# Relay routes that carry no credential of their own (OAuth / Bearer mode).
_TOKENLESS = re.compile(r"/proxy/mcp/(aggregate(/p/\d+)?|\d+)/?$")

# Key names that the user configured in Vibe itself
# (tool permissions, disabled tools) - never overridden by a sync.
KEEP_LOCAL = frozenset({"disabled_tools", "permission", "disabled", "startup_timeout_sec", "tool_timeout_sec"})

# Allowed transport types


def vibe_home() -> Path:
    """$VIBE_HOME or ~/.vibe, as Vibe resolves it."""
    home = os.environ.get("VIBE_HOME", "").strip()
    return Path(home).expanduser() if home else Path.home() / ".vibe"


def vibe_config_path() -> Path:
    """Return the canonical Mistral Vibe config path."""
    return vibe_home() / "config.toml"


def vibe_skills_dir() -> Path:
    """Vibe's user skills."""
    return vibe_home() / "skills"


def _skills_settings(settings: ClientSettings, args: argparse.Namespace) -> ClientSettings:
    """The settings for the skills: the script opt-in comes from the settings file
    (or environment), which get_settings_with_oauth does not carry over."""
    stored = load_settings(user_path=Path(args.config) if args.config else None)
    return dataclasses.replace(settings, allow_skill_scripts=stored.allow_skill_scripts)


def _server_entry(name: str, server: dict[str, Any]) -> dict[str, Any]:
    """Turn one (already validated) server of the answer into a Vibe entry."""
    entry: dict[str, Any] = {"name": name}
    # Vibe knows no "sse" and would refuse the whole config over it.
    entry["transport"] = "streamable-http" if server.get("type") == "streamable-http" else "http"
    entry["url"] = server["url"]
    if server.get("headers"):
        entry["auth"] = {"type": "static", "headers": server["headers"]}
    return entry


def _convert_to_vibe_servers(raw_config: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert mcprack config to Vibe server entries."""
    servers = raw_config.get("mcpServers", {})
    return [_server_entry(name, servers[name]) for name in sorted(servers.keys())]


def _load_vibe_config() -> dict[str, Any]:
    """Load the current Vibe config, or an empty dict when the file is missing."""
    path = vibe_config_path()
    if not path.exists():
        return {}
    return tomli.loads(path.read_text(encoding="utf-8-sig"))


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


def _merge(
    existing: list[Any], new_servers: list[dict[str, Any]], managed: set[str], remove_missing: bool
) -> list[Any]:
    """Upsert mcprack's servers. The user's own servers stay; of an entry that
    mcprack managed (or that has the same address) the local settings stay."""
    new_by_name = {s["name"]: s for s in new_servers}
    merged: list[Any] = []
    for old in existing:
        name = old.get("name") if isinstance(old, dict) else None
        if name not in new_by_name:
            if not (remove_missing and name in managed):
                merged.append(old)
            continue
        new = dict(new_by_name.pop(name))
        same_address = old.get("url") == new["url"]
        if name in managed or same_address:
            new.update({key: old[key] for key in KEEP_LOCAL if key in old})
        # A login set up by hand, when the server sends no credentials (OAuth).
        if same_address and "auth" in old and "auth" not in new:
            new["auth"] = old["auth"]
        merged.append(new)
    return merged + list(new_by_name.values())


def _add_token(servers: list[dict[str, Any]], settings: ClientSettings) -> None:
    """A relay URL without a credential of its own (OAuth instance) gets the
    API token. The URL has been validated to be mcprack's own."""
    for server in servers:
        if "auth" not in server and _TOKENLESS.search(urlsplit(server["url"]).path):
            server["auth"] = {"type": "static", "headers": {"Authorization": f"Bearer {settings.token}"}}


def _write_vibe_config(config: dict[str, Any], dry_run: bool = False) -> int:
    """Write ~/.vibe/config.toml atomically, keeping a .bak. 1 when written."""
    path = vibe_config_path()
    signature = file_signature(path)
    text = tomli_w.dumps(config)
    if path.is_file() and tomli.loads(path.read_text(encoding="utf-8-sig")) == config:
        return 0
    if dry_run:
        print(f"dry-run:   would write {path}")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, text, backup=True, expect_signature=signature)
    path.chmod(0o600)  # may hold the API token
    print(f"wrote:     {path}")
    return 1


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
            with token_path.open(encoding="utf-8-sig") as fp:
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
        available = fetch_groups(settings.url, settings.token, allow_insecure=settings.allow_insecure)
        chosen = choose_groups(available, tool=VIBE_CLIENT, url=settings.url, requested=getattr(args, "group", None))
        raw_config = fetch_group_entries(settings, VIBE_CLIENT, "mcpServers", chosen)
        args.group_ids = [group["id"] for group in chosen]
    except NoSelection as exc:
        return {}, 2, [str(exc)]
    except McprackApiError as exc:
        args.fetch_error = exc
        return {}, 2, [f"fetch failed: {exc}"]

    if not isinstance(raw_config.get("mcpServers"), dict):
        return {}, 2, ["the answer has no mcpServers - nothing was written"]
    try:
        validate_remote_config(
            raw_config,
            servers_key="mcpServers",
            base_url=settings.url,
            trusted_origins=settings.trusted_origins,
            allow_insecure=settings.allow_insecure,
        )
    except UnsafeConfigError as exc:
        return {}, 3, ["refusing the answer - nothing was written:", *(f"  - {p}" for p in exc.problems)]

    vibe_servers = _convert_to_vibe_servers(raw_config)

    try:
        current = _load_vibe_config()
    except (OSError, ValueError) as exc:
        return {}, 1, [f"cannot read {vibe_config_path()}: {exc}"]
    current_servers = current.get("mcp_servers", [])
    managed = set(_load_managed())
    # Only the confirmed groups stay: what earlier syncs added otherwise goes.
    merged = _merge(current_servers, vibe_servers, managed, True)
    # After the merge: a login the user set up wins over the token.
    if not getattr(args, "oauth", False):
        _add_token(
            [s for s in merged if isinstance(s, dict) and s.get("name") in {v["name"] for v in vibe_servers}], settings
        )
    new_config = {**current, "mcp_servers": merged}

    before = {s.get("name"): s for s in current_servers if isinstance(s, dict)}
    after = {s.get("name"): s for s in merged if isinstance(s, dict)}
    changes = [f"mcp:       added server '{n}'" for n in sorted(set(after) - set(before))]
    changes += [f"mcp:       removed server '{n}'" for n in sorted(set(before) - set(after))]
    changes += [f"mcp:       updated server '{n}'" for n in sorted(set(before) & set(after)) if before[n] != after[n]]

    # Remembered for --remove-missing: what mcprack sends, plus what it sent
    # before and is still in the file.
    names = {v["name"] for v in vibe_servers}
    args.managed_names = sorted(names | (managed & set(after)))
    return new_config, 0, changes or ["mcp:       configuration already up to date"]


def _load_managed() -> list[str]:
    try:
        data = json.loads(managed_state_path(VIBE_CLIENT).read_text(encoding="utf-8"))
        return [str(n) for n in data["managed"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _save_managed(names: list[str]) -> None:
    atomic_write_json(managed_state_path(VIBE_CLIENT), {"managed": names}, backup=False)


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
    parser.add_argument("--remove-missing", action="store_true", help=argparse.SUPPRESS)  # always on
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
    sync_parser = subparsers.add_parser("sync", help="Sync MCP servers with mcprack")
    # Accepted after the subcommand too, as in the other sync tools.
    sync_parser.add_argument(
        "--group",
        action="append",
        default=None,
        help="mcprack server group (id or name) to register, repeatable; without it you are asked",
    )
    sync_parser.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)
    sync_parser.add_argument("--remove-missing", action="store_true", default=argparse.SUPPRESS)
    sync_parser.add_argument("--no-skills", action="store_true", help="Do not sync Agent Skills")
    sync_parser.add_argument("--skills-dir", type=Path, default=None, help="Override Vibe's skills directory")
    subparsers.add_parser("status", help="Show current status")
    configure_parser = subparsers.add_parser("configure", help="Create configuration file")
    configure_parser.add_argument(
        "--allow-skill-scripts",
        action="store_true",
        help="Also sync the scripts of Agent Skills: programs from mcprack your agent may run on this machine",
    )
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
        path = save_settings(
            base_url,
            token,
            allow_insecure=args.allow_insecure,
            allow_skill_scripts=args.allow_skill_scripts,
        )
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
            available = fetch_groups(settings.url, settings.token, allow_insecure=settings.allow_insecure)
        except McprackApiError as exc:
            print(f"error:      {exc}", file=sys.stderr)
            return 1 if exc.status == 404 else 2

        confirmed = load_selection(VIBE_CLIENT, settings.url) or []
        names = [group["name"] for group in available if group["id"] in confirmed]
        print(f"mcprack:    {settings.url} (client={VIBE_CLIENT})")
        print(f"groups:     {', '.join(names) if names else '(none confirmed)'}")
        print(f"config:     {vibe_config_path()}")
        print(f"managed:    {', '.join(_load_managed()) or '(none yet)'}")
        allowed = _skills_settings(settings, args).allow_skill_scripts
        names = managed_skills(VIBE_CLIENT, vibe_skills_dir())
        print(f"skills dir: {vibe_skills_dir()}")
        print(f"skill scripts: {'allowed' if allowed else 'not synced'}")
        print(f"skills:     {', '.join(names) if names else '(none yet)'}")
        return 0

    elif args.command == "sync":
        args.fetch_error = None
        config, exit_code, changes = build_config_and_report(settings, args)
        target = (args.skills_dir or vibe_skills_dir()).expanduser()
        if args.fetch_error is not None and not args.no_skills:
            status = skills_without_servers(
                args.fetch_error, VIBE_CLIENT, target, _skills_settings(settings, args), dry_run=args.dry_run
            )
            if status is not None:
                return status
        for change in changes:
            print(change)
        if exit_code == 0:
            try:
                written = _write_vibe_config(config, dry_run=args.dry_run)
                if not args.dry_run:
                    _save_managed(args.managed_names)
                    save_selection(VIBE_CLIENT, settings.url, args.group_ids)
            except (OSError, ValueError, ConcurrentModification) as exc:
                print(f"cannot write {vibe_config_path()}: {exc}", file=sys.stderr)
                return 1
            if written == 0 and not args.dry_run:
                print("unchanged:  config.toml unchanged")
            status = 0
            if not args.no_skills:
                status = run_skills_sync(VIBE_CLIENT, target, _skills_settings(settings, args), dry_run=args.dry_run)
            if not args.dry_run and interactive():
                offer_timer("mcprack-sync-vibe")
            return status
        return exit_code
    else:
        parser.print_help()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
