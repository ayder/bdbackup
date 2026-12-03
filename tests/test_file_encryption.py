"""Encrypting file-job archives to age recipients (spec 19): settings, names, flow, history."""

import hashlib
import io
import json
import logging
import shutil
import stat
import subprocess
import tarfile
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from bdbackup.age import has_magic
from bdbackup.backends import BackupError, BackupResult
from bdbackup.cli import main
from bdbackup.config import Config, ConfigError
from bdbackup.filebackup import FileBackup
from bdbackup.history import History
from bdbackup.recovery import restore_record
from tests.age_fake import MAGIC, OTHER_RECIPIENT, RECIPIENT, AgeFake, identity_for
from tests.ssh_copy_fake import Remote
from tests.test_gfs_run import Env, corrupt_in_place

JOB = "notes"
BASE = (
    f'[{JOB}]\ntype="file"\ntemplate_filename="paths"\nchdir="input"\n'
    'backup_dst="out/notes"\nformat="tar.gz"\n'
)


def write_config(tmp_path, job_lines, *, base=BASE, extra=""):
    (tmp_path / "input").mkdir(exist_ok=True)
    (tmp_path / "input" / "data").write_text("data")
    (tmp_path / "paths").write_text("data\n")
    path = tmp_path / "config.toml"
    path.write_text(base + job_lines + extra)
    return path


def invoke(*args, input=None):
    return CliRunner().invoke(main, [str(a) for a in args], input=input)


def recipients(*values):
    return "age_recipients=[" + ",".join(f'"{value}"' for value in values) + "]\n"


UPPER = RECIPIENT.upper()
# age 1.3 and newer make post-quantum keys by default: "age1pq1" and 1952 bech32 characters.
PQ = "age1pq1" + ("qpzry9x8gf2tvdw0s3jn54khce6mua7l" * 62)[:1952]
PQ_REFUSAL = (
    "is a post-quantum age key. Post-quantum age keys are not supported yet; "
    "age-keygen -pq=false makes a classic X25519 key"
)
SETTING_CASES = {
    "encrypt-without-recipients": (
        "encrypt=true\n", "encrypt = true requires age_recipients",
    ),
    "recipients-without-encrypt": (
        recipients(RECIPIENT), "age_recipients requires encrypt = true",
    ),
    "recipients-with-encrypt-false": (
        "encrypt=false\n" + recipients(RECIPIENT), "age_recipients requires encrypt = true",
    ),
    "encrypt-not-boolean": (
        'encrypt="yes"\n' + recipients(RECIPIENT), "encrypt must be true or false",
    ),
    "empty-array": ("encrypt=true\nage_recipients=[]\n", "age_recipients must not be empty"),
    "not-an-array": (
        f'encrypt=true\nage_recipients="{RECIPIENT}"\n',
        "age_recipients must be an array of strings",
    ),
    "non-string-entry": (
        f'encrypt=true\nage_recipients=["{RECIPIENT}", 7]\n',
        "age_recipients must be an array of strings",
    ),
    "duplicate": (
        "encrypt=true\n" + recipients(RECIPIENT, OTHER_RECIPIENT, RECIPIENT),
        f"age_recipients lists {RECIPIENT} twice",
    ),
    "upper-case": (
        "encrypt=true\n" + recipients(UPPER),
        f"age_recipients entry {UPPER!r} is not an age X25519 recipient",
    ),
    "too-short": (
        "encrypt=true\n" + recipients(RECIPIENT[:-1]),
        f"age_recipients entry {RECIPIENT[:-1]!r} is not an age X25519 recipient",
    ),
    "too-long": (
        "encrypt=true\n" + recipients(RECIPIENT + "q"),
        f"age_recipients entry {RECIPIENT + 'q'!r} is not an age X25519 recipient",
    ),
    "ssh-recipient": (
        'encrypt=true\nage_recipients=["ssh-ed25519 AAAAC3Nza"]\n',
        "age_recipients entry 'ssh-ed25519 AAAAC3Nza' is not an age X25519 recipient",
    ),
    "excluded-bech32-letter": (
        "encrypt=true\n" + recipients(RECIPIENT[:-1] + "b"),
        f"age_recipients entry {RECIPIENT[:-1] + 'b'!r} is not an age X25519 recipient",
    ),
    "post-quantum": (
        "encrypt=true\n" + recipients(PQ),
        f"age_recipients entry {PQ[:20] + '...'!r} {PQ_REFUSAL}",
    ),
    "post-quantum-after-a-classic-key": (
        "encrypt=true\n" + recipients(RECIPIENT, PQ),
        f"age_recipients entry {PQ[:20] + '...'!r} {PQ_REFUSAL}",
    ),
    "post-quantum-prefix-only": (
        "encrypt=true\n" + recipients("age1pq1abc"),
        f"age_recipients entry 'age1pq1abc' {PQ_REFUSAL}",
    ),
    "age1pq-without-the-last-1": (
        "encrypt=true\n" + recipients("age1pq"),
        "age_recipients entry 'age1pq' is not an age X25519 recipient",
    ),
}


