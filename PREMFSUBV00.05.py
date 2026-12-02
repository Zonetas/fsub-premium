"""
PREMFSUB-V00.05 - Telegram media storage bot (Auto-Verify & Admin Panel)
Basis: PREMFSUB V00.04
"""

import asyncio
import html
import json
import logging
import os
import re
import secrets
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv

from telegram import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatType
from telegram.error import NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    ChatJoinRequestHandler,
    filters,
)

# ==================== CONFIGURATION ====================
VERSION = "V00.05"
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
try:
    OWNER_ID = int(os.getenv("OWNER_ID", "0").strip())
except ValueError:
    OWNER_ID = 0

MAX_DATABASES = 2
MAX_FSUB = 4
DEFAULT_AUTODELETE_MINUTES = 30
ALBUM_WAIT_SECONDS = 2.0
CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,64}$")

STATE_FILE = BASE_DIR / "premfsub_state.json"
LEGACY_CONFIG_FILE = BASE_DIR / "dmg_cloud_settings.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("PREMFSUB")

STATE_LOCK = asyncio.Lock()
ALBUM_LOCK = asyncio.Lock()
ALBUMS = {}
INVITE_LINKS = {}


def default_state():
    return {
        "storage_chat_ids": [],
        "fsub_chat_ids": [],
        "autopost_chat_id": None,
        "thumbnail_file_id": None,
        "protect_content": True,
        "autodelete_minutes": DEFAULT_AUTODELETE_MINUTES,
        "media": {},
        "pending_uploads": {},
        "delete_queue": [],
        "users_seen": [],
        "pending_fsub": {}, # {user_id: code} untuk Auto-Verify Join Request
    }


def validate_config():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN belum diisi. Salin .env.example menjadi .env lalu isi token bot.")
    if OWNER_ID <= 0:
        raise SystemExit("OWNER_ID belum valid. Isi Telegram user ID milikmu di file .env.")


def atomic_save(data):
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix="premfsub_", suffix=".tmp", dir=str(BASE_DIR)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, STATE_FILE)
    finally:
        if os.path.exists(temp_name):
            try:
                os.remove(temp_name)
            except OSError:
                pass


def load_state():
    if STATE_FILE.exists():
        try:
            with STATE_FILE.open("r", encoding="utf-8") as stream:
                loaded = json.load(stream)
            if not isinstance(loaded, dict):
                raise ValueError("Format state bukan object.")
            state = default_state()
            state.update(loaded)
            # Migration
            if "pending_fsub" not in state:
                state["pending_fsub"] = {}
        except Exception as exc:
            raise RuntimeError(
                f"Gagal membaca {STATE_FILE}. Jangan hapus file data."
            ) from exc
    else:
        state = default_state()
        if LEGACY_CONFIG_FILE.exists():
            try:
                with LEGACY_CONFIG_FILE.open("r", encoding="utf-8") as stream:
                    legacy = json.load(stream)
                old_ids = legacy.get("storage_chat_ids", [])
                if isinstance(old_ids, list):
                    state["storage_chat_ids"] = old_ids
            except Exception:
                log.exception("Konfigurasi lama tidak dapat dimigrasikan.")

    for key, maximum in (
        ("storage_chat_ids", MAX_DATABASES),
        ("fsub_chat_ids", MAX_FSUB),
    ):
        cleaned = []
        for value in state.get(key, []):
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            if value not in cleaned:
                cleaned.append(value)
        state[key] = cleaned

    if not isinstance(state.get("media"), dict):
        state["media"] = {}
    if not isinstance(state.get("pending_uploads"), dict):
        state["pending_uploads"] = {}
    if not isinstance(state.get("delete_queue"), list):
        state["delete_queue"] = []
    if not isinstance(state.get("users_seen"), list):
        state["users_seen"] = []
    return state


async def get_state():
    async with STATE_LOCK:
        return load_state()


async def update_state(mutator):
    async with STATE_LOCK:
        state = load_state()
        mutator(state)
        atomic_save(state)
        return state


async def owner_only(update: Update):
    user = update.effective_user
    chat = update.effective_chat
    message = update.effective_message
    if not user or user.id != OWNER_ID:
        if message:
            await message.reply_text("Maaf, perintah ini khusus Super Owner.")
        return False
    if not chat or chat.type != ChatType.PRIVATE:
        if message:
            await message.reply_text("Gunakan perintah melalui chat pribadi bot.")
        return False
    return True


def parse_id(context):
    if not context.args:
        return None
    try:
        return int(context.args[0])
    except (TypeError, ValueError):
        return None


def chat_type_name(chat):
    if chat.type == ChatType.CHANNEL:
        return "Channel"
    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        return "Grup"
    return str(chat.type)


