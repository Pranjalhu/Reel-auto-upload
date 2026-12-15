"""Instagram Reel Upload Bot — एक बार अकाउंट चुनो, कैप्शन दो, जितनी चाहो वीडियो भेजो।

फ़्लो:  🚀 नया अपलोड → ① अकाउंट चुनें (याद रहता है) → ② कैप्शन → ③ वीडियो भेजें → 🚀 शुरू
हर (वीडियो × अकाउंट) एक job बनकर DB की queue में जाता है — रीस्टार्ट के बाद भी वहीं से चलता है।
"""
import asyncio
import concurrent.futures
import logging
import secrets
import shutil
import time
from pathlib import Path

from pyrogram import Client, filters, idle
from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup as Kb,
    Message,
)

import db
import ig
import ui
from config import (
    API_HASH,
    API_ID,
    BOT_TOKEN,
    DATA_DIR,
    MAX_ATTEMPTS,
    MAX_PARALLEL_UPLOADS,
    MEDIA_DIR,
    TMP_DIR,
    UPLOAD_GAP_SECONDS,
)
from ui import LINE, THIN, esc, num

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logging.getLogger("pyrogram").setLevel(logging.WARNING)
logging.getLogger("instagrapi").setLevel(logging.WARNING)
logging.getLogger("private_request").setLevel(logging.WARNING)
logging.getLogger("public_request").setLevel(logging.WARNING)
log = logging.getLogger("bot")

app = Client(
    "igbot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workdir=str(DATA_DIR),
    parse_mode=ParseMode.HTML,
)

executor = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_PARALLEL_UPLOADS + 8)
LOOP: asyncio.AbstractEventLoop
DL_SEM: asyncio.Semaphore

STATE: dict[int, dict] = {}                 # लॉगिन/बायो वाले टेक्स्ट स्टेप
CODE_WAITERS: dict[int, concurrent.futures.Future] = {}
DRAFTS: dict[int, dict] = {}                # tg_id -> चल रहा नया अपलोड
RUNNING_ACCOUNTS: set[int] = set()
LAST_UPLOAD: dict[int, float] = {}          # account_id -> आखिरी अपलोड का समय
DIRTY_BATCHES: set[int] = set()
REFRESHING: set[int] = set()                # tg_id जिनका views-refresh चल रहा है

CODE_TIMEOUT = 300
PAGE = 8
RETRY_BACKOFF = [120, 300, 900, 1800, 3600, 7200]


# ═════════════════════════ छोटे helpers ═════════════════════════

async def safe_edit(msg: Message, text: str, markup=None):
    try:
        return await msg.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except MessageNotModified:
        return msg
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)
        try:
            return await msg.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:  # noqa: BLE001
            return msg
    except Exception as e:  # noqa: BLE001
        log.debug("edit failed: %r", e)
        return None


async def send(chat_id: int, text: str, markup=None):
    try:
        return await app.send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)
        return await app.send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)


def home_btn():
    return Btn("🏠 Menu", callback_data="menu")


