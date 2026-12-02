import asyncio
from pathlib import Path

from src.storage import Database
from src.config  import load_config


async def main():
    cfg = load_config()
    db  = Database(cfg.storage.db_path, wal=cfg.storage.wal_mode)
    await db.connect()
    print(f"[DB] initialized {cfg.storage.db_path}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