@pytest.mark.parametrize("case", SETTING_CASES)
def test_validate_refuses_unsafe_encryption_settings(tmp_path, case):
    job_lines, message = SETTING_CASES[case]
    config = write_config(tmp_path, job_lines)
    result = invoke("run", "--validate", "-c", config, "-j", JOB)
    output = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert f"Job '{JOB}' (file)" in output, result.output
    assert f"[FAIL] Invalid settings or inaccessible path: {message}" in output, result.output


def test_a_post_quantum_recipient_is_refused_without_echoing_the_whole_key(tmp_path, caplog):
    config = write_config(tmp_path, "encrypt=true\n" + recipients(PQ))
    result = invoke("run", "-c", config, "-j", JOB)
    assert result.exit_code == 1, result.output
    shown = PQ[:20] + "..."
    assert f"Job {JOB!r} failed: age_recipients entry {shown!r} {PQ_REFUSAL}" in caplog.text
    assert PQ not in caplog.text and PQ not in result.output, "a 1959 character key is not echoed"
    assert not (tmp_path / "out").exists() or not [
        p for p in (tmp_path / "out").iterdir() if not p.name.endswith(".lock")
    ], "a refused key must not produce an archive"


def test_run_with_recipients_but_no_encrypt_writes_nothing(tmp_path, caplog):
    config = write_config(tmp_path, recipients(RECIPIENT))
    result = invoke("run", "-c", config, "-j", JOB)
    assert result.exit_code == 1, result.output
    assert f"Job {JOB!r} failed: age_recipients requires encrypt = true" in caplog.text
    assert not (tmp_path / "out").exists() or not [
        p for p in (tmp_path / "out").iterdir() if not p.name.endswith(".lock")
    ], "a typo must not produce an archive"


@pytest.mark.parametrize(
    "job_type,lines",
    [
        ("mysqldump", 'out_dir="out"\n'),
        ("xtrabackup", 'backup_root="out"\nencrypt=true\nencrypt_key_file="key"\n'),
        ("pbm", 'storage_path="storage"\nout_dir="out"\n'),
    ],
)
def test_age_recipients_on_another_job_type_is_refused_naming_job_and_key(
    tmp_path, job_type, lines
):
    config = tmp_path / "config.toml"
    config.write_text(
        '[history]\ndatabase="history.db"\n'
        f'[db]\ntype="{job_type}"\n{lines}{recipients(RECIPIENT)}'
    )
    with pytest.raises(ConfigError, match="Job 'db': age_recipients applies only to file jobs"):
        Config(config)


def test_valid_encryption_settings_reach_the_backend(tmp_path):
    config = write_config(
        tmp_path, "encrypt=true\n" + recipients(RECIPIENT, OTHER_RECIPIENT)
    )
    job = Config(config).get(JOB)
    assert job.params["encrypt"] is True
    backend = FileBackup(**job.params)
    assert backend.encrypt is True
    assert backend.age_recipients == (RECIPIENT, OTHER_RECIPIENT)


STAMP = "2026-12-03-120000"
KEYS = [RECIPIENT, OTHER_RECIPIENT]


@pytest.fixture
def stamped(monkeypatch):
    monkeypatch.setattr(FileBackup, "_stamp", staticmethod(lambda: STAMP))


@pytest.mark.parametrize("stamp", ["", f"-{STAMP}"], ids=["plain", "timestamp"])
@pytest.mark.parametrize("format,extension", [("tar", ".tar"), ("tar.gz", ".tar.gz")])
def test_encrypted_job_publishes_the_age_name_and_keeps_the_lock_name(
    tmp_path, stamped, stamp, format, extension
):
    options = {"backup_dst": tmp_path / "out" / "notes", "format": format, "timestamp": bool(stamp)}
    encrypted = FileBackup(**options, encrypt=True, age_recipients=KEYS)
    plain = FileBackup(**options)
    destination = f"{tmp_path / 'out' / 'notes'}{stamp}{extension}"
    assert str(plain.tar_filename) == destination
    assert str(encrypted.tar_filename) == destination + ".age"
    assert encrypted.lock_filename == plain.lock_filename, "one lock serves both"
    assert encrypted.lock_filename.name == f"notes{extension}.lock"


@pytest.mark.parametrize("keys", [KEYS[:1], KEYS], ids=["one", "two"])
def test_dry_run_reports_the_recipient_count_and_the_age_path(tmp_path, stamped, keys):
    config = write_config(tmp_path, "timestamp=true\nencrypt=true\n" + recipients(*keys))
    result = invoke("run", "--dry-run", "-c", config, "-j", JOB)
    published = tmp_path / "out" / f"notes-{STAMP}.tar.gz.age"
    assert result.exit_code == 0, result.output
    assert f"Dry run; would create: {published}" in result.output
    assert f"Would encrypt to {len(keys)} age recipient(s): {published}" in result.output
    assert not (tmp_path / "out").exists(), "a dry run writes nothing"


def test_dry_run_of_a_plain_job_does_not_mention_encryption(tmp_path, stamped):
    result = invoke("run", "--dry-run", "-c", write_config(tmp_path, "timestamp=true\n"), "-j", JOB)
    assert result.exit_code == 0, result.output
    assert f"Dry run; would create: {tmp_path / 'out' / f'notes-{STAMP}.tar.gz'}" in result.output
    assert "Would encrypt" not in result.output


