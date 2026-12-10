"""Instagram Reel Upload Bot — Telegram पर वीडियो + कैप्शन भेजो, Instagram पर अपलोड।"""
import asyncio
import concurrent.futures
import html
import logging
import secrets
import shutil
import time
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import db
import ig
from config import (
    API_HASH,
    API_ID,
    BOT_TOKEN,
    DATA_DIR,
    MAX_ACCOUNTS_PER_USER,
    MAX_PARALLEL_UPLOADS,
    TMP_DIR,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logging.getLogger("pyrogram").setLevel(logging.WARNING)
logging.getLogger("instagrapi").setLevel(logging.WARNING)
log = logging.getLogger("bot")

app = Client(
    "igbot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workdir=str(DATA_DIR),
    parse_mode=ParseMode.HTML,
)

executor = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_PARALLEL_UPLOADS + 4)
upload_sem: asyncio.Semaphore  # main() में बनता है
LOOP: asyncio.AbstractEventLoop

# बातचीत की स्थिति: tg_id -> {"step": ..., ...}
STATE: dict[int, dict] = {}
# कोड का इंतज़ार: tg_id -> Future (thread से set नहीं, loop से set होता है)
CODE_WAITERS: dict[int, concurrent.futures.Future] = {}
# अकाउंट चुनने तक रुके हुए वीडियो: key -> {...}
PENDING: dict[str, dict] = {}

CODE_TIMEOUT = 300  # सेकंड


def esc(s) -> str:
    return html.escape(str(s or ""))


# ───────────────────────── कोड माँगना (thread से) ─────────────────────────

def make_ask_code(tg_id: int):
    def ask_code(prompt: str) -> str:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        CODE_WAITERS[tg_id] = fut
        try:
            asyncio.run_coroutine_threadsafe(
                app.send_message(tg_id, prompt), LOOP
            ).result(timeout=60)
            code = fut.result(timeout=CODE_TIMEOUT)
            return "".join(ch for ch in code if ch.isalnum())
        except concurrent.futures.TimeoutError:
            asyncio.run_coroutine_threadsafe(
                app.send_message(tg_id, "⌛ कोड का समय खत्म हो गया।"), LOOP
            )
            return ""
        finally:
            if CODE_WAITERS.get(tg_id) is fut:
                CODE_WAITERS.pop(tg_id, None)

    return ask_code


# ───────────────────────── कमांड्स ─────────────────────────

HELP = (
    "👋 <b>Instagram Reel Upload Bot</b>\n\n"
    "1️⃣ /add — अपना Instagram अकाउंट जोड़ें (यूज़रनेम/ईमेल/मोबाइल + पासवर्ड)\n"
    "2️⃣ वीडियो भेजें और उसी के <b>कैप्शन</b> में अपना Instagram कैप्शन लिखें\n"
    "3️⃣ बस! वीडियो Reel बनकर अपलोड हो जाएगी और ✅ Done आ जाएगा\n\n"
    "🍪 /session — पासवर्ड लॉगिन न चले तो Session ID से अकाउंट जोड़ें\n"
    "📋 /accounts — जुड़े हुए अकाउंट देखें / हटाएँ\n"
    "❌ /cancel — चल रहा काम रोकें\n\n"
    "💡 टिप: क्वालिटी के लिए वीडियो को <b>File</b> की तरह भेजें (compress नहीं होगी)।\n"
    "🔒 आपका पासवर्ड encrypted रखा जाता है और आपका मैसेज तुरंत डिलीट कर दिया जाता है।"
)


@app.on_message(filters.private & filters.command(["start", "help"]))
async def cmd_start(_, m: Message):
    db.touch_user(m.from_user.id, m.from_user.first_name or "")
    STATE.pop(m.from_user.id, None)
    await m.reply_text(HELP, disable_web_page_preview=True)


@app.on_message(filters.private & filters.command("cancel"))
async def cmd_cancel(_, m: Message):
    uid = m.from_user.id
    STATE.pop(uid, None)
    fut = CODE_WAITERS.pop(uid, None)
    if fut and not fut.done():
        fut.set_result("")
    for key in [k for k, p in PENDING.items() if p["tg_id"] == uid and not p.get("started")]:
        _drop_pending(key)
    await m.reply_text("❌ रद्द कर दिया।")


@app.on_message(filters.private & filters.command("add"))
async def cmd_add(_, m: Message):
    uid = m.from_user.id
    db.touch_user(uid, m.from_user.first_name or "")
    if len(db.list_accounts(uid)) >= MAX_ACCOUNTS_PER_USER:
        await m.reply_text(f"⚠️ आप ज़्यादा से ज़्यादा {MAX_ACCOUNTS_PER_USER} अकाउंट जोड़ सकते हैं।")
        return
    STATE[uid] = {"step": "username"}
    await m.reply_text(
        "📝 अपना Instagram <b>यूज़रनेम</b> या <b>ईमेल</b> या <b>मोबाइल नंबर</b> भेजें:\n\n"
        "(रद्द करने के लिए /cancel)"
    )


