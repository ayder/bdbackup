"""Encrypting file-job archives to age recipients (spec 19): settings, names, flow, history."""

import pytest
from click.testing import CliRunner

from bdbackup.cli import main
from bdbackup.config import Config, ConfigError
from bdbackup.filebackup import FileBackup
from tests.age_fake import OTHER_RECIPIENT, RECIPIENT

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


def invoke(*args):
    return CliRunner().invoke(main, [str(a) for a in args])


def recipients(*values):
    return "age_recipients=[" + ",".join(f'"{value}"' for value in values) + "]\n"


UPPER = RECIPIENT.upper()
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