GFS = (
    '[history]\ndatabase="state/history.db"\n'
    f'[{JOB}]\ntype="file"\ntemplate_filename="paths"\nbackup_dst="BACKUP/files/notes"\n'
    'format="tar.gz"\n{job}'
    '[gfs-main]\ntype="gfs"\n'
    '[[gfs-main.stage]]\npaths=["BACKUP"]\nperiod="daily"\nkeep="5d"\n'
    '[[gfs-main.stage]]\npaths=["NFS/daily"]\nperiod="daily"\nkeep="20d"\n'
)


def test_gfs_first_stage_takes_the_stamped_encrypted_job_and_still_needs_timestamp(tmp_path):
    config = tmp_path / "config.toml"
    encrypted = "encrypt=true\n" + recipients(RECIPIENT)
    config.write_text(GFS.replace("{job}", "timestamp=true\n" + encrypted))
    assert Config(config).get(JOB).params["encrypt"] is True
    config.write_text(GFS.replace("{job}", encrypted))
    with pytest.raises(ConfigError, match=r"writes into first stage .*set timestamp = true"):
        Config(config)


@pytest.fixture
def age(monkeypatch):
    fake = AgeFake()
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


def make_backup(tmp_path, *, timestamp=True, keys=KEYS):
    (tmp_path / "input").mkdir(exist_ok=True)
    (tmp_path / "input" / "data").write_text("data")
    backup = FileBackup(
        backup_dst=tmp_path / "out" / "notes", chdir=tmp_path / "input", format="tar.gz",
        timestamp=timestamp, encrypt=True, age_recipients=keys,
    )
    backup.backup_paths = [Path("data")]
    return backup


def listing(directory):
    return sorted(entry.name for entry in directory.iterdir())


def test_age_encrypts_a_verified_staging_tar_and_only_the_ciphertext_is_published(
    tmp_path, stamped, age
):
    out = tmp_path / "out"
    published = out / f"notes-{STAMP}.tar.gz.age"

    def observe(argv):
        source, target = Path(argv[-1]), Path(argv[argv.index("-o") + 1])
        with tarfile.open(source) as tar:
            members = tar.getnames()
        return {
            "members": members,
            "source_mode": stat.S_IMODE(source.stat().st_mode),
            "target_mode": stat.S_IMODE(target.stat().st_mode),
            "published": published.exists(),
            "listing": listing(out),
        }

    age.observe = observe
    result = make_backup(tmp_path).backup()

    argv, = age.calls
    source, target = Path(argv[-1]), Path(argv[argv.index("-o") + 1])
    assert argv == [
        "age", "--encrypt", "-r", RECIPIENT, "-r", OTHER_RECIPIENT, "-o", str(target), str(source),
    ]
    assert age.kwargs[0]["stdin"] is subprocess.DEVNULL, "age must not read the terminal"
    assert source.parent == target.parent == out
    assert source.name.startswith(f".notes-{STAMP}.tar.gz.") and source.name.endswith(".tmp")
    assert target.name.startswith(f".notes-{STAMP}.tar.gz.age.") and target.name.endswith(".tmp")
    during, = age.observed
    assert during["members"] == ["data"], "age sees the tar that passed verification"
    assert (during["source_mode"], during["target_mode"]) == (0o600, 0o600)
    assert not during["published"], "nothing is published before age has finished"

    assert result.path == published
    assert result.size_bytes == published.stat().st_size
    assert listing(out) == sorted(["notes.tar.gz.lock", published.name])
    assert stat.S_IMODE(published.stat().st_mode) == 0o600
    assert published.read_bytes().startswith(MAGIC)
    assert not tarfile.is_tarfile(published), "the published file is not a readable tar"


def corrupt_staging_tar(monkeypatch):
    close = tarfile.TarFile.close

    def corrupting(self):
        close(self)
        if self.mode == "w":
            Path(self.name).write_bytes(b"not a tar")

    monkeypatch.setattr(tarfile.TarFile, "close", corrupting)


FAILURES = {
    "tar-verification": (
        lambda age, monkeypatch, published: corrupt_staging_tar(monkeypatch),
        "Archive verification failed", 0,
    ),
    "age-exit": (
        lambda age, monkeypatch, published: setattr(age, "returncode", 1)
        or setattr(age, "stderr", "age: error: recipient is rejected\n"),
        "age: error: recipient is rejected", 1,
    ),
    "age-missing": (
        lambda age, monkeypatch, published: setattr(age, "missing", True),
        "Cannot run age", 1,
    ),
    "bad-version-line": (
        lambda age, monkeypatch, published: setattr(age, "magic", b"age-encryption.org/v2\n"),
        "does not start with the age-encryption.org/v1 line", 1,
    ),
    "wrong-stanza-count": (
        lambda age, monkeypatch, published: setattr(age, "stanzas", 1),
        "holds 1 X25519 recipient stanza(s), expected 2", 1,
    ),
    "no-ciphertext": (
        lambda age, monkeypatch, published: setattr(age, "payload", False),
        "no encrypted data follows the header", 1,
    ),
    "existing-stamped-name": (
        lambda age, monkeypatch, published: (
            published.parent.mkdir(parents=True), published.write_bytes(b"previous")
        ),
        "Archive already exists", 1,
    ),
}


