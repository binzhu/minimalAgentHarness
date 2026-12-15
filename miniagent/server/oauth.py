"""Google sign-in: the authorization-code flow, with nothing to install.

The browser is sent to Google; Google sends it back to `/login/google` with a
one-time `code`; the server trades that code for tokens over its own TLS
connection. The exchange is where the client secret is used, which is why this
is a *server* flow: a browser-side one (Google Identity Services) hands the
page a credential, and then anyone who reads the page's storage has it.

Two values ride in a cookie for the round trip:

* `state` is compared against the one this server issued, so a code some other
  browser obtained cannot be dropped into this one,
* the `code_verifier` is PKCE. TLS is usually terminated by a proxy in front,
  and the hop from there to this process is plain HTTP on a LAN; a `code` on
  that wire would be readable, but with PKCE it cannot be redeemed without the
  verifier, which never leaves the browser.

The client id and secret come from the `google` block in
`config/server.json`. They *are* a credential: the file is gitignored, and the
values are read once at startup and never served. An OAuth client file can
still be named with `MINIAGENT_GOOGLE_CLIENT` or passed as a path. With neither
the server simply has no Google door and keeps the demo picker.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ..config import ConfigError

AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
# The OpenID Connect profile endpoint, rather than reading the `id_token` JWT
# ourselves: Google answers it over the same TLS connection, so there is no
# signature to check by hand and no chance of getting that check subtly wrong.
USERINFO_URI = "https://openidconnect.googleapis.com/v1/userinfo"
SCOPES = "openid email profile"

# Where the state/verifier cookie lives, and how long a sign-in may take. The
# path is narrow so the cookie is not sent to every page.
STATE_COOKIE = "miniagent_oauth"
STATE_PATH = "/login/google"
STATE_TTL = 600

TIMEOUT = 15.0


class OAuthError(RuntimeError):
    """Google refused the exchange, or could not be reached."""


@dataclass(frozen=True)
class Client:
    """One configured OAuth client: who we are, and where Google sends them back."""

    client_id: str
    client_secret: str
    redirect_uri: str
    auth_uri: str = AUTH_URI
    token_uri: str = TOKEN_URI

    @property
    def host(self) -> str:
        """The `Host` the registered redirect URI names.

        Google matches the URI exactly, so a page served under another name
        cannot complete the flow — the browser would be sent to *this* host.
        The server refuses early instead of bouncing the user to localhost.
        """
        return (urllib.parse.urlsplit(self.redirect_uri).netloc or "").lower()

    @property
    def origin(self) -> str:
        """`scheme://host[:port]`, for messages that tell the user where to go."""
        parts = urllib.parse.urlsplit(self.redirect_uri)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def secure(self) -> bool:
        """True when the browser reaches this server over HTTPS.

        The process itself never terminates TLS; the registered redirect URI
        is the one statement of how the browser sees it, so it decides whether
        cookies carry `Secure`.
        """
        return urllib.parse.urlsplit(self.redirect_uri).scheme == "https"


def load(path: str | Path | None = None,
         redirect: str | None = None,
         client_id: str | None = None,
         client_secret: str | None = None) -> Client | None:
    """Build the Google client from values or a console JSON file.

    An explicit file path or `MINIAGENT_GOOGLE_CLIENT` wins and reads the
    console's JSON file. Otherwise `client_id` and `client_secret` from
    `config/server.json` are used with `redirect`. With none of these the
    server has no Google sign-in.

    `MINIAGENT_GOOGLE_REDIRECT` picks the redirect explicitly, then the
    configured `redirect`; a file may also list several URIs, in which case an
    `https` one wins. The console, not the config, is what Google checks.
    """
    named_path = path or os.environ.get("MINIAGENT_GOOGLE_CLIENT")
    if named_path:
        return _load_file(Path(named_path), redirect)
    if client_id or client_secret:
        if not client_id or not client_secret:
            raise ConfigError(
                "google.client_id and google.client_secret must be set together"
            )
        return _client(client_id, client_secret, redirect, None, None,
                       redirect, "config/server.json")
    return None


def _load_file(target: Path, redirect: str | None) -> Client:
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"could not read {target}: {exc}") from exc
    except ValueError as exc:
        raise ConfigError(f"{target} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{target} is not an OAuth client file")
    # A "web" client is what a server redirect needs; "installed" is accepted
    # because the same shape carries the two fields we use.
    section = data.get("web") or data.get("installed") or {}
    client_id = str(section.get("client_id") or "").strip()
    client_secret = str(section.get("client_secret") or "").strip()
    redirects = [str(uri).strip() for uri in section.get("redirect_uris") or []
                 if str(uri).strip()]
    if not client_id or not client_secret:
        raise ConfigError(f"{target} has no client_id/client_secret")
    if not redirects:
        raise ConfigError(f"{target} names no redirect_uri")
    return _client(
        client_id, client_secret, redirects,
        str(section.get("auth_uri") or AUTH_URI),
        str(section.get("token_uri") or TOKEN_URI),
        redirect, target,
    )


def _client(client_id: str, client_secret: str,
            redirects: str | list[str] | None,
            auth_uri: str | None, token_uri: str | None,
            default_redirect: str | None, source: Path | str) -> Client:
    if isinstance(redirects, str) or redirects is None:
        listed = [redirects] if redirects else []
    else:
        listed = list(redirects)
    if (not listed and not default_redirect
            and not os.environ.get("MINIAGENT_GOOGLE_REDIRECT")):
        raise ConfigError(f"{source} names no redirect_uri")
    return Client(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=_pick_redirect(listed, source, default_redirect),
        auth_uri=auth_uri or AUTH_URI,
        token_uri=token_uri or TOKEN_URI,
    )


def _pick_redirect(redirects: list[str], source: Path | str,
                   default: str | None = None) -> str:
    """Which of the file's URIs the browser is sent back to.

    Both are valid graphs, and picking wrongly is silent until Google answers
    `redirect_uri_mismatch` or the browser lands on a host it cannot reach, so
    the choice is made in one place and printed at startup.
    """
    wanted = (os.environ.get("MINIAGENT_GOOGLE_REDIRECT", "").strip()
              or (default or "").strip())
    if wanted:
        parts = urllib.parse.urlsplit(wanted)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ConfigError(
                f"MINIAGENT_GOOGLE_REDIRECT is not an absolute http(s) URL: {wanted!r}"
            )
        return wanted
    for uri in redirects:
        if urllib.parse.urlsplit(uri).scheme == "https":
            return uri
    if len(redirects) > 1:
        # Say which one won rather than leaving the operator to guess.
        name = source.name if isinstance(source, Path) else source
        print(f"note: {name} lists several http redirect URIs; using "
              f"{redirects[0]}", file=sys.stderr)
    return redirects[0]


def new_state() -> str:
    """The random value that ties one callback to one browser."""
    return secrets.token_urlsafe(24)


def new_verifier() -> str:
    """A PKCE verifier: 86 URL-safe characters, inside the 43–128 the spec allows."""
    return secrets.token_urlsafe(64)


def challenge(verifier: str) -> str:
    """The S256 challenge sent to Google: the verifier's hash, unpadded base64url."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def authorize_url(client: Client, state: str, verifier: str) -> str:
    """Where to send the browser. `prompt=select_account` so a shared machine can
    switch Google accounts without first guessing how to get to the chooser."""
    query = urllib.parse.urlencode({
        "client_id": client.client_id,
        "redirect_uri": client.redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge(verifier),
        "code_challenge_method": "S256",
        "access_type": "online",
        "prompt": "select_account",
    })
    return f"{client.auth_uri}?{query}"


