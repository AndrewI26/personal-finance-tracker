"""Symmetric encryption helpers for sensitive tokens stored at rest."""

from cryptography.fernet import Fernet


class TokenCipher:
    """Encrypts and decrypts Plaid access tokens using Fernet authenticated encryption."""

    def __init__(self, key: str) -> None:
        self._fernet = Fernet(key.encode("ascii"))

    def encrypt(self, plaintext: str) -> str:
        """Encrypt a plaintext token into a URL-safe base64 string."""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt a previously encrypted token string."""
        return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")

    @staticmethod
    def generate_key() -> str:
        """Generate a new base64-encoded 32-byte Fernet key."""
        return Fernet.generate_key().decode("ascii")