async def get_join_link(bot, chat_id):
    try:
        # Menggunakan Join Request agar bisa auto-verify
        invite = await bot.create_chat_invite_link(
            chat_id=chat_id, name="PREMFSUB FSub", creates_join_request=True
        )
        return invite.invite_link
    except TelegramError:
        log.exception("Tidak dapat membuat link FSub %s", chat_id)
        return None


async def check_fsub(bot, user_id):
    state = await get_state()
    missing = []
    for chat_id in state["fsub_chat_ids"]:
        try:
            member = await bot.get_chat_member(chat_id, user_id)
            status = str(member.status).lower()
            is_member = status in ("creator", "administrator", "member")
            if status == "restricted":
                is_member = bool(getattr(member, "is_member", False))
            if not is_member:
                missing.append(chat_id)
        except TelegramError as exc:
            log.warning("Pengecekan FSub gagal untuk %s: %s", chat_id, exc)
            missing.append(chat_id)
    return missing


async def fsub_keyboard(bot, missing):
    buttons = []
    for index, chat_id in enumerate(missing, 1):
        link = await get_join_link(bot, chat_id)
        if link:
            buttons.append(InlineKeyboardButton(f"📢 Join Channel/Grup {index}", url=link))
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    # Tombol coba lagi disembunyikan karena sudah pakai Join Request (tapi tetap disediakan untuk jaga-jaga)
    rows.append([InlineKeyboardButton("🔄 Coba Lagi", callback_data="fsub_retry")])
    return InlineKeyboardMarkup(rows)


def fsub_gate_text(user):
    full_name = html.escape(user.full_name) if user else "Pengguna"
    return (
        f"👋 Hello {full_name}\n\n"
        "Untuk menggunakan bot, silakan bergabung ke seluruh Channel/Grup berikut.\n\n"
        "Setelah bergabung, bot akan otomatis mengirimkan media yang kamu minta."
    )


async def show_fsub_gate(update, context, missing):
    keyboard = await fsub_keyboard(context.bot, missing)
    message = update.effective_message
    if message:
        await message.reply_text(
            fsub_gate_text(update.effective_user),
            reply_markup=keyboard,
        )


