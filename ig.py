"""Instagram से जुड़े काम (लॉगिन, अपलोड)। ये सब sync हैं और thread में चलते हैं।"""
import html
import json
import logging
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional

from instagrapi import Client
from instagrapi.exceptions import (
    BadPassword,
    ChallengeRequired,
    ClientError,
    ClientNeedsUpgradeError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    RecaptchaChallengeForm,
    TwoFactorRequired,
)
from instagrapi.mixins.challenge import ChallengeChoice

import db
from config import INSTAGRAM_PROXY

log = logging.getLogger("ig")

# ask_code(prompt) -> यूज़र का भेजा कोड ("" अगर समय खत्म)
AskCode = Callable[[str], str]

# एक ही अकाउंट पर एक समय में एक ही काम (लॉगिन/अपलोड)
_account_locks: dict = {}
_locks_guard = threading.Lock()


def _lock_for(account_key) -> threading.Lock:
    with _locks_guard:
        return _account_locks.setdefault(account_key, threading.Lock())


class IGError(Exception):
    """यूज़र को दिखाने लायक हिंदी मैसेज के साथ एरर।"""


def _new_client(settings: Optional[dict], ask_code: Optional[AskCode]) -> Client:
    cl = Client()
    cl.delay_range = [1, 3]
    if INSTAGRAM_PROXY:
        cl.set_proxy(INSTAGRAM_PROXY)
    if settings:
        cl.override_app_version = True
        cl.set_settings(settings)
        if INSTAGRAM_PROXY:
            cl.set_proxy(INSTAGRAM_PROXY)
    else:
        cl.set_locale("en_IN")
        cl.set_country("IN")
        cl.set_country_code(91)
        cl.set_timezone_offset(19800)

    def challenge_handler(username, choice):
        if ask_code is None:
            return ""
        where = {ChallengeChoice.SMS: "मोबाइल नंबर (SMS)", ChallengeChoice.EMAIL: "ईमेल"}.get(
            choice, str(choice)
        )
        return ask_code(
            f"🔐 Instagram ने सिक्योरिटी चेक के लिए आपके <b>{where}</b> पर 6 अंकों का कोड भेजा है।\n"
            "वो कोड यहाँ भेजें (5 मिनट के अंदर):"
        )

    cl.challenge_code_handler = challenge_handler
    # पासवर्ड बदलने वाला चेकपॉइंट बॉट से नहीं होता — ऐप में करना होगा
    cl.change_password_handler = lambda username: None
    return cl


def _friendly(exc: Exception) -> str:
    if isinstance(exc, IGError):
        return str(exc)
    if isinstance(exc, BadPassword):
        return "❌ यूज़रनेम या पासवर्ड गलत है। दोबारा /add करके सही डालें।"
    if isinstance(exc, TwoFactorRequired):
        return "❌ 2FA कोड गलत था या समय खत्म हो गया। दोबारा /add करें।"
    if isinstance(exc, RecaptchaChallengeForm):
        return (
            "❌ Instagram कैप्चा माँग रहा है। Instagram ऐप खोलकर लॉगिन करें, चेक पूरा करें, "
            "फिर यहाँ दोबारा /add करें।"
        )
    if isinstance(exc, ChallengeRequired):
        return (
            "❌ Instagram ने वेरिफिकेशन माँगा जो पूरा नहीं हुआ।\n"
            "Instagram ऐप खोलें → अगर 'Was this you?' आए तो <b>This was me</b> दबाएँ → "
            "फिर यहाँ दोबारा /add करें।"
        )
    if isinstance(exc, PleaseWaitFewMinutes):
        return "⏳ Instagram ने कुछ मिनट रुकने को कहा है। 10-15 मिनट बाद दोबारा कोशिश करें।"
    if isinstance(exc, FeedbackRequired):
        return (
            "⚠️ Instagram ने इस अकाउंट पर अस्थायी रोक लगाई है (action blocked)। "
            "कुछ घंटे बाद कोशिश करें।"
        )
    if isinstance(exc, ClientNeedsUpgradeError):
        return (
            "❌ Instagram ने पासवर्ड वाला लॉगिन मना कर दिया।\n\n"
            "ये करके देखें:\n"
            "1️⃣ ईमेल/मोबाइल की जगह <b>यूज़रनेम</b> से /add करें, और पासवर्ड एक बार चेक कर लें\n"
            "2️⃣ फिर भी न हो तो /session से <b>Session ID</b> वाला लॉगिन करें (ये तरीका पक्का चलता है)"
        )
    if isinstance(exc, LoginRequired):
        return "❌ अकाउंट का सेशन खत्म हो गया। /accounts से हटाकर दोबारा /add करें।"
    msg = str(exc) or exc.__class__.__name__
    return f"❌ Instagram एरर: {html.escape(msg[:300])}"


