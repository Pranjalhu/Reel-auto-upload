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


def _make_challenge_handler(ask_code: Optional[AskCode]):
    def challenge_handler(username, choice):
        if ask_code is None:
            return ""
        where = {ChallengeChoice.SMS: "mobile number (SMS)", ChallengeChoice.EMAIL: "email"}.get(
            choice, str(choice)
        )
        return ask_code(
            f"🔐 Instagram sent a 6-digit security code to your <b>{where}</b>.\n"
            "Send that code here (within 5 minutes):"
        )

    return challenge_handler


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

    cl.challenge_code_handler = _make_challenge_handler(ask_code)
    # पासवर्ड बदलने वाला चेकपॉइंट बॉट से नहीं होता — ऐप में करना होगा
    cl.change_password_handler = lambda username: None
    return cl


def _friendly(exc: Exception) -> str:
    if isinstance(exc, IGError):
        return str(exc)
    if isinstance(exc, BadPassword):
        return "❌ Wrong username or password. Use /add again and enter the correct one."
    if isinstance(exc, TwoFactorRequired):
        return "❌ The 2FA code was wrong or timed out. Please /add again."
    if isinstance(exc, RecaptchaChallengeForm):
        return (
            "❌ Instagram is asking for a captcha. Open the Instagram app, log in and complete the check, "
            "then /add here again."
        )
    if isinstance(exc, ChallengeRequired):
        return (
            "❌ Instagram asked for a verification that was not completed.\n"
            "Open the Instagram app → if you see 'Was this you?', tap <b>This was me</b> → "
            "then /add here again."
        )
    if isinstance(exc, PleaseWaitFewMinutes):
        return "⏳ Instagram asked to wait a few minutes. Try again in 10-15 minutes."
    if isinstance(exc, FeedbackRequired):
        return (
            "⚠️ Instagram has temporarily blocked actions on this account (action blocked). "
            "Try again in a few hours."
        )
    if isinstance(exc, ClientNeedsUpgradeError):
        return (
            "❌ Instagram refused the password login.\n\n"
            "Try this:\n"
            "1️⃣ Use /add with your <b>username</b> instead of email/mobile, and double-check the password\n"
            "2️⃣ If it still fails, log in with a <b>Session ID</b> via /session (this method works reliably)"
        )
    if isinstance(exc, LoginRequired):
        return "❌ The account session has expired — log in again with a 🍪 Session ID."
    msg = str(exc) or exc.__class__.__name__
    return f"❌ Instagram error: {html.escape(msg[:300])}"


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
                    "🔐 2-Step Verification is on for this account.\n"
                    "Send the 6-digit code from your authenticator app / SMS / WhatsApp "
                    "(or an 8-digit backup code):"
                )
                if not code:
                    raise IGError("⌛ Code timed out. Please /add again.")
                cl.login(username, password, verification_code=code)
            info = cl.account_info()
        except Exception as exc:  # noqa: BLE001
            log.warning("login failed for %s: %r", username, exc)
            _log_caa_reason(cl, exc)
            raise IGError(_friendly(exc)) from exc

        real_username = (info.username or username).lower()
        account_id = db.save_account(tg_id, real_username, password, cl.get_settings(), info.pk)
        forget_client(account_id)
        return {"id": account_id, "username": real_username, "full_name": info.full_name or ""}


def login_session(tg_id: int, sessionid: str) -> dict:
    """ब्राउज़र की sessionid कुकी से लॉगिन (पासवर्ड नहीं चाहिए)।"""
    sessionid = sessionid.strip().strip('"').strip("'")
    if sessionid.lower().startswith("sessionid="):
        sessionid = sessionid.split("=", 1)[1]
    sessionid = sessionid.split(";")[0].strip()
    if len(sessionid) < 30 or not sessionid.split("%3A")[0].split(":")[0].isdigit():
        raise IGError("❌ This Session ID doesn't look right. Copy the full <code>sessionid</code> value and send it.")
    sessionid = sessionid.replace("%3A", ":")
    cl = _new_client(None, None)
    try:
        cl.login_by_sessionid(sessionid)
        info = cl.account_info()
    except Exception as exc:  # noqa: BLE001
        log.warning("session login failed: %r", exc)
        raise IGError(
            "❌ Login with this Session ID failed (it may be old or logged out). "
            "Log in again in the browser and send a new Session ID."
        ) from exc
    username = (info.username or "").lower()
    with _lock_for((tg_id, username)):
        account_id = db.save_account(tg_id, username, "", cl.get_settings(), info.pk)
        forget_client(account_id)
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
        raise IGError("❌ This file doesn't look like a video / it is damaged.")
    return json.loads(out.stdout)


def prepare_video(src: Path) -> tuple[Path, Path]:
    """Instagram के लायक MP4 (H.264 + AAC) और thumbnail बनाता है। return (video, thumb)"""
    info = _probe(src)
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None:
        raise IGError("❌ No video stream found in this file.")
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
            raise IGError("❌ Video conversion failed: " + r.stderr[-200:])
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
        raise IGError("❌ Could not create the thumbnail.")
    return out, thumb


# ───────────────────────── queue के लिए एरर क़िस्में ─────────────────────────

class NeedsLogin(IGError):
    """सेशन खत्म / चेकपॉइंट — यूज़र को दोबारा लॉगिन करना होगा।"""


class TryLater(IGError):
    """Instagram ने रुकने को कहा — थोड़ी देर बाद दोबारा।"""

    def __init__(self, msg: str, wait: int):
        super().__init__(msg)
        self.wait = wait


class BadFile(IGError):
    """वीडियो फ़ाइल ही खराब है — दोबारा कोशिश बेकार।"""