SESSION_HELP = (
    "🍪 <b>Session ID से अकाउंट जोड़ें</b>\n\n"
    "1️⃣ कंप्यूटर के Chrome में instagram.com खोलकर अपने अकाउंट में लॉगिन करें\n"
    "2️⃣ <b>F12</b> दबाएँ → <b>Application</b> टैब → बाएँ <b>Cookies</b> → https://www.instagram.com\n"
    "3️⃣ <code>sessionid</code> वाली लाइन की <b>Value</b> पूरी कॉपी करें\n"
    "4️⃣ वो वैल्यू यहाँ भेज दें (मैसेज तुरंत डिलीट हो जाएगा)\n\n"
    "⚠️ ब्राउज़र में Instagram से <b>Log out</b> मत करना, वरना ये Session ID बंद हो जाएगी। "
    "बस टैब बंद कर दें।\n\n"
    "(रद्द करने के लिए /cancel)"
)


@app.on_message(filters.private & filters.command("session"))
async def cmd_session(_, m: Message):
    uid = m.from_user.id
    db.touch_user(uid, m.from_user.first_name or "")
    if len(db.list_accounts(uid)) >= MAX_ACCOUNTS_PER_USER:
        await m.reply_text(f"⚠️ आप ज़्यादा से ज़्यादा {MAX_ACCOUNTS_PER_USER} अकाउंट जोड़ सकते हैं।")
        return
    STATE[uid] = {"step": "session"}
    await m.reply_text(SESSION_HELP, disable_web_page_preview=True)


@app.on_message(filters.private & filters.command("accounts"))
async def cmd_accounts(_, m: Message):
    await _show_accounts(m.from_user.id, m)


async def _show_accounts(uid: int, m: Message, edit: bool = False):
    accs = db.list_accounts(uid)
    if not accs:
        text = "📭 अभी कोई अकाउंट नहीं जुड़ा है। /add से जोड़ें।"
        markup = None
    else:
        text = "📋 <b>आपके Instagram अकाउंट:</b>\n\n" + "\n".join(
            f"• @{esc(a['ig_username'])}" for a in accs
        ) + "\n\nहटाने के लिए नीचे दबाएँ 👇"
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"🗑 @{a['ig_username']} हटाएँ", f"del:{a['id']}")] for a in accs]
        )
    if edit:
        await m.edit_text(text, reply_markup=markup)
    else:
        await m.reply_text(text, reply_markup=markup)


@app.on_callback_query(filters.regex(r"^del:(\d+)$"))
async def cb_delete(_, q: CallbackQuery):
    acc_id = int(q.matches[0].group(1))
    ok = db.delete_account(acc_id, q.from_user.id)
    await q.answer("🗑 हटा दिया" if ok else "पहले ही हटाया जा चुका है")
    await _show_accounts(q.from_user.id, q.message, edit=True)


@app.on_message(filters.private & filters.command("skip"))
async def cmd_skip(_, m: Message):
    uid = m.from_user.id
    st = STATE.get(uid)
    if st and st.get("step") == "caption":
        STATE.pop(uid, None)
        p = PENDING.get(st["key"])
        if p:
            p["caption"] = ""
            await _choose_account_or_start(st["key"], m)
    else:
        await m.reply_text("अभी स्किप करने के लिए कुछ नहीं है।")


# ───────────────────────── टेक्स्ट (लॉगिन स्टेप्स / कोड / कैप्शन) ─────────────────────────

