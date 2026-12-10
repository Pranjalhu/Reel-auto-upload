"""Config: .env फ़ाइल / environment से सेटिंग्स पढ़ता है।"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file(BASE_DIR / ".env")


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"❌ .env में {name} सेट नहीं है")
    return value


BOT_TOKEN = _required("BOT_TOKEN")
API_ID = int(_required("API_ID"))
API_HASH = _required("API_HASH")
SECRET_KEY = _required("SECRET_KEY")

# वैकल्पिक: Instagram के लिए proxy, जैसे http://user:pass@host:port
INSTAGRAM_PROXY = os.environ.get("INSTAGRAM_PROXY", "").strip() or None

# एक यूज़र एक साथ कितने अकाउंट जोड़ सकता है
MAX_ACCOUNTS_PER_USER = int(os.environ.get("MAX_ACCOUNTS_PER_USER", "10"))

# एक साथ कितने अपलोड चल सकते हैं (पूरे बॉट में)
MAX_PARALLEL_UPLOADS = int(os.environ.get("MAX_PARALLEL_UPLOADS", "3"))

DATA_DIR = BASE_DIR / "data"
TMP_DIR = DATA_DIR / "tmp"
DB_PATH = DATA_DIR / "bot.db"
DATA_DIR.mkdir(exist_ok=True)
TMP_DIR.mkdir(exist_ok=True)
