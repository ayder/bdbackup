"""Encrypting file-job archives to age recipients with the system ``age`` binary."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

from bdbackup.backends import BackupError

# An age X25519 recipient: bech32 with the human-readable part "age", lower case.
RECIPIENT = re.compile(r"age1[02-9ac-hj-np-z]{58}")

VERSION_LINE = b"age-encryption.org/v1\n"
_X25519_STANZA = b"-> X25519 "
_MAC_LINE = b"--- "
_LINE_LIMIT = 64 * 1024
_HEADER_LIMIT = 1024 * 1024


def check_settings(encrypt: object, recipients: Iterable[str] | None) -> tuple[str, ...]:
    """Return the recipients, or refuse settings that could publish plaintext by mistake.

    Raises ``ValueError`` naming the key. ``encrypt = true`` needs recipients, and recipients
    need ``encrypt = true``, so a typo never turns an encrypted job into a plaintext one.
    """
    if not isinstance(encrypt, bool):
        raise ValueError("encrypt must be true or false")
    if recipients is None:
        if encrypt:
            raise ValueError("encrypt = true requires age_recipients")
        return ()
    if not encrypt:
        raise ValueError("age_recipients requires encrypt = true")
    if not isinstance(recipients, (list, tuple)) or any(
        not isinstance(value, str) for value in recipients
    ):
        raise ValueError("age_recipients must be an array of strings")
    if not recipients:
        raise ValueError("age_recipients must not be empty")
    seen: set[str] = set()
    for value in recipients:
        if not RECIPIENT.fullmatch(value):
            raise ValueError(
                f"age_recipients entry {value!r} is not an age X25519 recipient "
                "(age1 followed by 58 lower-case bech32 characters)"
            )
        if value in seen:
            raise ValueError(f"age_recipients lists {value} twice")
        seen.add(value)
    return tuple(recipients)


def encrypt_argv(recipients: Iterable[str], source: Path, target: Path) -> list[str]:
    """The command that encrypts ``source`` to ``target`` for every recipient (all public)."""
    argv = ["age", "--encrypt"]
    for recipient in recipients:
        argv += ["-r", recipient]
    return [*argv, "-o", str(target), str(source)]


def encrypt_to(source: Path, target: Path, recipients: Iterable[str]) -> None:
    """Run age on ``source``; a failure carries age's stderr, which holds no secret."""
    argv = encrypt_argv(recipients, source, target)
    try:
        completed = subprocess.run(  # noqa: S603
            argv, stdin=subprocess.DEVNULL, capture_output=True, check=False,
            encoding="utf-8", errors="replace",
        )
    except OSError as exc:
        raise BackupError(
            f"Cannot run age: {exc.strerror or exc}. Install age and put it in PATH"
        ) from None
    if completed.returncode:
        detail = completed.stderr.strip() or "no message"
        raise BackupError(f"age failed with exit status {completed.returncode}: {detail}")


def check_header(path: Path, recipients: int) -> None:
    """Raise ``ValueError`` unless ``path`` is age output for exactly ``recipients`` X25519 keys.

    Only the header is read: the version line, the stanzas up to the MAC line, and the size,
    which must exceed the header. Other stanzas, such as age's grease stanza, are not counted.
    Without the identity nothing more can be proved.
    """
    with path.open("rb") as stream:
        if stream.readline(len(VERSION_LINE) + 1) != VERSION_LINE:
            raise ValueError("it does not start with the age-encryption.org/v1 line")
        consumed = len(VERSION_LINE)
        stanzas = 0
        while True:
            line = stream.readline(_LINE_LIMIT)
            consumed += len(line)
            if not line.endswith(b"\n") or consumed > _HEADER_LIMIT:
                raise ValueError("the header has no MAC line")
            if line.startswith(_MAC_LINE):
                break
            if line.startswith(_X25519_STANZA):
                stanzas += 1
        size = os.fstat(stream.fileno()).st_size
    if stanzas != recipients:
        raise ValueError(
            f"the header holds {stanzas} X25519 recipient stanza(s), expected {recipients}"
        )
    if size <= consumed:
        raise ValueError("no encrypted data follows the header")


def has_magic(path: Path) -> bool:
    return False