def _log_caa_reason(cl: Client, exc: Exception) -> None:
    """needs_upgrade के पीछे छुपा असली CAA कारण लॉग में लिखता है (पासवर्ड/कुकी नहीं)।"""
    outcome = getattr(exc, "caa_initial_outcome", None)
    if not isinstance(outcome, dict):
        return
    try:
        markers = cl._caa_result_action_markers(outcome)
    except Exception:  # noqa: BLE001
        markers = []
    log.warning(
        "CAA detail: logged_in=%s reason=%r markers=%s",
        outcome.get("logged_in"), outcome.get("reason"), markers[:15],
    )


def login(tg_id: int, username: str, password: str, ask_code: AskCode) -> dict:
    """नया अकाउंट लॉगिन करके DB में सेव करता है। return: {'id', 'username', 'full_name'}"""
    username = username.strip().lstrip("@").lower()
    with _lock_for((tg_id, username)):
        cl = _new_client(None, ask_code)
        try:
            try:
                cl.login(username, password)
            except TwoFactorRequired:
                code = ask_code(
                    "🔐 इस अकाउंट पर 2-Step Verification चालू है।\n"
                    "Authenticator ऐप / SMS / WhatsApp पर आया 6 अंकों का कोड भेजें "
                    "(या 8 अंकों का बैकअप कोड):"
                )
                if not code:
                    raise IGError("⌛ कोड का समय खत्म हो गया। दोबारा /add करें।")
                cl.login(username, password, verification_code=code)
            info = cl.account_info()
        except Exception as exc:  # noqa: BLE001
            log.warning("login failed for %s: %r", username, exc)
            _log_caa_reason(cl, exc)
            raise IGError(_friendly(exc)) from exc

        real_username = (info.username or username).lower()
        account_id = db.save_account(tg_id, real_username, password, cl.get_settings())
        return {"id": account_id, "username": real_username, "full_name": info.full_name or ""}


def login_session(tg_id: int, sessionid: str) -> dict:
    """ब्राउज़र की sessionid कुकी से लॉगिन (पासवर्ड नहीं चाहिए)।"""
    sessionid = sessionid.strip().strip('"').strip("'")
    if sessionid.lower().startswith("sessionid="):
        sessionid = sessionid.split("=", 1)[1]
    sessionid = sessionid.split(";")[0].strip()
    if len(sessionid) < 30 or not sessionid.split("%3A")[0].split(":")[0].isdigit():
        raise IGError("❌ ये Session ID सही नहीं लग रही। पूरी <code>sessionid</code> वैल्यू कॉपी करके भेजें।")
    sessionid = sessionid.replace("%3A", ":")
    cl = _new_client(None, None)
    try:
        cl.login_by_sessionid(sessionid)
        info = cl.account_info()
    except Exception as exc:  # noqa: BLE001
        log.warning("session login failed: %r", exc)
        raise IGError(
            "❌ इस Session ID से लॉगिन नहीं हुआ (शायद पुरानी/लॉगआउट हो चुकी)। "
            "ब्राउज़र में दोबारा लॉगिन करके नई Session ID भेजें।"
        ) from exc
    username = (info.username or "").lower()
    with _lock_for((tg_id, username)):
        account_id = db.save_account(tg_id, username, "", cl.get_settings())
    return {"id": account_id, "username": username, "full_name": info.full_name or ""}


