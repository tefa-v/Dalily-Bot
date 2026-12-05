#!/usr/bin/env python3
import os
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

TELEGRAM_BOT_TOKEN: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
GEMINI_API_KEY: str = os.environ.get("GEMINI_API_KEY", "")

GEMINI_MODEL: str = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

OWNER_ID: int = int(os.environ.get("OWNER_ID", "7061188513"))

DEVELOPER_TELEGRAM = "@pxxss"
DEVELOPER_WHATSAPP = "01007753783"

DAILY_LIMIT_PER_USER: int = int(os.environ.get("DAILY_LIMIT_PER_USER", "20"))
MAX_FILE_MB: int = int(os.environ.get("MAX_FILE_MB", "10"))
DAILY_FILE_LIMIT: int = int(os.environ.get("DAILY_FILE_LIMIT", "5"))
MAX_VOICE_SECONDS: int = int(os.environ.get("MAX_VOICE_SECONDS", "300"))

DATA_DIR: Path = BASE / "data"
DB_PATH: Path = DATA_DIR / "dalili.db"
UPLOADS_DIR: Path = DATA_DIR / "uploads"

TIMEZONE = "Africa/Cairo"
