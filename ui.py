"""दिखावट: स्टाइलिश फ़ॉन्ट, नंबर फ़ॉर्मेट, प्रोग्रेस बार, समय।"""
import html
import time
from datetime import datetime, timedelta, timezone

from config import TIMEZONE

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(TIMEZONE)
except Exception:  # noqa: BLE001  (tzdata न हो तो भारत का समय)
    TZ = timezone(timedelta(hours=5, minutes=30))


def local(ts) -> datetime:
    """timestamp → यूज़र के टाइमज़ोन (डिफ़ॉल्ट भारत) का समय।"""
    return datetime.fromtimestamp(int(ts), TZ)

LINE = "━━━━━━━━━━━━━━━━━━"
THIN = "┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈"

_BOLD_SANS = {}
for _i, _c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _BOLD_SANS[_c] = chr(0x1D5D4 + _i)
for _i, _c in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _BOLD_SANS[_c] = chr(0x1D5EE + _i)
for _i, _c in enumerate("0123456789"):
    _BOLD_SANS[_c] = chr(0x1D7EC + _i)


def fancy(text: str) -> str:
    """'DASHBOARD' → '𝗗𝗔𝗦𝗛𝗕𝗢𝗔𝗥𝗗' (सिर्फ अंग्रेज़ी अक्षर/अंक बदलते हैं)।"""
    return "".join(_BOLD_SANS.get(c, c) for c in text)


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def title(emoji: str, text: str) -> str:
    return f"{emoji} <b>{fancy(text)}</b>\n{LINE}"


def num(n) -> str:
    """12345 → 12.3K, 1234567 → 1.23M"""
    n = int(n or 0)
    def short(x: float) -> str:
        return f"{x:.1f}".rstrip("0").rstrip(".")

    if n >= 999_950_000:
        return short(n / 1_000_000_000) + "B"
    if n >= 999_950:
        return short(n / 1_000_000) + "M"
    if n >= 1000:
        return short(n / 1000) + "K"
    return str(n)


def bar(done: int, total: int, width: int = 12) -> str:
    if total <= 0:
        return "▱" * width + "  0%"
    frac = max(0.0, min(1.0, done / total))
    filled = round(frac * width)
    return "▰" * filled + "▱" * (width - filled) + f"  {round(frac * 100)}%"


def ago(ts) -> str:
    if not ts:
        return "never"
    d = int(time.time()) - int(ts)
    if d < 60:
        return "just now"
    if d < 3600:
        return f"{d // 60} min ago"
    if d < 86400:
        return f"{d // 3600} h ago"
    return f"{d // 86400} days ago"


def date(ts) -> str:
    if not ts:
        return "—"
    return local(ts).strftime("%d %b")


def duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} sec"
    if seconds < 3600:
        return f"~{round(seconds / 60)} min"
    h, m = divmod(round(seconds / 60), 60)
    return f"~{h} h {m} min" if m else f"~{h} h"


def profile_url(username: str) -> str:
    return f"https://www.instagram.com/{username}/"


def reel_url(code: str) -> str:
    return f"https://www.instagram.com/reel/{code}/"


STATUS_ICON = {"ok": "🟢", "needs_login": "🔴"}
MEDALS = ["🥇", "🥈", "🥉"]
