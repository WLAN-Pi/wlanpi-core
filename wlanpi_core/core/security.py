"""Security manager for encryption keys and shared secrets."""

import os
import secrets
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from wlanpi_core.constants import ENCRYPTION_KEY_FILE, SECRETS_DIR, SHARED_SECRET_FILE
from wlanpi_core.core.logging import get_logger

log = get_logger(__name__)


class SecurityInitError(Exception):
    """Raised when security initialization fails."""


class SecurityManager:
    """Manage encryption keys and shared secrets on disk."""

    def __init__(self) -> None:
        self.secrets_path = Path(SECRETS_DIR)
        self._fernet: Fernet | None = None
        try:
            if not self._wait_for_filesystem_ready():
                raise SecurityInitError("Filesystem not ready after maximum retries")

            self._setup_secrets_directory()
            self.shared_secret = self._setup_shared_secret()
            self._setup_encryption_key()
            log.debug("Security initialization complete")
        except Exception as e:
            log.exception(f"Security initialization failed: {e}")
            raise SecurityInitError(f"Failed to initialize security: {e}") from None

    def _wait_for_filesystem_ready(
        self, max_retries: int = 5, retry_delay: float = 2.0
    ) -> bool:
        """Wait for filesystem to be ready for write operations."""
        for attempt in range(max_retries):
            try:
                self.secrets_path.mkdir(mode=0o700, parents=True, exist_ok=True)

                self.secrets_path.stat()

                test_file = self.secrets_path / f".test_{os.getpid()}_{attempt}"
                try:
                    test_data = os.urandom(16)
                    test_file.write_bytes(test_data)
                    read_data = test_file.read_bytes()

                    try:
                        test_file.unlink()
                    except OSError:
                        pass

                    if read_data == test_data:
                        log.debug(f"Filesystem ready after {attempt + 1} attempts")
                        return True
                except Exception as e:
                    try:
                        if test_file.exists():
                            test_file.unlink()
                    except OSError:
                        pass
                    log.debug(f"Write test failed: {e}")

                if attempt < max_retries - 1:
                    log.warning(
                        f"Filesystem not ready, attempt {attempt + 1}/{max_retries}, waiting {retry_delay}s"
                    )
                    time.sleep(retry_delay)

            except Exception as e:
                log.debug(f"Filesystem check failed: {e}")
                if attempt < max_retries - 1:
                    time.sleep(retry_delay)

        log.error("Filesystem not ready after all retries")
        return False

    def _setup_secrets_directory(self) -> None:
        """Create and secure secrets directory."""
        try:
            self.secrets_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        except Exception as e:
            log.exception(f"Failed to create secrets directory: {e}")
            raise

    def _setup_shared_secret(self) -> bytes:
        """Generate or load the HMAC shared secret.

        Root-only by design: only root (core itself, and the ``getjwt`` CLI)
        may read it. Clients authenticate with a JWT minted via ``getjwt``.
        """
        secret_path = self.secrets_path / SHARED_SECRET_FILE
        secrets_dir = self.secrets_path

        try:
            dir_stat = secrets_dir.stat()
            if (
                dir_stat.st_uid != 0
                or dir_stat.st_gid != 0
                or dir_stat.st_mode & 0o777 != 0o700
            ):
                os.chown(str(secrets_dir), 0, 0)
                secrets_dir.chmod(0o700)
                log.debug("Updated secrets directory permissions")

            if not secret_path.exists():
                secret = secrets.token_bytes(32)
                secret_path.write_bytes(secret)
                os.chown(str(secret_path), 0, 0)
                secret_path.chmod(0o600)
                log.debug("Generated new shared secret")
            else:
                stat = secret_path.stat()
                if stat.st_uid != 0 or stat.st_gid != 0:
                    os.chown(str(secret_path), 0, 0)
                    log.debug("Updated secret file ownership to root:root")
                if stat.st_mode & 0o777 != 0o600:
                    secret_path.chmod(0o600)
                    log.debug("Updated secret file permissions to 0o600")
                secret = secret_path.read_bytes()
                if not secret:
                    log.warning("Shared secret file is empty, regenerating...")
                    secret = secrets.token_bytes(32)
                    secret_path.write_bytes(secret)
                    os.chown(str(secret_path), 0, 0)
                    secret_path.chmod(0o600)
                    log.debug("Regenerated shared secret")
                else:
                    log.debug("Loaded existing shared secret")

            return secret

        except Exception as e:
            log.exception(f"Failed to setup shared secret: {e}")
            raise

    def _setup_encryption_key(self) -> None:
        """Generate or load Fernet encryption key."""
        key_path = self.secrets_path / ENCRYPTION_KEY_FILE

        try:
            if not key_path.exists():
                key = Fernet.generate_key()
                key_path.write_bytes(key)
                key_path.chmod(0o600)
                log.debug("Generated new encryption key")
            else:
                if key_path.stat().st_mode & 0o777 != 0o600:
                    key_path.chmod(0o600)
                    log.debug("Updated encryption key file permissions to 0o600")
                key = key_path.read_bytes()
                if not key:
                    log.warning("Encryption key file is empty, regenerating...")
                    key = Fernet.generate_key()
                    key_path.write_bytes(key)
                    key_path.chmod(0o600)
                    log.debug("Regenerated encryption key")
                else:
                    try:
                        test_fernet = Fernet(key)
                        test_fernet.decrypt(test_fernet.encrypt(b"test"))
                        log.debug("Loaded existing encryption key")
                    except Exception:
                        log.warning("Encryption key file is corrupted, regenerating...")
                        key = Fernet.generate_key()
                        key_path.write_bytes(key)
                        key_path.chmod(0o600)
                        log.debug("Regenerated encryption key")

            self._fernet = Fernet(key)

        except Exception as e:
            log.exception(f"Failed to setup encryption key: {e}")
            raise

    @property
    def fernet(self) -> Fernet:
        """Get initialized Fernet instance."""
        if not self._fernet:
            raise SecurityInitError("Fernet not initialized")
        return self._fernet

    def encrypt(self, data: bytes) -> bytes:
        """Encrypt data using Fernet."""
        return self.fernet.encrypt(data)

    def decrypt(self, data: bytes) -> bytes:
        """Decrypt data using Fernet."""
        return self.fernet.decrypt(data)


