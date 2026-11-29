import os
import asyncio
import re
import time
import hmac
import struct
import base64
import hashlib
import logging
import secrets
from html import escape
from urllib.parse import quote, unquote
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Request, Response
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    LabeledPrice,
    ReplyParameters,
    LinkPreviewOptions,
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeAllChatAdministrators,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    PreCheckoutQueryHandler,
    ContextTypes,
    filters,
)

# ─────────────────────────── НАСТРОЙКИ ───────────────────────────

TOKEN = os.environ["BOT_TOKEN"]
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").rstrip("/")


def _chat_id(value):
    value = (value or "").strip()
    if not value:
        return None
    if value.lstrip("-").isdigit():
        return int(value)
    return value if value.startswith("@") else "@" + value


# ID группы модераторов и канала берутся из переменных окружения,
# чтобы НЕ слетали после перезапуска/сна Render.
ADMIN_CHAT_ID = _chat_id(os.environ.get("ADMIN_CHAT_ID") or "-5419016833")
CHANNEL_ID = _chat_id(os.environ.get("CHANNEL_ID") or "@PodBladeBall3")
# Группа для трейдов и продаж.
TRADE_CHAT_ID = _chat_id(os.environ.get("TRADE_CHAT_ID") or "-1005896536179")  # Blade Ball Trade (@BladeBallTradde)
TRADE_NAME = "@BladeBallTradde"   # как группа трейдов подписана в сообщениях

SECRET = hashlib.sha256((os.environ.get("SECRET_KEY") or TOKEN).encode()).digest()
WEBHOOK_SECRET = hashlib.sha256(b"webhook:" + SECRET).hexdigest()[:48]

TITLE = "Blade Ball Anonymous"
MAX_TEXT = 800          # лимит описания (подпись к фото в Telegram — максимум 1024)
MIN_TEXT = 2
MAX_PHOTOS = 4          # сколько скринов можно прикрепить к одному посту
ALBUM_TAG = "https://t.me/s/album?ids="   # служебная ссылка: хранит ID скринов в заявке
# VIP-пост за звёзды: публикуется сразу и N минут остаётся последним в канале —
# остальные одобренные посты ждут в очереди.
# kind -> (цена в звёздах, сколько минут пост «держит» главную подслушку)
VIP_PLANS = {
    "report": (25, 15),   # обычный анонимный пост
    "trade": (50, 20),    # трейд/продажа — уходит ещё и в главную подслушку
}
PAID_TAG = "https://t.me/s/paid?c="       # служебная ссылка: ID оплаты в заявке
CHANNEL_SIZE = "1000+"                    # сколько подписчиков писать в описании VIP
SUPPORT_CONTACT = "@haatching"            # куда писать по вопросам оплаты (/paysupport)
COOLDOWN = 30           # секунд между заявками от одного человека
SEP = "━━━━━━━━━━━━━━"
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Дневной режим: в эти часы бот не засыпает, ночью спит и просыпается,
# только когда кто-то напишет (экономия часов Render).
TZ = ZoneInfo("Europe/Moscow")
ACTIVE_FROM = 9   # с 09:00
ACTIVE_TO = 1     # до 01:00 ночи

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

tg = Application.builder().token(TOKEN).build()

sessions = {}       # uid -> состояние формы
album_tasks = {}    # (uid, media_group_id) -> задача сборки альбома
post_queue = []     # одобренные посты, ждущие окончания VIP-окна
quiet_until = 0.0   # до этого времени в канал не публикуется ничего, кроме VIP
last_sent = {}      # uid -> время последней заявки
processing = set()  # заявки, которые прямо сейчас модерируются
channel_cache = {}


# ─────────────────────── АНОНИМНОСТЬ ОТПРАВИТЕЛЯ ───────────────────────
# ID автора заявки зашифрован прямо в кнопке модерации.
# Админы его не видят, а бот после перезапуска всё равно
# сможет сообщить автору, одобрили его заявку или нет.

def seal_uid(uid: int) -> str:
    nonce = secrets.token_bytes(4)
    key = hmac.new(SECRET, nonce, hashlib.sha256).digest()[:8]
    raw = struct.pack(">q", uid)
    enc = bytes(a ^ b for a, b in zip(raw, key))
    return base64.urlsafe_b64encode(nonce + enc).decode().rstrip("=")


def open_uid(token: str):
    try:
        data = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        nonce, enc = data[:4], data[4:12]
        key = hmac.new(SECRET, nonce, hashlib.sha256).digest()[:8]
        return struct.unpack(">q", bytes(a ^ b for a, b in zip(enc, key)))[0]
    except Exception:
        return None


# ─────────────────────────── КНОПКИ ───────────────────────────

def btn(text, data):
    return InlineKeyboardButton(text, callback_data=data)


def kb(*rows):
    return InlineKeyboardMarkup([list(r) for r in rows])


CANCEL_ROW = [btn("❌ Отмена", "form:cancel")]


def main_menu():
    return kb(
        [btn("✍️ Написать анонимно", "form:report")],
        [btn("💰 Трейд / Продажа", "form:trade")],
        [btn("ℹ️ Как это работает", "form:info")],
    )


def deep_link(payload):
    return f"https://t.me/{tg.bot.username}?start={payload}"


def post_footer(post_id):
    # Ссылки внизу каждого поста — сразу открывают бота с формой.
    return (
        "\n\n"
        f"✍️ Написать анонимно — <a href=\"{deep_link('report')}\">@{tg.bot.username}</a>\n"
        f"💬 <a href=\"{deep_link(f'reply_{post_id}')}\">Ответить анонимно</a>"
    )


def trade_footer():
    return (
        "\n\n"
        f"💰 Выставить свой трейд — <a href=\"{deep_link('trade')}\">@{tg.bot.username}</a>"
    )


TRADE_TYPES = {
    "trade": "🔄 <b>ТРЕЙД</b>",
    "sell": "💰 <b>ПРОДАМ</b>",
    "buy": "🛒 <b>КУПЛЮ</b>",
}


# ─────────────────────────── ХЕЛПЕРЫ ───────────────────────────

async def say(chat_id, text, markup=None):
    return await tg.bot.send_message(
        chat_id,
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        link_preview_options=NO_PREVIEW,
    )


async def get_channel():
    if not CHANNEL_ID:
        return None
    if "chat" not in channel_cache:
        try:
            channel_cache["chat"] = await tg.bot.get_chat(CHANNEL_ID)
        except TelegramError:
            log.exception("Не удалось получить канал")
            return None
    return channel_cache["chat"]


def message_link(chat, msg_id):
    if chat.username:
        return f"https://t.me/{chat.username}/{msg_id}"
    return f"https://t.me/c/{str(chat.id).removeprefix('-100')}/{msg_id}"


