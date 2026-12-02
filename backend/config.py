"""Application configuration and environment loading."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("MAILHUB_DATA_DIR", str(BASE_DIR / "data")))
ATTACHMENTS_DIR = DATA_DIR / "attachments"
DB_PATH = DATA_DIR / "mailhub.db"
SECRET_KEY_PATH = DATA_DIR / ".secret_key"


def load_dotenv() -> None:
    """Load simple KEY=VALUE pairs from .env if present (without overriding existing env)."""
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    try:
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


load_dotenv()

HOST = os.environ.get("MAILHUB_HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT") or os.environ.get("MAILHUB_PORT") or "8765")
MAX_UPLOAD_BYTES = int(os.environ.get("MAILHUB_MAX_UPLOAD_MB", "25")) * 1024 * 1024
DEFAULT_SYNC_LIMIT = int(os.environ.get("MAILHUB_SYNC_LIMIT", "40"))
DATABASE_URL = (os.environ.get("DATABASE_URL") or os.environ.get("MAILHUB_DATABASE_URL") or "").strip()
USE_POSTGRES = DATABASE_URL.lower().startswith(("postgres://", "postgresql://"))


def ensure_directories() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