@pytest.mark.parametrize("case", FAILURES)
def test_every_failure_leaves_no_staging_file_and_publishes_nothing(
    tmp_path, stamped, age, monkeypatch, case
):
    out = tmp_path / "out"
    published = out / f"notes-{STAMP}.tar.gz.age"
    arrange, message, age_calls = FAILURES[case]
    arrange(age, monkeypatch, published)

    with pytest.raises(BackupError, match=message.replace("(", r"\(").replace(")", r"\)")):
        make_backup(tmp_path).backup()

    assert len(age.calls) == age_calls
    expected = ["notes.tar.gz.lock"] + ([published.name] if case == "existing-stamped-name" else [])
    assert listing(out) == sorted(expected), "no staging file may remain"
    if case == "existing-stamped-name":
        assert published.read_bytes() == b"previous", "a stamped archive is never replaced"


def test_an_interrupt_while_age_runs_leaves_no_staging_file(tmp_path, stamped, age):
    age.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        make_backup(tmp_path).backup()
    assert listing(tmp_path / "out") == ["notes.tar.gz.lock"]


HISTORY = '[history]\ndatabase="state/history.db"\n' + BASE
ENCRYPTED = "timestamp=true\nencrypt=true\n" + recipients(*KEYS)


def only_record(config):
    records = History(Config(config).history).records()
    assert len(records) == 1, records
    return records[0]


def test_history_records_the_ciphertext_and_how_to_decrypt_it(tmp_path, stamped, age):
    config = write_config(tmp_path, ENCRYPTED, base=HISTORY)
    result = invoke("run", "-c", config, "-j", JOB)
    published = tmp_path / "out" / f"notes-{STAMP}.tar.gz.age"

    assert result.exit_code == 0, result.output  # the default --verify accepts the .age file
    record = only_record(config)
    assert record.status == "success"
    assert Path(record.path) == published.resolve()
    assert record.encrypted == 1
    assert record.checksum == hashlib.sha256(published.read_bytes()).hexdigest()
    assert record.size_bytes == published.stat().st_size
    assert json.loads(record.restore_info) == {
        "kind": "file", "encryption": "age", "recipients": KEYS,
    }


def test_a_plain_job_records_no_encryption(tmp_path, stamped):
    config = write_config(tmp_path, "timestamp=true\n", base=HISTORY)
    assert invoke("run", "-c", config, "-j", JOB).exit_code == 0
    record = only_record(config)
    assert record.encrypted == 0
    assert json.loads(record.restore_info) == {"kind": "file"}


def test_default_verify_rejects_a_published_file_with_a_damaged_header(
    tmp_path, stamped, age, monkeypatch, caplog
):
    backup = FileBackup.backup

    def damaging(self, **kwargs):
        result = backup(self, **kwargs)
        result.path.write_bytes(b"damaged" + result.path.read_bytes())
        return result

    monkeypatch.setattr(FileBackup, "backup", damaging)
    config = write_config(tmp_path, ENCRYPTED, base=HISTORY)
    with caplog.at_level(logging.ERROR):
        result = invoke("run", "-c", config, "-j", JOB)
    assert result.exit_code == 1, result.output
    assert "Archive verification failed" in caplog.text
    assert "does not start with the age-encryption.org/v1 line" in caplog.text
    assert only_record(config).status == "failed"


@pytest.mark.parametrize(
    "damage,message",
    [
        (lambda data: b"x" + data, "it does not start with the age-encryption.org/v1 line"),
        (lambda data: data[: data.index(b"--- ")], "the header has no MAC line"),
        (
            lambda data: data[: data.index(b"\n", data.index(b"--- ")) + 1],
            "no encrypted data follows the header",
        ),
    ],
    ids=["version-line", "no-mac-line", "no-data"],
)
def test_verify_reads_only_the_header_of_the_published_file(
    tmp_path, stamped, age, damage, message
):
    backup = make_backup(tmp_path)
    result = backup.backup()
    assert backup.verify(result).success, "a published .age file passes without the identity"

    result.path.write_bytes(damage(result.path.read_bytes()))
    with pytest.raises(BackupError, match=f"Archive verification failed for .*: {message}"):
        backup.verify(result)


def test_ssh_copy_sends_only_the_ciphertext(tmp_path, stamped, monkeypatch):
    remote = Remote()
    age = AgeFake(fallback=remote)
    monkeypatch.setattr(subprocess, "run", age)
    copy = '[notes.copy]\ndestination="ssh://vault/remote/archive"\nmethod="rsync"\n'
    config = write_config(tmp_path, ENCRYPTED, base=HISTORY, extra=copy)

    result = invoke("run", "-c", config, "-j", JOB)

    published = tmp_path / "out" / f"notes-{STAMP}.tar.gz.age"
    assert result.exit_code == 0, result.output
    assert [path.name for _, path, _ in remote.transfers] == [published.name]
    assert remote.files, "the server received a file"
    assert all(content.startswith(MAGIC) for content in remote.files.values())
    assert all(name.endswith(".tar.gz.age") for name in remote.files if "/" in name)
    assert listing(tmp_path / "out") == sorted(["notes.tar.gz.lock", published.name])


