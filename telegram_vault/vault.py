"""Authenticated encryption at rest; the key exists only in process memory."""

import json
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt


class VaultError(Exception):
    pass


def secure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise VaultError("Каталог данных должен принадлежать текущему пользователю и не быть ссылкой.")
    path.chmod(0o700)


def check_file(path: Path) -> None:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077):
        raise VaultError("Небезопасные права или ссылка вместо файла данных.")


def atomic_write(path: Path, data: bytes) -> None:
    if path.exists() or path.is_symlink():
        check_file(path)
    fd, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def data_lock(path: Path):
    import fcntl

    secure_directory(path)
    lock_path = path / "process.lock"
    if lock_path.exists() or lock_path.is_symlink():
        check_file(lock_path)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise VaultError("Эти данные уже использует другой процесс.") from None
        yield
    finally:
        os.close(fd)


class Vault:
    HEADER = b"CBV1"

    def __init__(self, root: Path, password: str, *, create: bool = False):
        secure_directory(root)
        self.root = root
        marker = root / "key.vault"
        exists = marker.exists() or marker.is_symlink()
        if exists:
            check_file(marker)
            envelope = marker.read_bytes()
            if len(envelope) < 48 or envelope[:4] != self.HEADER:
                raise VaultError("Повреждён файл хранилища.")
            salt = envelope[4:20]
        else:
            if not create:
                raise VaultError("Сначала выполните setup.")
            if len(password) < 16:
                raise VaultError("Используйте пароль не короче 16 символов, лучше длинную фразу.")
            if any(p.name != "process.lock" for p in root.iterdir()):
                raise VaultError("Для нового хранилища требуется пустой каталог данных.")
            salt = os.urandom(16)
        key = Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(password.encode())
        self._cipher = AESGCM(key)
        if exists:
            if self.decrypt(envelope[20:], "check") != b"telegram-message-vault-v1":
                raise VaultError("Неверный пароль или повреждённое хранилище.")
        else:
            atomic_write(marker, self.HEADER + salt + self.encrypt(b"telegram-message-vault-v1", "check"))

    def encrypt(self, data: bytes, purpose: str) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._cipher.encrypt(nonce, data, purpose.encode())

    def decrypt(self, data: bytes, purpose: str) -> bytes:
        try:
            if len(data) < 28:
                raise InvalidTag
            return self._cipher.decrypt(data[:12], data[12:], purpose.encode())
        except InvalidTag:
            raise VaultError("Неверный пароль или повреждённое хранилище.") from None

    def write_json(self, name: str, value: dict) -> None:
        encoded = json.dumps(value, ensure_ascii=False).encode()
        atomic_write(self.root / f"{name}.enc", self.encrypt(encoded, name))

    def read_json(self, name: str) -> dict:
        path = self.root / f"{name}.enc"
        check_file(path)
        return json.loads(self.decrypt(path.read_bytes(), name))