def exchange(client: Client, code: str, verifier: str) -> dict:
    """Trade the one-time code for tokens. This is the only place the secret is used."""
    return _read(_form_request(client.token_uri, {
        "client_id": client.client_id,
        "client_secret": client.client_secret,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": client.redirect_uri,
    }))


def userinfo(access_token: str) -> dict:
    """The signed-in account's profile: `sub`, name, email, picture."""
    if not access_token:
        raise OAuthError("no access token to ask Google with")
    return _read(urllib.request.Request(
        USERINFO_URI,
        headers={"Authorization": f"Bearer {access_token}",
                 "Accept": "application/json"},
    ))


def identity(profile: dict) -> dict:
    """Turn that profile into the fields `UserStore.upsert` wants, minus `id`.

    No id is invented here on purpose. A Google sign-in is a way into an
    account this server already has, not a way to make one: the callback looks
    the person up by `subject`, then by verified email, and refuses the sign-in
    when neither finds a row. That is why `subject` is here — it is the key a
    returning visit uses, and it is stable across a name or email change.
    """
    subject = str(profile.get("sub") or "").strip()
    if not subject:
        raise OAuthError("Google returned no subject id")
    email = str(profile.get("email") or "").strip()
    name = str(profile.get("name") or "").strip() or email or "Google user"
    return {"name": name, "email": email, "provider": "google",
            "subject": subject}


def _form_request(url: str, fields: dict[str, str]) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        data=urllib.parse.urlencode(fields).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"},
    )


def _read(request: urllib.request.Request) -> dict:
    """One HTTPS call to Google, with its errors turned into one exception type."""
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise OAuthError(f"Google answered {exc.code}: {_detail(exc)}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise OAuthError(f"could not reach Google: {exc}") from exc
    except ValueError as exc:
        raise OAuthError(f"Google sent something that is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise OAuthError("Google sent JSON that is not an object")
    return payload


def _detail(exc: urllib.error.HTTPError) -> str:
    """The `error_description` in an error body, so the page can say why."""
    try:
        raw = exc.read().decode("utf-8", "replace")
    except OSError:
        return "no details"
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw.strip()[:200] or "no details"
    if isinstance(payload, dict):
        for key in ("error_description", "error", "message"):
            value = payload.get(key)
            if value:
                return str(value)[:200]
    return raw.strip()[:200] or "no details"
