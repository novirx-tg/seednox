import logging
from pathlib import Path
from typing import Any

import aiosqlite

logger = logging.getLogger(__name__)


def _sqlcipher_connector(db_path: Path, key: str):
    def connector() -> Any:
        import sqlcipher3.dbapi2 as sqlcipher  # type: ignore[import-untyped]

        conn = sqlcipher.connect(str(db_path))
        # PRAGMA не принимает bind-параметр — ключ вставляется литералом
        # с удвоением одинарных кавычек.
        escaped = key.replace("'", "''")
        conn.execute(f"PRAGMA key = '{escaped}'")
        conn.execute("PRAGMA cipher_compatibility = 4")
        return conn

    return connector


async def open_database(db_path: Path, encryption_key: str | None) -> aiosqlite.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)

    if encryption_key:
        try:
            connector = _sqlcipher_connector(db_path, encryption_key)
            # aiosqlite >= 0.20 не принимает connector= в connect() —
            # Connection собирается напрямую из нашего connector-вызываемого.
            from aiosqlite.core import Connection as _AsyncConnection

            conn = await _AsyncConnection(connector, 64)
            logger.info("SQLCipher: база зашифрована")
            return conn
        except ImportError as exc:
            logger.error("DB_ENCRYPTION_KEY задан, но модуль sqlcipher3 не установлен")
            raise RuntimeError(
                "DB_ENCRYPTION_KEY задан, но модуль 'sqlcipher3' не установлен. "
                "Установите sqlcipher3 или удалите DB_ENCRYPTION_KEY для работы в открытом режиме."
            ) from exc
        except Exception as exc:
            logger.error("Ошибка открытия зашифрованной базы SQLCipher: %s", exc)
            raise RuntimeError(f"Не удалось открыть зашифрованную базу SQLCipher: {exc}") from exc

    conn = await aiosqlite.connect(db_path)
    return conn