@app.on_message(filters.private & filters.text & ~filters.regex(r"^/"))
async def on_text(_, m: Message):
    uid = m.from_user.id
    text = m.text.strip()

    # 1) कोई कोड माँगा गया है?
    fut = CODE_WAITERS.get(uid)
    if fut and not fut.done():
        fut.set_result(text)
        await m.reply_text("⏳ कोड चेक हो रहा है...")
        return

    st = STATE.get(uid)
    if not st:
        await m.reply_text("🎬 वीडियो भेजें (कैप्शन के साथ), या /help देखें।")
        return

    if st["step"] == "username":
        st["username"] = text.lstrip("@")
        st["step"] = "password"
        await m.reply_text("🔑 अब <b>पासवर्ड</b> भेजें (मैसेज तुरंत डिलीट कर दिया जाएगा):")
        return

    if st["step"] == "password":
        username, password = st["username"], m.text  # पासवर्ड में spaces हो सकते हैं
        st["step"] = "logging_in"
        try:
            await m.delete()
        except Exception:  # noqa: BLE001
            pass
        status = await app.send_message(uid, f"⏳ @{esc(username)} में लॉगिन हो रहा है...")
        try:
            res = await LOOP.run_in_executor(
                executor, ig.login, uid, username, password, make_ask_code(uid)
            )
        except ig.IGError as e:
            await status.edit_text(str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("login crash")
            await status.edit_text(f"❌ लॉगिन नहीं हुआ: {esc(e)}")
        else:
            await status.edit_text(
                f"✅ <b>@{esc(res['username'])}</b> जुड़ गया!\n\n"
                "अब वीडियो भेजें, उसके कैप्शन में अपना Instagram कैप्शन लिखें — "
                "वो तुरंत अपलोड हो जाएगी।"
            )
        finally:
            STATE.pop(uid, None)
        return

    if st["step"] == "session":
        st["step"] = "logging_in"
        try:
            await m.delete()
        except Exception:  # noqa: BLE001
            pass
        status = await app.send_message(uid, "⏳ Session ID से लॉगिन हो रहा है...")
        try:
            res = await LOOP.run_in_executor(executor, ig.login_session, uid, m.text)
        except ig.IGError as e:
            await status.edit_text(str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("session login crash")
            await status.edit_text(f"❌ लॉगिन नहीं हुआ: {esc(e)}")
        else:
            await status.edit_text(
                f"✅ <b>@{esc(res['username'])}</b> जुड़ गया!\n\n"
                "अब वीडियो भेजें, उसके कैप्शन में अपना Instagram कैप्शन लिखें — "
                "वो तुरंत अपलोड हो जाएगी।"
            )
        finally:
            STATE.pop(uid, None)
        return

    if st["step"] == "logging_in":
        await m.reply_text("⏳ लॉगिन चल रहा है, थोड़ा रुकें...")
        return

    if st["step"] == "caption":
        STATE.pop(uid, None)
        p = PENDING.get(st["key"])
        if not p:
            await m.reply_text("⚠️ वीडियो नहीं मिली, दोबारा भेजें।")
            return
        p["caption"] = m.text
        await _choose_account_or_start(st["key"], m)
        return


# ───────────────────────── वीडियो ─────────────────────────

def _is_video_doc(_, __, m: Message) -> bool:
    d = m.document
    return bool(d and (d.mime_type or "").startswith("video/"))


video_doc = filters.create(_is_video_doc)


@app.on_message(filters.private & (filters.video | video_doc))
async def on_video(_, m: Message):
    uid = m.from_user.id
    db.touch_user(uid, m.from_user.first_name or "")
    if STATE.get(uid, {}).get("step") in ("username", "password", "session", "logging_in"):
        await m.reply_text("⚠️ पहले अकाउंट जोड़ना पूरा करें या /cancel करें।")
        return
    if not db.list_accounts(uid):
        await m.reply_text("📭 पहले /add से अपना Instagram अकाउंट जोड़ें, फिर वीडियो भेजें।")
        return

    key = secrets.token_hex(4)
    PENDING[key] = {
        "tg_id": uid,
        "chat_id": m.chat.id,
        "msg": m,
        "caption": m.caption or None,
        "created": time.time(),
        "download": asyncio.create_task(_download(m, key)),  # तुरंत डाउनलोड शुरू
    }

    if PENDING[key]["caption"] is None:
        STATE[uid] = {"step": "caption", "key": key}
        await m.reply_text(
            "✍️ इस वीडियो का <b>कैप्शन</b> भेजें।\nबिना कैप्शन अपलोड करना हो तो /skip"
        )
        return
    await _choose_account_or_start(key, m)


async def _download(m: Message, key: str) -> Path:
    folder = TMP_DIR / key
    folder.mkdir(parents=True, exist_ok=True)
    media = m.video or m.document
    name = getattr(media, "file_name", None) or "video.mp4"
    ext = Path(name).suffix or ".mp4"
    path = await m.download(file_name=str(folder / f"source{ext}"))
    return Path(path)


async def _choose_account_or_start(key: str, m: Message):
    p = PENDING[key]
    accs = db.list_accounts(p["tg_id"])
    if not accs:
        _drop_pending(key)
        await m.reply_text("📭 कोई अकाउंट नहीं जुड़ा। /add करें।")
        return
    if len(accs) == 1:
        await _start_upload(key, [accs[0]["id"]], reply_to=p["msg"])
        return
    rows = [[InlineKeyboardButton(f"📸 @{a['ig_username']}", f"up:{key}:{a['id']}")] for a in accs]
    rows.append([InlineKeyboardButton("✅ सभी अकाउंट पर", f"up:{key}:all")])
    rows.append([InlineKeyboardButton("❌ रद्द करें", f"up:{key}:cancel")])
    await p["msg"].reply_text(
        "📲 किस अकाउंट पर अपलोड करना है?", reply_markup=InlineKeyboardMarkup(rows)
    )


@app.on_callback_query(filters.regex(r"^up:([0-9a-f]+):(\w+)$"))
async def cb_upload(_, q: CallbackQuery):
    key, choice = q.matches[0].group(1), q.matches[0].group(2)
    p = PENDING.get(key)
    if not p or p["tg_id"] != q.from_user.id or p.get("started"):
        await q.answer("ये वीडियो अब उपलब्ध नहीं है", show_alert=True)
        return
    await q.answer()
    if choice == "cancel":
        _drop_pending(key)
        await q.message.edit_text("❌ अपलोड रद्द।")
        return
    accs = db.list_accounts(p["tg_id"])
    ids = [a["id"] for a in accs] if choice == "all" else [int(choice)]
    await q.message.delete()
    await _start_upload(key, ids, reply_to=p["msg"])


def _drop_pending(key: str):
    p = PENDING.pop(key, None)
    if p:
        t = p.get("download")
        if t and not t.done():
            t.cancel()
        shutil.rmtree(TMP_DIR / key, ignore_errors=True)


async def _start_upload(key: str, account_ids: list[int], reply_to: Message):
    p = PENDING[key]
    p["started"] = True
    uid = p["tg_id"]
    status = await reply_to.reply_text("📥 वीडियो डाउनलोड हो रही है...")
    try:
        try:
            src = await p["download"]
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("download failed")
            await status.edit_text(f"❌ वीडियो डाउनलोड नहीं हुई: {esc(e)}")
            return

        await status.edit_text("⚙️ वीडियो तैयार हो रही है...")
        try:
            video, thumb = await LOOP.run_in_executor(executor, ig.prepare_video, src)
        except ig.IGError as e:
            await status.edit_text(str(e))
            return

        caption = p["caption"] or ""
        results = []
        async with upload_sem:
            for i, acc_id in enumerate(account_ids, 1):
                acc_name = next(
                    (a["ig_username"] for a in db.list_accounts(uid) if a["id"] == acc_id), "?"
                )
                prefix = f"[{i}/{len(account_ids)}] " if len(account_ids) > 1 else ""
                await status.edit_text(f"⏫ {prefix}@{esc(acc_name)} पर अपलोड हो रही है...")
                try:
                    res = await LOOP.run_in_executor(
                        executor, ig.upload_reel, uid, acc_id, video, thumb, caption,
                        make_ask_code(uid),
                    )
                    results.append(
                        f"✅ @{esc(res['username'])} — <a href=\"{res['url']}\">Reel देखें</a>"
                    )
                except ig.IGError as e:
                    results.append(f"❌ @{esc(acc_name)} — {e}")
                except Exception as e:  # noqa: BLE001
                    log.exception("upload crash")
                    results.append(f"❌ @{esc(acc_name)} — {esc(e)}")
                if i < len(account_ids):
                    await asyncio.sleep(5)

        ok = sum(r.startswith("✅") for r in results)
        if ok == len(results):
            head = "✅ <b>Done!</b> आपकी वीडियो अपलोड हो गई है 🎉"
        elif ok:
            head = f"⚠️ {ok}/{len(results)} अकाउंट पर अपलोड हुई"
        else:
            head = "❌ वीडियो अपलोड नहीं हो पाई"
        await status.edit_text(head + "\n\n" + "\n".join(results), disable_web_page_preview=True)
    finally:
        PENDING.pop(key, None)
        shutil.rmtree(TMP_DIR / key, ignore_errors=True)


# ───────────────────────── सफ़ाई ─────────────────────────

async def janitor():
    """1 घंटे से पुराने, बिना शुरू हुए वीडियो हटाता है।"""
    while True:
        await asyncio.sleep(600)
        now = time.time()
        for key in [k for k, p in PENDING.items() if not p.get("started") and now - p["created"] > 3600]:
            _drop_pending(key)


async def main():
    global LOOP, upload_sem
    LOOP = asyncio.get_running_loop()
    upload_sem = asyncio.Semaphore(MAX_PARALLEL_UPLOADS)
    db.init()
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    await app.start()
    me = await app.get_me()
    log.info("Bot चालू: @%s", me.username)
    asyncio.create_task(janitor())
    from pyrogram import idle
    await idle()
    await app.stop()


if __name__ == "__main__":
    app.run(main())
