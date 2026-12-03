# File and directory backups with tar

A file job archives the files and directories listed in a template file into a
tar, tar.gz or tar.zst archive, with gitignore-style exclusion templates. It can
encrypt the archive to age recipients. This page covers its keys, encryption,
exclusions, the dry run and restoring an archive.

Part of the [bdbackup documentation](../README.md).

A file job archives the paths listed in a template file (one per line, `#` for
comments, whitespace allowed):

```text
# files.template
Documents
Videos
data/projects
```

## Configuration keys

| Key | Description |
|-----|-------------|
| `template_filename` | Template file listing paths to archive |
| `backup_dst` | Destination archive path (without extension) |
| `chdir` | Source path: resolve template paths and relative excludes against it |
| `format` | Archive format: `tar`, `tar.gz`, `tar.zst` (Python 3.14+) |
| `exclude` | Exact paths to exclude |
| `exclude_pattern` | Glob patterns to exclude |
| `exclude_templates` | Named exclusion templates, e.g. `["python-dev"]` |
| `follow_symlinks` | Follow symbolic links when archiving (default: `false`) |
| `timestamp` | Write `<dst>-<UTC YYYY-MM-DD-HHMMSS><ext>` instead of replacing one archive; an existing name is never overwritten (default: `false`) |
| `encrypt` | Encrypt the archive to age recipients and publish only the ciphertext (default: `false`); see [Encryption](#encryption) |
| `age_recipients` | Array of age X25519 recipients (`age1…`). Required with `encrypt = true` and refused without it |

Without `timestamp`, every run replaces the same archive, so only the newest
run stays restorable. With it, each run writes a new archive such as
`daily-2026-09-29-020000.tar.gz`, and a run that would reuse an existing name
fails instead. File jobs that GFS rotates set `timestamp = true`.

## Copy the archive to an SSH server

With `[history]` and `timestamp = true`, add a `copy` table to the job.

```toml
[files-daily.copy]
destination = "ssh://backup@vault.example.com/srv/bdbackup/files-daily"
method = "rsync"
```

For server setup, verification and retries, see the [SSH copy guide](README_COPY.md).

## Encryption

An encrypted file job publishes only ciphertext. bdbackup encrypts the archive
to one or more age public keys before it publishes anything, so `backup_dst`,
GFS stages and the SSH copy never hold a readable archive. The backup host needs
only the public keys. It never holds the identity (the private key).

bdbackup runs the system `age` binary, version 1.0 or newer, from `PATH`. Install
it with `brew install age` on macOS, `apt install age` on Debian 12 and Ubuntu
22.04 or newer, and from EPEL on RHEL-family systems.

Create the key pair once, on a machine you trust:

```bash
age-keygen -pq=false -o backup-identity.txt
# Public key: age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p
```

`-pq=false` matters: age 1.3 and newer make post-quantum keys (`age1pq1…`) by
default, and bdbackup 0.7.6 accepts classic X25519 keys only. Ubuntu's age 1.0
and 1.1 cannot use post-quantum keys. They make classic keys and do not know the
flag, so leave it out there. age 1.3 and newer print `age: warning: the encrypted
file could be decrypted by a future quantum computer` when they work with a
classic key. That is expected and not an error.

Keep `backup-identity.txt` off the backup host. It is the only way to read the
backups. A passphrase-protected identity works too: `age` asks for the
passphrase on the terminal. Put the public key in the job:

```toml
[notes]
type = "file"
template_filename = "notes.template"
chdir = "source"
backup_dst = "archives/notes"
format = "tar.gz"
timestamp = true
encrypt = true
age_recipients = ["age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"]
```

- `encrypt = true` needs `age_recipients`, and `age_recipients` needs
  `encrypt = true`. A job with only one of them is refused, so a typo cannot
  silently produce a plain archive.
- Each recipient is an `age1…` key in lower case, listed once. Any one of the
  matching identities opens the archive. Add a second recipient for recovery,
  with its identity kept offline. Post-quantum (`age1pq1…`), SSH, plugin and
  file recipients are not supported, and a post-quantum key is refused with a
  message that names `-pq=false`.
- The recipients are public. They may appear in the configuration, in process
  arguments and in history.

The published name gains `.age`: `archives/notes-2026-12-03-020000.tar.gz.age`.
The lock file name does not change. GFS and the SSH copy work as for any file
job, with `timestamp = true`, and handle only the `.age` file.

### What a run does

1. bdbackup builds the tar in a hidden staging file next to the destination
   (mode 0600) and reads it back in full, as for any file job.
2. It encrypts the tar into a second hidden staging file in the same
   directory, with `age --encrypt -r KEY … -o STAGING TAR`. A failure of `age`
   fails the run with its message.
3. It checks the result: the age version line, one X25519 stanza per
   recipient, and data after the header. It then syncs the file and renames it
   to the final name. An existing stamped name is never replaced.
4. It removes both staging files, on success and on failure.

The destination needs room for the tar and the ciphertext at once. A crash such
as SIGKILL or a power loss can leave the hidden plaintext staging file behind. Look
for leftover `.<name>.*.tmp` files in the destination directory and remove them.
bdbackup promises no secure erasure.

History records the run as encrypted, the SHA-256 of the `.age` file, and the
recipients. Turning encryption on does not remove older plaintext archives, in
the destination, in GFS stages or on an SSH server. Delete them yourself.

### Verification

`--verify`, the default, checks only the header of the published `.age` file,
because the backup host cannot decrypt it. The tar was already read in full
before it was encrypted. A full check of a published archive is a restore with
the identity.

`bdbackup run -c config.toml -j notes --validate` reports the `age`
executable and its version, and checks each recipient by having `age` encrypt
empty input to it. A malformed recipient is a FAIL line and exit 1. `--dry-run`
adds `Would encrypt to N age recipient(s): <archive>.age`.

### Restore an encrypted archive

Give the identity file with `--identity-file`, as for `age -i`:

```bash
bdbackup restore -c config.toml --backup-id 12 -d /restore/notes-12 \
  --identity-file backup-identity.txt
bdbackup restore --archive notes-2026-12-03-020000.tar.gz.age -d /restore/notes \
  --identity-file backup-identity.txt
```

- From history, the record says that it is age-encrypted. Without
  `--identity-file` the restore fails before any prompt or confirmation and lists
  the recipients. A record that is not age-encrypted refuses the option.
- With `--archive`, bdbackup tells age data by its first bytes, never by the
  file name. An archive that starts with the age header needs `--identity-file`.
  A plain tar refuses it.
- `age` decrypts into a hidden 0600 file next to the destination, and only
  after it exits 0, which means the whole stream authenticated, is that file
  extracted with the usual safe filters. A wrong key, tampering or truncation
  makes `age` fail and nothing is extracted. The file is removed in every case.
  The restore needs free space next to the destination for one decrypted tar.
- A unit that GFS manages is checked against its recorded checksum first, as
  ciphertext, before `age` sees it.
- `--encrypt-key-file` is for xtrabackup backups only. Each option is refused
  where it does not apply, and the message names the other one.

To read an archive without bdbackup, for example after the host is lost, only
`age` and `tar` are needed:

```bash
age -d -i backup-identity.txt notes-2026-12-03-020000.tar.gz.age | tar -tz
```

Use `tar -t` for a plain tar. Replace `-t` with `-x` to extract into an empty
directory.

## Dry run

List what a job would archive without writing it:

```bash
bdbackup run -c config.toml -j files-daily --dry-run
```

It prints the archive it would create (`Dry run; would create: <archive>`) and
logs each entry it would archive at INFO level on stderr
(`Would back up: <path> -> <member>`), which `--logging WARNING` or `ERROR`
hides. An encrypted job also prints `Would encrypt to N age recipient(s): <archive>.age`.

## History restore

File archives are extracted into the selected directory with the existing
safe extraction filters.

Restore any file archive, with or without history:

```bash
bdbackup restore --archive /backup/files/daily.tar -d /restore/here
```

An age-encrypted archive also needs `--identity-file`; see
[Restore an encrypted archive](#restore-an-encrypted-archive).

When the archive is a pgBackRest export, `restore --archive` also prints the pgBackRest
restore command; see
[When the repository host is lost](README_PGBACKREST.md#when-the-repository-host-is-lost).

## Exclusion templates

`exclude_templates` applies named bundles of gitignore-style exclusion
patterns so you don't have to repeat common artifact rules:

```toml
exclude_templates = ["python-dev"]
```

The built-in `python-dev` template skips `__pycache__/`, `*.py[cod]`, `.venv/`,
`venv/`, `uv.lock`, `Pipfile.lock`, `poetry.lock`, `*.egg-info/`, `build/`,
`dist/`, and common tool caches (`.mypy_cache/`, `.pytest_cache/`,
`.ruff_cache/`, `.tox/`, ...). Templates combine with `exclude` and
`exclude_pattern`.

Patterns use gitignore-style syntax: `*.pyc` matches at any depth, a trailing
`/` matches directories only, patterns containing a `/` (e.g.
`tests/containers/*img`) match that path at any depth, a leading `/` anchors to
the root, and `!` negates a previous pattern.

Custom templates are plain Python files in `~/.config/bdbackup/templates/`
(honours `$XDG_CONFIG_HOME` and `$BDBACKUP_CONFIG_DIR`) that self-register —
no existing code needs to change to add one:

```python
# ~/.config/bdbackup/templates/go_dev.py
from bdbackup.templates import ExclusionTemplate

TEMPLATE = ExclusionTemplate(
    name="go-dev",
    patterns=("vendor/", "vendor/**", "*.test", "go.work"),
    description="Go development artifacts",
)
```