@pytest.fixture
def encrypted_archive(tmp_path, age):
    """An archive made by a run of an encrypted job (member ``data``), and an identity file."""
    path = make_backup(tmp_path, timestamp=False).backup().path
    identity = tmp_path / "identity.txt"
    identity.write_text(identity_for(RECIPIENT))
    return path, identity


def test_decrypt_runs_age_on_a_private_temporary_file_then_extracts_it(
    tmp_path, age, encrypted_archive
):
    archive, identity = encrypted_archive
    destination = tmp_path / "restores" / "new"

    def observe(argv):
        target = Path(argv[argv.index("-o") + 1])
        return {
            "mode": stat.S_IMODE(target.stat().st_mode),
            "extracted": sorted(destination.rglob("*")) if destination.exists() else [],
        }

    age.observe = observe
    FileBackup.restore_archive(archive, destination, identity=identity)

    argv = age.calls[-1]
    temporary = Path(argv[argv.index("-o") + 1])
    assert argv == [
        "age", "--decrypt", "-i", str(identity), "-o", str(temporary), str(archive),
    ]
    assert temporary.parent == destination.parent and temporary.name.startswith(".")
    # A passphrase prompt needs the terminal: age's stdin and stderr are not captured or closed.
    assert not {"stdin", "stderr", "stdout", "input", "capture_output"} & age.kwargs[-1].keys()
    assert age.observed[-1] == {"mode": 0o600, "extracted": []}
    assert (destination / "data").read_text() == "data"
    assert listing(destination.parent) == ["new"], "the temporary file is removed"


def damage(path, how):
    data = path.read_bytes()
    path.write_bytes(data[:-5] if how == "truncated" else data[:-20] + b"X" + data[-19:])


DECRYPT_FAILURES = {
    "wrong-identity": (
        lambda age, archive, identity: identity.write_text(identity_for("age1" + "q" * 58)),
        r"age could not decrypt .* \(exit 1\); see its message above",
    ),
    "truncated": (
        lambda age, archive, identity: damage(archive, "truncated"),
        r"age could not decrypt .* \(exit 1\); see its message above",
    ),
    "tampered": (
        lambda age, archive, identity: damage(archive, "tampered"),
        r"age could not decrypt .* \(exit 1\); see its message above",
    ),
    "age-missing": (
        lambda age, archive, identity: setattr(age, "missing", True), "Cannot run age",
    ),
}


@pytest.mark.parametrize("case", DECRYPT_FAILURES)
def test_a_failed_decryption_extracts_nothing_and_leaves_no_temporary_file(
    tmp_path, age, encrypted_archive, case
):
    archive, identity = encrypted_archive
    arrange, message = DECRYPT_FAILURES[case]
    arrange(age, archive, identity)
    destination = tmp_path / "restores" / "new"

    with pytest.raises(BackupError, match=message):
        FileBackup.restore_archive(archive, destination, identity=identity)

    assert not destination.exists(), "nothing is extracted when age fails"
    assert listing(destination.parent) == []


def test_a_decrypted_archive_still_goes_through_the_safe_extraction_filter(tmp_path, age):
    plain = tmp_path / "unsafe.tar"
    with tarfile.open(plain, "w") as tar:
        member = tarfile.TarInfo("../evil")
        tar.addfile(member)
    archive = tmp_path / "unsafe.tar.age"
    age(["age", "--encrypt", "-r", RECIPIENT, "-o", str(archive), str(plain)])
    identity = tmp_path / "identity.txt"
    identity.write_text(identity_for(RECIPIENT))
    destination = tmp_path / "restores" / "new"

    with pytest.raises(BackupError, match="Unsafe archive member path"):
        FileBackup.restore_archive(archive, destination, identity=identity)

    assert not (tmp_path / "restores" / "evil").exists()
    assert not [name for name in listing(destination.parent) if name.endswith(".tmp")]


def test_age_data_is_recognised_by_its_first_bytes_never_by_the_file_name(tmp_path):
    encrypted = tmp_path / "x.tar.gz"
    encrypted.write_bytes(MAGIC + b"-> X25519 abc\n--- mac\npayload")
    plain = tmp_path / "x.tar.age"
    with tarfile.open(plain, "w") as tar:
        tar.addfile(tarfile.TarInfo("data"))
    empty = tmp_path / "empty.age"
    empty.write_bytes(b"")
    short = tmp_path / "short"
    short.write_bytes(MAGIC[:-1])

    assert has_magic(encrypted) is True
    assert [has_magic(path) for path in (plain, empty, short)] == [False, False, False]


@pytest.fixture
def recorded(tmp_path, stamped, age):
    """A history holding one run of an encrypted job, and an identity file for its first key."""
    config = write_config(tmp_path, ENCRYPTED, base=HISTORY)
    assert invoke("run", "-c", config, "-j", JOB).exit_code == 0
    identity = tmp_path / "identity.txt"
    identity.write_text(identity_for(RECIPIENT))
    return SimpleNamespace(
        config=config, identity=identity, out=tmp_path / "restored",
        published=tmp_path / "out" / f"notes-{STAMP}.tar.gz.age",
    )


