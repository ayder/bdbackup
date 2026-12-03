"""A fake age binary at the subprocess boundary of encryption tests."""

import hashlib
import subprocess
from pathlib import Path

RECIPIENT = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"
# Another syntactically valid recipient: "age1" and 58 characters of the bech32 alphabet.
OTHER_RECIPIENT = "age1" + ("qpzry9x8gf2tvdw0s3jn54khce6mua7l" * 2)[:58]

MAGIC = b"age-encryption.org/v1\n"
_KEY = 0x5A  # the "cipher": the plaintext never appears in the output
_TAG = 16  # the trailing authentication tag the fake appends to the encrypted data
_IDENTITY = "AGE-SECRET-KEY-FAKE-"


def identity_for(recipient):
    """The text of an identity file that decrypts what was encrypted to ``recipient``."""
    return f"# created by the fake\n{_IDENTITY}{recipient}\n"


def _stanza_argument(recipient):
    return hashlib.sha256(recipient.encode()).hexdigest()[:43].encode()


def _xor(data):
    return bytes(byte ^ _KEY for byte in data)


def _tag(plaintext):
    return hashlib.sha256(plaintext).digest()[:_TAG]


class AgeFake:
    """Stands in for ``subprocess.run``: it answers ``age`` and passes other commands on.

    Encryption writes what the real tool writes in shape: the version line, one X25519 stanza
    per ``-r`` plus the grease stanza age adds, the MAC line, then the encrypted data and a
    tag. It writes into the ``-o`` file that exists, so that file keeps its mode, as with the
    real tool. Decryption needs an identity file made with ``identity_for`` for one of the
    recipients; a wrong identity or data that does not authenticate fails with exit status 1,
    the latter after the plaintext decrypted so far was written, as age streams it.
    """

    def __init__(self, fallback=None):
        self.fallback = fallback
        self.calls = []  # the argv of every age call
        self.kwargs = []  # the keyword arguments of every age call
        self.observed = []  # what ``observe`` returned, one per encryption or decryption
        self.observe = None  # ``observe(argv)``, called before age writes its output
        self.returncode = 0  # the exit status of an encryption
        self.stderr = ""
        self.missing = False  # age is not installed
        self.interrupt = False  # the operator presses ^C while age runs
        self.magic = MAGIC
        self.stanzas = None  # X25519 stanzas to write; one per recipient when None
        self.payload = True  # whether encrypted data follows the header
        self.version = "v1.1.1"  # what ``age --version`` prints
        self.rejected = set()  # recipients age refuses to parse
        self.hang = None  # an option ("--version", "--encrypt") whose call never returns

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
        if self.hang in argv:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, self.version + "\n", "")
        if "--decrypt" in argv:
            return self._decrypt(argv)
        assert "--encrypt" in argv, f"unexpected age command: {argv}"
        return self._encrypt(argv, kwargs)

    def _encrypt(self, argv, kwargs):
        recipients, target, source = [], None, None  # no source: the plaintext is on stdin
        options = iter(argv[2:])
        for option in options:
            if option == "-r":
                recipients.append(next(options))
            elif option == "-o":
                target = Path(next(options))
            else:
                source = Path(option)
        if self.rejected & set(recipients):
            return subprocess.CompletedProcess(
                argv, 1, "", "age: error: failed to parse recipient: invalid checksum\n"
            )
        if self.observe is not None:
            self.observed.append(self.observe(argv))
        if self.returncode:
            target.write_bytes(b"partial output")
            return subprocess.CompletedProcess(argv, self.returncode, "", self.stderr)
        count = len(recipients) if self.stanzas is None else self.stanzas
        header = self.magic + b"-> x1-grease Wg\nQUJD\n"
        for index in range(count):
            argument = _stanza_argument(recipients[index % len(recipients)])
            header += b"-> X25519 " + argument + b"\n" + b"B" * 43 + b"\n"
        header += b"--- " + b"C" * 43 + b"\n"
        data = source.read_bytes() if source else str(kwargs.get("input") or "").encode()
        body = _xor(data) + _tag(data) if self.payload else b""
        target.write_bytes(header + body)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _decrypt(self, argv):
        identity = Path(argv[argv.index("-i") + 1])
        target = Path(argv[argv.index("-o") + 1])
        data = Path(argv[-1]).read_bytes()
        if self.observe is not None:
            self.observed.append(self.observe(argv))

        def fail(message, status=1):
            return subprocess.CompletedProcess(argv, status, "", f"age: error: {message}\n")

        wanted = [
            line[len(_IDENTITY):] for line in identity.read_text().splitlines()
            if line.startswith(_IDENTITY)
        ]
        if not wanted:
            return fail("no identities found in the identity file")
        mac = data.find(b"\n--- ")
        if not data.startswith(MAGIC) or mac < 0:
            return fail("failed to read header: not an age file")
        end = data.index(b"\n", mac + 1) + 1
        arguments = {
            line[len(b"-> X25519 "):]
            for line in data[:end].split(b"\n") if line.startswith(b"-> X25519 ")
        }
        if _stanza_argument(wanted[0]) not in arguments:
            return fail("no identity matched any of the recipients")
        body = data[end:]
        plaintext = _xor(body[:-_TAG])
        target.write_bytes(plaintext)
        if len(body) < _TAG or body[-_TAG:] != _tag(plaintext):
            return fail("failed to decrypt and authenticate payload chunk")
        return subprocess.CompletedProcess(argv, 0, "", "")
