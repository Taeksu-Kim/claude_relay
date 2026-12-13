"""Where things live. Secrets (private keys, host key, API key) are kept apart from ordinary data.

- secrets: ``$CLAUDE_RELAY_SECRETS`` or ``~/.config/claude_relay`` (private keys — keep it out of backups and sync,
           and deny it to Claude Code: README "비밀 폴더")
- data:    ``$CLAUDE_RELAY_DATA``    or ``~/.local/share/claude_relay`` (databases, members, receiver config, work dirs)
Both must be on a Linux filesystem: on /mnt/* (drvfs) key files show as 0777 and SSH refuses them.
"""
import os
from pathlib import Path


def secrets_dir() -> Path:
    p = Path(os.environ.get("CLAUDE_RELAY_SECRETS") or Path.home() / ".config/claude_relay")
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    return p


def data_dir() -> Path:
    p = Path(os.environ.get("CLAUDE_RELAY_DATA") or Path.home() / ".local/share/claude_relay")
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)        # requests and answers of other people live here
    return p


def host_dir() -> Path:
    p = data_dir() / "host"
    p.mkdir(parents=True, exist_ok=True)
    return p


def write_private(path: Path, data: bytes) -> None:
    """Create a file readable only by the owner (umask-independent)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(path, 0o600)
