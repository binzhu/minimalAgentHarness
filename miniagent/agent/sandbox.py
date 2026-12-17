"""Process sandbox for shell and Python tools.

A confined toolbox runs `run_python` and `run_terminal_command` through
Bubblewrap (`bwrap`). The child sees a shallow, fake view of the workspace:
the real workspace path exists, but it holds only the allowed folders of this
user. Everything else in the repo, other users' folders and the network are
not present. The process runs with its own pid, mount, user, ipc, uts and
network namespaces.

If `bwrap` is missing or cannot start a namespace, the command fails. It never
falls back to running unsandboxed.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Sequence

SYSTEM_RO_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/lib32", "/etc", "/opt")
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"


class SandboxError(RuntimeError):
    """The sandbox cannot be built for this call."""


def bwrap_path() -> str | None:
    return shutil.which("bwrap")


def _system_binds(python: Path) -> list[str]:
    args: list[str] = []
    seen: set[str] = set()
    for folder in SYSTEM_RO_DIRS:
        path = Path(folder)
        if path.exists() and folder not in seen:
            seen.add(folder)
            args.extend(["--ro-bind", folder, folder])
    # A Python outside /usr (for example a venv) still needs its interpreter
    # and libraries. Bind the resolved executable's prefix read-only.
    prefix = Path(sys.prefix).resolve()
    if prefix.exists() and not str(prefix).startswith("/usr"):
        args.extend(["--ro-bind", str(prefix), str(prefix)])
    exe_dir = python.resolve().parent
    if exe_dir.exists() and not any(
            exe_dir.is_relative_to(Path(d)) for d in SYSTEM_RO_DIRS
            if Path(d).exists()):
        args.extend(["--ro-bind", str(exe_dir), str(exe_dir)])
    return args


def sandbox_argv(argv: Sequence[str], *, workspace: str | Path,
                 roots: Sequence[Path]) -> list[str]:
    """Wrap one command in a bwrap sandbox.

    Raises `SandboxError` when bwrap is not installed or a root is not inside
    the workspace, so a misconfigured scope cannot run outside the sandbox.
    """
    exe = bwrap_path()
    if exe is None:
        raise SandboxError(
            "bubblewrap (bwrap) is not installed; shell and Python tools are "
            "off for this user")
    ws = Path(workspace).resolve()
    resolved_roots: list[Path] = []
    for root in roots:
        path = Path(root).resolve()
        if not path.is_relative_to(ws):
            raise SandboxError(f"scope root is outside the workspace: {root}")
        resolved_roots.append(path)
    home = next((p for p in resolved_roots if p.name == "scratch"),
                resolved_roots[0] if resolved_roots else ws)
    args: list[str] = [
        exe,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--setenv", "PATH", DEFAULT_PATH,
        "--setenv", "HOME", str(home),
        "--setenv", "LANG", "C.UTF-8",
    ]
    args.extend(_system_binds(Path(sys.executable)))
    # Give the workspace path an empty tmpfs, then bind only the allowed
    # folders at their real absolute paths. Relative paths and the `/doc`
    # viewer path therefore match what the agent writes.
    if ws == Path("/"):
        raise SandboxError("workspace root cannot be sandboxed")
    args.extend(["--tmpfs", str(ws)])
    for path in resolved_roots:
        args.extend(["--bind", str(path), str(path)])
    args.extend(["--chdir", str(ws)])
    args.extend(str(part) for part in argv)
    return args