def decrypt_calls(age):
    return [argv for argv in age.calls if "--decrypt" in argv]


def test_history_restore_decrypts_with_the_identity_file(tmp_path, age, recorded):
    result = invoke(
        "restore", "-c", recorded.config, "--backup-id", 1, "--yes", "-d", recorded.out,
        "--identity-file", recorded.identity,
    )
    assert result.exit_code == 0, result.output
    assert (recorded.out / "data").read_text() == "data"
    assert f"Restored to: {recorded.out}" in result.output
    argv, = decrypt_calls(age)
    assert argv[:4] == ["age", "--decrypt", "-i", str(recorded.identity)]
    assert argv[-1] == str(recorded.published.resolve())


@pytest.mark.parametrize("chosen", ["explicit-id", "prompted"])
def test_history_restore_without_an_identity_fails_before_any_further_prompt(
    age, recorded, chosen
):
    args = ["--backup-id", 1] if chosen == "explicit-id" else []
    result = invoke("restore", "-c", recorded.config, *args, input="1\n")
    output = " ".join(result.output.split())
    assert result.exit_code == 2, result.output
    assert "--identity-file" in output
    assert f"{RECIPIENT}, {OTHER_RECIPIENT}" in output, "the error lists the recipients"
    assert ("Backup ID" in output) == (chosen == "prompted"), "only a missing id is prompted"
    assert "Restore destination" not in output and "Restore this backup?" not in output
    assert not decrypt_calls(age) and not recorded.out.exists()


def test_history_restore_with_a_wrong_identity_removes_the_destination(tmp_path, age, recorded):
    recorded.identity.write_text(identity_for("age1" + "q" * 58))
    result = invoke(
        "restore", "-c", recorded.config, "--backup-id", 1, "--yes", "-d", recorded.out,
        "--identity-file", recorded.identity,
    )
    assert result.exit_code == 1, result.output
    assert not recorded.out.exists(), "a failed restore leaves no destination, as today"
    assert [name for name in listing(tmp_path) if name.endswith(".tmp")] == []


def test_history_restore_refuses_the_other_options_key(tmp_path, age, recorded):
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    result = invoke(
        "restore", "-c", recorded.config, "--backup-id", 1, "--yes", "-d", recorded.out,
        "--encrypt-key-file", key, "--identity-file", recorded.identity,
    )
    assert result.exit_code == 2, result.output
    assert "--encrypt-key-file does not apply to backup 1" in " ".join(result.output.split())
    assert "use --identity-file" in " ".join(result.output.split())
    assert not decrypt_calls(age)


def test_identity_file_is_refused_for_a_record_that_is_not_age_encrypted(tmp_path, stamped):
    config = write_config(tmp_path, "timestamp=true\n", base=HISTORY)
    assert invoke("run", "-c", config, "-j", JOB).exit_code == 0
    identity = tmp_path / "identity.txt"
    identity.write_text(identity_for(RECIPIENT))
    out = tmp_path / "restored"
    result = invoke(
        "restore", "-c", config, "--backup-id", 1, "--yes", "-d", out, "--identity-file", identity,
    )
    assert result.exit_code == 2, result.output
    assert "--identity-file does not apply to backup 1: it is not encrypted with age" in (
        " ".join(result.output.split())
    )
    assert not out.exists()


def test_identity_file_is_refused_for_an_xtrabackup_record_and_names_the_key_option(tmp_path):
    root = tmp_path / "physical"
    full = root / "2026-12-01" / "Full_20261201"
    full.mkdir(parents=True)
    config = tmp_path / "config.toml"
    config.write_text('[history]\ndatabase="state/history.db"\n')
    info = {"kind": "xtrabackup", "backup_root": str(root), "binary": "xtrabackup"}
    History(Config(config).history).run(
        "db", "xtrabackup-full", lambda: BackupResult(full, 1, True), info,
    )
    identity = tmp_path / "identity.txt"
    identity.write_text(identity_for(RECIPIENT))
    result = invoke(
        "restore", "-c", config, "--backup-id", 1, "--yes", "-d", tmp_path / "out",
        "--identity-file", identity,
    )
    assert result.exit_code == 2, result.output
    assert "--identity-file does not apply to backup 1" in " ".join(result.output.split())
    assert "--encrypt-key-file" in result.output


def test_library_restore_of_an_age_record_without_an_identity_fails_before_the_destination(
    tmp_path, age, recorded
):
    record = History(Config(recorded.config).history).records()[0]
    with pytest.raises(BackupError, match="encrypted with age"):
        restore_record(record, recorded.out)
    assert not recorded.out.exists()


def test_archive_restore_recognises_age_data_by_content_and_needs_the_identity(
    tmp_path, age, recorded
):
    disguised = tmp_path / "copy.tar.gz"
    disguised.write_bytes(recorded.published.read_bytes())
    result = invoke("restore", "--archive", disguised, "-d", recorded.out)
    assert result.exit_code == 2, result.output
    assert "is encrypted with age" in " ".join(result.output.split())
    assert "--identity-file" in result.output
    assert not recorded.out.exists() and not decrypt_calls(age)

    result = invoke(
        "restore", "--archive", disguised, "-d", recorded.out, "--identity-file", recorded.identity
    )
    assert result.exit_code == 0, result.output
    assert (recorded.out / "data").read_text() == "data"
    assert decrypt_calls(age)[0][-1] == str(disguised)


