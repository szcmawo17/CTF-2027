"""Offline local installations. Only three fixed files ever cross the archive boundary."""
import json
import os
import secrets
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .local_storage import SetupError, check_private, create_private_directory, directory


DATABASE = "platform.sqlite3"
KEYS = ("django.key", "checker.key")
REPOSITORY = Path(__file__).resolve().parents[1]
# v1 = magic | salt | nonce | authenticated encryption of JSON line + SQLite.
MAGIC = b"CTF-LOCAL\x01"
MAX_METADATA = 16 * 1024
MAX_DATABASE = 64 * 1024**2
MAX_CIPHERTEXT = MAX_METADATA + 1 + MAX_DATABASE + 16  # JSON newline, data and GCM tag
MAX_ARCHIVE = len(MAGIC) + 16 + 12 + MAX_CIPHERTEXT


def external_path(path, *, new=False):
    if not path.is_absolute() or path.is_symlink() or path.is_junction():
        raise SetupError("Use an absolute path outside the repository, without links.")
    path = path.resolve()
    if path.is_relative_to(REPOSITORY) or not path.parent.is_dir():
        raise SetupError("Choose an existing parent directory outside the repository.")
    if new and path.exists():
        raise SetupError("Destination exists. Choose a new path. Nothing was overwritten.")
    return path


@contextmanager
def staging_directory(parent=None):
    """Keep the plaintext in a private, disposable installation until all checks pass."""
    with tempfile.TemporaryDirectory(dir=parent, prefix="ctf-recovery-") as temp:
        stage = external_path(Path(temp) / "installation", new=True)
        create_private_directory(stage)
        yield stage


def snapshot(stage):
    """Copy one committed SQLite snapshot, including any committed WAL pages."""
    root = directory()
    source = root / DATABASE
    check_private(source)
    if not source.is_file():
        raise SetupError("Local database missing.")
    for name in KEYS:
        check_private(root / name)
        if (root / name).stat().st_size > 1024:
            raise SetupError("Invalid local key file.")
        (stage / name).write_bytes((root / name).read_bytes())
    deadline = time.monotonic() + 60

    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise SetupError("Snapshot timed out. Stop other writers and retry.")

    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        pages = src.execute("PRAGMA page_count").fetchone()[0]
        size = src.execute("PRAGMA page_size").fetchone()[0]
        if pages * size > MAX_DATABASE:
            raise SetupError("Database exceeds the 64 MiB archive limit.")
        with closing(sqlite3.connect(stage / DATABASE)) as dst:
            src.backup(dst, pages=128, progress=progress)


def _cipher(password, salt):
    # Fixed costs, never selected by the input file.
    kdf = Scrypt(salt=salt, length=32, n=2**16, r=8, p=2)
    return AESGCM(kdf.derive(password.encode("utf-8")))


def _open_archive(path, password):
    if not path.is_file() or path.stat().st_size > MAX_ARCHIVE:
        raise SetupError("Expected a regular local archive within the size limit.")
    with path.open("rb") as stream:
        magic = stream.read(len(MAGIC))
        salt = stream.read(16)
        nonce = stream.read(12)
        ciphertext = stream.read(MAX_CIPHERTEXT + 1)
    if (magic != MAGIC or len(salt) != 16 or len(nonce) != 12
            or not 16 < len(ciphertext) <= MAX_CIPHERTEXT):
        raise SetupError("Unsupported or incomplete backup.")
    try:
        return _cipher(password, salt).decrypt(nonce, ciphertext, MAGIC)
    except InvalidTag:
        raise SetupError("Backup authentication failed. Check the passphrase and archive.") from None


def write_archive(stage, destination, password, report):
    metadata = {
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "keys": {name: (stage / name).read_bytes().decode("ascii") for name in KEYS},
        "report": report,
    }
    header = json.dumps(metadata).encode()
    if len(header) > MAX_METADATA or (stage / DATABASE).stat().st_size > MAX_DATABASE:
        raise SetupError("Installation exceeds the archive size limit.")
    payload = header + b"\n" + (stage / DATABASE).read_bytes()
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    encrypted = _cipher(password, salt).encrypt(nonce, payload, MAGIC)
    with staging_directory(destination.parent) as temp:
        output = temp / "backup.ctfbak"
        with output.open("xb") as stream:
            stream.write(MAGIC + salt + nonce)
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        del encrypted
        if _open_archive(output, password) != payload:
            raise SetupError("Backup read-back failed.")
        # Windows rename and POSIX hard link both fail if the destination appeared.
        if os.name == "nt":
            output.rename(destination)
        else:
            os.link(output, destination)
    return metadata["created"]


def unpack_archive(stage, archive, password):
    # Authenticate before writing any plaintext or opening the recovered database.
    payload = _open_archive(archive, password)
    end = payload.find(b"\n", 0, MAX_METADATA + 1)
    if end < 0 or len(payload) - end - 1 > MAX_DATABASE or not payload.startswith(b"SQLite format 3\x00", end + 1):
        raise SetupError("Invalid backup contents.")
    try:
        metadata = json.loads(payload[:end])
        created = datetime.fromisoformat(metadata["created"]).isoformat()
        report = metadata["report"]
        for name in KEYS:
            (stage / name).write_bytes(metadata["keys"][name].encode("ascii"))
        (stage / DATABASE).write_bytes(memoryview(payload)[end + 1:])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SetupError("Invalid backup metadata.") from None
    return created, report


def publish_installation(stage, target):
    """Publish only a verified, closed database and its original keys."""
    if os.name == "nt":
        stage.rename(target)
    else:
        # POSIX rename can replace an existing empty directory. Reserve it first.
        create_private_directory(target)
        for name in (DATABASE, *KEYS):
            os.link(stage / name, target / name)
