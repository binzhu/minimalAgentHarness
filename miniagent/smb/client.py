"""SMB share client: one connection per call, using smbprotocol.

The credential is read fresh on each call by `tools.py`, so a rotated
password or a changed server takes effect without a restart. The `smbclient`
module is imported lazily: a missing `smbprotocol` install gives a clear tool
error instead of a startup crash.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from .credentials import SmbCredential


class SmbClientError(RuntimeError):
    """An SMB operation failed; the message is safe to show the model."""


def split_share_path(path: str | None) -> tuple[str, ...]:
    """Share-relative path -> parts, refusing `..` and absolute paths."""
    text = str(path or "").replace("\\", "/").strip()
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise SmbClientError("path must not contain '..'")
        parts.append(part)
    return tuple(parts)


class SmbClient:
    """List, read and write files on one share."""

    def __init__(self, credential: SmbCredential, timeout: float = 30.0,
                 module: Any | None = None):
        self.credential = credential
        self.timeout = float(timeout)
        self._module = module

    def _smb(self) -> Any:
        if self._module is None:
            try:
                import smbclient  # type: ignore[import-not-found]
            except ImportError:
                raise SmbClientError(
                    "the smbprotocol package is not installed "
                    "(python3 -m pip install smbprotocol)") from None
            self._module = smbclient
        return self._module

    def unc(self, path: str | None = None) -> str:
        parts = split_share_path(path)
        base = f"\\\\{self.credential.server}\\{self.credential.share}"
        return base + ("\\" + "\\".join(parts) if parts else "")

    @contextmanager
    def _session(self) -> Iterator[Any]:
        smb = self._smb()
        cred = self.credential
        try:
            smb.register_session(
                cred.server,
                username=cred.login,
                password=cred.password,
                port=cred.port,
                connection_timeout=self.timeout,
            )
        except Exception as exc:  # noqa: BLE001 - keep credential out of errors
            raise SmbClientError(
                f"could not connect to {cred.summary()}: {_reason(exc)}") from None
        try:
            yield smb
        finally:
            try:
                smb.delete_session(cred.server)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass

    def list_dir(self, path: str | None = None) -> list[dict[str, Any]]:
        """Entries in a folder: name, is_dir, size. Sorted folders first."""
        target = self.unc(path)
        try:
            with self._session() as smb:
                entries: list[dict[str, Any]] = []
                for entry in smb.scandir(target):
                    is_dir = bool(entry.is_dir())
                    size = 0
                    if not is_dir:
                        try:
                            size = int(entry.stat().st_size)
                        except Exception:  # noqa: BLE001 - size is optional
                            size = 0
                    entries.append({
                        "name": entry.name, "is_dir": is_dir, "size": size,
                    })
        except SmbClientError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SmbClientError(
                f"could not list {self.credential.summary()}: {_reason(exc)}"
            ) from None
        entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
        return entries

    def read_file(self, path: str, max_bytes: int) -> bytes:
        """Read a file's bytes, refusing one larger than `max_bytes`."""
        target = self.unc(path)
        try:
            with self._session() as smb:
                size = int(smb.stat(target).st_size)
                if size > max_bytes:
                    raise SmbClientError(
                        f"file is {human_size(size)}, over the "
                        f"tools.smb.max_file_mb limit")
                with smb.open_file(target, mode="rb") as handle:
                    data = handle.read(max_bytes + 1)
        except SmbClientError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SmbClientError(
                f"could not read {self.credential.summary()}: {_reason(exc)}"
            ) from None
        if len(data) > max_bytes:
            raise SmbClientError(
                f"file is over the tools.smb.max_file_mb limit")
        return bytes(data)

    def write_file(self, path: str, data: bytes) -> None:
        """Write bytes to a file, creating its parent folders on the share."""
        parts = split_share_path(path)
        if not parts:
            raise SmbClientError("path must name a file on the share")
        target = self.unc(path)
        parent = self.unc("/".join(parts[:-1])) if len(parts) > 1 else None
        try:
            with self._session() as smb:
                if parent:
                    smb.makedirs(parent, exist_ok=True)
                with smb.open_file(target, mode="wb") as handle:
                    handle.write(data)
        except SmbClientError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SmbClientError(
                f"could not write {self.credential.summary()}: {_reason(exc)}"
            ) from None

    def read_prefix(self, path: str, max_bytes: int) -> bytes:
        """Read the first `max_bytes` of a file (or the whole file if smaller)."""
        target = self.unc(path)
        try:
            with self._session() as smb:
                with smb.open_file(target, mode="rb") as handle:
                    return bytes(handle.read(max_bytes))
        except SmbClientError:
            raise
        except FileNotFoundError:
            raise SmbClientError(f"file does not exist: {path}") from None
        except Exception as exc:  # noqa: BLE001
            raise SmbClientError(
                f"could not read {self.credential.summary()}: {_reason(exc)}"
            ) from None

    def read_suffix(self, path: str, max_bytes: int) -> bytes:
        """Read the last `max_bytes` of a file (or the whole file if smaller)."""
        target = self.unc(path)
        try:
            with self._session() as smb:
                size = int(smb.stat(target).st_size)
                with smb.open_file(target, mode="rb") as handle:
                    start = max(0, size - max_bytes)
                    handle.seek(start)
                    return bytes(handle.read(max_bytes))
        except SmbClientError:
            raise
        except FileNotFoundError:
            raise SmbClientError(f"file does not exist: {path}") from None
        except Exception as exc:  # noqa: BLE001
            raise SmbClientError(
                f"could not read {self.credential.summary()}: {_reason(exc)}"
            ) from None

    def move_file(self, source: str, destination: str) -> None:
        """Rename or move a file, creating the destination folder.

        Refuses to overwrite a file that already exists at `destination`.
        """
        src_parts = split_share_path(source)
        dst_parts = split_share_path(destination)
        if not src_parts:
            raise SmbClientError("path must name a source file on the share")
        if not dst_parts:
            raise SmbClientError("dest must name a destination file on the share")
        if src_parts == dst_parts:
            raise SmbClientError("source and destination are the same path")
        src = self.unc(source)
        dst = self.unc(destination)
        parent = self.unc("/".join(dst_parts[:-1])) if len(dst_parts) > 1 else None
        try:
            with self._session() as smb:
                if smb.path.exists(dst):
                    raise SmbClientError(
                        f"destination already exists: {destination}")
                if parent:
                    smb.makedirs(parent, exist_ok=True)
                smb.rename(src, dst)
        except SmbClientError:
            raise
        except FileNotFoundError:
            raise SmbClientError(f"file does not exist: {source}") from None
        except Exception as exc:  # noqa: BLE001
            raise SmbClientError(
                f"could not move on {self.credential.summary()}: {_reason(exc)}"
            ) from None

    def make_dir(self, path: str) -> None:
        """Create a folder on the share, including missing parent folders."""
        parts = split_share_path(path)
        if not parts:
            raise SmbClientError("path must name a folder on the share")
        target = self.unc(path)
        try:
            with self._session() as smb:
                smb.makedirs(target, exist_ok=True)
        except SmbClientError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SmbClientError(
                f"could not create folder on {self.credential.summary()}: "
                f"{_reason(exc)}") from None

    def delete_file(self, path: str) -> None:
        """Delete one file from the share."""
        parts = split_share_path(path)
        if not parts:
            raise SmbClientError("path must name a file on the share")
        target = self.unc(path)
        try:
            with self._session() as smb:
                smb.remove(target)
        except SmbClientError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SmbClientError(
                f"could not delete file on {self.credential.summary()}: "
                f"{_reason(exc)}") from None

    def update_file(self, path: str, data: bytes, mode: str,
                    max_bytes: int) -> bytes:
        """Append, prepend or replace a file, capped at `max_bytes`."""
        action = str(mode or "append").strip().lower()
        if action not in ("append", "prepend", "replace"):
            raise SmbClientError(
                f"unknown mode {mode!r}; use append, prepend or replace")
        if action == "replace":
            if len(data) > max_bytes:
                raise SmbClientError(
                    "content is over the tools.smb.max_file_mb limit")
            self.write_file(path, data)
            return data
        target = self.unc(path)
        try:
            with self._session() as smb:
                size = int(smb.stat(target).st_size)
                if size > max_bytes:
                    raise SmbClientError(
                        f"file is {human_size(size)}, over the "
                        f"tools.smb.max_file_mb limit")
                with smb.open_file(target, mode="rb") as handle:
                    existing = bytes(handle.read(max_bytes + 1))
        except SmbClientError:
            raise
        except FileNotFoundError:
            raise SmbClientError(f"file does not exist: {path}") from None
        except Exception as exc:  # noqa: BLE001
            raise SmbClientError(
                f"could not read {self.credential.summary()}: {_reason(exc)}"
            ) from None
        if len(existing) > max_bytes:
            raise SmbClientError(
                "file is over the tools.smb.max_file_mb limit")
        combined = (existing + data if action == "append" else data + existing)
        if len(combined) > max_bytes:
            raise SmbClientError(
                f"updated file would be {human_size(len(combined))}, over the "
                f"tools.smb.max_file_mb limit")
        self.write_file(path, combined)
        return combined


def _reason(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
    return f"{size} B"


__all__ = ["SmbClient", "SmbClientError", "human_size", "split_share_path"]