async def is_group_admin(update: Update) -> bool:
    msg = update.effective_message
    chat = update.effective_chat
    # Анонимный админ пишет «от имени группы».
    if msg.sender_chat and msg.sender_chat.id == chat.id:
        return True
    try:
        member = await chat.get_member(update.effective_user.id)
        return member.status in ("administrator", "creator")
    except TelegramError:
        return False


async def roblox_user(username):
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                "https://users.roblox.com/v1/usernames/users",
                json={"usernames": [username], "excludeBannedUsers": False},
                headers={"User-Agent": "BladeBallAnonymousBot/2.0"},
            )
            r.raise_for_status()
            data = r.json().get("data", [])
        if not data:
            return None
        u = data[0]
        return {
            "id": int(u["id"]),
            "name": u["name"],
            "profile": f"https://www.roblox.com/users/{u['id']}/profile",
        }
    except Exception:
        log.exception("Roblox API error")
        return "error"


def report_body(d):
    body = "💬 <b>У тебя новое анонимное сообщение!</b>"
    if d.get("vip"):
        body = "⭐ <b>VIP-ПОСТ</b>\n" + body
    r = d["roblox"]
    if r:
        body += f"\n\n🎯 <b>Ник:</b> <a href=\"{r['profile']}\">{escape(r['name'])}</a>"
    if d["text"]:
        body += f"\n\n<blockquote>{escape(d['text'])}</blockquote>"
    return body


def reply_body(d):
    body = "↩️ <b>Анонимный ответ</b>"
    if d["text"]:
        body += f"\n\n<blockquote>{escape(d['text'])}</blockquote>"
    return body


def trade_body(d):
    body = TRADE_TYPES.get(d["ttype"], TRADE_TYPES["trade"])
    if d.get("vip"):
        body = "⭐ <b>VIP</b> · " + body
    if d["text"]:
        body += f"\n\n<blockquote>{escape(d['text'])}</blockquote>"
    if d["contact"]:
        body += f"\n\n📩 <b>Связь:</b> {d['contact']}"
    return body


def body_of(d):
    if d["kind"] == "trade":
        return trade_body(d)
    return report_body(d) if d["kind"] == "report" else reply_body(d)


# ─────────────────────────── ФОРМА ───────────────────────────

async def start_report(uid):
    sessions[uid] = {
        "kind": "report", "step": "username",
        "roblox": None, "text": None, "photos": [], "reply_to": None,
    }
    await say(
        uid,
        "🎯 <b>Шаг 1/3 — про кого?</b>\n\n"
        "Отправь ник игрока в Roblox или нажми «Пропустить».\n"
        "<i>Например: Builderman</i>",
        kb([btn("⏭ Пропустить", "form:skip_nick")], CANCEL_ROW),
    )


async def ask_text(uid, found=None):
    d = sessions[uid]
    d["step"] = "description"
    head = ""
    if found:
        head = f"✅ Нашёл: <a href=\"{found['profile']}\">{escape(found['name'])}</a>\n\n"
    await say(
        uid,
        f"{head}✍️ <b>Шаг 2/3 — сообщение</b>\n\n"
        "Напиши, что хочешь сказать.\n"
        "<i>Можно сразу отправить скриншот с подписью.</i>",
        kb(CANCEL_ROW),
    )


async def start_reply(uid, post_id):
    sessions[uid] = {
        "kind": "reply", "step": "text",
        "roblox": None, "text": None, "photos": [], "reply_to": post_id,
    }
    where = "на пост"
    ch = await get_channel()
    if ch:
        where = f"на <a href=\"{message_link(ch, post_id)}\">этот пост</a>"
    await say(
        uid,
        f"💬 <b>Анонимный ответ {where}</b>\n\n"
        "Напиши ответ (можно прикрепить фото с подписью).\n"
        "Перед публикацией его проверит модератор.",
        kb(CANCEL_ROW),
    )


async def start_trade(uid, username=None):
    contact = None
    if username:
        contact = f"<a href=\"https://t.me/{username}\">@{escape(username)}</a>"
    sessions[uid] = {
        "kind": "trade", "step": "trade_type", "ttype": None,
        "roblox": None, "text": None, "photos": [], "reply_to": None,
        "contact": contact,
    }
    await say(
        uid,
        "💰 <b>Трейд / Продажа — шаг 1/3</b>\n\n"
        "Что хочешь сделать?\n\n"
        "⚠️ <i>Это НЕ анонимно: в посте будет твой контакт, "
        "чтобы с тобой могли связаться.</i>",
        kb(
            [btn("🔄 Трейд", "trade:trade")],
            [btn("💰 Продам", "trade:sell"), btn("🛒 Куплю", "trade:buy")],
            CANCEL_ROW,
        ),
    )


async def ask_trade_text(uid):
    d = sessions[uid]
    d["step"] = "description"
    hints = {
        "trade": "Что отдаёшь и что хочешь взамен.\n<i>Например: Отдам Frozen Scythe, ищу Dragon Sword</i>",
        "sell": "Что продаёшь и за сколько.\n<i>Например: Продам Frozen Scythe — 500₽ / 2000 R$</i>",
        "buy": "Что ищешь и сколько готов дать.\n<i>Например: Куплю Dragon Sword до 300₽</i>",
    }
    await say(
        uid,
        "✍️ <b>Шаг 2/3 — описание</b>\n\n"
        f"{hints.get(d['ttype'], hints['trade'])}\n\n"
        "Можно сразу отправить скриншот с подписью.",
        kb(CANCEL_ROW),
    )


async def ask_contact(uid):
    sessions[uid]["step"] = "contact"
    await say(
        uid,
        "📩 <b>Как с тобой связаться?</b>\n\n"
        "У тебя нет @username в Telegram, поэтому напиши контакт сам:\n"
        "ник в Roblox, Discord или другой способ.",
        kb(CANCEL_ROW),
    )


async def trade_next(uid):
    # После описания/фото: контакт, затем превью.
    d = sessions[uid]
    if not d["photos"] and d["step"] == "description":
        sessions[uid]["step"] = "photo"
        await say(
            uid,
            "📸 <b>Шаг 3/3 — скриншоты</b>\n\n"
            f"Отправь до {MAX_PHOTOS} скринов предмета/инвентаря (можно альбомом) "
            "или нажми «Пропустить».",
            kb([btn("⏭ Пропустить", "form:skip_photo")], CANCEL_ROW),
        )
        return
    if not d["contact"]:
        await ask_contact(uid)
        return
    await show_confirm(uid)


async def ask_photo(uid):
    sessions[uid]["step"] = "photo"
    await say(
        uid,
        "📸 <b>Шаг 3/3 — доказательства</b>\n\n"
        f"Отправь до {MAX_PHOTOS} скриншотов (можно сразу альбомом) "
        "или нажми «Пропустить».",
        kb([btn("⏭ Пропустить", "form:skip_photo")], CANCEL_ROW),
    )