async def handle_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Fitur Baru: Auto-Verify saat user klik Join Channel"""
    request = update.chat_join_request
    if not request:
        return
    
    user_id = request.from_user.id
    chat_id = request.chat.id

    # 1. Setujui permintaan join
    try:
        await context.bot.approve_chat_join_request(chat_id=chat_id, user_id=user_id)
    except TelegramError as e:
        log.error(f"Gagal approve join request: {e}")
        return

    # 2. Cek apakah dia sudah join SEMUA channel FSub
    missing = await check_fsub(context.bot, user_id)
    if missing:
        return # Masih ada yang kurang, diamkan saja.

    # 3. Jika sudah lengkap, kirim file yang tertunda
    state = await get_state()
    pending_code = state.get("pending_fsub", {}).get(str(user_id))
    
    if pending_code:
        # Hapus dari antrean
        def clear_pending(s):
            if str(user_id) in s.get("pending_fsub", {}):
                del s["pending_fsub"][str(user_id)]
        await update_state(clear_pending)

        # Kirim pesan sukses & file
        try:
            await context.bot.send_message(chat_id=user_id, text="✅ Keanggotaan berhasil diverifikasi. Media sedang dikirim...")
            # Panggil fungsi deliver_media menggunakan update tiruan
            await deliver_media_direct(context, user_id, pending_code)
        except TelegramError:
            pass


async def fsub_retry_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query: return
    await query.answer()
    user = update.effective_user

    missing = await check_fsub(context.bot, user.id)
    if missing:
        await query.edit_message_text(
            fsub_gate_text(user),
            reply_markup=await fsub_keyboard(context.bot, missing),
        )
        return

    state = await get_state()
    pending_code = state.get("pending_fsub", {}).get(str(user.id))
    if pending_code:
        def clear_pending(s):
            if str(user.id) in s.get("pending_fsub", {}):
                del s["pending_fsub"][str(user.id)]
        await update_state(clear_pending)
        
        await query.edit_message_text("✅ Keanggotaan berhasil diverifikasi. Media sedang dikirim...")
        await deliver_media_direct(context, user.id, pending_code)
        return

    await query.edit_message_text(
        f"👋 Hello {html.escape(user.full_name)}\n\n"
        "✅ Keanggotaan berhasil diverifikasi. Silakan buka tautan media yang dibagikan."
    )


async def deliver_media_direct(context, user_id, code):
    clean_code = (code or "").strip()
    if not clean_code or not CODE_PATTERN.match(clean_code):
        return

    state = await get_state()
    item = state["media"].get(clean_code)
    if not item: return

    backups = item.get("backups", [])
    protect = bool(state.get("protect_content", True))
    sent_ids = None

    for backup in backups:
        chat_id = backup.get("chat_id")
        message_ids = backup.get("message_ids", [])
        if not chat_id or not message_ids: continue
        try:
            if len(message_ids) > 1:
                copied = await context.bot.copy_messages(chat_id=user_id, from_chat_id=chat_id, message_ids=message_ids, protect_content=protect)
                sent_ids = [entry.message_id for entry in copied]
            else:
                copied = await context.bot.copy_message(chat_id=user_id, from_chat_id=chat_id, message_id=message_ids[0], protect_content=protect)
                sent_ids = [copied.message_id]
            if sent_ids: break
        except TelegramError:
            pass

    if not sent_ids: return

    minutes = state.get("autodelete_minutes", DEFAULT_AUTODELETE_MINUTES)
    if minutes:
        entry = {"chat_id": user_id, "message_ids": sent_ids, "delete_at": time.time() + int(minutes) * 60, "attempts": 0}
        await update_state(lambda current: current["delete_queue"].append(entry))
        await context.bot.send_message(chat_id=user_id, text=f"⏳ Media akan otomatis dihapus dalam {minutes} menit.")


async def deliver_media(update, context, code):
    user = update.effective_user
    if not user: return
    await deliver_media_direct(context, user.id, code)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    if not user or not message: return

    if message.chat.type == ChatType.PRIVATE:
        def remember(state):
            if user.id not in state["users_seen"]:
                state["users_seen"].append(user.id)
        await update_state(remember)

    code = None
    if context.args: code = context.args[0].strip()
    elif message.text and " " in message.text:
        parts = message.text.strip().split(maxsplit=1)
        if len(parts) == 2: code = parts[1].strip()

    if user.id == OWNER_ID:
        if code:
            await deliver_media(update, context, code)
            return
        await message.reply_text(
            f"👋 Hello {html.escape(user.full_name)}\n\n"
            "Kirim foto/video atau album untuk disimpan ke Database, "
            "atau ketik /admin untuk membuka Panel Admin."
        )
        return

    missing = await check_fsub(context.bot, user.id)
    if missing:
        if code:
            # Simpan kode ke state database (bukan context.user_data)
            await update_state(lambda s: s["pending_fsub"].update({str(user.id): code}))
        await show_fsub_gate(update, context, missing)
        return

    if not code:
        await message.reply_text(f"👋 Hello {html.escape(user.full_name)}\n\nSilakan buka tautan media yang dibagikan untuk mengakses konten.")
        return

    await deliver_media(update, context, code)


# ==================== ADMIN PANEL (INLINE KEYBOARD) ====================

async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    
    keyboard = [
        [InlineKeyboardButton("📦 Kelola Database", callback_data="adm_db"), InlineKeyboardButton("📢 Kelola FSub", callback_data="adm_fsub")],
        [InlineKeyboardButton("⚙️ Pengaturan Bot", callback_data="adm_settings"), InlineKeyboardButton("📊 Statistik", callback_data="adm_stats")],
        [InlineKeyboardButton("📣 Kelola Autopost", callback_data="adm_autopost")]
    ]
    await update.effective_message.reply_text(
        "🛠️ **PANEL ADMIN PREMFSUB**\n\nSilakan pilih menu di bawah ini:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "adm_db":
        state = await get_state()
        ids = state["storage_chat_ids"]
        text = f"📦 **DATABASE ({len(ids)}/{MAX_DATABASES})**\n\n"
        if not ids: text += "Belum ada Database."
        for i, cid in enumerate(ids, 1): text += f"{i}. `{cid}`\n"
        kb = [[InlineKeyboardButton("➕ Tambah Database", callback_data="adm_add_db")], [InlineKeyboardButton("🔙 Kembali", callback_data="adm_home")]]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown")

    elif data == "adm_fsub":
        state = await get_state()
        ids = state["fsub_chat_ids"]
        text = f"📢 **FORCE SUBSCRIBE ({len(ids)}/{MAX_FSUB})**\n\n"
        if not ids: text += "Belum ada FSub."
        for i, cid in enumerate(ids, 1): text += f"{i}. `{cid}`\n"
        kb = [[InlineKeyboardButton("➕ Tambah FSub", callback_data="adm_add_fsub")], [InlineKeyboardButton("🔙 Kembali", callback_data="adm_home")]]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown")

    elif data == "adm_settings":
        state = await get_state()
        protect = "Aktif" if state.get("protect_content", True) else "Nonaktif"
        ad = state.get("autodelete_minutes")
        ad_text = f"{ad} Menit" if ad else "Nonaktif"
        
        text = f"⚙️ **PENGATURAN**\n\n🛡️ Protect Content: {protect}\n🕒 Auto-Delete: {ad_text}"
        kb = [
            [InlineKeyboardButton("🛡️ Toggle Protect", callback_data="adm_toggle_protect")],
            [InlineKeyboardButton("🕒 Ubah Auto-Delete", callback_data="adm_set_autodelete")],
            [InlineKeyboardButton("🔙 Kembali", callback_data="adm_home")]
        ]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown")

    elif data == "adm_autopost":
        state = await get_state()
        ap = state.get("autopost_chat_id") or "Belum diatur"
        text = f"📣 **AUTOPOST**\n\nTarget: `{ap}`"
        kb = [[InlineKeyboardButton("✏️ Set Autopost", callback_data="adm_set_autopost")], [InlineKeyboardButton("🔙 Kembali", callback_data="adm_home")]]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown")

    elif data == "adm_home":
        kb = [
            [InlineKeyboardButton("📦 Kelola Database", callback_data="adm_db"), InlineKeyboardButton("📢 Kelola FSub", callback_data="adm_fsub")],
            [InlineKeyboardButton("⚙️ Pengaturan Bot", callback_data="adm_settings"), InlineKeyboardButton("📊 Statistik", callback_data="adm_stats")],
            [InlineKeyboardButton("📣 Kelola Autopost", callback_data="adm_autopost")]
        ]
        await query.edit_message_text("🛠️ **PANEL ADMIN PREMFSUB**\n\nSilakan pilih menu:", reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown")

    elif data == "adm_stats":
        await stats_cmd(update, context, is_callback=True)

    elif data == "adm_add_db":
        context.user_data["admin_state"] = "waiting_db_id"
        await query.edit_message_text("Ketik ID Channel/Grup Database yang ingin ditambahkan:\n(Contoh: `-100123456789`)", parse_mode="Markdown")
    
    elif data == "adm_add_fsub":
        context.user_data["admin_state"] = "waiting_fsub_id"
        await query.edit_message_text("Ketik ID Channel/Grup FSub yang ingin ditambahkan:\n(Contoh: `-100123456789`)", parse_mode="Markdown")

    elif data == "adm_set_autopost":
        context.user_data["admin_state"] = "waiting_autopost_id"
        await query.edit_message_text("Ketik ID Channel Autopost:\n(Contoh: `-100123456789`)", parse_mode="Markdown")

    elif data == "adm_set_autodelete":
        context.user_data["admin_state"] = "waiting_autodelete"
        await query.edit_message_text("Ketik durasi auto-delete dalam menit (atau ketik `off` untuk mematikan):")

    elif data == "adm_toggle_protect":
        state = await get_state()
        new_val = not state.get("protect_content", True)
        await update_state(lambda s: s.update({"protect_content": new_val}))
        await admin_callback(update, context) # Refresh menu (cukup panggil ulang dengan data settings)
        query.data = "adm_settings"


async def handle_admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Menangkap input ID dari Panel Admin"""
    if not await owner_only(update): return
    state_action = context.user_data.get("admin_state")
    if not state_action: return

    text = update.effective_message.text.strip()
    
    if state_action == "waiting_db_id":
        if text == "Batal": 
            context.user_data.pop("admin_state")
            return await admin_cmd(update, context)
        try:
            chat_id = int(text)
            state = await get_state()
            if len(state["storage_chat_ids"]) >= MAX_DATABASES:
                return await update.effective_message.reply_text("❌ Database penuh.")
            target = await context.bot.get_chat(chat_id)
            bot_user = await context.bot.get_me()
            bot_member = await context.bot.get_chat_member(chat_id, bot_user.id)
            if str(bot_member.status).lower() not in ("administrator", "creator"):
                return await update.effective_message.reply_text("❌ Jadikan bot admin dulu di channel/grup tersebut!")
            
            await update_state(lambda s: s["storage_chat_ids"].append(chat_id))
            context.user_data.pop("admin_state")
            await update.effective_message.reply_text(f"✅ Database {target.title or chat_id} ditambahkan!")
            await admin_cmd(update, context)
        except Exception as e:
            await update.effective_message.reply_text(f"❌ Gagal: {e}")

    elif state_action == "waiting_fsub_id":
        if text == "Batal": 
            context.user_data.pop("admin_state")
            return await admin_cmd(update, context)
        try:
            chat_id = int(text)
            state = await get_state()
            if len(state["fsub_chat_ids"]) >= MAX_FSUB:
                return await update.effective_message.reply_text("❌ FSub penuh.")
            target = await context.bot.get_chat(chat_id)
            bot_user = await context.bot.get_me()
            bot_member = await context.bot.get_chat_member(chat_id, bot_user.id)
            
            if str(bot_member.status).lower() not in ("administrator", "creator"):
                return await update.effective_message.reply_text("❌ Bot harus jadi Admin!")
            
            if not getattr(bot_member, "can_invite_users", False) and str(bot_member.status).lower() != "creator":
                return await update.effective_message.reply_text("❌ Bot butuh izin 'Undang Pengguna dengan Tautan'!")

            await update_state(lambda s: s["fsub_chat_ids"].append(chat_id))
            context.user_data.pop("admin_state")
            await update.effective_message.reply_text(f"✅ FSub {target.title or chat_id} ditambahkan!")
            await admin_cmd(update, context)
        except Exception as e:
            await update.effective_message.reply_text(f"❌ Gagal: {e}")

    elif state_action == "waiting_autopost_id":
        if text == "Batal": 
            context.user_data.pop("admin_state")
            return await admin_cmd(update, context)
        try:
            chat_id = int(text)
            target = await context.bot.get_chat(chat_id)
            bot_user = await context.bot.get_me()
            bot_member = await context.bot.get_chat_member(chat_id, bot_user.id)
            if str(bot_member.status).lower() not in ("administrator", "creator"):
                return await update.effective_message.reply_text("❌ Bot harus jadi Admin di Channel Autopost!")
            
            await update_state(lambda s: s.update({"autopost_chat_id": chat_id}))
            context.user_data.pop("admin_state")
            await update.effective_message.reply_text(f"✅ Autopost diset ke {target.title or chat_id}!")
            await admin_cmd(update, context)
        except Exception as e:
            await update.effective_message.reply_text(f"❌ Gagal: {e}")

    elif state_action == "waiting_autodelete":
        if text == "Batal": 
            context.user_data.pop("admin_state")
            return await admin_cmd(update, context)
        if text.lower() == "off":
            await update_state(lambda s: s.update({"autodelete_minutes": None}))
            msg = "✅ Auto-delete dimatikan."
        else:
            try:
                mins = int(text)
                await update_state(lambda s: s.update({"autodelete_minutes": mins}))
                msg = f"✅ Auto-delete diset {mins} menit."
            except ValueError:
                return await update.effective_message.reply_text("❌ Harus berupa angka atau 'off'.")
        
        context.user_data.pop("admin_state")
        await update.effective_message.reply_text(msg)
        await admin_cmd(update, context)


