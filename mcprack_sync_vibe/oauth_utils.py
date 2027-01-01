"""OAuth 2.1 utilities for mcprack-sync-vibe.

Implements Authorization Code Grant with PKCE for CLI applications.
This allows users to authenticate via their browser and obtain OAuth tokens.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import sys
import time
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import urlencode, urlparse, parse_qs, urlsplit


# Default OAuth scopes for mcprack-sync-vibe
DEFAULT_SCOPES = "config:read proxy:access"

# Token storage file
TOKEN_FILE = Path.home() / ".config" / "mcprack" / "oauth-tokens.json"


class OAuthError(Exception):
    """Raised when OAuth flow fails."""
    pass


def _generate_pkce():
    """Generate PKCE code_verifier and code_challenge."""
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = hashlib.sha256(code_verifier.encode()).hexdigest()
    return code_verifier, code_challenge


def _get_client_id():
    """Generate or retrieve client ID for OAuth flow."""
    # For OAuth, we need a client_id. For mcprack, we can use a dynamic registration
    # or use a predefined client. For now, we'll generate a simple client_id.
    # In production, this should be registered with mcprack.
    return "mcprack-sync-vibe-cli"


def _get_redirect_uri():
    """Get the redirect URI for OAuth flow."""
    return "http://localhost:8124/oauth/callback"


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    """Simple HTTP handler for OAuth callback."""
    
    # Class variables to store the auth code and server
    auth_code = None
    error = None
    server = None
    
    def log_message(self, format, *args):
        """Suppress logging to avoid cluttering the console."""
        pass
    
    def do_GET(self):
        """Handle GET requests (callback from OAuth provider)."""
        query = parse_qs(urlsplit(self.path).query)
        
        if 'code' in query:
            OAuthCallbackHandler.auth_code = query['code'][0]
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(b"""
            <!DOCTYPE html>
            <html>
            <head><title>OAuth Success</title></head>
            <body>
                <h1>Authentication Successful</h1>
                <p>You can close this window and return to the terminal.</p>
                <script>window.close();</script>
            </body>
            </html>
            """)
        elif 'error' in query:
            OAuthCallbackHandler.error = query.get('error', ['unknown'])[0]
            error_desc = query.get('error_description', ['No description'])[0]
            self.send_response(400)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(f"""
            <!DOCTYPE html>
            <html>
            <head><title>OAuth Error</title></head>
            <body>
                <h1>Authentication Failed</h1>
                <p>Error: {error}</p>
                <p>Description: {error_desc}</p>
                <p>You can close this window and return to the terminal.</p>
            </body>
            </html>
            """.encode())
        else:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"Invalid callback")
    
    @classmethod
    def get_auth_code(cls, timeout=120):
        """Wait for and return the authorization code."""
        cls.auth_code = None
        cls.error = None
        
        # Start server
        server = HTTPServer(('127.0.0.1', 8124), cls)
        cls.server = server
        
        # Start server in a thread
        server_thread = Thread(target=server.serve_forever)
        server_thread.daemon = True
        server_thread.start()
        
        # Wait for auth code or timeout
        start_time = time.time()
        while time.time() - start_time < timeout:
            if cls.auth_code is not None:
                server.shutdown()
                return cls.auth_code
            if cls.error is not None:
                server.shutdown()
                raise OAuthError(f"OAuth error: {cls.error}")
            time.sleep(0.1)
        
        server.shutdown()
        raise OAuthError("OAuth flow timed out")


def discover_oauth_metadata(base_url: str) -> dict[str, Any]:
    """Discover OAuth 2.1 metadata from the provider."""
    import urllib.request
    import json
    
    # Try well-known endpoints
    urls = [
        f"{base_url.rstrip('/')}/.well-known/oauth-authorization-server",
        f"{base_url.rstrip('/')}/.well-known/openid-configuration",
    ]
    
    for url in urls:
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                return json.loads(response.read().decode())
        except Exception:
            continue
    
    # Fallback to common mcprack endpoints
    return {
        "issuer": base_url,
        "authorization_endpoint": f"{base_url.rstrip('/')}/oauth/authorize",
        "token_endpoint": f"{base_url.rstrip('/')}/oauth/token",
        "registration_endpoint": f"{base_url.rstrip('/')}/oauth/register",
        "scopes_supported": ["config:read", "proxy:access", "mcprack:read", "mcprack:manage"],
    }


def register_oauth_client(base_url: str, client_name: str = "mcprack-sync-vibe") -> dict[str, str]:
    """Dynamically register an OAuth client."""
    import urllib.request
    import json
    
    metadata = discover_oauth_metadata(base_url)
    registration_endpoint = metadata.get("registration_endpoint")
    
    if not registration_endpoint:
        # Fallback to mcprack default
        registration_endpoint = f"{base_url.rstrip('/')}/oauth/register"
    
    client_data = {
        "client_name": client_name,
        "redirect_uris": [_get_redirect_uri()],
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "scope": DEFAULT_SCOPES,
        "token_endpoint_auth_method": "none",  # Public client
    }
    
    try:
        req = urllib.request.Request(
            registration_endpoint,
            data=json.dumps(client_data).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode())
    except Exception as e:
        # If registration fails, use predefined client_id
        print(f"Warning: Client registration failed: {e}", file=sys.stderr)
        print("Using predefined client configuration.", file=sys.stderr)
        return {
            "client_id": _get_client_id(),
            "client_secret": "",
        }


def authorize_with_oauth(base_url: str, scopes: str = DEFAULT_SCOPES) -> dict[str, Any]:
    """Perform OAuth Authorization Code flow with PKCE."""
    metadata = discover_oauth_metadata(base_url)
    
    auth_endpoint = metadata.get("authorization_endpoint")
    token_endpoint = metadata.get("token_endpoint")
    
    # Generate PKCE values
    code_verifier, code_challenge = _generate_pkce()
    
    # Register client or use predefined
    client_info = register_oauth_client(base_url)
    client_id = client_info.get("client_id", _get_client_id())
    client_secret = client_info.get("client_secret", "")
    
    # Build authorization URL
    auth_params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": _get_redirect_uri(),
        "scope": scopes,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": secrets.token_urlsafe(16),
    }
    
    auth_url = f"{auth_endpoint}?{urlencode(auth_params)}"
    
    print(f"\nOpening browser for authentication...")
    print(f"If browser doesn't open, navigate to: {auth_url}")
    
    # Open browser
    try:
        webbrowser.open(auth_url)
    except webbrowser.Error:
        print(f"Could not open browser. Please navigate to: {auth_url}")
    
    # Wait for callback
    try:
        auth_code = OAuthCallbackHandler.get_auth_code(timeout=300)
    except OAuthError as e:
        raise OAuthError(f"OAuth authorization failed: {e}")
    
    # Exchange code for token
    token_params = {
        "grant_type": "authorization_code",
        "code": auth_code,
        "redirect_uri": _get_redirect_uri(),
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    
    if client_secret:
        token_params["client_secret"] = client_secret
    
    try:
        req = urllib.request.Request(
            token_endpoint,
            data=urlencode(token_params).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            token_data = json.loads(response.read().decode())
            
        # Verify token response
        if "access_token" not in token_data:
            raise OAuthError(f"Invalid token response: {token_data}")
        
        return {
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get("refresh_token"),
            "expires_in": token_data.get("expires_in"),
            "token_type": token_data.get("token_type", "Bearer"),
            "scope": token_data.get("scope"),
            "issued_at": time.time(),
            "client_id": client_id,
        }
    except Exception as e:
        raise OAuthError(f"Token exchange failed: {e}")


def refresh_token(base_url: str, refresh_token: str, client_id: str) -> dict[str, Any]:
    """Refresh an OAuth token."""
    metadata = discover_oauth_metadata(base_url)
    token_endpoint = metadata.get("token_endpoint")
    
    token_params = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    
    try:
        req = urllib.request.Request(
            token_endpoint,
            data=urlencode(token_params).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            token_data = json.loads(response.read().decode())
            
        if "access_token" not in token_data:
            raise OAuthError(f"Invalid refresh response: {token_data}")
        
        return {
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get("refresh_token", refresh_token),  # Use new or keep old
            "expires_in": token_data.get("expires_in"),
            "token_type": token_data.get("token_type", "Bearer"),
            "scope": token_data.get("scope"),
            "issued_at": time.time(),
        }
    except Exception as e:
        raise OAuthError(f"Token refresh failed: {e}")


def save_tokens(tokens: dict[str, Any], base_url: str) -> None:
    """Save OAuth tokens to a file."""
    # Encrypt sensitive data (simple hash for now)
    stored_tokens = {
        "base_url": base_url,
        "access_token_hash": hashlib.sha256(tokens["access_token"].encode()).hexdigest(),
        "refresh_token": tokens.get("refresh_token"),
        "expires_in": tokens.get("expires_in"),
        "token_type": tokens.get("token_type"),
        "scope": tokens.get("scope"),
        "issued_at": tokens.get("issued_at"),
        "client_id": tokens.get("client_id"),
    }
    
    # Create directory if it doesn't exist
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    
    # Write with restrictive permissions
    old_umask = os.umask(0o077)
    try:
        with open(TOKEN_FILE, 'w', encoding='utf-8') as f:
            json.dump(stored_tokens, f, indent=2)
    finally:
        os.umask(old_umask)


def load_tokens(base_url: str) -> dict[str, Any] | None:
    """Load OAuth tokens from a file."""
    if not TOKEN_FILE.exists():
        return None
    
    try:
        with open(TOKEN_FILE, 'r', encoding='utf-8-sig') as f:
            stored_tokens = json.load(f)
        
        if stored_tokens.get("base_url") != base_url:
            return None
        
        return stored_tokens
    except Exception:
        return None


def is_token_valid(stored_tokens: dict[str, Any]) -> bool:
    """Check if the token is still valid."""
    issued_at = stored_tokens.get("issued_at", 0)
    expires_in = stored_tokens.get("expires_in", 0)
    
    if expires_in == 0:
        return True  # Never expires
    
    return time.time() - issued_at < expires_in - 60  # 60 seconds buffer