def test_archive_restore_refuses_an_identity_for_a_plain_tar_whatever_its_name(
    tmp_path, age, recorded
):
    plain = tmp_path / "plain.tar.age"
    with tarfile.open(plain, "w") as tar:
        tar.add(tmp_path / "input" / "data", arcname="data")
    result = invoke(
        "restore", "--archive", plain, "-d", recorded.out, "--identity-file", recorded.identity
    )
    assert result.exit_code == 2, result.output
    assert "--identity-file does not apply to" in " ".join(result.output.split())
    assert "not encrypted with age" in " ".join(result.output.split())
    assert not recorded.out.exists() and not decrypt_calls(age)

    plain_restore = invoke("restore", "--archive", plain, "-d", recorded.out)
    assert plain_restore.exit_code == 0, plain_restore.output
    assert (recorded.out / "data").read_text() == "data", "plain tars restore as before"


def test_archive_restore_with_a_wrong_identity_extracts_nothing(tmp_path, age, recorded):
    recorded.identity.write_text(identity_for("age1" + "q" * 58))
    result = invoke(
        "restore", "--archive", recorded.published, "-d", recorded.out,
        "--identity-file", recorded.identity,
    )
    assert result.exit_code == 1, result.output
    assert not recorded.out.exists()


RESTORE_RULES = {
    "identity-with-backup": (
        ["--backup", "B", "--root", "B", "-d", "D", "--identity-file", "I"],
        "--identity-file does not apply to --backup; use --encrypt-key-file",
    ),
    "key-with-archive": (
        ["--archive", "A", "--encrypt-key-file", "K", "-d", "D"],
        "--encrypt-key-file does not apply to --archive; use --identity-file",
    ),
}


@pytest.mark.parametrize("case", RESTORE_RULES)
def test_each_restore_key_option_is_refused_where_it_does_not_apply(tmp_path, case):
    (tmp_path / "physical").mkdir()
    (tmp_path / "A.tar").write_bytes(b"")
    for name in ("key", "identity"):
        (tmp_path / name).write_text("x")
    paths = {
        "A": tmp_path / "A.tar", "B": tmp_path / "physical", "D": tmp_path / "out",
        "K": tmp_path / "key", "I": tmp_path / "identity",
    }
    args, message = RESTORE_RULES[case]
    result = invoke("restore", *[paths.get(arg, arg) for arg in args])
    assert result.exit_code == 2, result.output
    assert message in " ".join(result.output.split())
    assert not (tmp_path / "out").exists()


def test_identity_file_must_exist(tmp_path):
    archive = tmp_path / "a.tar"
    archive.write_bytes(b"")
    result = invoke("restore", "--archive", archive, "--identity-file", tmp_path / "missing")
    assert result.exit_code == 2, result.output
    assert "--identity-file" in result.output and "does not exist" in result.output


def test_a_gfs_moved_age_record_is_checked_against_its_ledger_checksum_before_decryption(
    tmp_path, monkeypatch, caplog
):
    env = Env(tmp_path)
    fake = AgeFake()
    plain = tmp_path / "plain.tar"
    with tarfile.open(plain, "w") as tar:
        member = tarfile.TarInfo("hello")
        member.size = 10
        tar.addfile(member, io.BytesIO(b"recover me"))
    unit = env.root / "BACKUP" / "files" / "a.tar.gz.age"
    unit.parent.mkdir(parents=True)
    fake(["age", "--encrypt", "-r", RECIPIENT, "-o", str(unit), str(plain)])
    info = {"kind": "file", "encryption": "age", "recipients": [RECIPIENT]}
    env._record(unit, info, "files", date.today() - timedelta(days=7), "file")
    env.file_unit("b.tar.gz", days_ago=0)
    assert env.run_cli().exit_code == 0
    moved = env.abs("NFS/daily/files/a.tar.gz.age")
    assert moved.exists() and not unit.exists(), "GFS moved the unit"
    record_id = env.query("SELECT id FROM backup_runs WHERE path=?", str(unit.resolve()))[0][0]
    identity = tmp_path / "identity.txt"
    identity.write_text(identity_for(RECIPIENT))
    monkeypatch.setattr(subprocess, "run", fake)

    out = tmp_path / "out"
    result = invoke(
        "restore", "--config", env.config_path, "--backup-id", record_id, "--yes", "-d", out,
        "--identity-file", identity,
    )
    assert result.exit_code == 0, result.output
    assert (out / "hello").read_text() == "recover me"
    assert f"Backup: {moved}" in result.output
    assert decrypt_calls(fake)[-1][-1] == str(moved)

    corrupt_in_place(moved)
    calls = len(decrypt_calls(fake))
    out2 = tmp_path / "out2"
    result = invoke(
        "restore", "--config", env.config_path, "--backup-id", record_id, "--yes", "-d", out2,
        "--identity-file", identity,
    )
    assert result.exit_code == 1, result.output
    assert "checksum mismatch" in caplog.text
    assert len(decrypt_calls(fake)) == calls, "age never sees a ciphertext that fails its checksum"
    assert not out2.exists()


