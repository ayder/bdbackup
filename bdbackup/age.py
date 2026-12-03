"""Encrypting file-job archives to age recipients with the system ``age`` binary."""

from __future__ import annotations

import re
from collections.abc import Iterable

# An age X25519 recipient: bech32 with the human-readable part "age", lower case.
RECIPIENT = re.compile(r"age1[02-9ac-hj-np-z]{58}")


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