# ==================== FUNGSI LAMA (Dipertahankan) ====================

async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, is_callback=False):
    if not is_callback and not await owner_only(update): return
    state = await get_state()
    autopost = "Aktif" if state.get("autopost_chat_id") else "Belum diatur"
    thumbnail = "Aktif" if state.get("thumbnail_file_id") else "Belum diatur"
    minutes = state.get("autodelete_minutes", DEFAULT_AUTODELETE_MINUTES)
    autodelete = "Nonaktif" if not minutes else f"Aktif ({minutes} menit)"
    protection = "Aktif" if state.get("protect_content", True) else "Nonaktif"
    
    text = (
        "📊 **PREMFSUB — STATISTIK BOT**\n\n"
        f"📦 Database terpasang: {len(state['storage_chat_ids'])}/{MAX_DATABASES}\n"
        f"📢 Grup/Channel FSub: {len(state['fsub_chat_ids'])}/{MAX_FSUB}\n"
        f"👥 Pengguna pernah mengakses: {len(state['users_seen'])}\n"
        f"🗂️ Item media tersimpan: {len(state['media'])}\n\n"
        f"📣 Autopost: {autopost}\n"
        f"🖼️ Thumbnail: {thumbnail}\n"
        f"🕒 Auto-delete: {autodelete}\n"
        f"🛡️ Protection: {protection}"
    )
    if is_callback:
        kb = [[InlineKeyboardButton("🔙 Kembali", callback_data="adm_home")]]
        await update.callback_query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown")
    else:
        await update.effective_message.reply_text(text, parse_mode="Markdown")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    await update.effective_message.reply_text(
        "🛠️ PANEL PERINTAH SUPER OWNER\n\n"
        "Ketik /admin untuk membuka Panel Visual (Disarankan).\n\n"
        "Perintah manual (Command):\n"
        "/setdb ID — Tambah Database\n"
        "/cekdb — Lihat Database\n"
        "/deldb ID — Hapus Database\n"
        "/addfsub ID — Tambah channel/grup wajib join\n"
        "/delfsub ID — Hapus tujuan FSub\n"
        "/listfsub — Lihat daftar FSub\n"
        "/setautopost ID — Atur channel Autopost\n"
        "/cekautopost — Cek Autopost\n"
        "/delautopost — Hapus Autopost\n"
        "/addpic — Reply foto untuk pasang thumbnail postingan\n"
        "/delpic — Hapus thumbnail postingan\n"
        "/autodelete 30 — Hapus salinan DM setelah 30 menit\n"
        "/protect true — Aktifkan perlindungan konten\n"
        "/stats — Lihat statistik bot\n"
        "/broadcast — Reply pesan/media untuk broadcast\n"
    )

