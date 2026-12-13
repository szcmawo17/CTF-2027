"""Operator-owned storage for the managed localhost installation."""
import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet


class SetupError(Exception):
    """Fixed operator messages only. Do not include key material or SDK messages."""


def directory():
    default = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CTF-Platform"
    root = Path(os.environ.get("CTF_LOCAL_HOME", default))
    if not root.is_absolute() or root.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        raise SetupError("CTF_LOCAL_HOME must be an absolute path outside the repository.")
    return root.resolve()


def windows_acl(path, *, create=False):
    import win32api
    import win32con
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    owner = security.GetTokenInformation(token, security.TokenUser)[0]
    if create:
        acl = security.ACL()
        inherit = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
        acl.AddAccessAllowedAceEx(security.ACL_REVISION, inherit, win32con.GENERIC_ALL, owner)
        flags = security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION
        security.SetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT, flags, None, None, acl, None)
    descriptor = security.GetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION)
    acl = descriptor.GetSecurityDescriptorDacl()
    if not acl or not acl.GetAceCount() or any(acl.GetAce(i)[2] != owner for i in range(acl.GetAceCount())):
        raise SetupError("Restrict the Windows ACL to the operator account.")


def check_private(path):
    if path.is_symlink() or not path.exists():
        raise SetupError("Local configuration missing. Use init for a new installation or restore a backup.")
    if os.name == "nt":
        windows_acl(path)
    elif path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise SetupError("Restrict platform files to the operator account.")


def create_private_directory(root, *, parents=False):
    root.mkdir(mode=0o700, parents=parents, exist_ok=False)
    if os.name == "nt":
        windows_acl(root, create=True)
    check_private(root)


def initialize():
    root = directory()
    if not root.exists():
        create_private_directory(root, parents=True)
    check_private(root)
    if not any(root.iterdir()):
        for name, value in (("django.key", secrets.token_hex(48).encode()), ("checker.key", Fernet.generate_key())):
            with os.fdopen(os.open(root / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
                file.write(value)
    load_keys()


def load_keys():
    root = directory()
    for path in (root, root / "django.key", root / "checker.key"):
        check_private(path)
    try:
        secret = (root / "django.key").read_text(encoding="ascii").strip()
        checker = (root / "checker.key").read_bytes().strip()
        Fernet(checker)
        if len(secret) < 64 or len(set(secret)) < 10 or secret.startswith("django-insecure-"):
            raise ValueError
    except (OSError, ValueError):
        raise SetupError("Invalid local keys. Restore the original key pair.") from None
    return secret
