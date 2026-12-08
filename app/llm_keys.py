import re
from time import time
from typing import Literal

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, Field, SecretStr, field_validator

from .auth_store import connect
from .config import Settings


Provider = Literal["deepseek", "polza"]


class LLMKeyRequest(BaseModel):
    provider: Provider
    api_key: SecretStr = Field(description="Provider API key, 5–512 printable ASCII characters after trimming")

    @field_validator("api_key")
    @classmethod
    def validate_key(cls, value: SecretStr) -> SecretStr:
        key = value.get_secret_value().strip()
        if not re.fullmatch(r"[!-~]{20,512}", key):
            raise ValueError("Invalid provider API key")
        return SecretStr(key)


class LLMKeyStatus(BaseModel):
    available: bool
    configured: bool = False
    provider: Provider | None = None
    last4: str | None = None
    readable: bool = True


def encryption(settings: Settings) -> Fernet | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}=", settings.key_secret):
        return None
    return Fernet(settings.key_secret)


def keys_unavailable() -> HTTPException:
    return HTTPException(503, detail={
        "code": "personal_keys_unavailable",
        "message": "Личные ключи языковой модели сейчас недоступны",
    })


def key_status(user_id: int, settings: Settings) -> LLMKeyStatus:
    cipher = encryption(settings)
    if cipher is None:
        return LLMKeyStatus(available=False)
    with connect(settings.auth_db_path) as db:
        row = db.execute(
            "SELECT provider, ciphertext, last4 FROM user_llm_keys WHERE user_id = ?", (user_id,),
        ).fetchone()
    if row is None:
        return LLMKeyStatus(available=True)
    try:
        cipher.decrypt(row["ciphertext"])
    except InvalidToken:
        return LLMKeyStatus(
            available=True, configured=True, provider=row["provider"], last4=row["last4"], readable=False,
        )
    return LLMKeyStatus(available=True, configured=True, provider=row["provider"], last4=row["last4"])


def save_key(user_id: int, body: LLMKeyRequest, settings: Settings) -> LLMKeyStatus:
    cipher = encryption(settings)
    if cipher is None:
        raise keys_unavailable()
    key = body.api_key.get_secret_value()
    last4 = key[-4:]
    with connect(settings.auth_db_path, write=True) as db:
        db.execute(
            """INSERT INTO user_llm_keys(user_id, provider, ciphertext, last4, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET provider = excluded.provider,
               ciphertext = excluded.ciphertext, last4 = excluded.last4, updated_at = excluded.updated_at""",
            (user_id, body.provider, cipher.encrypt(key.encode()), last4, time()),
        )
    return LLMKeyStatus(available=True, configured=True, provider=body.provider, last4=last4)


def delete_key(user_id: int, settings: Settings) -> None:
    with connect(settings.auth_db_path, write=True) as db:
        db.execute("DELETE FROM user_llm_keys WHERE user_id = ?", (user_id,))


def personal_key(user_id: int, settings: Settings) -> LLMKeyRequest | None:
    with connect(settings.auth_db_path) as db:
        row = db.execute("SELECT provider, ciphertext FROM user_llm_keys WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        return None
    cipher = encryption(settings)
    if cipher is None:
        raise keys_unavailable()
    try:
        key = cipher.decrypt(row["ciphertext"]).decode("ascii")
    except (InvalidToken, UnicodeError):
        raise keys_unavailable() from None
    return LLMKeyRequest(provider=row["provider"], api_key=SecretStr(key))