def pager(prefix: str, page: int, total: int, per: int = PAGE) -> list:
    pages = max(1, (total + per - 1) // per)
    if pages <= 1:
        return []
    row = []
    if page > 0:
        row.append(Btn("◀️", callback_data=f"{prefix}:{page - 1}"))
    row.append(Btn(f"{page + 1} / {pages}", callback_data="noop"))
    if page < pages - 1:
        row.append(Btn("▶️", callback_data=f"{prefix}:{page + 1}"))
    return row


def make_ask_code(tg_id: int):
    """Instagram कोड माँगे तो (worker thread से) यूज़र से पूछता है।"""
    def ask_code(prompt: str) -> str:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        CODE_WAITERS[tg_id] = fut
        try:
            asyncio.run_coroutine_threadsafe(send(tg_id, prompt), LOOP).result(timeout=60)
            code = fut.result(timeout=CODE_TIMEOUT)
            return "".join(ch for ch in code if ch.isalnum())
        except concurrent.futures.TimeoutError:
            asyncio.run_coroutine_threadsafe(send(tg_id, "⌛ Code timed out."), LOOP)
            return ""
        finally:
            if CODE_WAITERS.get(tg_id) is fut:
                CODE_WAITERS.pop(tg_id, None)

    return ask_code


# ═════════════════════════ मेन्यू ═════════════════════════

def menu_view(uid: int):
    accs = db.list_accounts(uid)
    bad = sum(a["status"] == "needs_login" for a in accs)
    q = db.queue_overview(uid)
    pending = q.get("pending", 0) + q.get("running", 0) + q.get("waiting_login", 0)
    t = db.totals(uid)
    lines = [
        ui.title("🎬", "REEL UPLOAD BOT"),
        f"👤 Accounts: <b>{len(accs)}</b>" + (f"   🔴 <b>{bad}</b> need login" if bad else ""),
        f"⏳ In queue: <b>{pending}</b> uploads",
        f"👁 Total views: <b>{num(t['views'])}</b>   🎬 Reels: <b>{t['reels']}</b>",
        "",
        "👇 Choose an option below",
    ]
    kb = Kb([
        [Btn("🚀 New Upload", callback_data="up:new"), Btn("🤖 Auto Post", callback_data="ap")],
        [Btn("📊 Dashboard", callback_data="dash:0"), Btn("👤 Accounts", callback_data="accs:0")],
        [Btn("📦 Upload Status", callback_data="queue"), Btn("❓ Help", callback_data="help")],
    ])
    return "\n".join(lines), kb


HELP = (
    ui.title("❓", "HOW TO USE") + "\n"
    "<b>① Add accounts</b>\n"
    "👤 Accounts → 🍪 Add with Session ID (most reliable) or 🔑 with password.\n\n"
    "<b>② Upload</b>\n"
    "🚀 New Upload → tick accounts (your selection is remembered) → send caption → "
    "send as many videos as you like → 🚀 Start Upload.\n"
    f"Every video goes to every selected account, with a ~{UPLOAD_GAP_SECONDS} sec gap between two uploads on the same account.\n\n"
    "<b>③ Views</b>\n"
    "📊 Dashboard → 🔄 Refresh. Tap an account to see the views and Instagram link of each of its Reels.\n\n"
    "<b>④ Bio</b>\n"
    "Open an account → ✏️ Change Bio, or 👤 Accounts → ✏️ Change All Bios.\n\n"
    f"{THIN}\n"
    "🛡 Uploads never stop midway — failures are retried automatically, "
    "and after a bot restart it continues where it left off. If an account's session expires, just log that one in again; the rest keep running.\n"
    "💡 For best quality, send videos as a <b>File</b>."
)


@app.on_message(filters.private & filters.command(["start", "menu"]))
async def cmd_start(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    STATE.pop(m.from_user.id, None)
    text, kb = menu_view(m.from_user.id)
    await m.reply_text(text, reply_markup=kb, disable_web_page_preview=True)


@app.on_message(filters.private & filters.command("help"))
async def cmd_help(_, m: Message):
    await m.reply_text(HELP, reply_markup=Kb([[home_btn()]]), disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^noop$"))
async def cb_noop(_, q: CallbackQuery):
    await q.answer()


@app.on_callback_query(filters.regex(r"^menu$"))
async def cb_menu(_, q: CallbackQuery):
    STATE.pop(q.from_user.id, None)
    text, kb = menu_view(q.from_user.id)
    await q.answer()
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^help$"))
async def cb_help(_, q: CallbackQuery):
    await q.answer()
    await safe_edit(q.message, HELP, Kb([[home_btn()]]))


@app.on_message(filters.private & filters.command("cancel"))
async def cmd_cancel(_, m: Message):
    uid = m.from_user.id
    STATE.pop(uid, None)
    fut = CODE_WAITERS.pop(uid, None)
    if fut and not fut.done():
        fut.set_result("")
    drop_draft(uid)
    await m.reply_text("❌ Cancelled.", reply_markup=Kb([[home_btn()]]))


# ═════════════════════════ अकाउंट जोड़ना ═════════════════════════

SESSION_HELP = (
    ui.title("🍪", "ADD WITH SESSION ID") + "\n"
    "1️⃣ In Firefox, log in to your account on instagram.com\n"
    "2️⃣ Menu ⋮ → Extensions → open <b>Cookie-Editor</b>\n"
    "3️⃣ Tap <code>sessionid</code> and copy its full <b>Value</b>\n"
    "4️⃣ Send that value here (the message is deleted instantly)\n\n"
    "⚠️ After that, do not <b>Log out</b> of Instagram in the browser.\n"
    "For more accounts, repeat this for each one.\n\n"
    "(/cancel to cancel)"
)
PASSWORD_HELP = (
    ui.title("🔑", "ADD WITH PASSWORD") + "\n"
    "Send your Instagram <b>username</b>, <b>email</b> or <b>mobile number</b>:\n\n"
    "(/cancel to cancel)"
)


@app.on_message(filters.private & filters.command("add"))
async def cmd_add(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    STATE[m.from_user.id] = {"step": "username"}
    await m.reply_text(PASSWORD_HELP)


@app.on_message(filters.private & filters.command("session"))
async def cmd_session(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    STATE[m.from_user.id] = {"step": "session"}
    await m.reply_text(SESSION_HELP, disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^add:(pw|sess)$"))
async def cb_add(_, q: CallbackQuery):
    uid = q.from_user.id
    db.touch_user(uid, q.from_user.first_name or "")
    await q.answer()
    if q.matches[0].group(1) == "pw":
        STATE[uid] = {"step": "username"}
        await send(uid, PASSWORD_HELP)
    else:
        STATE[uid] = {"step": "session"}
        await send(uid, SESSION_HELP)


def added_view(res: dict):
    text = (
        f"✅ <b>@{esc(res['username'])}</b> added!\n{LINE}\n"
        f"🔗 <a href=\"{ui.profile_url(res['username'])}\">instagram.com/{esc(res['username'])}</a>\n\n"
        "Now tap 🚀 New Upload, or add more accounts."
    )
    kb = Kb([
        [Btn("🚀 New Upload", callback_data="up:new")],
        [Btn("➕ Add Another", callback_data="add:sess"), home_btn()],
    ])
    return text, kb


async def _do_login(uid: int, status: Message, fn, *args):
    try:
        res = await LOOP.run_in_executor(executor, fn, *args)
    except ig.IGError as e:
        await safe_edit(status, str(e), Kb([[home_btn()]]))
    except Exception as e:  # noqa: BLE001
        log.exception("login crash")
        await safe_edit(status, f"❌ Login failed: {esc(e)}", Kb([[home_btn()]]))
    else:
        text, kb = added_view(res)
        await safe_edit(status, text, kb)
    finally:
        STATE.pop(uid, None)


# ═════════════════════════ टेक्स्ट मैसेज ═════════════════════════

@app.on_message(filters.private & filters.text & ~filters.regex(r"^/"))
async def on_text(_, m: Message):
    uid = m.from_user.id
    text = m.text.strip()

    fut = CODE_WAITERS.get(uid)
    if fut and not fut.done():
        fut.set_result(text)
        await m.reply_text("⏳ Checking code...")
        return

    st = STATE.get(uid)
    if st:
        step = st["step"]
        if step == "username":
            st["username"] = text.lstrip("@")
            st["step"] = "password"
            await m.reply_text("🔑 Now send the <b>password</b> (the message will be deleted instantly):")
            return
        if step == "password":
            st["step"] = "busy"
            username, password = st["username"], m.text
            await _try_delete(m)
            status = await send(uid, f"⏳ Logging in to @{esc(username)}...")
            await _do_login(uid, status, ig.login, uid, username, password, make_ask_code(uid))
            return
        if step == "session":
            st["step"] = "busy"
            await _try_delete(m)
            status = await send(uid, "⏳ Logging in with Session ID...")
            await _do_login(uid, status, ig.login_session, uid, m.text)
            return
        if step == "bio":
            if len(m.text) > 150:
                await m.reply_text(f"⚠️ Bio can be up to 150 characters (now {len(m.text)}). Send a shorter one:")
                return
            STATE.pop(uid, None)
            await run_bio(uid, st["ids"], m.text)
            return
        if step == "busy":
            await m.reply_text("⏳ Working on it, please wait...")
            return
        if step in ("ap_caption", "ap_interval", "ap_count"):
            await ap_text_input(uid, step, m)
            return
        if step == "ap_pool":
            await m.reply_text("🎬 Send videos to add them to the Auto Post pool, or tap ✅ Done Adding.")
            return

    d = DRAFTS.get(uid)
    if d and d["step"] == "caption":
        d["caption"] = m.text
        d["step"] = "videos"
        await show_draft(uid, resend=True)
        return
    if d and d["step"] == "videos":
        await m.reply_text("🎬 Send videos now, or tap 🚀 Start Upload below.")
        return

    text_, kb = menu_view(uid)
    await m.reply_text(text_, reply_markup=kb, disable_web_page_preview=True)


async def _try_delete(m: Message):
    try:
        await m.delete()
    except Exception:  # noqa: BLE001
        pass


# ═════════════════════════ नया अपलोड (draft) ═════════════════════════

def new_draft(uid: int) -> dict:
    drop_draft(uid)
    d = {
        "id": secrets.token_hex(4),
        "step": "select",
        "selected": set(db.get_selected(uid)),
        "caption": None,
        "videos": [],
        "page": 0,
        "panel": None,
        "redraw": None,
    }
    DRAFTS[uid] = d
    return d


def drop_draft(uid: int):
    d = DRAFTS.pop(uid, None)
    if not d:
        return
    for v in d["videos"]:
        if not v["task"].done():
            v["task"].cancel()
    shutil.rmtree(MEDIA_DIR / f"d{d['id']}", ignore_errors=True)


def videos_line(d: dict) -> str:
    n = len(d["videos"])
    ready = sum(1 for v in d["videos"] if v["task"].done() and not v["task"].cancelled()
                and v["task"].exception() is None)
    bad = sum(1 for v in d["videos"] if v["task"].done() and (v["task"].cancelled()
              or v["task"].exception() is not None))
    s = f"🎬 Videos: <b>{n}</b>"
    if n:
        s += f"   ✅ Ready {ready}"
        if n - ready - bad:
            s += f"   ⏳ {n - ready - bad}"
        if bad:
            s += f"   ❌ {bad}"
    return s


def draft_view(uid: int):
    d = DRAFTS[uid]
    accs = db.list_accounts(uid)
    sel = d["selected"] & {a["id"] for a in accs}
    d["selected"] = sel

    if d["step"] == "select":
        text = (
            ui.title("🚀", "NEW UPLOAD") + "\n"
            "<b>Step 1/3 · Select accounts</b>\n"
            f"✅ Selected: <b>{len(sel)}</b> / {len(accs)}\n"
            + (videos_line(d) + "\n" if d["videos"] else "")
            + "\nTick the accounts to upload to. Your selection is remembered for next time."
        )
        rows = []
        page = d["page"]
        chunk = accs[page * PAGE:(page + 1) * PAGE]
        for i in range(0, len(chunk), 2):
            row = []
            for a in chunk[i:i + 2]:
                mark = "✅" if a["id"] in sel else "⬜"
                warn = " 🔴" if a["status"] == "needs_login" else ""
                row.append(Btn(f"{mark} @{a['ig_username']}{warn}", callback_data=f"sel:t:{a['id']}"))
            rows.append(row)
        nav = pager("sel:p", page, len(accs))
        if nav:
            rows.append(nav)
        rows.append([Btn("☑️ Select All", callback_data="sel:all"),
                     Btn("✖️ Clear", callback_data="sel:none")])
        rows.append([Btn(f"➡️ Next — Caption ({len(sel)})", callback_data="sel:next")])
        rows.append([Btn("❌ Cancel", callback_data="dr:cancel")])
        if not accs:
            text = (ui.title("🚀", "NEW UPLOAD") + "\n📭 No accounts added yet. Add an account first 👇")
            rows = [[Btn("🍪 Add with Session ID", callback_data="add:sess")],
                    [Btn("🔑 Add with Password", callback_data="add:pw")], [home_btn()]]
        return text, Kb(rows)

    if d["step"] == "caption":
        last = db.get_last_caption(uid)
        text = (
            ui.title("🚀", "NEW UPLOAD") + "\n"
            "<b>Step 2/3 · Caption</b>\n"
            f"👤 Accounts: <b>{len(sel)}</b>\n"
            + (videos_line(d) + "\n" if d["videos"] else "")
            + "\n✍️ Now <b>type and send your caption</b> 👇\n"
            "This caption will be used on all videos in this upload."
        )
        rows = []
        if last:
            preview = last if len(last) <= 120 else last[:117] + "..."
            text += f"\n\n♻️ <b>Last caption:</b>\n<blockquote>{esc(preview)}</blockquote>"
            rows.append([Btn("♻️ Use Last Caption", callback_data="cap:last")])
        rows.append([Btn("⏭ No Caption", callback_data="cap:none")])
        rows.append([Btn("⬅️ Back", callback_data="cap:back"), Btn("❌ Cancel", callback_data="dr:cancel")])
        return text, Kb(rows)

    # videos
    n = len(d["videos"])
    cap = d["caption"] or ""
    cap_prev = cap if len(cap) <= 200 else cap[:197] + "..."
    total = n * len(sel)
    text = (
        ui.title("🚀", "NEW UPLOAD") + "\n"
        "<b>Step 3/3 · Send videos</b>\n"
        f"👤 Accounts: <b>{len(sel)}</b>\n"
        f"{videos_line(d)}\n"
        f"📝 Caption:\n<blockquote>{esc(cap_prev) if cap else '<i>(no caption)</i>'}</blockquote>\n"
        "📤 Send as many videos as you like, then tap 🚀 below."
    )
    if n:
        text += f"\n\n🧮 Total uploads: <b>{n} × {len(sel)} = {total}</b>"
    rows = []
    if n:
        rows.append([Btn(f"🚀 Start Upload ({total})", callback_data="dr:start")])
    rows.append([Btn("✏️ Edit Caption", callback_data="cap:edit"),
                 Btn("👤 Change Accounts", callback_data="cap:back")])
    rows.append([Btn("❌ Cancel", callback_data="dr:cancel")])
    return text, Kb(rows)


async def show_draft(uid: int, resend: bool = False, msg: Message = None):
    d = DRAFTS.get(uid)
    if not d:
        return
    text, kb = draft_view(uid)
    if msg is not None:
        d["panel"] = await safe_edit(msg, text, kb) or msg
        return
    if resend or d["panel"] is None:
        old = d["panel"]
        d["panel"] = await send(uid, text, kb)
        if old is not None:
            await _try_delete(old)
    else:
        await safe_edit(d["panel"], text, kb)


def schedule_redraw(uid: int, resend: bool):
    """कई वीडियो एक साथ आएँ तो पैनल एक बार ही बने (debounce)।"""
    d = DRAFTS.get(uid)
    if not d:
        return
    if d["redraw"] and not d["redraw"].done():
        d["redraw"].cancel()
        resend = True

    async def later():
        await asyncio.sleep(1.5)
        await show_draft(uid, resend=resend)

    d["redraw"] = asyncio.create_task(later())


@app.on_callback_query(filters.regex(r"^up:new$"))
async def cb_new(_, q: CallbackQuery):
    uid = q.from_user.id
    db.touch_user(uid, q.from_user.first_name or "")
    await q.answer()
    new_draft(uid)
    await show_draft(uid, msg=q.message)


@app.on_message(filters.private & filters.command("upload"))
async def cmd_upload(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    new_draft(m.from_user.id)
    await show_draft(m.from_user.id, resend=True)


@app.on_callback_query(filters.regex(r"^sel:(t|p|all|none|next)(?::(\d+))?$"))
async def cb_select(_, q: CallbackQuery):
    uid = q.from_user.id
    d = DRAFTS.get(uid)
    if not d or d["step"] != "select":
        await q.answer("This panel is old — tap 🚀 New Upload", show_alert=True)
        return
    action, arg = q.matches[0].group(1), q.matches[0].group(2)
    accs = db.list_accounts(uid)
    if action == "t":
        aid = int(arg)
        d["selected"] ^= {aid}
        await q.answer()
    elif action == "p":
        d["page"] = int(arg)
        await q.answer()
    elif action == "all":
        d["selected"] = {a["id"] for a in accs}
        await q.answer(f"☑️ All {len(accs)} accounts selected")
    elif action == "none":
        d["selected"] = set()
        await q.answer("✖️ Selection cleared")
    elif action == "next":
        if not d["selected"]:
            await q.answer("⚠️ Select at least one account", show_alert=True)
            return
        db.set_selected(uid, list(d["selected"]))
        d["step"] = "caption"
        await q.answer("✅ Selection saved")
    await show_draft(uid, msg=q.message)


@app.on_callback_query(filters.regex(r"^cap:(last|none|back|edit)$"))
async def cb_caption(_, q: CallbackQuery):
    uid = q.from_user.id
    d = DRAFTS.get(uid)
    if not d:
        await q.answer("This panel is old — tap 🚀 New Upload", show_alert=True)
        return
    action = q.matches[0].group(1)
    await q.answer()
    if action == "last":
        d["caption"] = db.get_last_caption(uid) or ""
        d["step"] = "videos"
    elif action == "none":
        d["caption"] = ""
        d["step"] = "videos"
    elif action == "back":
        d["step"] = "select"
    elif action == "edit":
        d["step"] = "caption"
    await show_draft(uid, msg=q.message)


@app.on_callback_query(filters.regex(r"^dr:(cancel|start)$"))
async def cb_draft(_, q: CallbackQuery):
    uid = q.from_user.id
    d = DRAFTS.get(uid)
    if not d:
        await q.answer("This panel is old", show_alert=True)
        return
    if q.matches[0].group(1) == "cancel":
        drop_draft(uid)
        await q.answer("❌ Cancelled")
        await safe_edit(q.message, "❌ New upload cancelled.", Kb([[home_btn()]]))
        return
    if not d["videos"] or not d["selected"]:
        await q.answer("⚠️ Send videos first", show_alert=True)
        return
    await q.answer("🚀 Starting...")
    DRAFTS.pop(uid, None)  # अब नई वीडियो नया draft बनाएँगी
    if d["redraw"] and not d["redraw"].done():
        d["redraw"].cancel()
    await start_batch(uid, d, q.message)


# ═════════════════════════ वीडियो आना ═════════════════════════

def _is_video_doc(_, __, m: Message) -> bool:
    doc = m.document
    return bool(doc and (doc.mime_type or "").startswith("video/"))


video_doc = filters.create(_is_video_doc)


@app.on_message(filters.private & (filters.video | video_doc))
async def on_video(_, m: Message):
    uid = m.from_user.id
    db.touch_user(uid, m.from_user.first_name or "")
    if STATE.get(uid, {}).get("step") in ("username", "password", "session", "busy"):
        await m.reply_text("⚠️ Finish adding the account first, or /cancel.")
        return
    if STATE.get(uid, {}).get("step") == "ap_pool":
        await ap_add_pool_video(uid, m)
        return

    d = DRAFTS.get(uid)
    created = d is None
    if created:
        d = new_draft(uid)
        if d["selected"]:
            # पहले से चुने अकाउंट हैं — सीधा कैप्शन पर
            d["step"] = "caption"
    folder = MEDIA_DIR / f"d{d['id']}"
    folder.mkdir(parents=True, exist_ok=True)
    idx = len(d["videos"]) + 1
    task = asyncio.create_task(_download_and_prepare(m, folder, idx))
    d["videos"].append({"task": task})
    task.add_done_callback(lambda _t, u=uid: schedule_redraw(u, resend=False))

    # वीडियो के साथ कैप्शन आया और अभी कैप्शन स्टेप है → वही कैप्शन ले लो
    if d["step"] == "caption" and m.caption:
        d["caption"] = str(m.caption)
        d["step"] = "videos"
    schedule_redraw(uid, resend=True)


async def _download_and_prepare(m: Message, folder: Path, idx: int) -> tuple[str, str]:
    media = m.video or m.document
    name = getattr(media, "file_name", None) or "video.mp4"
    ext = Path(name).suffix or ".mp4"
    async with DL_SEM:
        path = Path(await m.download(file_name=str(folder / f"v{idx:03d}_src{ext}")))
    video, thumb = await LOOP.run_in_executor(executor, ig.prepare_video, path)
    final_v = folder / f"v{idx:03d}.mp4"
    final_t = folder / f"v{idx:03d}.jpg"
    Path(video).replace(final_v)
    Path(thumb).replace(final_t)
    for leftover in folder.glob(f"v{idx:03d}_src*"):
        leftover.unlink(missing_ok=True)
    return str(final_v), str(final_t)


async def start_batch(uid: int, d: dict, panel: Message):
    n = len(d["videos"])
    await safe_edit(panel, f"⏳ Preparing videos... (0/{n})")
    files, errors = [], 0
    for i, v in enumerate(d["videos"], 1):
        try:
            files.append(await v["task"])
        except Exception as e:  # noqa: BLE001
            errors += 1
            log.warning("video prep failed: %r", e)
        if i % 3 == 0 or i == n:
            await safe_edit(panel, f"⏳ Preparing videos... ({i}/{n})")
    if not files:
        await safe_edit(panel, "❌ None of the videos could be prepared. Please send them again.", Kb([[home_btn()]]))
        shutil.rmtree(MEDIA_DIR / f"d{d['id']}", ignore_errors=True)
        return

    # फ़ाइलों को batch फ़ोल्डर में ले जाना
    accounts = sorted(d["selected"])
    caption = d["caption"] or ""
    batch_id = db.create_batch(uid, caption, files, accounts)
    src = MEDIA_DIR / f"d{d['id']}"
    dst = MEDIA_DIR / f"b{batch_id}"
    src.rename(dst)
    with db._conn() as con:  # noqa: SLF001
        con.execute(
            "UPDATE videos SET path=REPLACE(path, ?, ?), thumb=REPLACE(thumb, ?, ?) WHERE batch_id=?",
            (str(src), str(dst), str(src), str(dst), batch_id),
        )
    if caption:
        db.set_last_caption(uid, caption)

    note = f"\n⚠️ {errors} video(s) were damaged and skipped." if errors else ""
    text, kb = batch_view(batch_id)
    msg = await safe_edit(panel, text + note, kb) or await send(uid, text + note, kb)
    db.set_batch_message(batch_id, msg.chat.id, msg.id)
    log.info("batch #%s: %s videos × %s accounts", batch_id, len(files), len(accounts))


# ═════════════════════════ batch स्टेटस ═════════════════════════

def batch_view(batch_id: int):
    b = db.get_batch(batch_id)
    s = db.batch_stats(batch_id)
    left = s["pending"] + s["running"] + s["waiting_login"]
    finished = left == 0
    cap = (b["caption"] or "").strip()
    cap_prev = cap if len(cap) <= 80 else cap[:77] + "..."

    head = "✅" if finished and s["failed"] == 0 else ("⚠️" if finished else "🚀")
    lines = [
        ui.title(head, f"UPLOAD #{batch_id}") + ("\n🤖 <i>Auto Post</i>" if db.is_auto_batch(batch_id) else ""),
        f"🎬 Videos: <b>{s['videos']}</b>   👤 Accounts: <b>{s['accounts']}</b>",
        f"📝 <i>{esc(cap_prev) if cap else '(no caption)'}</i>",
        THIN,
        f"✅ Uploaded: <b>{s['done']}</b> / {s['total'] - s['cancelled']}",
    ]
    if left:
        lines.append(f"⏳ Remaining: <b>{left}</b>" + (f"   ⚡ Running now: {s['running']}" if s["running"] else ""))
    if s["waiting_login"]:
        lines.append(f"🔴 Waiting for login: <b>{s['waiting_login']}</b>")
    if s["failed"]:
        lines.append(f"❌ Failed: <b>{s['failed']}</b>")
    if s["cancelled"]:
        lines.append(f"⏹ Stopped: {s['cancelled']}")
    lines.append(ui.bar(s["done"], max(1, s["total"] - s["cancelled"])))
    if s["pending"] + s["running"]:
        per_acc = max(1, min(MAX_PARALLEL_UPLOADS, s["accounts"]))
        eta = (s["pending"] + s["running"]) * (UPLOAD_GAP_SECONDS + 30) / per_acc
        lines.append(f"⏱ Estimated time: {ui.duration(int(eta))}")
    elif left:
        lines.append("⏸ Remaining uploads are waiting for the account to log in again")
    else:
        lines.append("")
        lines.append("✅ <b>Done!</b> Your videos have been uploaded 🎉" if s["failed"] == 0
                     else "⚠️ Some uploads failed — tap 🔁 to retry them")

    rows = [[Btn("🔄 Refresh", callback_data=f"bt:r:{batch_id}"),
             Btn("📋 Per Account", callback_data=f"bt:d:{batch_id}")]]
    if left:
        rows.append([Btn("⏹ Stop Remaining", callback_data=f"bt:x:{batch_id}")])
    if s["failed"]:
        rows.append([Btn(f"🔁 Retry Failed ({s['failed']})", callback_data=f"bt:y:{batch_id}")])
    rows.append([Btn("📊 Dashboard", callback_data="dash:0"), home_btn()])
    return "\n".join(lines), Kb(rows)


def batch_detail_view(batch_id: int):
    rows_ = db.batch_account_summary(batch_id)
    lines = [ui.title("📋", f"UPLOAD #{batch_id}"), "<b>Status per account</b>", ""]
    for r in rows_:
        icon = "✅" if not r["left_"] and not r["failed"] else ("❌" if r["failed"] and not r["left_"] else "⏳")
        lines.append(
            f"{icon} <a href=\"{ui.profile_url(r['username'])}\">@{esc(r['username'])}</a> — "
            f"✅ {r['done'] or 0}  ⏳ {r['left_'] or 0}  ❌ {r['failed'] or 0}"
        )
        if r["failed"] and r["error"]:
            err = r["error"] if len(r["error"]) <= 120 else r["error"][:117] + "..."
            lines.append(f"     └ <i>{esc(_strip_tags(err))}</i>")
    kb = Kb([[Btn("⬅️ Back", callback_data=f"bt:r:{batch_id}"), home_btn()]])
    return "\n".join(lines), kb


def _strip_tags(s: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", s or "")


@app.on_callback_query(filters.regex(r"^bt:(r|d|x|y):(\d+)$"))
async def cb_batch(_, q: CallbackQuery):
    uid = q.from_user.id
    action, bid = q.matches[0].group(1), int(q.matches[0].group(2))
    b = db.get_batch(bid)
    if not b or b["tg_id"] != uid:
        await q.answer("Upload not found", show_alert=True)
        return
    if action == "d":
        await q.answer()
        text, kb = batch_detail_view(bid)
        await safe_edit(q.message, text, kb)
        return
    if action == "x":
        n = db.cancel_batch(bid, uid)
        await q.answer(f"⏹ Stopped {n} remaining uploads", show_alert=True)
        DIRTY_BATCHES.add(bid)
    elif action == "y":
        n = db.retry_failed(bid, uid)
        await q.answer(f"🔁 {n} uploads added back to the queue", show_alert=True)
    else:
        await q.answer("🔄 Updated")
    text, kb = batch_view(bid)
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^queue$"))
async def cb_queue(_, q: CallbackQuery):
    uid = q.from_user.id
    await q.answer()
    batches = db.active_batches(uid)
    recent = [b for b in db.recent_batches(uid, 5) if b["finished"]]
    lines = [ui.title("📦", "UPLOAD STATUS")]
    rows = []
    if not batches and not recent:
        lines.append("No uploads yet. Start with 🚀 New Upload.")
    if batches:
        lines.append("<b>⏳ In progress</b>")
        for b in batches:
            s = db.batch_stats(b["id"])
            lines.append(f"#{b['id']}  {ui.bar(s['done'], max(1, s['total'] - s['cancelled']), 8)}  "
                         f"({s['done']}/{s['total'] - s['cancelled']})")
            rows.append([Btn(f"🚀 Open #{b['id']}", callback_data=f"bt:r:{b['id']}")])
    if recent:
        lines.append("\n<b>✅ Recently completed</b>")
        for b in recent:
            s = db.batch_stats(b["id"])
            lines.append(f"#{b['id']}  ✅ {s['done']}  ❌ {s['failed']}  · {ui.ago(b['created'])}")
            rows.append([Btn(f"📋 View #{b['id']}", callback_data=f"bt:r:{b['id']}")])
    rows.append([Btn("🔄 Refresh", callback_data="queue"), home_btn()])
    await safe_edit(q.message, "\n".join(lines), Kb(rows))


# ═════════════════════════ queue worker ═════════════════════════

async def worker_loop():
    while True:
        try:
            await _schedule_jobs()
        except Exception:  # noqa: BLE001
            log.exception("worker loop error")
        await asyncio.sleep(3)


async def _schedule_jobs():
    if len(RUNNING_ACCOUNTS) >= MAX_PARALLEL_UPLOADS:
        return
    t = time.time()
    for job in db.due_jobs(300):
        if len(RUNNING_ACCOUNTS) >= MAX_PARALLEL_UPLOADS:
            break
        acc = job["account_id"]
        if acc in RUNNING_ACCOUNTS:
            continue
        if t - LAST_UPLOAD.get(acc, 0) < UPLOAD_GAP_SECONDS:
            continue
        RUNNING_ACCOUNTS.add(acc)
        db.update_job(job["id"], status="running")
        DIRTY_BATCHES.add(job["batch_id"])
        asyncio.create_task(_run_job(job))


async def _run_job(job: dict):
    acc_id, tg_id = job["account_id"], job["tg_id"]
    try:
        code = await LOOP.run_in_executor(
            executor, ig.upload_job, acc_id, job["path"], job["thumb"], job["caption"] or "",
            make_ask_code(tg_id),
        )
        db.update_job(job["id"], status="done", media_code=code, error=None)
        log.info("job %s ✅ acc=%s reel=%s", job["id"], acc_id, code)
    except ig.NeedsLogin as e:
        db.update_job(job["id"], status="waiting_login", error=str(e))
        db.pause_account_jobs(acc_id)
        db.set_account_status(acc_id, "needs_login")
        await _alert_login(acc_id, tg_id, str(e))
    except ig.TryLater as e:
        attempts = job["attempts"] + 1
        if attempts >= MAX_ATTEMPTS * 2:
            db.update_job(job["id"], status="failed", attempts=attempts, error=str(e))
        else:
            db.update_job(job["id"], status="pending", attempts=attempts,
                          next_try=int(time.time()) + e.wait, error=str(e))
    except ig.BadFile as e:
        db.update_job(job["id"], status="failed", error=str(e))
    except Exception as e:  # noqa: BLE001
        attempts = job["attempts"] + 1
        msg = str(e) if isinstance(e, ig.IGError) else f"❌ {ui.esc(e)}"
        if not isinstance(e, ig.IGError):
            log.exception("job %s crash", job["id"])
        if attempts >= MAX_ATTEMPTS:
            db.update_job(job["id"], status="failed", attempts=attempts, error=msg)
        else:
            wait = RETRY_BACKOFF[min(attempts - 1, len(RETRY_BACKOFF) - 1)]
            db.update_job(job["id"], status="pending", attempts=attempts,
                          next_try=int(time.time()) + wait, error=msg)
            log.info("job %s retry %s in %ss: %s", job["id"], attempts, wait, msg[:120])
    finally:
        LAST_UPLOAD[acc_id] = time.time()
        RUNNING_ACCOUNTS.discard(acc_id)
        DIRTY_BATCHES.add(job["batch_id"])


async def _alert_login(acc_id: int, tg_id: int, reason: str):
    if not db.mark_alerted(acc_id):
        return
    acc = db.account_brief(acc_id, tg_id)
    name = acc["ig_username"] if acc else "?"
    text = (
        ui.title("🔴", "LOGIN NEEDED") + "\n"
        f"The session for <b>@{esc(name)}</b> has expired / Instagram asked for verification.\n\n"
        f"<i>{esc(_strip_tags(reason))[:300]}</i>\n\n"
        "⏸ Uploads for this account are paused (other accounts keep running).\n"
        "They will resume automatically as soon as you log in again 👇"
    )
    kb = Kb([[Btn("🍪 Log in with Session ID", callback_data="add:sess")],
             [Btn("🔑 Log in with Password", callback_data="add:pw")]])
    try:
        await send(tg_id, text, kb)
    except Exception:  # noqa: BLE001
        log.exception("alert failed")


async def status_loop():
    """batch स्टेटस मैसेज को लाइव अपडेट करता है और पूरा होने पर Done भेजता है।"""
    while True:
        await asyncio.sleep(5)
        try:
            dirty = list(DIRTY_BATCHES)
            DIRTY_BATCHES.clear()
            for bid in dirty:
                await _refresh_batch_message(bid)
        except Exception:  # noqa: BLE001
            log.exception("status loop error")


async def _refresh_batch_message(bid: int):
    b = db.get_batch(bid)
    if not b:
        return
    s = db.batch_stats(bid)
    left = s["pending"] + s["running"] + s["waiting_login"]
    text, kb = batch_view(bid)
    if b["status_chat"] and b["status_msg"]:
        try:
            await app.edit_message_text(b["status_chat"], b["status_msg"], text,
                                        reply_markup=kb, disable_web_page_preview=True)
        except MessageNotModified:
            pass
        except FloodWait as e:
            await asyncio.sleep(e.value)
            DIRTY_BATCHES.add(bid)
        except Exception as e:  # noqa: BLE001
            log.debug("status edit failed: %r", e)
    if left == 0 and db.mark_batch_finished(bid):
        ok = s["done"]
        if s["failed"] == 0:
            head = "✅ <b>Done!</b> Your videos have been uploaded 🎉"
        else:
            head = f"⚠️ <b>Upload finished</b> — {s['failed']} failed"
        msg = (
            f"{head}\n{LINE}\n"
            f"🚀 Upload #{bid}\n"
            f"🎬 {s['videos']} videos × 👤 {s['accounts']} accounts\n"
            f"✅ {ok} successful" + (f"   ❌ {s['failed']} failed" if s["failed"] else "")
        )
        kb2 = Kb([[Btn("📋 Details", callback_data=f"bt:d:{bid}"), Btn("📊 Dashboard", callback_data="dash:0")]])
        try:
            await send(b["tg_id"], msg, kb2)
        except Exception:  # noqa: BLE001
            log.exception("done msg failed")


async def cleanup_loop():
    while True:
        await asyncio.sleep(600)
        try:
            for v in db.videos_to_clean() + db.old_failed_videos(int(time.time()) - 3 * 86400):
                for p in (v["path"], v["thumb"]):
                    if p and not db.is_pool_file(p):   # Auto Post की वीडियो loop में दोबारा चलेंगी
                        Path(p).unlink(missing_ok=True)
                db.mark_video_cleaned(v["id"])
            # खाली batch फ़ोल्डर हटाना
            for folder in MEDIA_DIR.glob("b*"):
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            # 6 घंटे से पुराने अधूरे draft फ़ोल्डर
            for folder in MEDIA_DIR.glob("d*"):
                if folder.is_dir() and time.time() - folder.stat().st_mtime > 6 * 3600:
                    if not any(d["id"] == folder.name[1:] for d in DRAFTS.values()):
                        shutil.rmtree(folder, ignore_errors=True)
        except Exception:  # noqa: BLE001
            log.exception("cleanup error")


# ═════════════════════════ डैशबोर्ड / views ═════════════════════════

def dashboard_view(uid: int, page: int = 0):
    accs = sorted(db.list_accounts(uid), key=lambda a: a["views"], reverse=True)
    t = db.totals(uid)
    lines = [
        ui.title("📊", "DASHBOARD"),
        f"👁 Total views: <b>{num(t['views'])}</b>",
        f"🎬 Total Reels: <b>{t['reels']}</b>   👤 Accounts: <b>{len(accs)}</b>",
        f"📤 Uploads in last 24h: <b>{t['uploads_24h']}</b>",
        f"🕒 Views updated: {ui.ago(t['newest'])}",
        THIN,
    ]
    if not accs:
        lines.append("📭 No accounts added yet.")
    else:
        lines.append("🏆 <b>Account ranking</b> (by views)")
        chunk = accs[page * PAGE:(page + 1) * PAGE]
        for i, a in enumerate(chunk, page * PAGE):
            medal = ui.MEDALS[i] if i < 3 else f"{i + 1}."
            st = " 🔴" if a["status"] == "needs_login" else ""
            lines.append(
                f"{medal} <a href=\"{ui.profile_url(a['ig_username'])}\">@{esc(a['ig_username'])}</a>{st}"
                f" — 👁 <b>{num(a['views'])}</b> · 🎬 {a['reels']}"
            )
        top = db.top_reels(uid, 3)
        if top and top[0]["views"]:
            lines.append(f"\n🔥 <b>Top Reels</b>")
            for i, r in enumerate(top):
                if not r["views"]:
                    break
                lines.append(
                    f"{ui.MEDALS[i]} <a href=\"{ui.reel_url(r['code'])}\">👁 {num(r['views'])}</a>"
                    f" · @{esc(r['ig_username'])} · {ui.date(r['taken_at'])}"
                )
    lines.append("\n<i>Tap an account to see the views of each of its Reels</i>")

    rows = []
    chunk = accs[page * PAGE:(page + 1) * PAGE]
    for i in range(0, len(chunk), 2):
        rows.append([
            Btn(f"@{a['ig_username']} · {num(a['views'])}", callback_data=f"acc:{a['id']}:0")
            for a in chunk[i:i + 2]
        ])
    nav = pager("dash", page, len(accs))
    if nav:
        rows.append(nav)
    rows.append([Btn("🔄 Refresh All Views", callback_data=f"dref:{page}")])
    rows.append([home_btn()])
    return "\n".join(lines), Kb(rows)


@app.on_message(filters.private & filters.command(["dashboard", "views"]))
async def cmd_dashboard(_, m: Message):
    text, kb = dashboard_view(m.from_user.id)
    await m.reply_text(text, reply_markup=kb, disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^dash:(\d+)$"))
async def cb_dash(_, q: CallbackQuery):
    await q.answer()
    text, kb = dashboard_view(q.from_user.id, int(q.matches[0].group(1)))
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^dref:(\d+)$"))
async def cb_dash_refresh(_, q: CallbackQuery):
    uid = q.from_user.id
    page = int(q.matches[0].group(1))
    if uid in REFRESHING:
        await q.answer("⏳ A refresh is already running", show_alert=True)
        return
    accs = db.list_accounts(uid)
    if not accs:
        await q.answer("No accounts", show_alert=True)
        return
    await q.answer("🔄 Updating views...")
    REFRESHING.add(uid)
    try:
        failed = []
        for i, a in enumerate(accs, 1):
            await safe_edit(
                q.message,
                ui.title("🔄", "REFRESHING") + f"\n👁 Fetching views... <b>{i}/{len(accs)}</b>\n"
                f"@{esc(a['ig_username'])}\n{ui.bar(i - 1, len(accs))}",
            )
            if a["status"] == "needs_login":
                failed.append(a["ig_username"])
                continue
            if a["views_refreshed"] and time.time() - a["views_refreshed"] < 60:
                continue
            try:
                await LOOP.run_in_executor(executor, ig.fetch_views, a["id"], uid)
            except ig.NeedsLogin as e:
                failed.append(a["ig_username"])
                db.set_account_status(a["id"], "needs_login")
                db.pause_account_jobs(a["id"])
                await _alert_login(a["id"], uid, str(e))
            except Exception as e:  # noqa: BLE001
                failed.append(a["ig_username"])
                log.warning("refresh @%s failed: %r", a["ig_username"], e)
            if i < len(accs):
                await asyncio.sleep(2)
        text, kb = dashboard_view(uid, page)
        if failed:
            text += "\n\n⚠️ Could not get views for: " + ", ".join(f"@{esc(x)}" for x in failed[:10])
        await safe_edit(q.message, text, kb)
    finally:
        REFRESHING.discard(uid)


REELS_PER_PAGE = 10


def account_view(uid: int, acc_id: int, page: int = 0):
    a = db.account_brief(acc_id, uid)
    if not a:
        return "❌ Account not found (it may have been removed).", Kb([[Btn("👤 Accounts", callback_data="accs:0"), home_btn()]])
    total = db.count_reels(acc_id)
    reels = db.list_reels(acc_id, page * REELS_PER_PAGE, REELS_PER_PAGE)
    ok = a["status"] != "needs_login"
    lines = [
        f"👤 <b>@{esc(a['ig_username'])}</b>\n{LINE}",
        f"🔗 <a href=\"{ui.profile_url(a['ig_username'])}\">instagram.com/{esc(a['ig_username'])}</a>",
        f"{'🟢 Status: Active' if ok else '🔴 Status: Login required'}",
        f"👁 Total views: <b>{num(a['views'])}</b>   🎬 Reels: <b>{total}</b>",
        f"🕒 Views updated: {ui.ago(a['views_refreshed'])}",
        THIN,
    ]
    if not reels:
        lines.append("No Reels shown yet. Tap 🔄 Refresh Views.")
    else:
        lines.append(f"🎬 <b>Reels</b> (newest first)")
        for i, r in enumerate(reels, page * REELS_PER_PAGE + 1):
            bot_mark = " 🤖" if r["from_bot"] else ""
            lines.append(
                f"<b>{i}.</b> <a href=\"{ui.reel_url(r['code'])}\">👁 {num(r['views'])} views</a>"
                f" · {ui.date(r['taken_at'])}{bot_mark}"
            )
        lines.append("\n<i>🤖 = uploaded by this bot · tap a link to open it on Instagram</i>")
    rows = [[Btn("🔗 Open on Instagram", url=ui.profile_url(a["ig_username"]))]]
    rows.append([Btn("🔄 Refresh Views", callback_data=f"accr:{acc_id}:{page}"),
                 Btn("✏️ Change Bio", callback_data=f"bio:{acc_id}")])
    nav = pager(f"acc:{acc_id}", page, total, REELS_PER_PAGE)
    if nav:
        rows.append(nav)
    if not ok:
        rows.append([Btn("🍪 Log in again (Session)", callback_data="add:sess"),
                     Btn("🔑 With Password", callback_data="add:pw")])
    rows.append([Btn("🗑 Remove Account", callback_data=f"del:{acc_id}")])
    rows.append([Btn("📊 Dashboard", callback_data="dash:0"), Btn("👤 Accounts", callback_data="accs:0")])
    return "\n".join(lines), Kb(rows)


@app.on_callback_query(filters.regex(r"^acc:(\d+):(\d+)$"))
async def cb_account(_, q: CallbackQuery):
    await q.answer()
    text, kb = account_view(q.from_user.id, int(q.matches[0].group(1)), int(q.matches[0].group(2)))
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^accr:(\d+):(\d+)$"))
async def cb_account_refresh(_, q: CallbackQuery):
    uid = q.from_user.id
    acc_id, page = int(q.matches[0].group(1)), int(q.matches[0].group(2))
    a = db.account_brief(acc_id, uid)
    if not a:
        await q.answer("Account not found", show_alert=True)
        return
    if a["views_refreshed"] and time.time() - a["views_refreshed"] < 30:
        await q.answer("✅ Just updated", show_alert=False)
        text, kb = account_view(uid, acc_id, page)
        await safe_edit(q.message, text, kb)
        return
    await q.answer("🔄 Fetching views...")
    await safe_edit(q.message, f"🔄 Fetching views for <b>@{esc(a['ig_username'])}</b>...")
    note = ""
    try:
        n = await LOOP.run_in_executor(executor, ig.fetch_views, acc_id, uid)
        note = f"\n\n✅ {n} Reels updated"
    except ig.NeedsLogin as e:
        db.set_account_status(acc_id, "needs_login")
        db.pause_account_jobs(acc_id)
        note = f"\n\n🔴 {e}"
    except ig.IGError as e:
        note = f"\n\n⚠️ {e}"
    except Exception as e:  # noqa: BLE001
        log.exception("refresh crash")
        note = f"\n\n⚠️ {esc(e)}"
    text, kb = account_view(uid, acc_id, page)
    await safe_edit(q.message, text + note, kb)


# ═════════════════════════ अकाउंट्स मैनेज ═════════════════════════

def accounts_view(uid: int, page: int = 0):
    accs = db.list_accounts(uid)
    lines = [ui.title("👤", "ACCOUNTS"), f"Total accounts: <b>{len(accs)}</b>", ""]
    chunk = accs[page * PAGE:(page + 1) * PAGE]
    for i, a in enumerate(chunk, page * PAGE + 1):
        icon = ui.STATUS_ICON.get(a["status"] or "ok", "🟢")
        lines.append(
            f"{icon} <b>{i}.</b> <a href=\"{ui.profile_url(a['ig_username'])}\">@{esc(a['ig_username'])}</a>"
            f"  · 👁 {num(a['views'])}"
        )
    if not accs:
        lines.append("📭 No accounts added yet. Add one below 👇")
    else:
        lines.append("\n<i>🟢 Active · 🔴 Login required · tap a name to open Instagram</i>")
    rows = []
    for i in range(0, len(chunk), 2):
        rows.append([Btn(f"⚙️ @{a['ig_username']}", callback_data=f"acc:{a['id']}:0") for a in chunk[i:i + 2]])
    nav = pager("accs", page, len(accs))
    if nav:
        rows.append(nav)
    rows.append([Btn("🍪 Add with Session ID", callback_data="add:sess"),
                 Btn("🔑 Add with Password", callback_data="add:pw")])
    if accs:
        rows.append([Btn("✏️ Change All Bios", callback_data="bio:all")])
    rows.append([home_btn()])
    return "\n".join(lines), Kb(rows)


@app.on_message(filters.private & filters.command("accounts"))
async def cmd_accounts(_, m: Message):
    text, kb = accounts_view(m.from_user.id)
    await m.reply_text(text, reply_markup=kb, disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^accs:(\d+)$"))
async def cb_accounts(_, q: CallbackQuery):
    await q.answer()
    text, kb = accounts_view(q.from_user.id, int(q.matches[0].group(1)))
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^del:(\d+)$"))
async def cb_delete_ask(_, q: CallbackQuery):
    acc_id = int(q.matches[0].group(1))
    a = db.account_brief(acc_id, q.from_user.id)
    await q.answer()
    if not a:
        text, kb = accounts_view(q.from_user.id)
        await safe_edit(q.message, text, kb)
        return
    await safe_edit(
        q.message,
        f"🗑 Remove <b>@{esc(a['ig_username'])}</b>?\n\n"
        "Its remaining uploads will stop and its views data will be deleted. "
        "Your Instagram account itself is not affected.",
        Kb([[Btn("✅ Yes, Remove", callback_data=f"delc:{acc_id}"),
             Btn("❌ No", callback_data=f"acc:{acc_id}:0")]]),
    )


@app.on_callback_query(filters.regex(r"^delc:(\d+)$"))
async def cb_delete(_, q: CallbackQuery):
    acc_id = int(q.matches[0].group(1))
    ok = db.delete_account(acc_id, q.from_user.id)
    ig.forget_client(acc_id)
    await q.answer("🗑 Removed" if ok else "Already removed")
    text, kb = accounts_view(q.from_user.id)
    await safe_edit(q.message, text, kb)


# ═════════════════════════ बायो ═════════════════════════

@app.on_callback_query(filters.regex(r"^bio:(\d+|all)$"))
async def cb_bio(_, q: CallbackQuery):
    uid = q.from_user.id
    arg = q.matches[0].group(1)
    accs = db.list_accounts(uid)
    if arg == "all":
        ids = [a["id"] for a in accs]
        who = f"all <b>{len(ids)}</b> accounts"
    else:
        a = db.account_brief(int(arg), uid)
        if not a:
            await q.answer("Account not found", show_alert=True)
            return
        ids = [a["id"]]
        who = f"<b>@{esc(a['ig_username'])}</b>"
    if not ids:
        await q.answer("No accounts", show_alert=True)
        return
    await q.answer()
    STATE[uid] = {"step": "bio", "ids": ids}
    await send(
        uid,
        ui.title("✏️", "SET BIO") + f"\nSend the new bio for {who} 👇\n\n"
        "• Up to 150 characters\n• New lines, emoji, @mentions and #hashtags all work\n\n(/cancel to cancel)",
    )


async def run_bio(uid: int, ids: list[int], text: str):
    status = await send(uid, f"⏳ Setting bio... (0/{len(ids)})")
    ok, bad = [], []
    for i, acc_id in enumerate(ids, 1):
        a = db.account_brief(acc_id, uid)
        if not a:
            continue
        try:
            await LOOP.run_in_executor(executor, ig.set_bio, acc_id, uid, text)
            ok.append(a["ig_username"])
        except ig.IGError as e:
            bad.append((a["ig_username"], _strip_tags(str(e))))
        except Exception as e:  # noqa: BLE001
            bad.append((a["ig_username"], str(e)))
        await safe_edit(status, f"⏳ Setting bio... ({i}/{len(ids)})\n{ui.bar(i, len(ids))}")
        if i < len(ids):
            await asyncio.sleep(3)
    lines = [ui.title("✏️", "BIO UPDATED")]
    lines.append(f"<blockquote>{esc(text)}</blockquote>")
    if ok:
        lines.append(f"✅ {len(ok)} accounts: " + ", ".join(f"@{esc(x)}" for x in ok[:20]))
    for name, err in bad[:20]:
        lines.append(f"❌ @{esc(name)} — <i>{esc(err[:120])}</i>")
    kb = Kb([[Btn("👤 Accounts", callback_data="accs:0"), home_btn()]])
    await safe_edit(status, "\n".join(lines), kb)



# ═════════════════════════ 🤖 Auto Post ═════════════════════════

AP_INTERVALS = [60, 120, 180, 240, 300, 360, 480, 720, 1440]   # मिनट
AP_COUNTS = [1, 2, 3, 4, 5, 10]
POOL_IDX = iter(range(int(time.time()) % 1_000_000 * 1000, 10**12))
POOL_PANEL: dict[int, dict] = {}   # tg_id -> {"msg": Message, "added": n, "task": redraw}


def _every(minutes: int) -> str:
    if minutes % 60 == 0:
        h = minutes // 60
        return f"{h} hour" + ("s" if h != 1 else "")
    return f"{minutes} min"


def _when(ts: int) -> str:
    left = int(ts) - int(time.time())
    clock = ui.local(ts).strftime("%d %b, %I:%M %p")
    if left <= 60:
        return f"now ({clock})"
    return f"in {ui.duration(left).lstrip('~')} ({clock})"


def ap_view(uid: int):
    ap = db.get_autopilot(uid)
    pool = db.pool_count(uid)
    cap = (ap["caption"] or "").strip()
    cap_prev = cap if len(cap) <= 150 else cap[:147] + "..."
    on = bool(ap["enabled"])
    lines = [
        ui.title("🤖", "AUTO POST"),
        f"Status: {'🟢 <b>Running</b>' if on else '🔴 <b>Stopped</b>'}",
        THIN,
        f"⏰ Every: <b>{_every(ap['interval_min'])}</b>",
        f"🎬 Videos per post: <b>{ap['per_run']}</b>",
        f"👤 Accounts: <b>{len(ap['accounts'])}</b>",
        f"📦 Videos in pool: <b>{pool}</b>" + ("  🔁 <i>repeat in a loop</i>" if pool else ""),
        f"📝 Caption:\n<blockquote>{esc(cap_prev) if cap else '<i>(no caption)</i>'}</blockquote>",
    ]
    if on:
        lines.append(f"⏭ Next post: <b>{_when(ap['next_run'])}</b>")
        if not pool:
            lines.append("⚠️ Pool is empty — add videos or nothing will be posted.")
    if ap["last_run"]:
        lines.append(f"🕒 Last post: {ui.ago(ap['last_run'])}")
    lines.append(
        "\n<i>Add videos to the pool once. Every interval the bot posts the next videos from the pool "
        "to all selected accounts with the caption above. When it reaches the end it starts again "
        "from the first video — so the same videos keep posting until you tap ⏹ Stop.</i>"
    )
    rows = [[Btn("⏹ Stop Auto Post", callback_data="ap:stop")] if on
            else [Btn("▶️ Start Auto Post", callback_data="ap:start")]]
    rows.append([Btn("⏰ Interval", callback_data="ap:int"), Btn("🎬 Videos/Post", callback_data="ap:cnt")])
    rows.append([Btn("👤 Accounts", callback_data="ap:acc:0"), Btn("📝 Caption", callback_data="ap:cap")])
    rows.append([Btn("➕ Add Videos", callback_data="ap:pool")]
                + ([Btn("🗑 Clear Pool", callback_data="ap:clear")] if pool else []))
    rows.append([Btn("🔄 Refresh", callback_data="ap"), home_btn()])
    return "\n".join(lines), Kb(rows)


@app.on_message(filters.private & filters.command("autopost"))
async def cmd_autopost(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    text, kb = ap_view(m.from_user.id)
    await m.reply_text(text, reply_markup=kb, disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^ap$"))
async def cb_ap(_, q: CallbackQuery):
    STATE.pop(q.from_user.id, None)
    await q.answer()
    text, kb = ap_view(q.from_user.id)
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^ap:(start|stop|int|cnt|cap|pool|clear|clearok|capnone|caplast|pooldone)$"))
async def cb_ap_action(_, q: CallbackQuery):
    uid = q.from_user.id
    action = q.matches[0].group(1)
    ap = db.get_autopilot(uid)

    if action == "start":
        if not ap["accounts"]:
            await q.answer("⚠️ Select accounts first (👤 Accounts)", show_alert=True)
            return
        db.update_autopilot(uid, enabled=1, next_run=int(time.time()), empty_alerted=0)
        await q.answer("▶️ Auto Post started — first post goes out now", show_alert=True)
    elif action == "stop":
        db.update_autopilot(uid, enabled=0)
        await q.answer("⏹ Auto Post stopped", show_alert=True)
    elif action == "int":
        await q.answer()
        rows, row = [], []
        for mins in AP_INTERVALS:
            mark = "✅ " if mins == ap["interval_min"] else ""
            row.append(Btn(f"{mark}{_every(mins)}", callback_data=f"ap:setint:{mins}"))
            if len(row) == 3:
                rows.append(row); row = []
        if row:
            rows.append(row)
        rows.append([Btn("✍️ Custom (hours)", callback_data="ap:setint:custom")])
        rows.append([Btn("⬅️ Back", callback_data="ap")])
        await safe_edit(q.message, ui.title("⏰", "INTERVAL") + "\nHow often should the bot post?", Kb(rows))
        return
    elif action == "cnt":
        await q.answer()
        row = [Btn(("✅ " if n == ap["per_run"] else "") + str(n), callback_data=f"ap:setcnt:{n}")
               for n in AP_COUNTS]
        rows = [row[:3], row[3:], [Btn("✍️ Custom", callback_data="ap:setcnt:custom")],
                [Btn("⬅️ Back", callback_data="ap")]]
        await safe_edit(q.message, ui.title("🎬", "VIDEOS PER POST") +
                        "\nHow many videos should be uploaded each time?\n"
                        "<i>Each video goes to every selected account.</i>", Kb(rows))
        return
    elif action == "cap":
        await q.answer()
        STATE[uid] = {"step": "ap_caption"}
        last = db.get_last_caption(uid)
        rows = []
        if last:
            rows.append([Btn("♻️ Use Last Caption", callback_data="ap:caplast")])
        rows.append([Btn("⏭ No Caption", callback_data="ap:capnone")])
        rows.append([Btn("⬅️ Back", callback_data="ap")])
        await safe_edit(q.message, ui.title("📝", "AUTO POST CAPTION") +
                        "\n✍️ Type and send the caption to use on every auto-posted video 👇", Kb(rows))
        return
    elif action in ("caplast", "capnone"):
        STATE.pop(uid, None)
        db.update_autopilot(uid, caption=(db.get_last_caption(uid) or "") if action == "caplast" else "")
        await q.answer("✅ Caption saved")
    elif action == "pool":
        await q.answer()
        STATE[uid] = {"step": "ap_pool"}
        POOL_PANEL[uid] = {"msg": q.message, "added": 0, "pending": 0, "failed": 0, "task": None}
        await safe_edit(q.message, _pool_text(uid), _pool_kb())
        return
    elif action == "pooldone":
        p = POOL_PANEL.get(uid)
        if p and p["pending"]:
            await q.answer(f"⏳ {p['pending']} videos are still processing — wait a moment", show_alert=True)
            return
        STATE.pop(uid, None)
        POOL_PANEL.pop(uid, None)
        await q.answer("✅ Saved to pool")
    elif action == "clear":
        await q.answer()
        await safe_edit(q.message, f"🗑 Remove all <b>{db.pool_count(uid)}</b> videos from the pool?",
                        Kb([[Btn("✅ Yes, Clear", callback_data="ap:clearok"), Btn("❌ No", callback_data="ap")]]))
        return
    elif action == "clearok":
        for v in db.clear_pool(uid):
            for p in (v["path"], v["thumb"]):
                if p:
                    Path(p).unlink(missing_ok=True)
        await q.answer("🗑 Pool cleared")
    text, kb = ap_view(uid)
    await safe_edit(q.message, text, kb)


@app.on_callback_query(filters.regex(r"^ap:(setint|setcnt):(\d+|custom)$"))
async def cb_ap_set(_, q: CallbackQuery):
    uid = q.from_user.id
    kind, val = q.matches[0].group(1), q.matches[0].group(2)
    if val == "custom":
        await q.answer()
        if kind == "setint":
            STATE[uid] = {"step": "ap_interval"}
            await send(uid, "⏰ Send the interval in <b>hours</b> (e.g. <code>5</code> or <code>1.5</code>):")
        else:
            STATE[uid] = {"step": "ap_count"}
            await send(uid, "🎬 Send how many videos per post (e.g. <code>7</code>):")
        return
    ap = db.get_autopilot(uid)
    if kind == "setint":
        mins = int(val)
        fields = {"interval_min": mins}
        if ap["enabled"]:
            base = ap["last_run"] or int(time.time())
            fields["next_run"] = max(int(time.time()), base + mins * 60)
        db.update_autopilot(uid, **fields)
        await q.answer(f"✅ Every {_every(mins)}")
    else:
        db.update_autopilot(uid, per_run=int(val))
        await q.answer(f"✅ {val} videos per post")
    text, kb = ap_view(uid)
    await safe_edit(q.message, text, kb)


async def ap_text_input(uid: int, step: str, m: Message):
    ap = db.get_autopilot(uid)
    if step == "ap_caption":
        db.update_autopilot(uid, caption=m.text)
        db.set_last_caption(uid, m.text)
    elif step == "ap_interval":
        try:
            hours = float(m.text.replace(",", ".").lower().replace("h", "").strip())
            assert 0.25 <= hours <= 168
        except Exception:  # noqa: BLE001
            await m.reply_text("⚠️ Send a number of hours between 0.25 and 168, e.g. <code>5</code>")
            return
        mins = int(round(hours * 60))
        fields = {"interval_min": mins}
        if ap["enabled"]:
            base = ap["last_run"] or int(time.time())
            fields["next_run"] = max(int(time.time()), base + mins * 60)
        db.update_autopilot(uid, **fields)
    elif step == "ap_count":
        try:
            n = int(m.text.strip())
            assert 1 <= n <= 100
        except Exception:  # noqa: BLE001
            await m.reply_text("⚠️ Send a number between 1 and 100")
            return
        db.update_autopilot(uid, per_run=n)
    STATE.pop(uid, None)
    text, kb = ap_view(uid)
    await m.reply_text("✅ Saved\n\n" + text, reply_markup=kb, disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^ap:acc:(t|p|all|none|save)?:?(\d+)?$"))
async def cb_ap_accounts(_, q: CallbackQuery):
    uid = q.from_user.id
    action, arg = q.matches[0].group(1), q.matches[0].group(2)
    ap = db.get_autopilot(uid)
    sel = set(ap["accounts"])
    accs = db.list_accounts(uid)
    page = 0
    if action == "t":
        sel ^= {int(arg)}
    elif action == "p":
        page = int(arg)
    elif action == "all":
        sel = {a["id"] for a in accs}
    elif action == "none":
        sel = set()
    elif action is None and arg:
        page = int(arg)
    db.update_autopilot(uid, accounts=list(sel))
    if action == "save":
        await q.answer(f"✅ {len(sel)} accounts saved")
        text, kb = ap_view(uid)
        await safe_edit(q.message, text, kb)
        return
    await q.answer()
    if action == "t":
        page = next((i // PAGE for i, a in enumerate(accs) if a["id"] == int(arg)), 0)
    text = (ui.title("👤", "AUTO POST ACCOUNTS") +
            f"\n✅ Selected: <b>{len(sel)}</b> / {len(accs)}\n\nTick the accounts Auto Post should upload to.")
    rows = []
    chunk = accs[page * PAGE:(page + 1) * PAGE]
    for i in range(0, len(chunk), 2):
        rows.append([Btn(f"{'✅' if a['id'] in sel else '⬜'} @{a['ig_username']}"
                         + (" 🔴" if a["status"] == "needs_login" else ""),
                         callback_data=f"ap:acc:t:{a['id']}") for a in chunk[i:i + 2]])
    nav = pager("ap:acc:p", page, len(accs))
    if nav:
        rows.append(nav)
    rows.append([Btn("☑️ Select All", callback_data="ap:acc:all:0"),
                 Btn("✖️ Clear", callback_data="ap:acc:none:0")])
    rows.append([Btn(f"✅ Save ({len(sel)})", callback_data="ap:acc:save:0")])
    await safe_edit(q.message, text, Kb(rows))


def _pool_text(uid: int) -> str:
    p = POOL_PANEL.get(uid, {})
    lines = [
        ui.title("➕", "ADD VIDEOS TO POOL"),
        "📤 Send as many videos as you like (send as <b>File</b> for best quality).",
        "",
        f"📦 Total in pool: <b>{db.pool_count(uid)}</b>",
    ]
    if p.get("added"):
        lines.append(f"✅ Added now: <b>{p['added']}</b>")
    if p.get("pending"):
        lines.append(f"⏳ Processing: <b>{p['pending']}</b>")
    if p.get("failed"):
        lines.append(f"❌ Failed: <b>{p['failed']}</b>")
    lines.append("\nTap ✅ Done Adding when finished.")
    return "\n".join(lines)


def _pool_kb():
    return Kb([[Btn("✅ Done Adding", callback_data="ap:pooldone")]])


def _pool_redraw(uid: int, resend: bool):
    p = POOL_PANEL.get(uid)
    if not p:
        return
    if p["task"] and not p["task"].done():
        p["task"].cancel()
        resend = True

    async def later():
        await asyncio.sleep(1.5)
        if uid not in POOL_PANEL:
            return
        if resend:
            old = p["msg"]
            p["msg"] = await send(uid, _pool_text(uid), _pool_kb())
            await _try_delete(old)
        else:
            await safe_edit(p["msg"], _pool_text(uid), _pool_kb())

    p["task"] = asyncio.create_task(later())


async def ap_add_pool_video(uid: int, m: Message):
    p = POOL_PANEL.setdefault(uid, {"msg": None, "added": 0, "pending": 0, "failed": 0, "task": None})
    folder = MEDIA_DIR / f"pool{uid}"
    folder.mkdir(parents=True, exist_ok=True)
    p["pending"] += 1
    if p["msg"] is None:
        p["msg"] = await send(uid, _pool_text(uid), _pool_kb())
    _pool_redraw(uid, resend=True)
    try:
        video, thumb = await _download_and_prepare(m, folder, next(POOL_IDX))
        db.add_pool_video(uid, video, thumb)
        db.update_autopilot(uid, empty_alerted=0)
        p["added"] += 1
    except Exception as e:  # noqa: BLE001
        log.warning("pool video failed: %r", e)
        p["failed"] += 1
    finally:
        p["pending"] -= 1
    _pool_redraw(uid, resend=False)


async def autopilot_loop():
    """हर 30 सेकंड: जिनका टाइम आ गया उनके लिए pool से वीडियो लेकर batch बनाता है।"""
    while True:
        await asyncio.sleep(30)
        try:
            for ap in db.due_autopilots():
                await _autopilot_run(ap)
        except Exception:  # noqa: BLE001
            log.exception("autopilot loop error")


async def _autopilot_run(ap: dict):
    uid = ap["tg_id"]
    now_ = int(time.time())
    interval = ap["interval_min"] * 60
    # अगली बार का समय (बॉट बंद रहा हो तो भी आगे का ही समय)
    nxt = ap["next_run"] + interval
    if nxt <= now_:
        nxt = now_ + interval

    if not ap["accounts"]:
        db.update_autopilot(uid, next_run=nxt)
        await send(uid, "⚠️ <b>Auto Post</b>: no accounts selected — skipped this post.",
                   Kb([[Btn("🤖 Auto Post", callback_data="ap")]]))
        return
    vids = db.take_pool_videos(uid, ap["per_run"], ap.get("cursor") or 0)
    vids = [v for v in vids if v["path"] and Path(v["path"]).exists()]
    if not vids:
        db.update_autopilot(uid, next_run=nxt)
        if not ap["empty_alerted"]:
            db.update_autopilot(uid, empty_alerted=1)
            await send(uid, ui.title("📭", "AUTO POST POOL EMPTY") +
                       "\nThere are no videos in the pool. Add videos — Auto Post keeps running and will "
                       f"post them at the next slot ({_when(nxt)}).",
                       Kb([[Btn("➕ Add Videos", callback_data="ap:pool")],
                           [Btn("🤖 Auto Post", callback_data="ap")]]))
        return

    caption = ap["caption"] or ""
    batch_id = db.create_batch(uid, caption, [(v["path"], v["thumb"]) for v in vids], ap["accounts"])
    db.mark_auto_batch(batch_id)
    db.update_autopilot(uid, next_run=nxt, last_run=now_, cursor=vids[-1]["id"])
    text, kb = batch_view(batch_id)
    left = db.pool_count(uid)
    note = (f"\n\n🤖 <b>Auto Post</b> · next post {_when(nxt)} · 📦 {left} videos in loop")
    msg = await send(uid, text + note, kb)
    db.set_batch_message(batch_id, msg.chat.id, msg.id)
    log.info("autopost user=%s batch #%s: %s videos × %s accounts", uid, batch_id, len(vids), len(ap["accounts"]))

# ═════════════════════════ start ═════════════════════════

async def main():
    global LOOP, DL_SEM
    LOOP = asyncio.get_running_loop()
    DL_SEM = asyncio.Semaphore(3)
    db.init()
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    # अधूरे draft फ़ोल्डर (रीस्टार्ट से पहले के) हटाना
    for folder in MEDIA_DIR.glob("d*"):
        shutil.rmtree(folder, ignore_errors=True)

    await app.start()
    me = await app.get_me()
    try:
        await app.set_bot_commands([
            BotCommand("start", "🏠 Main menu"),
            BotCommand("upload", "🚀 New upload"),
            BotCommand("autopost", "🤖 Auto Post (scheduled uploads)"),
            BotCommand("dashboard", "📊 Views dashboard"),
            BotCommand("accounts", "👤 Accounts"),
            BotCommand("session", "🍪 Add account with Session ID"),
            BotCommand("add", "🔑 Add account with password"),
            BotCommand("cancel", "❌ Cancel"),
            BotCommand("help", "❓ Help"),
        ])
    except Exception:  # noqa: BLE001
        log.warning("set_bot_commands failed")

    for b in db.active_batches():
        DIRTY_BATCHES.add(b["id"])
    asyncio.create_task(worker_loop())
    asyncio.create_task(status_loop())
    asyncio.create_task(cleanup_loop())
    asyncio.create_task(autopilot_loop())
    log.info("Bot started: @%s | gap=%ss parallel=%s", me.username, UPLOAD_GAP_SECONDS, MAX_PARALLEL_UPLOADS)
    await idle()
    await app.stop()


if __name__ == "__main__":
    app.run(main())
