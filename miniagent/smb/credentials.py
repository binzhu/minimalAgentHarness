"""SMB credentials stored in a secrets folder, read only by server code.

One file per server (or per set of shares) lives in that user's own folder at
`users/<user>/secrets/smb/<name>.json`:

    {
      "server": "192.168.1.10",
      "share": "documents",        // optional default share
      "shares": ["documents", "photos", "backup"],  // optional allowed shares
      "username": "alice",
      "password": "...",          // or "password_env": "NAS_PASSWORD"
      "domain": "WORKGROUP",      // optional
      "port": 445                 // optional
    }

At least one of `share` or `shares` is required. When `shares` is given, the
model may pick any share in that list. `share` is the default used when the
model does not name a share. The folder is per user and lives beside that
user's documents. Credential files are never read by the model.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

SECRETS_DIRNAME = "secrets"
SMB_SUBDIR = "smb"

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_KEYS = frozenset({
    "server", "share", "shares", "username", "password", "password_env",
    "domain", "port",
})


class CredentialError(RuntimeError):
    """A credential name or file is missing, unsafe or malformed."""


@dataclass(frozen=True)
class SmbCredential:
    """One resolved credential. `password` is never shown to the model."""

    server: str
    share: str
    username: str
    password: str
    domain: str | None = None
    port: int = 445
    shares: tuple[str, ...] = ()

    @property
    def login(self) -> str:
        """Username as smbprotocol expects it (with domain when given)."""
        if self.domain and "\\" not in self.username and "@" not in self.username:
            return f"{self.domain}\\{self.username}"
        return self.username

    def share_names(self) -> tuple[str, ...]:
        """Shares this credential may reach. Empty when none is configured."""
        if self.shares:
            return self.shares
        return (self.share,) if self.share else ()

    def with_share(self, share: str) -> "SmbCredential":
        """Same credential pointed at one share of the allowed list."""
        return replace(self, share=share, shares=self.share_names())

    def summary(self) -> str:
        return f"{self.server}/{self.share}" if self.share else self.server


def _smb_dir(root: Path) -> Path:
    return (root / SMB_SUBDIR).resolve()


def _safe_name(name: str) -> str:
    text = str(name or "").strip()
    if not _NAME_RE.fullmatch(text):
        raise CredentialError(
            f"invalid credential name {name!r}; use letters, digits, '.', '_' or '-'")
    return text


def credential_path(root: Path, name: str) -> Path:
    """Path of one credential file, checked to stay inside `<root>/smb`."""
    folder = _smb_dir(root)
    target = (folder / f"{_safe_name(name)}.json").resolve()
    if target.parent != folder:
        raise CredentialError(f"credential name {name!r} points outside {folder}")
    return target


def list_credentials(root: Path) -> list[str]:
    """Names of the credential files present. Only names, never contents."""
    folder = _smb_dir(root)
    try:
        entries = list(folder.iterdir())
    except OSError:
        return []
    names = []
    for entry in entries:
        if entry.suffix != ".json" or not entry.is_file():
            continue
        if _NAME_RE.fullmatch(entry.stem):
            names.append(entry.stem)
    return sorted(names)


def load_credential(root: Path, name: str) -> SmbCredential:
    """Read one credential file and resolve its password."""
    target = credential_path(root, name)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CredentialError(
            f"no SMB credential named {name!r}; known: "
            f"{', '.join(list_credentials(root)) or 'none'}") from None
    except OSError as exc:
        raise CredentialError(f"could not read credential {name!r}: {exc}") from None
    except json.JSONDecodeError as exc:
        raise CredentialError(
            f"credential {name!r} is not valid JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise CredentialError(f"credential {name!r} must be a JSON object")
    unknown = sorted(set(raw) - _KEYS)
    if unknown:
        raise CredentialError(
            f"credential {name!r} has unknown field(s): {', '.join(unknown)}")

    server = _required_str(raw, "server", name)
    share = _optional_share(raw.get("share"), name, "share") or ""
    shares = _share_list(raw.get("shares"), name)
    if not share and not shares:
        raise CredentialError(
            f"credential {name!r} needs 'share' or 'shares'")
    if share and shares and share not in shares:
        raise CredentialError(
            f"credential {name!r}: default share {share!r} is not in 'shares'")
    username = _required_str(raw, "username", name)

    password = raw.get("password")
    password_env = raw.get("password_env")
    if password is not None and not isinstance(password, str):
        raise CredentialError(f"credential {name!r}: password must be a string")
    if password is None:
        if not isinstance(password_env, str) or not password_env.strip():
            raise CredentialError(
                f"credential {name!r} needs 'password' or 'password_env'")
        env_name = password_env.strip()
        password = os.environ.get(env_name)
        if password is None:
            raise CredentialError(
                f"credential {name!r}: environment variable {env_name!r} is not set")

    domain = raw.get("domain")
    if domain is not None and (not isinstance(domain, str) or not domain.strip()):
        raise CredentialError(f"credential {name!r}: domain must be a non-empty string")
    port = raw.get("port", 445)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise CredentialError(f"credential {name!r}: port must be 1 to 65535")

    return SmbCredential(
        server=server,
        share=share,
        username=username,
        password=password,
        domain=domain.strip() if isinstance(domain, str) else None,
        port=port,
        shares=shares,
    )


def _required_str(raw: dict, key: str, name: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CredentialError(f"credential {name!r} needs a non-empty {key!r}")
    return value.strip()


def _optional_share(value: object, name: str, key: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CredentialError(
            f"credential {name!r}: {key!r} must be a non-empty string")
    text = value.strip()
    if "/" in text or "\\" in text or text in (".", ".."):
        raise CredentialError(
            f"credential {name!r}: {key!r} must be one share name, not a path")
    return text


def _share_list(value: object, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise CredentialError(
            f"credential {name!r}: 'shares' must be a list of share names")
    names: list[str] = []
    for item in value:
        text = _optional_share(item, name, "shares")
        if text and text not in names:
            names.append(text)
    return tuple(names)


def check_workspace_relative(path: Path, workspace: Path) -> str | None:
    """The workspace-relative form of a secret path, when it is inside."""
    try:
        rel = path.relative_to(workspace.resolve())
    except ValueError:
        return None
    text = rel.as_posix()
    return None if text in ("", ".") else text


__all__ = [
    "CredentialError",
    "SECRETS_DIRNAME",
    "SMB_SUBDIR",
    "SmbCredential",
    "check_workspace_relative",
    "credential_path",
    "list_credentials",
    "load_credential",
]
