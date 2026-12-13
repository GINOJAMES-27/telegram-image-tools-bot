import logging
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"

# Telegram Bot API standard limits
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_UPLOAD_BYTES = 50 * 1024 * 1024    # 50 MB

# Clean up abandoned uploaded/output files older than 1 hour
SESSION_TTL_SECONDS = 3600
CLEANUP_INTERVAL_SECONDS = 900

SUPPORTED_IMAGE_FORMATS = ("png", "jpeg", "webp")
COMPRESSION_LEVELS = {
    "80": ("Low Compression", 80),
    "50": ("Medium Compression", 50),
    "25": ("High Compression", 25),
}


def setup_logging() -> None:
    """Configure application-wide logging."""
    logging.basicConfig(
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        level=logging.INFO,
    )
    # Reduce noisy HTTP polling logs from httpx
    logging.getLogger("httpx").setLevel(logging.WARNING)


def ensure_directories() -> None:
    """Ensure local working directories exist."""
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def get_bot_token() -> str:
    """Return the Telegram bot token or fail fast if missing."""
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "BOT_TOKEN environment variable is not set. "
            "Set it in your environment or .env file before starting the bot."
        )
    return token