async def show_confirm(uid):
    d = sessions[uid]
    d["step"] = "confirm"
    n = len(d["photos"])
    extra = f"\n\n📸 <i>+ скриншотов: {n}</i>" if n else ""
    await say(
        uid,
        "👀 <b>Так это будет выглядеть:</b>\n\n"
        f"{body_of(d)}{extra}\n\n"
        "Всё верно?",
        confirm_kb(d),
    )


def confirm_kb(d):
    rows = [[btn("✅ Отправить", "form:send")]]
    plan = VIP_PLANS.get(d["kind"])
    if plan:
        price, mins = plan
        label = (f"⭐ VIP за {price} ⭐ — {mins} мин на вершине" if d["kind"] == "report"
                 else f"⭐ В главную подслушку за {price} ⭐ — {mins} мин")
        rows.append([btn(label, "form:vip")])
        rows.append([btn("❓ Что такое VIP", "form:vipinfo")])
    rows.append([btn("✏️ Заново", "form:restart"), btn("❌ Отмена", "form:cancel")])
    return InlineKeyboardMarkup(rows)


def vip_info_text(kind):
    price, mins = VIP_PLANS[kind]
    if kind == "trade":
        return (
            "⭐ <b>VIP-трейд</b>\n\n"
            f"📢 Твой трейд уйдёт не только в группу трейдов, но и в "
            f"<b>главную подслушку Blade Ball — {CHANNEL_SIZE} участников</b>.\n"
            f"⏱ После проверки он выходит <b>сразу</b> и <b>{mins} минут</b> "
            "остаётся последним в канале — другие посты ждут.\n"
            "🏷 Пост отмечен значком «⭐ VIP».\n"
            f"↩️ Если модератор отклонит — {price} ⭐ вернутся автоматически.\n\n"
            f"Цена: <b>{price} ⭐</b>"
        )
    return (
        "⭐ <b>VIP-пост</b>\n\n"
        f"📢 Пост уйдёт в <b>главную подслушку Blade Ball</b> — "
        f"<b>{CHANNEL_SIZE} участников</b>.\n"
        f"⏱ После проверки он выходит <b>сразу</b> и <b>{mins} минут</b> "
        "остаётся последним в канале — другие посты ждут, пока его все прочитают.\n"
        "🏷 Пост отмечен значком «⭐ VIP-ПОСТ».\n"
        "🕶 Всё так же анонимно.\n"
        f"↩️ Если модератор отклонит — {price} ⭐ вернутся автоматически.\n\n"
        f"Цена: <b>{price} ⭐</b>"
    )


async def send_vip_invoice(uid):
    d = sessions.get(uid)
    if not d or d["step"] != "confirm" or d["kind"] not in VIP_PLANS:
        return
    price, mins = VIP_PLANS[d["kind"]]
    if d["kind"] == "trade":
        title, desc = "⭐ VIP-трейд", (
            f"Трейд уйдёт в группу трейдов И в главную подслушку Blade Ball "
            f"({CHANNEL_SIZE} участников) сразу после проверки, и {mins} минут будет "
            "последним в канале. Отклонят — звёзды вернутся."
        )
    else:
        title, desc = "⭐ VIP-пост", (
            f"Твой пост уйдёт в главную подслушку Blade Ball ({CHANNEL_SIZE} участников) "
            f"сразу после проверки и {mins} минут будет последним в канале — "
            "остальные посты подождут. Отклонят — звёзды вернутся."
        )
    await tg.bot.send_invoice(
        chat_id=uid,
        title=title,
        description=desc,
        payload=f"vip:{d['kind']}:{uid}:{int(time.time())}",
        currency="XTR",
        prices=[LabeledPrice(title.replace("⭐ ", ""), price)],
    )


async def submit(uid, paid_charge=None):
    d = sessions.get(uid)
    if not d or d["step"] != "confirm":
        return

    if not ADMIN_CHAT_ID:
        await say(uid, "⚠️ Бот ещё не настроен. Попробуй позже.")
        return

    wait = COOLDOWN - (time.time() - last_sent.get(uid, 0))
    if wait > 0 and not paid_charge:
        await say(
            uid,
            f"⏳ Слишком часто. Подожди {int(wait) + 1} сек. и нажми «✅ Отправить» ещё раз.",
        )
        return

    header = "🛡 <b>Новая заявка на модерацию</b>"
    if d["kind"] == "reply":
        ch = await get_channel()
        if ch:
            header += f"\n↩️ Ответ на <a href=\"{message_link(ch, d['reply_to'])}\">пост</a>"
        else:
            header += f"\n↩️ Ответ на пост #{d['reply_to']}"

    if d["kind"] == "trade":
        header = f"💰 <b>Новый трейд на модерацию</b>\n➡️ Пойдёт в {TRADE_NAME}"

    if paid_charge:
        d["vip"] = True
        price, mins = VIP_PLANS[d["kind"]]
        what = (f"VIP-трейд — оплачено {price} ⭐</b>\n➡️ Пойдёт в {TRADE_NAME} "
                f"+ в главную подслушку ({mins} мин)" if d["kind"] == "trade"
                else f"VIP-заявка — оплачено {price} ⭐</b> ({mins} мин)")
        header = (
            f"⭐ <b>{what}\n"
            f"<a href=\"{PAID_TAG}{quote(paid_charge, safe='')}\">💳 ID оплаты</a> · "
            "при отклонении звёзды вернутся автоматически"
        )

    full = f"{header}\n{SEP}\n\n{body_of(d)}"
    token = seal_uid(uid)
    rt = "t" if d["kind"] == "trade" else (d["reply_to"] or 0)
    markup = kb([
        btn("✅ Опубликовать", f"mod:ok:{rt}:{token}"),
        btn("❌ Отклонить", f"mod:no:{rt}:{token}"),
    ])

    try:
        photos = d["photos"]
        visible = len(re.sub(r"<[^>]+>", "", full))
        if len(photos) == 1 and visible <= 1000:
            await tg.bot.send_photo(
                ADMIN_CHAT_ID, photos[0], caption=full,
                parse_mode=ParseMode.HTML, reply_markup=markup,
            )
        elif photos:
            # Альбом нельзя отправить с кнопками, поэтому: сначала альбом,
            # потом заявка с кнопками ответом на него. ID скринов спрятаны
            # в служебной ссылке — так публикация работает даже после перезапуска.
            if len(photos) == 1:
                album = [await tg.bot.send_photo(ADMIN_CHAT_ID, photos[0])]
            else:
                album = await tg.bot.send_media_group(
                    ADMIN_CHAT_ID, [InputMediaPhoto(p) for p in photos],
                )
            tag = f"<a href=\"{ALBUM_TAG}{'.'.join(photos)}\">📸 Скринов: {len(photos)}</a>"
            full = f"{header}\n{tag}\n{SEP}\n\n{body_of(d)}"
            await tg.bot.send_message(
                ADMIN_CHAT_ID, full, parse_mode=ParseMode.HTML,
                reply_markup=markup, link_preview_options=NO_PREVIEW,
                reply_parameters=ReplyParameters(message_id=album[0].message_id),
            )
        else:
            await tg.bot.send_message(
                ADMIN_CHAT_ID, full, parse_mode=ParseMode.HTML,
                reply_markup=markup, link_preview_options=NO_PREVIEW,
            )
    except TelegramError:
        log.exception("Не удалось отправить заявку модераторам")
        await say(uid, "❌ Не удалось отправить. Попробуй ещё раз чуть позже.")
        return

    sessions.pop(uid, None)
    last_sent[uid] = time.time()
    if paid_charge:
        await say(
            uid,
            "⭐ <b>Оплата прошла! VIP-заявка отправлена на проверку.</b>\n\n"
            "Как только модератор её одобрит — пост выйдет в главную подслушку. "
            "Если отклонят — звёзды вернутся.",
            main_menu(),
        )
        return
    await say(
        uid,
        "✅ <b>Отправлено на проверку!</b>\n\n"
        "Как только модератор примет решение — я напишу тебе здесь.",
        main_menu(),
    )


