"""A fake age binary at the subprocess boundary of encryption tests."""

import subprocess
from pathlib import Path

RECIPIENT = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"
# Another syntactically valid recipient: "age1" and 58 characters of the bech32 alphabet.
OTHER_RECIPIENT = "age1" + ("qpzry9x8gf2tvdw0s3jn54khce6mua7l" * 2)[:58]

MAGIC = b"age-encryption.org/v1\n"
_KEY = 0x5A  # the "cipher": the plaintext never appears in the output


class AgeFake:
    """Stands in for ``subprocess.run``: it answers ``age`` and passes other commands on.

    Encryption writes what the real tool writes in shape: the version line, one X25519 stanza
    per ``-r`` plus the grease stanza age adds, the MAC line, then the encrypted data. It
    writes into the ``-o`` file that exists, so that file keeps its mode, as with the real tool.
    """

    def __init__(self, fallback=None):
        self.fallback = fallback
        self.calls = []  # the argv of every age call
        self.kwargs = []  # the keyword arguments of every age call
        self.observed = []  # what ``observe`` returned, one per encryption
        self.observe = None  # ``observe(argv)``, called before age writes its output
        self.returncode = 0
        self.stderr = ""
        self.missing = False  # age is not installed
        self.interrupt = False  # the operator presses ^C while age runs
        self.magic = MAGIC
        self.stanzas = None  # X25519 stanzas to write; one per recipient when None
        self.payload = True  # whether encrypted data follows the header

    def __call__(self, argv, **kwargs):
        if argv[0] != "age":
            if self.fallback is None:
                raise AssertionError(f"unexpected command: {argv}")
            return self.fallback(argv, **kwargs)
        self.calls.append(list(argv))
        self.kwargs.append(kwargs)
        if self.missing:
            raise FileNotFoundError(2, "No such file or directory", "age")
        if self.interrupt:
            raise KeyboardInterrupt
        assert "--encrypt" in argv, f"unexpected age command: {argv}"
        return self._encrypt(argv)

    def _encrypt(self, argv):
        recipients = [argv[i + 1] for i, value in enumerate(argv) if value == "-r"]
        target = Path(argv[argv.index("-o") + 1])
        source = Path(argv[-1])
        if self.observe is not None:
            self.observed.append(self.observe(argv))
        if self.returncode:
            target.write_bytes(b"partial output")
            return subprocess.CompletedProcess(argv, self.returncode, "", self.stderr)
        count = len(recipients) if self.stanzas is None else self.stanzas
        header = self.magic + b"-> x1-grease Wg\nQUJD\n"
        for _ in range(count):
            header += b"-> X25519 " + b"A" * 43 + b"\n" + b"B" * 43 + b"\n"
        header += b"--- " + b"C" * 43 + b"\n"
        data = source.read_bytes() if self.payload else b""
        target.write_bytes(header + bytes(byte ^ _KEY for byte in data))
        return subprocess.CompletedProcess(argv, 0, "", "")