async def addpic_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    msg = update.effective_message
    replied = msg.reply_to_message if msg else None
    if not replied or not replied.photo:
        await msg.reply_text("❌ Balas (reply) sebuah foto dengan perintah /addpic.")
        return
    await update_state(lambda s: s.update({"thumbnail_file_id": replied.photo[-1].file_id}))
    await msg.reply_text("✅ Foto thumbnail berhasil disimpan.")

async def delpic_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    await update_state(lambda s: s.update({"thumbnail_file_id": None}))
    await update.effective_message.reply_text("🗑️ Thumbnail dihapus.")

async def setdb_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    chat_id = parse_id(context)
    if chat_id is None: return await update.effective_message.reply_text("Format: /setdb -100123")
    state = await get_state()
    if len(state["storage_chat_ids"]) >= MAX_DATABASES: return await update.effective_message.reply_text("❌ Penuh.")
    try:
        target = await context.bot.get_chat(chat_id)
        bot_member = await context.bot.get_chat_member(chat_id, (await context.bot.get_me()).id)
        if str(bot_member.status).lower() not in ("administrator", "creator"): return await update.effective_message.reply_text("❌ Bot bukan admin.")
    except Exception as e: return await update.effective_message.reply_text(f"❌ Gagal: {e}")
    await update_state(lambda s: s["storage_chat_ids"].append(chat_id))
    await update.effective_message.reply_text(f"✅ Database {target.title} ditambahkan.")