# ─────────────────────────── МОДЕРАЦИЯ ───────────────────────────

async def publish(src, reply_to, trade=False, to_main=False):
    # trade=True → оформление трейда; to_main=True → всё равно в главную подслушку.
    target = CHANNEL_ID if (to_main or not trade) else TRADE_CHAT_ID
    html = src.caption_html if src.photo else src.text_html
    body = html.split(f"{SEP}\n\n", 1)[-1]
    rp = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None

    album_ids = []
    for ent in (src.entities or []):
        if ent.url and ent.url.startswith(ALBUM_TAG):
            album_ids = [x for x in ent.url[len(ALBUM_TAG):].split(".") if x]
            break

    if len(album_ids) == 1:
        post = await tg.bot.send_photo(
            target, album_ids[0], caption=body,
            parse_mode=ParseMode.HTML, reply_parameters=rp,
        )
        full = body + (trade_footer() if trade else post_footer(post.message_id))
        try:
            await tg.bot.edit_message_caption(
                chat_id=post.chat_id, message_id=post.message_id,
                caption=full, parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            log.exception("Не удалось добавить ссылки к посту")
        return post

    if album_ids:
        msgs = await tg.bot.send_media_group(
            target,
            [InputMediaPhoto(fid, caption=body if i == 0 else None,
                             parse_mode=ParseMode.HTML if i == 0 else None)
             for i, fid in enumerate(album_ids)],
            reply_parameters=rp,
        )
        post = msgs[0]
        full = body + (trade_footer() if trade else post_footer(post.message_id))
        try:
            await tg.bot.edit_message_caption(
                chat_id=post.chat_id, message_id=post.message_id,
                caption=full, parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            log.exception("Не удалось добавить ссылки к альбому")
        return post

    if src.photo:
        post = await tg.bot.send_photo(
            target, src.photo[-1].file_id, caption=body,
            parse_mode=ParseMode.HTML, reply_parameters=rp,
        )
    else:
        post = await tg.bot.send_message(
            target, body, parse_mode=ParseMode.HTML,
            reply_parameters=rp, link_preview_options=NO_PREVIEW,
        )

    # Ссылка «Ответить анонимно» знает номер поста только после отправки.
    full = body + (trade_footer() if trade else post_footer(post.message_id))
    try:
        if src.photo:
            await tg.bot.edit_message_caption(
                chat_id=post.chat_id, message_id=post.message_id,
                caption=full, parse_mode=ParseMode.HTML,
            )
        else:
            await tg.bot.edit_message_text(
                full, chat_id=post.chat_id, message_id=post.message_id,
                parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW,
            )
    except TelegramError:
        log.exception("Не удалось добавить ссылки к посту")
    return post


async def notify(uid, text, markup=None):
    try:
        await say(uid, text, markup)
    except TelegramError:
        pass  # человек мог заблокировать бота


def find_tag(msg, prefix):
    for ent in list(msg.entities or ()) + list(msg.caption_entities or ()):
        if ent.url and ent.url.startswith(prefix):
            return unquote(ent.url[len(prefix):])
    return None


def channel_busy():
    return time.time() < quiet_until or bool(post_queue)


def eta_minutes():
    # Примерно через сколько минут выйдет пост, если встанет в очередь сейчас.
    wait = max(quiet_until - time.time(), 0)
    wait += sum(it["minutes"] for it in post_queue if it["paid"]) * 60
    return max(1, int(wait // 60) + 1)


def enqueue(item):
    if item["paid"]:
        # VIP встаёт после других VIP, но перед обычными постами.
        idx = next((i for i, it in enumerate(post_queue) if not it["paid"]), len(post_queue))
        post_queue.insert(idx, item)
    else:
        post_queue.append(item)


async def finish_publish(msg, post, who, uid, trade, paid, minutes, extra_link=None):
    global quiet_until
    main_post = paid or not trade   # пост попал в главную подслушку
    if paid:
        quiet_until = time.time() + minutes * 60
    link = message_link(post.chat, post.message_id)
    rows = [[InlineKeyboardButton(f"✅ Опубликовал(а) {who}", url=link)]]
    if extra_link:
        rows.append([InlineKeyboardButton("💰 В группе трейдов", url=extra_link)])
    try:
        await msg.edit_reply_markup(InlineKeyboardMarkup(rows))
    except TelegramError:
        pass
    if not uid:
        return
    if paid and trade:
        text = (f"⭐ <b>Твой VIP-трейд опубликован!</b>\n\n"
                f"Он в группе трейдов и в главной подслушке — {CHANNEL_SIZE} участников. "
                f"{minutes} минут он будет последним в канале.")
    elif trade:
        text = "✅ <b>Твой трейд опубликован!</b>"
    elif paid:
        text = (f"⭐ <b>Твой VIP-пост опубликован!</b>\n\n"
                f"Его видит главная подслушка — {CHANNEL_SIZE} участников. "
                f"{minutes} минут он будет последним в канале.")
    else:
        text = "✅ <b>Твоя заявка опубликована!</b>"
    buttons = [[InlineKeyboardButton("👀 Посмотреть", url=link)]]
    if extra_link:
        buttons.append([InlineKeyboardButton("💰 В группе трейдов", url=extra_link)])
    await notify(uid, text, InlineKeyboardMarkup(buttons))


async def queue_worker():
    # Публикует посты из очереди, когда закончилось VIP-окно.
    while True:
        await asyncio.sleep(5)
        if not post_queue or time.time() < quiet_until:
            continue
        item = post_queue.pop(0)
        try:
            post = await publish(item["msg"], item["reply_to"], item["trade"], to_main=True)
            await finish_publish(item["msg"], post, item["who"], item["uid"],
                                 item["trade"], item["paid"], item["minutes"],
                                 item.get("extra_link"))
        except Exception:
            log.exception("Не удалось опубликовать пост из очереди")


async def moderate(q, action, reply_to, token, trade=False):
    msg = q.message
    if ADMIN_CHAT_ID is None or msg.chat.id != ADMIN_CHAT_ID:
        await q.answer("Нет доступа.", show_alert=True)
        return

    key = (msg.chat.id, msg.message_id)
    if key in processing:
        await q.answer("Уже обрабатывается…")
        return
    processing.add(key)

    try:
        who = q.from_user.first_name or "модератор"
        uid = open_uid(token)
        charge = find_tag(msg, PAID_TAG)
        paid = bool(charge)
        price, minutes = VIP_PLANS["trade" if trade else "report"]
        goes_main = paid or not trade     # этот пост должен выйти в главную подслушку

        if action in ("ok", "now"):
            if not (TRADE_CHAT_ID if trade else CHANNEL_ID):
                await q.answer("Куда публиковать — не настроено.", show_alert=True)
                return

            extra_link = None
            # «Опубликовать сейчас» для поста из очереди — убираем его из очереди.
            if action == "now":
                for it in post_queue:
                    if (it["msg"].chat.id, it["msg"].message_id) == key:
                        extra_link = it.get("extra_link")
                post_queue[:] = [it for it in post_queue
                                 if (it["msg"].chat.id, it["msg"].message_id) != key]

            # VIP-трейд: сначала сразу кидаем его в группу трейдов.
            if action == "ok" and trade and paid:
                try:
                    tpost = await publish(msg, 0, trade=True)
                    extra_link = message_link(tpost.chat, tpost.message_id)
                except TelegramError as e:
                    log.exception("Ошибка публикации в группу трейдов")
                    await q.answer(f"Ошибка публикации: {e.message}", show_alert=True)
                    return

            # Пока идёт VIP-окно — пост в главную подслушку встаёт в очередь.
            if action == "ok" and goes_main and channel_busy():
                mins = eta_minutes()
                enqueue({"msg": msg, "reply_to": reply_to, "uid": uid, "who": who,
                         "paid": paid, "trade": trade, "minutes": minutes,
                         "extra_link": extra_link})
                rt = "t" if trade else (reply_to or 0)
                rows = [[btn(f"⏳ В очереди ({who}) · опубликовать сейчас", f"mod:now:{rt}:{token}")]]
                if extra_link:
                    rows.append([InlineKeyboardButton("💰 Уже в группе трейдов", url=extra_link)])
                await msg.edit_reply_markup(InlineKeyboardMarkup(rows))
                await q.answer(f"Сейчас идёт VIP — пост выйдет примерно через {mins} мин.")
                if uid:
                    first = ("✅ <b>Твой трейд уже в группе трейдов!</b>\n\n"
                             "В главную подслушку" if extra_link
                             else "✅ <b>Твоя заявка принята!</b>\n\nВ канал")
                    await notify(
                        uid,
                        f"{first} он выйдет примерно через {mins} мин — "
                        "сейчас там другой VIP-пост. Я напишу, когда он выйдет.",
                    )
                return

            try:
                post = await publish(msg, reply_to, trade, to_main=goes_main)
            except TelegramError as e:
                log.exception("Ошибка публикации")
                await q.answer(f"Ошибка публикации: {e.message}", show_alert=True)
                return

            await finish_publish(msg, post, who, uid, trade, paid, minutes, extra_link)
            await q.answer("Опубликовано ✅")

        elif action == "no":
            post_queue[:] = [it for it in post_queue
                             if (it["msg"].chat.id, it["msg"].message_id) != key]
            refunded = False
            if paid and uid:
                try:
                    await tg.bot.refund_star_payment(uid, charge)
                    refunded = True
                except TelegramError as e:
                    log.exception("Не удалось вернуть звёзды")
                    await q.answer(f"Отклонено, но звёзды вернуть не удалось: {e.message}",
                                   show_alert=True)
            label = f"❌ Отклонил(а) {who}" + (" · ⭐ возвращены" if refunded else "")
            await msg.edit_reply_markup(kb([btn(label, "noop")]))
            if not (paid and not refunded):
                await q.answer("Отклонено")
            if uid:
                if trade:
                    text = ("❌ <b>Трейд не прошёл модерацию.</b>\n\n"
                            "Проверь, что понятно написано, что отдаёшь/продаёшь и что хочешь, "
                            "и попробуй ещё раз.")
                else:
                    text = ("❌ <b>Заявка не прошла модерацию.</b>\n\n"
                            "Проверь, что указан правильный ник и подробно описано, что случилось, "
                            "и попробуй ещё раз.")
                if refunded:
                    text += f"\n\n⭐ {price} звёзд возвращены тебе."
                await notify(uid, text, main_menu())
        else:
            await q.answer()
    finally:
        processing.discard(key)


# ─────────────────────────── ОБРАБОТЧИКИ ───────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    arg = context.args[0] if context.args else ""

    # Кнопки из канала ведут сюда — форма открывается сразу.
    if arg == "report":
        await start_report(uid)
        return
    if arg == "trade":
        await start_trade(uid, update.effective_user.username)
        return
    if arg.startswith("reply_") and arg[6:].isdigit():
        await start_reply(uid, int(arg[6:]))
        return

    sessions.pop(uid, None)
    await say(
        uid,
        f"👋 <b>{TITLE}</b>\n\n"
        "✍️ Анонимно написать в подслушку — никто не увидит, кто отправил.\n"
        "💰 Выставить трейд или продажу в группу трейдов.",
        main_menu(),
    )


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start_report(update.effective_user.id)


async def cmd_trade(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start_trade(update.effective_user.id, update.effective_user.username)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sessions.pop(update.effective_user.id, None)
    await say(update.effective_user.id, "❌ Отменено.", main_menu())


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""

    if data == "noop":
        await q.answer()
        return

    if data.startswith("mod:"):
        parts = data.split(":")
        if len(parts) != 4:
            await q.answer()
            return
        _, action, rt, token = parts
        if rt == "t":
            await moderate(q, action, 0, token, trade=True)
        else:
            await moderate(q, action, int(rt) if rt.isdigit() else 0, token)
        return

    await q.answer()
    uid = q.from_user.id

    # Убираем кнопки с нажатого сообщения, чтобы не жали по старым.
    if data in ("form:skip_nick", "form:skip_photo", "form:photos_done", "form:send",
                "form:restart", "form:cancel") \
            or data.startswith("trade:"):
        try:
            await q.edit_message_reply_markup(None)
        except TelegramError:
            pass

    if data == "form:report":
        await start_report(uid)

    elif data == "form:trade":
        await start_trade(uid, q.from_user.username)

    elif data.startswith("trade:"):
        d = sessions.get(uid)
        ttype = data.split(":", 1)[1]
        if d and d["kind"] == "trade" and d["step"] == "trade_type" and ttype in TRADE_TYPES:
            d["ttype"] = ttype
            await ask_trade_text(uid)

    elif data == "form:info":
        await say(
            uid,
            "ℹ️ <b>Как это работает</b>\n\n"
            "1. Указываешь ник игрока в Roblox (можно пропустить)\n"
            "2. Пишешь сообщение\n"
            f"3. По желанию — до {MAX_PHOTOS} скриншотов\n"
            "4. Заявку проверяет модератор\n"
            "5. Если одобрят — она появится в канале\n\n"
            f"⭐ <b>VIP-пост</b> — за {VIP_PLANS['report'][0]} звёзд твой пост уйдёт в главную "
            f"подслушку ({CHANNEL_SIZE} участников) сразу после проверки и "
            f"{VIP_PLANS['report'][1]} минут будет последним в канале.\n"
            f"⭐ <b>VIP-трейд</b> — за {VIP_PLANS['trade'][0]} звёзд трейд уйдёт ещё и в главную "
            f"подслушку на {VIP_PLANS['trade'][1]} минут.\n"
            "Отклонят — звёзды вернутся.\n\n"
            "💰 <b>Трейд / Продажа</b> — выбираешь тип, описываешь предмет, "
            "по желанию скрин. После проверки пост выйдет в группе трейдов "
            "вместе с твоим контактом (это не анонимно).\n\n"
            "🕶 Твоё имя никто не увидит.\n"
            "Под каждым постом есть ссылки «Написать анонимно» и "
            "«Ответить анонимно» — по ним бот сразу открывается с формой.",
            main_menu(),
        )

    elif data == "form:skip_nick":
        d = sessions.get(uid)
        if d and d["step"] == "username":
            d["roblox"] = None
            await ask_text(uid)

    elif data == "form:skip_photo":
        d = sessions.get(uid)
        if d and d["step"] == "photo":
            if d["kind"] == "trade":
                d["step"] = "photo_done"
                await trade_next(uid)
            else:
                await show_confirm(uid)

    elif data == "form:photos_done":
        d = sessions.get(uid)
        if d and d["step"] == "photo" and d["photos"]:
            await photos_done(uid)

    elif data == "form:send":
        await submit(uid)

    elif data == "form:vip":
        await send_vip_invoice(uid)

    elif data == "form:vipinfo":
        d = sessions.get(uid)
        await say(uid, vip_info_text(d["kind"] if d and d["kind"] in VIP_PLANS else "report"))

    elif data == "form:restart":
        d = sessions.get(uid)
        if d and d["kind"] == "reply":
            await start_reply(uid, d["reply_to"])
        elif d and d["kind"] == "trade":
            await start_trade(uid, q.from_user.username)
        else:
            await start_report(uid)

    elif data == "form:cancel":
        sessions.pop(uid, None)
        await say(uid, "❌ Отменено.", main_menu())


async def on_private_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = update.message.text.strip()
    d = sessions.get(uid)

    # Человек просто написал боту — сразу показываем меню, без /start.
    if not d:
        await say(uid, "Хочешь написать анонимно? 👇", main_menu())
        return

    step = d["step"]

    if step == "trade_type":
        await say(uid, "Выбери тип кнопкой 👆", kb(
            [btn("🔄 Трейд", "trade:trade")],
            [btn("💰 Продам", "trade:sell"), btn("🛒 Куплю", "trade:buy")],
            CANCEL_ROW,
        ))
        return

    if step == "contact":
        if len(text) > 100:
            await say(uid, "❌ Слишком длинно. Напиши коротко, например ник в Roblox.", kb(CANCEL_ROW))
            return
        d["contact"] = escape(text)
        await show_confirm(uid)
        return

    if d["kind"] == "trade" and step == "description":
        if len(text) > MAX_TEXT:
            await say(uid, f"❌ Слишком длинно: {len(text)}/{MAX_TEXT} символов. Сократи.", kb(CANCEL_ROW))
            return
        if len(text) < 3:
            await say(uid, "❌ Напиши подробнее, что отдаёшь/продаёшь.", kb(CANCEL_ROW))
            return
        d["text"] = text
        await trade_next(uid)
        return

    if step == "username":
        name = text.lstrip("@").strip()
        if not USERNAME_RE.match(name):
            await say(
                uid,
                "❌ Ник в Roblox — это 3–20 символов: латиница, цифры и «_».\n"
                "Отправь ещё раз или пропусти.",
                kb([btn("⏭ Пропустить", "form:skip_nick")], CANCEL_ROW),
            )
            return

        wait_msg = await say(uid, "🔎 Ищу игрока...")
        roblox = await roblox_user(name)
        try:
            await wait_msg.delete()
        except TelegramError:
            pass

        if roblox == "error":
            await say(uid, "⚠️ Roblox сейчас не отвечает. Отправь ник ещё раз или пропусти.", kb([btn("⏭ Пропустить", "form:skip_nick")], CANCEL_ROW))
            return
        if not roblox:
            await say(uid, "❌ Такой игрок не найден. Проверь написание или пропусти.", kb([btn("⏭ Пропустить", "form:skip_nick")], CANCEL_ROW))
            return

        d["roblox"] = roblox
        await ask_text(uid, roblox)

    elif step in ("description", "text"):
        min_len = MIN_TEXT if step == "description" else 1
        if len(text) < min_len:
            await say(uid, "❌ Напиши чуть подробнее.", kb(CANCEL_ROW))
            return
        if len(text) > MAX_TEXT:
            await say(uid, f"❌ Слишком длинно: {len(text)}/{MAX_TEXT} символов. Сократи.", kb(CANCEL_ROW))
            return

        d["text"] = text
        if d["kind"] == "report" and not d["photos"]:
            await ask_photo(uid)
        else:
            await show_confirm(uid)

    elif step == "photo":
        if d["photos"]:
            await say(
                uid,
                f"📸 Скринов: {len(d['photos'])}/{MAX_PHOTOS}. Отправь ещё или нажми «Готово».",
                kb([btn("✅ Готово", "form:photos_done")], CANCEL_ROW),
            )
        else:
            await say(
                uid,
                "📸 Жду скриншот. Если его нет — нажми «Пропустить».",
                kb([btn("⏭ Пропустить", "form:skip_photo")], CANCEL_ROW),
            )

    elif step == "confirm":
        await say(uid, "Нажми «✅ Отправить» или «✏️ Заново».", confirm_kb(d))


async def photos_done(uid):
    d = sessions[uid]
    if d["kind"] == "trade":
        d["step"] = "photo_done"
        await trade_next(uid)
    else:
        await show_confirm(uid)


async def after_photos(uid):
    # Вызывается после одиночного фото или когда весь альбом догрузился.
    d = sessions.get(uid)
    if not d:
        return
    cap = d.pop("pending_caption", None)
    over = d.pop("overflow", False)
    min_len = 3 if d["kind"] == "trade" else (MIN_TEXT if d["kind"] == "report" else 1)
    if cap and len(cap) >= min_len and not d["text"]:
        d["text"] = cap

    n = len(d["photos"])
    note = f"\n⚠️ Максимум {MAX_PHOTOS} скрина, лишние не добавлены." if over else ""

    if not d["text"] and d["kind"] != "reply":
        d["step"] = "description"
        what = "что отдаёшь/продаёшь" if d["kind"] == "trade" else "текст сообщения"
        await say(uid, f"📸 Скринов: {n}/{MAX_PHOTOS}.{note}\nТеперь напиши {what}.", kb(CANCEL_ROW))
        return

    if n >= MAX_PHOTOS:
        if note:
            await say(uid, note.strip())
        await photos_done(uid)
        return

    d["step"] = "photo"
    await say(
        uid,
        f"📸 Добавлено скринов: {n}/{MAX_PHOTOS}.{note}\n"
        "Отправь ещё или нажми «Готово».",
        kb([btn("✅ Готово", "form:photos_done")], CANCEL_ROW),
    )


async def _album_done(uid, key):
    # Telegram присылает альбом по одному фото — ждём, пока придут все.
    await asyncio.sleep(1.5)
    album_tasks.pop(key, None)
    try:
        await after_photos(uid)
    except Exception:
        log.exception("Ошибка обработки альбома")


async def on_private_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    msg = update.message
    photo = msg.photo[-1].file_id
    caption = (msg.caption or "").strip()
    d = sessions.get(uid)

    if not d:
        await say(uid, "Чтобы отправить скриншот, сначала нажми «Написать анонимно» 👇", main_menu())
        return

    if d["step"] == "trade_type":
        await say(uid, "Сначала выбери тип кнопкой 👆")
        return
    if d["step"] == "contact":
        await say(uid, "Сейчас нужен текст — напиши контакт 🙂", kb(CANCEL_ROW))
        return

    if caption and len(caption) > MAX_TEXT:
        await say(uid, f"❌ Подпись слишком длинная: {len(caption)}/{MAX_TEXT}.", kb(CANCEL_ROW))
        return

    if d["step"] == "username":
        d["step"] = "description"   # ник пропущен

    if caption:
        d["pending_caption"] = caption
    if len(d["photos"]) < MAX_PHOTOS:
        d["photos"].append(photo)
    else:
        d["overflow"] = True

    gid = msg.media_group_id
    if gid:
        key = (uid, gid)
        if key not in album_tasks:
            album_tasks[key] = asyncio.create_task(_album_done(uid, key))
        return

    await after_photos(uid)


async def on_precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.pre_checkout_query
    uid = q.from_user.id
    d = sessions.get(uid)
    parts = q.invoice_payload.split(":")
    kind = parts[1] if len(parts) == 4 else None
    ok = (
        kind in VIP_PLANS
        and parts[0] == "vip" and parts[2] == str(uid)
        and q.currency == "XTR"
        and q.total_amount == VIP_PLANS[kind][0]
        and d is not None and d["step"] == "confirm" and d["kind"] == kind
    )
    if ok:
        await q.answer(ok=True)
    else:
        await q.answer(ok=False, error_message="Заявка устарела. Заполни её заново и попробуй ещё раз.")


async def on_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    pay = update.message.successful_payment
    charge = pay.telegram_payment_charge_id
    d = sessions.get(uid)
    if not d or d["step"] != "confirm":
        # Заявка потерялась (например, бот перезапустился) — возвращаем звёзды.
        try:
            await tg.bot.refund_star_payment(uid, charge)
            await say(uid, "⚠️ Заявка потерялась, звёзды возвращены. Заполни её заново 🙏", main_menu())
        except TelegramError:
            log.exception("Не удалось вернуть звёзды")
            await say(uid, f"⚠️ Что-то пошло не так. Напиши {SUPPORT_CONTACT} — вернём звёзды.")
        return
    await submit(uid, paid_charge=charge)


async def cmd_paysupport(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await say(
        update.effective_user.id,
        "💳 <b>Поддержка по оплате</b>\n\n"
        f"⭐ VIP-пост — {VIP_PLANS['report'][0]} звёзд ({VIP_PLANS['report'][1]} мин).\n"
        f"⭐ VIP-трейд в главную подслушку — {VIP_PLANS['trade'][0]} звёзд "
        f"({VIP_PLANS['trade'][1]} мин).\n\n"
        "Если модератор отклоняет VIP, "
        "звёзды возвращаются автоматически.\n\n"
        f"Если что-то пошло не так — напиши {SUPPORT_CONTACT}.",
    )


async def on_private_other(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await say(
        update.effective_user.id,
        "Я понимаю только текст и фото 🙂",
        main_menu() if update.effective_user.id not in sessions else kb(CANCEL_ROW),
    )


# ─────────────────────── КОМАНДЫ ДЛЯ АДМИНОВ ───────────────────────

async def cmd_setup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ADMIN_CHAT_ID
    # Защита: /setup работает только в уже настроенной админ-группе.
    # Чужой человек не сможет добавить бота к себе и перехватить заявки.
    if ADMIN_CHAT_ID is not None and update.effective_chat.id != ADMIN_CHAT_ID:
        return
    if not await is_group_admin(update):
        await update.message.reply_text("❌ Только администратор группы может это сделать.")
        return

    ADMIN_CHAT_ID = update.effective_chat.id
    await update.message.reply_text(
        "✅ <b>Эта группа теперь для модерации.</b>\n\n"
        f"ID: <code>{ADMIN_CHAT_ID}</code>\n\n"
        "⚠️ Чтобы настройка не слетала после перезапуска Render, "
        f"добавь в Environment переменную:\n<code>ADMIN_CHAT_ID = {ADMIN_CHAT_ID}</code>\n\n"
        "Дальше: <code>/setchannel @твой_канал</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_setchannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global CHANNEL_ID
    if update.effective_chat.id != ADMIN_CHAT_ID:
        await update.message.reply_text("❌ Сначала сделай /setup в этой группе.")
        return
    if not await is_group_admin(update):
        await update.message.reply_text("❌ Только для администраторов.")
        return
    if not context.args:
        await update.message.reply_text(
            "Пример: /setchannel @PodBladeBall3  (канал или публичная группа)"
        )
        return

    target = _chat_id(context.args[0].replace("https://", "").replace("t.me/", ""))
    try:
        chat = await tg.bot.get_chat(target)
        me = await chat.get_member(tg.bot.id)
    except TelegramError:
        await update.message.reply_text(
            "❌ Не вижу такой канал/группу. Сначала добавь туда бота "
            "(лучше админом), потом повтори команду."
        )
        return

    if chat.type not in ("channel", "group", "supergroup"):
        await update.message.reply_text("❌ Это не канал и не группа.")
        return

    if chat.type == "channel":
        if me.status != "administrator" or not getattr(me, "can_post_messages", False):
            await update.message.reply_text(
                "❌ Дай боту в канале права администратора на публикацию."
            )
            return
    else:
        cant_write = me.status in ("left", "kicked") or (
            me.status == "restricted" and not getattr(me, "can_send_messages", True)
        )
        if cant_write:
            await update.message.reply_text(
                "❌ Бот не может писать в эту группу. Добавь его в группу (лучше админом)."
            )
            return

    CHANNEL_ID = chat.id
    channel_cache["chat"] = chat
    kind = "Канал" if chat.type == "channel" else "Группа"
    await update.message.reply_text(
        f"✅ {kind} <b>{escape(chat.title)}</b> подключён(а) для публикаций.\n\n"
        "⚠️ Добавь в Environment на Render:\n"
        f"<code>CHANNEL_ID = {chat.id}</code>\n\n"
        "Команда /post опубликует туда пост с кнопкой «Отправить анонимно».",
        parse_mode=ParseMode.HTML,
    )


async def cmd_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID or not await is_group_admin(update):
        return
    if not CHANNEL_ID:
        await update.message.reply_text("❌ Сначала /setchannel @канал")
        return

    try:
        post = await tg.bot.send_message(
            CHANNEL_ID,
            "📮 <b>Анонимные жалобы Blade Ball</b>\n\n"
            "Видел читера, токсика или скамера?\n"
            "Нажми кнопку ниже — бот сразу откроет форму.\n\n"
            "🕶 Никто не узнает, кто отправил.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✍️ Написать анонимно", url=deep_link("report"))]
            ]),
        )
        try:
            await tg.bot.pin_chat_message(CHANNEL_ID, post.message_id, disable_notification=True)
        except TelegramError:
            pass
        await update.message.reply_text("✅ Пост опубликован (и закреплён, если есть права).")
    except TelegramError as e:
        await update.message.reply_text(f"❌ Ошибка: {e.message}")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_CHAT_ID or not await is_group_admin(update):
        return
    ch = await get_channel()
    await update.message.reply_text(
        "⚙️ <b>Статус</b>\n\n"
        f"Группа модерации: <code>{ADMIN_CHAT_ID or 'не задана'}</code>\n"
        f"Канал: {escape(ch.title) if ch else 'не задан'}\n"
        f"Группа трейдов: {TRADE_NAME} (<code>{TRADE_CHAT_ID}</code>)\n"
        f"VIP-окно: {('ещё ' + str(int((quiet_until - time.time()) // 60) + 1) + ' мин') if time.time() < quiet_until else 'нет'}"
        f" · в очереди постов: {len(post_queue)}\n"
        f"Ссылка на форму: {deep_link('report')}\n"
        f"Ссылка на трейд: {deep_link('trade')}",
        parse_mode=ParseMode.HTML,
        link_preview_options=NO_PREVIEW,
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Ошибка при обработке апдейта", exc_info=context.error)


# ─────────────────────────── ЗАПУСК ───────────────────────────

PRIVATE = filters.ChatType.PRIVATE
GROUPS = filters.ChatType.GROUPS

tg.add_handler(CommandHandler("start", cmd_start, filters=PRIVATE))
tg.add_handler(CommandHandler("report", cmd_report, filters=PRIVATE))
tg.add_handler(CommandHandler("trade", cmd_trade, filters=PRIVATE))
tg.add_handler(CommandHandler("cancel", cmd_cancel, filters=PRIVATE))
tg.add_handler(CommandHandler("setup", cmd_setup, filters=GROUPS))
tg.add_handler(CommandHandler("setchannel", cmd_setchannel, filters=GROUPS))
tg.add_handler(CommandHandler("post", cmd_post, filters=GROUPS))
tg.add_handler(CommandHandler("status", cmd_status, filters=GROUPS))
tg.add_handler(CommandHandler("paysupport", cmd_paysupport, filters=PRIVATE))
tg.add_handler(CallbackQueryHandler(on_button))
tg.add_handler(PreCheckoutQueryHandler(on_precheckout))
tg.add_handler(MessageHandler(PRIVATE & filters.SUCCESSFUL_PAYMENT, on_payment))
tg.add_handler(MessageHandler(PRIVATE & filters.PHOTO, on_private_photo))
tg.add_handler(MessageHandler(PRIVATE & filters.TEXT & ~filters.COMMAND, on_private_text))
tg.add_handler(MessageHandler(PRIVATE & ~filters.COMMAND, on_private_other))
tg.add_error_handler(on_error)


async def setup_bot_profile():
    try:
        await tg.bot.set_my_commands(
            [
                BotCommand("report", "Написать анонимно"),
                BotCommand("trade", "Трейд / Продажа"),
                BotCommand("paysupport", "Помощь по оплате звёздами"),
                BotCommand("cancel", "Отменить"),
            ],
            scope=BotCommandScopeAllPrivateChats(),
        )
        await tg.bot.set_my_commands(
            [
                BotCommand("setup", "Сделать эту группу модерационной"),
                BotCommand("setchannel", "Подключить канал"),
                BotCommand("post", "Пост с кнопкой в канал"),
                BotCommand("status", "Текущие настройки"),
            ],
            scope=BotCommandScopeAllChatAdministrators(),
        )
        await tg.bot.set_my_short_description("Анонимные жалобы на игроков Blade Ball 🕶")
    except TelegramError:
        log.exception("Не удалось обновить профиль бота")


def is_daytime():
    h = datetime.now(TZ).hour
    if ACTIVE_FROM < ACTIVE_TO:
        return ACTIVE_FROM <= h < ACTIVE_TO
    return h >= ACTIVE_FROM or h < ACTIVE_TO


async def keep_alive():
    # Render (free) засыпает через 15 минут без ВХОДЯЩИХ запросов.
    # Днём бот сам стучится на свой адрес каждые 10 минут, чтобы не уснуть.
    # Ночью не стучится — сервер засыпает и экономит часы.
    if not WEBHOOK_URL:
        return
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            await asyncio.sleep(600)
            if not is_daytime() and not channel_busy():
                continue
            try:
                await client.get(f"{WEBHOOK_URL}/")
            except Exception:
                log.warning("keep-alive ping не прошёл")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await tg.initialize()
    await setup_bot_profile()
    if WEBHOOK_URL:
        await tg.bot.set_webhook(
            url=f"{WEBHOOK_URL}/telegram",
            secret_token=WEBHOOK_SECRET,
            allowed_updates=["message", "callback_query", "pre_checkout_query"],
        )
    await tg.start()
    pinger = asyncio.create_task(keep_alive())
    worker = asyncio.create_task(queue_worker())
    yield
    pinger.cancel()
    worker.cancel()
    await tg.stop()
    await tg.shutdown()


app = FastAPI(lifespan=lifespan)


@app.post("/telegram")
async def telegram_webhook(request: Request):
    # Принимаем апдейты только от Telegram.
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return Response(status_code=403)
    update = Update.de_json(await request.json(), tg.bot)
    await tg.process_update(update)
    return {"ok": True}


@app.api_route("/", methods=["GET", "HEAD"])
async def home():
    return {"status": "ok", "bot": tg.bot.username if tg.bot else None}
