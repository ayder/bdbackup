"""Host-side witnesses for the SSH Docker harness without executing Docker."""

import subprocess
from pathlib import Path

import pytest

from bdbackup.age import RECIPIENT
from scripts import integration_ssh_copy as harness
from tests.age_fake import RECIPIENT as SAMPLE


def test_wheel_source_hash_covers_python_shell_and_packaging(tmp_path):
    package = tmp_path / "bdbackup"
    package.mkdir()
    files = [package / "copy.py", package / "_ssh_status.sh", tmp_path / "pyproject.toml"]
    for path in files:
        path.write_text(path.name)
    baseline = harness.source_hash(tmp_path)
    assert len(baseline) == 64, "the wheel needs a source fingerprint"
    for path in files:
        original = path.read_text()
        path.write_text(original + "\nchange")
        assert harness.source_hash(tmp_path) != baseline, f"{path.name} must affect provenance"
        path.write_text(original)
    (package / "copy.pyc").write_bytes(b"generated")
    assert harness.source_hash(tmp_path) == baseline


@pytest.fixture
def docker(monkeypatch):
    calls = []
    state = {"label": "candidate"}
    monkeypatch.setattr(harness, "source_hash", lambda: "candidate")
    monkeypatch.setattr(harness.shutil, "which", lambda name: "/fixture/docker")

    def run(argv, **kwargs):
        calls.append(tuple(argv))
        if tuple(argv[1:3]) == ("image", "inspect"):
            return subprocess.CompletedProcess(argv, 0, state["label"] + "\n", "")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    return calls, state


def test_full_gate_checks_and_runs_both_docker_images(docker):
    calls, _ = docker
    harness.run_integration()
    assert [command[1] for command in calls] == ["image", "run", "image", "run"]
    for command, ubuntu in zip(calls[1::2], harness.FIXTURES, strict=True):
        assert command[-2:] == ("--inside-integration", ubuntu)
        assert command[command.index("--network") + 1] == "none"


def test_one_case_can_run_on_one_fixture(docker):
    calls, _ = docker
    harness.run_integration(case="checksum", ubuntu="24.04")
    assert len(calls) == 2, "one case on one image needs one inspect and one run"
    assert calls[-1][-4:] == ("--inside-integration", "24.04", "--case", "checksum")


def test_stale_image_is_rejected_before_running_a_container(docker):
    calls, state = docker
    state["label"] = "stale"
    with pytest.raises(SystemExit, match="other sources"):
        harness.run_integration()
    assert [command[1] for command in calls] == ["image"]


def test_assertions_print_pass_and_name_the_failure(capsys):
    harness.expect("the file is published", True)
    assert capsys.readouterr().out == "PASS: the file is published\n"
    with pytest.raises(AssertionError, match="the checksum matches"):
        harness.expect("the checksum matches", False)


def test_the_encrypted_case_is_part_of_the_gate_and_the_images_install_age():
    assert "encrypted" in harness.CASES
    dockerfile = Path(harness.__file__).parent / "docker" / "ssh-copy.Dockerfile"
    lines = dockerfile.read_text().splitlines()
    start = next(index for index, line in enumerate(lines) if "apt-get install" in line)
    block = [lines[start]]
    while block[-1].endswith("\\"):
        block.append(lines[start + len(block)])
    assert "age" in " ".join(block).replace("\\", " ").split(), "the images need the age package"


def test_the_stanza_types_of_an_age_header_are_read_up_to_the_mac_line():
    data = (
        b"age-encryption.org/v1\n-> X25519 abc\nAAAA\n-> X25519 def\nBBBB\n"
        b"-> grease-q 1\nCCCC\n--- mac\n\x00-> X25519 in the data\n--- not a header\n"
    )
    assert harness.header_stanzas(data) == ["X25519", "X25519", "grease-q"]


def test_the_recipient_of_an_identity_file_is_its_public_key_line():
    text = f"# created: 2026-12-03T10:00:00Z\n# public key: {SAMPLE}\nAGE-SECRET-KEY-1ABC\n"
    assert harness.recipient_of(text) == SAMPLE


def test_a_recipient_with_a_broken_checksum_still_passes_the_configuration_rules():
    broken = harness.break_checksum(SAMPLE)
    assert broken != SAMPLE and broken[:-1] == SAMPLE[:-1], "only the last character changes"
    assert RECIPIENT.fullmatch(broken), "bdbackup must reach the age probe, not its own rule"