AGE_PATH = "/usr/bin/age"


@pytest.fixture
def validating(age, monkeypatch):
    """``age`` is installed at AGE_PATH, and everything else is not."""
    monkeypatch.setattr(shutil, "which", lambda name: AGE_PATH if name == "age" else None)
    return age


def validate(tmp_path, job_lines=ENCRYPTED):
    config = write_config(tmp_path, job_lines, base=HISTORY)
    result = invoke("run", "--validate", "-c", config, "-j", JOB)
    return result, [line for line in result.output.splitlines() if "age" in line.lower()]


def test_validate_reports_the_age_binary_its_version_and_every_recipient(tmp_path, validating):
    result, lines = validate(tmp_path)
    assert result.exit_code == 0, result.output
    assert f"[OK] Executable: {AGE_PATH}" in lines
    assert "[OK] age version v1.1.1 (1.0 or newer is required)." in lines
    for recipient in KEYS:
        assert f"[OK] age recipient {recipient} is accepted by age." in lines
    assert validating.calls == [
        ["age", "--version"],
        *(["age", "--encrypt", "-r", recipient, "-o", "/dev/null"] for recipient in KEYS),
    ]
    for kwargs in validating.kwargs:
        assert kwargs["input"] == "", "the probe gets empty input, never the terminal"
        assert kwargs["timeout"] > 0, "a stuck age cannot hang --validate"


def test_validate_fails_without_age_and_runs_no_probe(tmp_path, validating, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    result, lines = validate(tmp_path)
    assert result.exit_code == 1, result.output
    assert "[FAIL] Required executable 'age' is missing or not executable in PATH." in lines
    assert validating.calls == []


@pytest.mark.parametrize("printed", ["v1.1.1", "1.0.0", "v1.2.0", "v1.4.0"])
def test_validate_accepts_both_forms_of_an_age_version(tmp_path, validating, printed):
    validating.version = printed
    result, lines = validate(tmp_path)
    assert result.exit_code == 0, result.output
    assert f"[OK] age version {printed} (1.0 or newer is required)." in lines


@pytest.mark.parametrize(
    "printed,message",
    [
        ("v0.2.0", "[FAIL] age version v0.2.0 is older than 1.0; upgrade age."),
        ("0.9.2", "[FAIL] age version 0.9.2 is older than 1.0; upgrade age."),
        ("(devel)", "[FAIL] Cannot read the age version from '(devel)'; 1.0 or newer is required."),
        ("", "[FAIL] Cannot read the age version from ''; 1.0 or newer is required."),
    ],
    ids=["v0.2.0", "0.9.2", "devel", "empty"],
)
def test_validate_fails_an_old_or_unreadable_age_version(tmp_path, validating, printed, message):
    validating.version = printed
    result, lines = validate(tmp_path)
    assert result.exit_code == 1, result.output
    assert message in lines
    assert len(validating.calls) == 1 + len(KEYS), "the recipients are still probed"


def test_validate_fails_a_recipient_that_age_rejects_and_checks_the_others(tmp_path, validating):
    validating.rejected = {OTHER_RECIPIENT}
    result, lines = validate(tmp_path)
    assert result.exit_code == 1, result.output
    assert f"[OK] age recipient {RECIPIENT} is accepted by age." in lines
    rejected = [
        line for line in lines
        if line.startswith(f"[FAIL] age recipient {OTHER_RECIPIENT} is rejected by age (exit 1): ")
    ]
    assert len(rejected) == 1 and "invalid checksum" in rejected[0], lines


def test_validate_stops_at_an_age_that_does_not_answer(tmp_path, validating):
    validating.hang = "--version"
    result, lines = validate(tmp_path)
    assert result.exit_code == 1, result.output
    assert any(
        line.startswith("[FAIL] age --version did not answer within") and "not checked" in line
        for line in lines
    ), lines
    assert validating.calls == [["age", "--version"]]


def test_validate_reports_a_recipient_probe_that_does_not_answer(tmp_path, validating):
    validating.hang = "--encrypt"
    result, lines = validate(tmp_path)
    assert result.exit_code == 1, result.output
    for recipient in KEYS:
        assert any(
            line.startswith(f"[FAIL] age recipient {recipient}: age did not answer within")
            for line in lines
        ), lines


def test_validate_runs_no_age_probe_for_a_plain_job_or_a_malformed_recipient(
    tmp_path, validating
):
    (tmp_path / "plain").mkdir()
    (tmp_path / "bad").mkdir()
    plain_result, _ = validate(tmp_path / "plain", "timestamp=true\n")
    assert plain_result.exit_code == 0, plain_result.output
    bad_result, _ = validate(tmp_path / "bad", "encrypt=true\n" + recipients(RECIPIENT.upper()))
    assert bad_result.exit_code == 1, bad_result.output
    assert "is not an age X25519 recipient" in bad_result.output
    assert validating.calls == []