ENCRYPTED_KEY_PREFIX = "fernet:"


def load_fernet() -> Fernet:
    """Load the existing Fernet key from the secrets directory.

    For code that runs without a SecurityManager, such as Alembic revisions.

    Raises:
        SecurityInitError: the key file is missing, empty or invalid.
    """
    key_path = Path(SECRETS_DIR) / ENCRYPTION_KEY_FILE
    try:
        return Fernet(key_path.read_bytes())
    except (OSError, ValueError) as e:
        raise SecurityInitError(f"Cannot load encryption key {key_path}: {e}") from None


def seal_signing_key(key: str, fernet: Fernet | None) -> str:
    """Return the stored form of a signing key: encrypted when fernet is given."""
    if fernet is None:
        return key
    return ENCRYPTED_KEY_PREFIX + fernet.encrypt(key.encode("utf-8")).decode("ascii")


def open_signing_key(stored: str, fernet: Fernet | None) -> str:
    """Return the signing key from its stored form (plaintext passes through).

    Raises:
        SecurityInitError: the key is encrypted and fernet is None or wrong.
    """
    if not stored.startswith(ENCRYPTED_KEY_PREFIX):
        return stored
    if fernet is None:
        raise SecurityInitError("Signing key is encrypted but no key is loaded")
    try:
        sealed = stored.removeprefix(ENCRYPTED_KEY_PREFIX).encode("ascii")
        return fernet.decrypt(sealed).decode("utf-8")
    except InvalidToken:
        raise SecurityInitError("Signing key does not decrypt with this key") from None
