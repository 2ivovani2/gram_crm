"""Versioned Fernet envelope, matching Hello's pure TokenKeyring format."""
import json
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken


@dataclass(frozen=True)
class TokenKeyring:
    keys: dict[int, Fernet]
    current_version: int

    @classmethod
    def parse(cls, value: str) -> "TokenKeyring":
        try:
            keys = {int(version): Fernet(key.encode()) for version, key in json.loads(value).items()}
            if not keys or min(keys) < 1:
                raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("PARTNERS_TOKEN_ENCRYPTION_KEYS is invalid") from exc
        return cls(keys, max(keys))

    def encrypt(self, value: str) -> str:
        return f"v{self.current_version}:" + self.keys[self.current_version].encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        try:
            prefix, encrypted = value.split(":", 1)
            if not prefix.startswith("v"):
                raise ValueError
            return self.keys[int(prefix.removeprefix("v"))].decrypt(encrypted.encode()).decode()
        except (ValueError, KeyError, InvalidToken) as exc:
            raise ValueError("Unable to decrypt Partners secret") from exc
