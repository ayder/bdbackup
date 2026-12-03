"""The documents explain age encryption of file jobs, and their example is runnable."""

import re
import subprocess
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from bdbackup.age import check_settings
from bdbackup.cli import main

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
FILE_GUIDE = (ROOT / "docs" / "README_FILE.md").read_text()
COPY_GUIDE = (ROOT / "docs" / "README_COPY.md").read_text()
EXAMPLE = (ROOT / "config.toml.example").read_text()


def section(text, heading):
    found = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    assert found, f"missing a '## {heading}' section"
    return found[1]


def section_between(text, start, end):
    return text[text.index(start):text.index(end)]


def flat(text):
    return " ".join(text.split())


def paragraph(text, term):
    """The paragraph holding ``term``, on one line (the documents wrap their text)."""
    return flat(next(p for p in text.split("\n\n") if term in flat(p)))


def test_file_guide_lists_the_keys_and_covers_the_encryption_workflow():
    for key in ("encrypt", "age_recipients"):
        assert re.search(rf"^\| `{key}` \|", FILE_GUIDE, re.M), f"the key table lacks {key}"
    text = flat(section(FILE_GUIDE, "Encryption"))
    for term in (
        "age-keygen",
        "encrypt = true",
        "age_recipients",
        ".tar.gz.age",
        "brew install age",
        "apt install age",
        "off the backup host",
        "second recipient",
        "staging",
        "SIGKILL",
        "does not remove older plaintext",
        "header",
        "--validate",
        "--identity-file",
        "--archive",
        "first bytes",
        "age -d -i",
        "tar -t",
    ):
        assert term in text, f"the Encryption section of README_FILE must mention {term!r}"


def test_file_guide_makes_classic_keys_and_explains_why():
    section_text = section(FILE_GUIDE, "Encryption")
    assert "age-keygen -pq=false -o backup-identity.txt" in section_text
    why = paragraph(section_text, "post-quantum")
    for term in ("1.3", "age1pq1", "classic", "1.0", "1.1", "future quantum computer"):
        assert term in why, f"the post-quantum paragraph must mention {term!r}"
    assert "age-keygen -o backup-identity.txt" not in section_text


def test_documented_encryption_example_dry_runs_without_age(tmp_path, monkeypatch):
    snippet = re.search(r"^```toml\n(.*?)^```", section(FILE_GUIDE, "Encryption"), re.M | re.S)
    assert snippet, "the Encryption section must show a complete TOML example"
    example = tomllib.loads(snippet[1])
    name, job = next((n, j) for n, j in example.items() if j.get("type") == "file")
    assert job["encrypt"] is True and job["timestamp"] is True
    source = tmp_path / job["chdir"]
    source.mkdir()
    (source / "payload").write_text("fixture")
    (tmp_path / job["template_filename"]).write_text("payload\n")
    config = tmp_path / "config.toml"
    config.write_text(snippet[1])

    def unexpected(*args, **kwargs):
        raise AssertionError("the documented dry run launched an external command")

    monkeypatch.setattr(subprocess, "run", unexpected)
    result = CliRunner().invoke(main, ["run", "-c", str(config), "-j", name, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert f"Would encrypt to {len(job['age_recipients'])} age recipient(s): " in result.output
    assert ".tar.gz.age" in result.output


def test_copy_guide_says_an_encrypted_file_job_sends_only_ciphertext():
    at_rest = paragraph(COPY_GUIDE, "encryption at rest")
    for term in ("encrypt = true", "ciphertext", "README_FILE.md#encryption"):
        assert term in at_rest, f"the at-rest paragraph must mention {term!r}"
    assert "bdbackup sends the archive as-is and" not in COPY_GUIDE


def test_example_config_documents_the_encryption_keys_with_a_valid_recipient():
    block = section_between(EXAMPLE, "[files-daily]", "[mysql-dump]")
    assert "# encrypt = true" in block
    recipients = re.search(r'^# age_recipients = (\[.*\])$', block, re.M)
    assert recipients, "the file job must show an age_recipients line"
    assert check_settings(True, tomllib.loads(f"r = {recipients[1]}")["r"])
    for term in ("age-keygen -pq=false", "identity", "--identity-file", "ciphertext", ".age"):
        assert term in block, f"the file job comments must mention {term!r}"
    assert "age-keygen -o" not in block


@pytest.mark.parametrize(
    "line",
    [
        "bdbackup restore  -c CONFIG [--backup-id N] [--job JOB] [-y] [-d DIR]"
        " [--encrypt-key-file KEY] [--identity-file IDENTITY]",
        "bdbackup restore  --archive ARCHIVE -d DIR [--identity-file IDENTITY]",
    ],
)
def test_readme_synopsis_shows_the_identity_file_option(line):
    assert line in README


def test_readme_names_age_as_a_dependency_and_explains_its_verification_and_restore():
    dependencies = paragraph(README, "system dependencies")
    assert "`age`" in dependencies and "encrypted file jobs" in dependencies
    assert "README_FILE.md#encryption" in README
    verified = paragraph(README, "`--no-verify` skips")
    assert "age header" in verified and "restore with the identity" in verified
    assert "An age-encrypted file backup also needs `--identity-file`" in flat(README)
    assert "`age --version`" in paragraph(README, "`--validate` cannot be combined")


def test_restore_help_describes_the_identity_file_option():
    result = CliRunner().invoke(main, ["restore", "--help"], terminal_width=200)
    text = flat(result.output)
    assert "--identity-file" in text and "age -i" in text and "passphrase" in text
    assert "an age-encrypted one also needs --identity-file" in text