async def cekdb_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    state = await get_state()
    ids = state["storage_chat_ids"]
    if not ids: return await update.effective_message.reply_text("Belum ada.")
    lines = [f"📦 DATABASE"]
    for i, cid in enumerate(ids, 1): lines.append(f"{i}. {cid}")
    await update.effective_message.reply_text("\n".join(lines))

async def deldb_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    chat_id = parse_id(context)
    state = await get_state()
    if chat_id in state["storage_chat_ids"]:
        await update_state(lambda s: s["storage_chat_ids"].remove(chat_id))
        await update.effective_message.reply_text(f"🗑️ Database {chat_id} dihapus.")

async def addfsub_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    chat_id = parse_id(context)
    if chat_id is None: return await update.effective_message.reply_text("Format: /addfsub -100123")
    state = await get_state()
    if len(state["fsub_chat_ids"]) >= MAX_FSUB: return await update.effective_message.reply_text("❌ Penuh.")
    try:
        target = await context.bot.get_chat(chat_id)
        bot_member = await context.bot.get_chat_member(chat_id, (await context.bot.get_me()).id)
        if str(bot_member.status).lower() not in ("administrator", "creator"): return await update.effective_message.reply_text("❌ Bot bukan admin.")
        if not getattr(bot_member, "can_invite_users", False) and str(bot_member.status).lower() != "creator": return await update.effective_message.reply_text("❌ Butuh izin Invite.")
    except Exception as e: return await update.effective_message.reply_text(f"❌ Gagal: {e}")
    await update_state(lambda s: s["fsub_chat_ids"].append(chat_id))
    await update.effective_message.reply_text(f"✅ FSub {target.title} ditambahkan.")

async def delfsub_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    chat_id = parse_id(context)
    state = await get_state()
    if chat_id in state["fsub_chat_ids"]:
        await update_state(lambda s: s["fsub_chat_ids"].remove(chat_id))
        await update.effective_message.reply_text(f"🗑️ FSub {chat_id} dihapus.")

async def listfsub_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    state = await get_state()
    ids = state["fsub_chat_ids"]
    if not ids: return await update.effective_message.reply_text("Belum ada.")
    lines = [f"📢 FSUB"]
    for i, cid in enumerate(ids, 1): lines.append(f"{i}. {cid}")
    await update.effective_message.reply_text("\n".join(lines))

async def setautopost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    chat_id = parse_id(context)
    if chat_id is None: return await update.effective_message.reply_text("Format: /setautopost -100123")
    try:
        bot_member = await context.bot.get_chat_member(chat_id, (await context.bot.get_me()).id)
        if str(bot_member.status).lower() not in ("administrator", "creator"): return await update.effective_message.reply_text("❌ Bot bukan admin.")
    except Exception as e: return await update.effective_message.reply_text(f"❌ Gagal: {e}")
    await update_state(lambda s: s.update({"autopost_chat_id": chat_id}))
    await update.effective_message.reply_text(f"✅ Autopost diset.")

async def cekautopost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    state = await get_state()
    chat_id = state.get("autopost_chat_id")
    await update.effective_message.reply_text(f"Autopost: {chat_id or 'Belum diatur'}")

async def delautopost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    await update_state(lambda s: s.update({"autopost_chat_id": None}))
    await update.effective_message.reply_text("🗑️ Autopost dihapus.")