def _classify(exc: Exception) -> IGError:
    if isinstance(exc, IGError):
        return exc
    if isinstance(exc, (LoginRequired, ChallengeRequired, RecaptchaChallengeForm, BadPassword,
                        ClientNeedsUpgradeError, TwoFactorRequired)):
        return NeedsLogin(_friendly(exc))
    if isinstance(exc, PleaseWaitFewMinutes):
        return TryLater(_friendly(exc), 15 * 60)
    if isinstance(exc, FeedbackRequired):
        return TryLater(_friendly(exc), 60 * 60)
    if isinstance(exc, (FileNotFoundError, ValueError)):
        return BadFile(f"❌ Problem with the video file: {html.escape(str(exc)[:200])}")
    return IGError(_friendly(exc))


# ───────────────────────── लॉगिन किए हुए client का cache ─────────────────────────

_clients: dict[int, Client] = {}


def forget_client(account_id: int) -> None:
    _clients.pop(account_id, None)


def _client(acc: dict, ask_code: Optional[AskCode]) -> Client:
    cl = _clients.get(acc["id"])
    if cl is None:
        cl = _new_client(acc["settings"], ask_code)
        _clients[acc["id"]] = cl
    else:
        cl.challenge_code_handler = _make_challenge_handler(ask_code)
    return cl


def _run(acc: dict, fn, ask_code: Optional[AskCode]):
    """fn(cl) चलाता है; सेशन खत्म हो तो (पासवर्ड हो तो) दोबारा लॉगिन करके फिर चलाता है।"""
    cl = _client(acc, ask_code)
    try:
        return fn(cl)
    except LoginRequired as exc:
        if not acc["password"]:
            forget_client(acc["id"])
            raise NeedsLogin(_friendly(exc)) from exc
        log.info("relogin @%s", acc["username"])
        try:
            try:
                cl.login(acc["username"], acc["password"], relogin=True)
            except TwoFactorRequired:
                code = ask_code(
                    f"🔐 Instagram is asking for a 2FA code again for @{acc['username']}. Send the code:"
                ) if ask_code else ""
                if not code:
                    raise NeedsLogin("⌛ No 2FA code received — please log in again.")
                cl.login(acc["username"], acc["password"], verification_code=code)
        except Exception as e2:  # noqa: BLE001
            forget_client(acc["id"])
            raise _classify(e2) from e2
        db.update_settings(acc["id"], cl.get_settings())
        return fn(cl)
    finally:
        try:
            db.update_settings(acc["id"], cl.get_settings())
        except Exception:  # noqa: BLE001
            pass


def _load(account_id: int, tg_id: Optional[int] = None) -> dict:
    acc = db.get_account(account_id, tg_id)
    if not acc:
        raise BadFile("❌ Account not found (it may have been removed).")
    return acc


def upload_job(account_id: int, video: Path, thumb: Path, caption: str,
               ask_code: Optional[AskCode] = None) -> str:
    """queue का एक काम: Reel अपलोड करके उसका code लौटाता है।"""
    video, thumb = Path(video), Path(thumb)
    if not video.exists():
        raise BadFile("❌ Video file not found on the server.")
    with _lock_for(("acc", account_id)):
        acc = _load(account_id)
        try:
            media = _run(acc, lambda cl: cl.clip_upload(video, caption=caption, thumbnail=thumb),
                         ask_code)
        except Exception as exc:  # noqa: BLE001
            log.warning("upload failed @%s: %r", acc["username"], exc)
            raise _classify(exc) from exc
        db.add_reel(account_id, media.code, from_bot=True)
        return media.code


def fetch_views(account_id: int, tg_id: int, amount: int = 60) -> int:
    """अकाउंट की हाल की Reels के views Instagram से लाकर DB में सेव करता है।"""
    with _lock_for(("acc", account_id)):
        acc = _load(account_id, tg_id)

        def work(cl: Client):
            uid = acc["ig_user_id"] or cl.user_id
            if not uid:
                uid = cl.account_info().pk
            if not acc["ig_user_id"]:
                db.set_ig_user_id(account_id, uid)
            medias = cl.user_clips_v1(uid, amount=amount)
            items = {}
            for m in medias:
                views = m.play_count or m.view_count or 0
                taken = int(m.taken_at.timestamp()) if m.taken_at else None
                items[m.code] = (m.code, views, taken)
            # बॉट वाली पुरानी Reels जो ऊपर की लिस्ट में नहीं आईं (ज़्यादा से ज़्यादा 15)
            missing = [c for c in db.bot_reel_codes(account_id) if c not in items][:15]
            for code in missing:
                try:
                    m = cl.media_info_v1(cl.media_pk_from_code(code))
                    items[code] = (code, m.play_count or m.view_count or 0,
                                   int(m.taken_at.timestamp()) if m.taken_at else None)
                except Exception:  # noqa: BLE001
                    pass
            return list(items.values())

        try:
            items = _run(acc, work, None)
        except Exception as exc:  # noqa: BLE001
            log.warning("views failed @%s: %r", acc["username"], exc)
            raise _classify(exc) from exc
        db.upsert_reel_views(account_id, items)
        return len(items)


def set_bio(account_id: int, tg_id: int, text: str) -> None:
    with _lock_for(("acc", account_id)):
        acc = _load(account_id, tg_id)
        try:
            ok = _run(acc, lambda cl: cl.account_set_biography(text), None)
        except Exception as exc:  # noqa: BLE001
            log.warning("bio failed @%s: %r", acc["username"], exc)
            raise _classify(exc) from exc
        if not ok:
            raise IGError("❌ Instagram did not save the bio.")


__all__ = [
    "IGError", "NeedsLogin", "TryLater", "BadFile", "login", "login_session",
    "prepare_video", "upload_job", "fetch_views", "set_bio", "forget_client",
]
