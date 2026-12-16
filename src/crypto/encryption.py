from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .kdf import derive_key, generate_nonce

# Формат v2: префикс + nonce (12) + ciphertext+tag, с привязкой к контексту
# через AAD (telegram_id, тип записи, поле). Перестановка ciphertext между
# записями разных типов/полей/пользователей больше не расшифруется.
# Legacy-блобы без префикса читаются как раньше (AAD=None) и мигрируют
# в v2 при первом успешном открытии записи.
FORMAT_V2_PREFIX = b"SN2:"


def make_aad(telegram_id: int, entry_type: str, field_name: str) -> bytes:
    return f"seednox:{telegram_id}:{entry_type}:{field_name}".encode("utf-8")


def is_v2_blob(encrypted_data: bytes) -> bool:
    return encrypted_data.startswith(FORMAT_V2_PREFIX)


def encrypt_seed(
    seed_phrase: str,
    password: str | bytes | bytearray,
    salt: bytes,
    aad: bytes | None = None,
) -> bytes:
    """
    Шифрует сид-фразу AES-256-GCM.
    Формат v2 (aad задан): "SN2:" + nonce (12) + ciphertext+tag.
    Legacy (aad=None): nonce (12) + ciphertext+tag (совместимость со старыми записями и тестами).
    """
    key = derive_key(password, salt)
    nonce = generate_nonce()
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(nonce, seed_phrase.encode("utf-8"), aad)
    if aad is not None:
        return FORMAT_V2_PREFIX + nonce + ciphertext
    return nonce + ciphertext


def decrypt_seed(
    encrypted_data: bytes,
    password: str | bytes | bytearray,
    salt: bytes,
    aad: bytes | None = None,
) -> str:
    """Расшифровывает сид-фразу. Выбрасывает исключение при неверном пароле/контексте."""
    if is_v2_blob(encrypted_data):
        if aad is None:
            raise ValueError("Требуется контекст (AAD) для записи формата v2")
        body = encrypted_data[len(FORMAT_V2_PREFIX):]
        if len(body) < 28:  # 12 байт nonce + минимум 16 байт GCM-тега
            raise ValueError("Некорректные зашифрованные данные")
        nonce = body[:12]
        ciphertext = body[12:]
        key = derive_key(password, salt)
        aesgcm = AESGCM(key)
        plaintext = aesgcm.decrypt(nonce, ciphertext, aad)
        return plaintext.decode("utf-8")

    if len(encrypted_data) < 28:  # 12 байт nonce + минимум 16 байт GCM-тега
        raise ValueError("Некорректные зашифрованные данные")

    nonce = encrypted_data[:12]
    ciphertext = encrypted_data[12:]
    key = derive_key(password, salt)
    aesgcm = AESGCM(key)
    plaintext = aesgcm.decrypt(nonce, ciphertext, None)
    return plaintext.decode("utf-8")