async def autodelete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    if not context.args: return await update.effective_message.reply_text("Format: /autodelete 30 atau off")
    val = context.args[0].lower()
    if val == "off": mins = None
    else:
        try: mins = int(val)
        except: return await update.effective_message.reply_text("Format salah.")
    await update_state(lambda s: s.update({"autodelete_minutes": mins}))
    await update.effective_message.reply_text(f"✅ Auto-delete diset.")

async def protect_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    if not context.args or context.args[0].lower() not in ("true", "false"): return await update.effective_message.reply_text("Format: /protect true/false")
    val = context.args[0].lower() == "true"
    await update_state(lambda s: s.update({"protect_content": val}))
    await update.effective_message.reply_text(f"✅ Protection {'aktif' if val else 'nonaktif'}.")

def supported_media(message):
    return bool(message and (message.photo or message.video))

async def make_unique_code(state):
    while True:
        candidate = secrets.token_urlsafe(19)[:25]
        if candidate not in state.get("media", {}): return candidate

async def store_upload(messages, context):
    messages.sort(key=lambda m: m.message_id)
    state = await get_state()
    destinations = state["storage_chat_ids"]
    if not destinations: return await messages[0].reply_text("❌ Database kosong.")
    backups, errors = [], []
    for chat_id in destinations:
        try:
            if len(messages) > 1:
                copied = await context.bot.copy_messages(chat_id=chat_id, from_chat_id=messages[0].chat_id, message_ids=[m.message_id for m in messages])
                ids = [entry.message_id for entry in copied]
            else:
                copied = await context.bot.copy_message(chat_id=chat_id, from_chat_id=messages[0].chat_id, message_id=messages[0].message_id)
                ids = [copied.message_id]
            backups.append({"chat_id": chat_id, "message_ids": ids})
        except Exception as exc:
            errors.append(f"{chat_id}: {str(exc)[:120]}")
    if not backups: return await messages[0].reply_text("❌ Media gagal disimpan.")
    state = await get_state()
    code = await make_unique_code(state)
    item = {"backups": backups, "media_count": len(messages), "created_at": int(time.time())}
    await update_state(lambda current: current["media"].update({code: item}))
    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start={code}"
    await messages[0].reply_text(
        f"🖇️ Link Sharing File Berhasil Di Buat :\n\n{link}\nSilahkan Cek DataBase",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📋 Copy Link", copy_text=CopyTextButton(text=link))]]),
        disable_web_page_preview=True,
    )

async def manual_autopost_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, message = update.effective_user, update.effective_message
    if not user or user.id != OWNER_ID or not message or not message.text or message.chat.type != ChatType.PRIVATE: return
    if context.user_data.get("admin_state"): return # Biarkan handle_admin_text yang urus
    raw_text = message.text.strip()
    if not raw_text.startswith("#"): return

    state = await get_state()
    autopost_id = state.get("autopost_chat_id")
    if not autopost_id: return await message.reply_text("❌ Set Autopost dulu.")

    me = await context.bot.get_me()
    pattern = re.compile(r"https://t\.me/[A-Za-z0-9_]+(?:\?start=|\?startapp=)([A-Za-z0-9_-]{4,64})")
    codes = list(dict.fromkeys(pattern.findall(raw_text)))
    if not codes: return await message.reply_text("❌ Tidak ada link valid.")
    
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    title = re.sub(r"^#+\s*", "", lines[0] if lines else raw_text).strip()
    
    body = [f"<b>{html.escape(title)}</b>"]
    for idx, code in enumerate(codes, 1):
        body.append(f"LINK NONTON {idx}:\nhttps://t.me/{me.username}?start={code}")
    body.append(f"<blockquote>Fsub By @{me.username}</blockquote>")
    post_text = "\n\n".join(body)
    thumb_id = state.get("thumbnail_file_id")
    try:
        if thumb_id and len(post_text) <= 1024:
            await context.bot.send_photo(chat_id=autopost_id, photo=thumb_id, caption=post_text, parse_mode="HTML")
        else:
            if thumb_id: await context.bot.send_photo(chat_id=autopost_id, photo=thumb_id)
            await context.bot.send_message(chat_id=autopost_id, text=post_text, parse_mode="HTML", disable_web_page_preview=True)
        await message.reply_text(f"✅ Postingan Autopost terkirim!")
    except Exception as e: await message.reply_text(f"⚠️ Gagal: {e}")

async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    msg = update.effective_message
    src = msg.reply_to_message if msg else None
    if not src: return await msg.reply_text("Reply pesan yang mau di-broadcast.")
    state = await get_state()
    recipients = list(set(state.get("users_seen", [])))
    await msg.reply_text(f"📢 Broadcast ke {len(recipients)} user...")
    success = 0
    for uid in recipients:
        try:
            await context.bot.copy_message(chat_id=uid, from_chat_id=src.chat_id, message_id=src.message_id)
            success += 1
        except: pass
        await asyncio.sleep(0.05)
    await msg.reply_text(f"✅ Selesai! Berhasil: {success}")