def _probe(path: Path) -> dict:
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_streams", "-show_format", str(path),
        ],
        capture_output=True, text=True, timeout=60,
    )
    if out.returncode != 0:
        raise IGError("❌ ये फ़ाइल वीडियो नहीं लग रही / खराब है।")
    return json.loads(out.stdout)


def prepare_video(src: Path) -> tuple[Path, Path]:
    """Instagram के लायक MP4 (H.264 + AAC) और thumbnail बनाता है। return (video, thumb)"""
    info = _probe(src)
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None:
        raise IGError("❌ इस फ़ाइल में वीडियो नहीं मिला।")
    fmt = info.get("format", {}).get("format_name", "")
    duration = float(info.get("format", {}).get("duration") or v.get("duration") or 0)

    ok_video = v.get("codec_name") == "h264" and v.get("pix_fmt") in ("yuv420p", "yuvj420p")
    ok_audio = a is None or a.get("codec_name") == "aac"
    ok_container = "mp4" in fmt

    out = src
    if not (ok_video and ok_audio and ok_container):
        out = src.with_name(src.stem + "_ig.mp4")
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src)]
        cmd += ["-c:v", "copy"] if ok_video else [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-vf", "scale='min(1080,iw)':-2",
        ]
        cmd += ["-c:a", "aac", "-b:a", "128k"] if a is not None else ["-an"]
        cmd += ["-movflags", "+faststart", str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise IGError("❌ वीडियो कन्वर्ट नहीं हो पाई: " + r.stderr[-200:])
    else:
        # moov atom को आगे लाना (instagrapi के metadata reader के लिए सुरक्षित)
        fixed = src.with_name(src.stem + "_fs.mp4")
        r = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-c", "copy",
             "-movflags", "+faststart", str(fixed)],
            capture_output=True, text=True, timeout=600,
        )
        if r.returncode == 0:
            out = fixed

    thumb = out.with_suffix(".jpg")
    t = max(0.0, min(duration / 3 if duration else 0.5, 3.0))
    r = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(out),
         "-frames:v", "1", "-q:v", "2", str(thumb)],
        capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0 or not thumb.exists():
        raise IGError("❌ thumbnail नहीं बन पाया।")
    return out, thumb


def upload_reel(tg_id: int, account_id: int, video: Path, thumb: Path, caption: str,
                ask_code: AskCode) -> dict:
    """Reel अपलोड करता है। return {'code', 'url', 'username'}"""
    with _lock_for(("acc", account_id)):
        acc = db.get_account(account_id, tg_id)
        if not acc:
            raise IGError("❌ ये अकाउंट नहीं मिला (शायद हटा दिया गया)।")
        cl = _new_client(acc["settings"], ask_code)
        try:
            # सेव सेशन से लॉगिन; अगर सेशन खत्म तो पासवर्ड से दोबारा लॉगिन
            # (Session ID वाले अकाउंट में पासवर्ड नहीं होता — सीधे सेव सेशन से अपलोड)
            try:
                if acc["password"]:
                    cl.login(acc["username"], acc["password"])
            except TwoFactorRequired:
                code = ask_code(
                    f"🔐 @{acc['username']} के लिए Instagram दोबारा 2FA कोड माँग रहा है। कोड भेजें:"
                )
                if not code:
                    raise IGError("⌛ कोड का समय खत्म हो गया, वीडियो अपलोड नहीं हुई।")
                cl.login(acc["username"], acc["password"], verification_code=code)
            db.update_settings(account_id, cl.get_settings())

            media = cl.clip_upload(video, caption=caption, thumbnail=thumb)
        except Exception as exc:  # noqa: BLE001
            log.warning("upload failed for %s: %r", acc["username"], exc)
            raise IGError(_friendly(exc)) from exc
        finally:
            try:
                db.update_settings(account_id, cl.get_settings())
            except Exception:  # noqa: BLE001
                pass

        code = media.code
        db.log_upload(tg_id, account_id, code)
        return {
            "code": code,
            "url": f"https://www.instagram.com/reel/{code}/",
            "username": acc["username"],
        }


__all__ = ["IGError", "login", "login_session", "prepare_video", "upload_reel", "ClientError"]