async def cancelupload_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await owner_only(update): return
    async with ALBUM_LOCK: ALBUMS.clear()
    await update.effective_message.reply_text("Upload dibatalkan.")

async def flush_album(key, context):
    try:
        while True:
            await asyncio.sleep(ALBUM_WAIT_SECONDS)
            async with ALBUM_LOCK:
                album = ALBUMS.get(key)
                if not album: return
                if time.monotonic() - album["last_update"] >= ALBUM_WAIT_SECONDS:
                    messages = list(album["messages"].values())
                    del ALBUMS[key]
                    break
        await store_upload(messages, context)
    except Exception: pass

async def media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, message = update.effective_user, update.effective_message
    if not user or user.id != OWNER_ID or not message or not supported_media(message): return
    if message.chat.type != ChatType.PRIVATE: return
    if message.media_group_id:
        key = (message.chat_id, message.media_group_id)
        async with ALBUM_LOCK:
            album = ALBUMS.setdefault(key, {"messages": {}, "last_update": time.monotonic()})
            album["messages"][message.message_id] = message
            album["last_update"] = time.monotonic()
            if not album.get("task_started"):
                album["task_started"] = True
                context.application.create_task(flush_album(key, context))
        return
    await store_upload([message], context)

async def delete_worker(app: Application):
    while True:
        try:
            state = await get_state()
            now = time.time()
            due = [e for e in state["delete_queue"] if e.get("delete_at", 0) <= now]
            if due:
                due_keys = {(e["chat_id"], tuple(e["message_ids"]), e.get("delete_at")) for e in due}
                await update_state(lambda s: s.update({"delete_queue": [e for e in s["delete_queue"] if (e.get("chat_id"), tuple(e.get("message_ids", [])), e.get("delete_at")) not in due_keys]}))
                for entry in due:
                    for mid in entry.get("message_ids", []):
                        try: await app.bot.delete_message(chat_id=entry["chat_id"], message_id=mid)
                        except: pass
        except asyncio.CancelledError: raise
        except Exception: log.exception("Delete worker error.")
        await asyncio.sleep(5)

async def post_init(app: Application):
    me = await app.bot.get_me()
    log.info("PREMFSUB v%s aktif sebagai @%s", VERSION, me.username)
    app.create_task(delete_worker(app))

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Exception:", exc_info=context.error)

def build_application():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .connect_timeout(30).read_timeout(40).write_timeout(40).pool_timeout(30)
        .post_init(post_init)
        .build()
    )
    # --- HANDLERS BARU ---
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^adm_"))
    app.add_handler(ChatJoinRequestHandler(handle_join_request))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_admin_text), group=0)
    # ---------------------
    
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(fsub_retry_callback, pattern=r"^fsub_retry$"))
    
    # HANDLERS LAMA
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("addpic", addpic_cmd))
    app.add_handler(CommandHandler("delpic", delpic_cmd))
    app.add_handler(CommandHandler("setdb", setdb_cmd))
    app.add_handler(CommandHandler("cekdb", cekdb_cmd))
    app.add_handler(CommandHandler("deldb", deldb_cmd))
    app.add_handler(CommandHandler("addfsub", addfsub_cmd))
    app.add_handler(CommandHandler("delfsub", delfsub_cmd))
    app.add_handler(CommandHandler("listfsub", listfsub_cmd))
    app.add_handler(CommandHandler("setautopost", setautopost_cmd))
    app.add_handler(CommandHandler("cekautopost", cekautopost_cmd))
    app.add_handler(CommandHandler("delautopost", delautopost_cmd))
    app.add_handler(CommandHandler("autodelete", autodelete_cmd))
    app.add_handler(CommandHandler("protect", protect_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("cancelupload", cancelupload_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, manual_autopost_handler), group=1)
    app.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO, media_handler), group=2)
    app.add_error_handler(error_handler)
    return app

def main():
    validate_config()
    if not STATE_FILE.exists(): atomic_save(load_state())
    delay = 5
    while True:
        app = build_application()
        try:
            log.info("Menjalankan PREMFSUB-%s...", VERSION)
            app.run_polling(timeout=30, bootstrap_retries=-1, drop_pending_updates=False, allowed_updates=Update.ALL_TYPES, close_loop=False)
            break
        except KeyboardInterrupt: break
        except Exception:
            log.exception("Polling error. Restart dalam %s detik.", delay)
            time.sleep(delay)
            delay = min(delay * 2, 60)

if __name__ == "__main__":
    main()