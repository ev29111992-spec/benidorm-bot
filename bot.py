"""
Бот для групи @benidorm_rent_sale.

Як працює:
1. Олена надсилає боту в особисті оголошення: текст + фото (альбомом або окремо,
   можна переслати з іншого чату). Порядок не важливий: спершу фото, потім текст,
   або навпаки.
2. Бот збирає все в одну чернетку і питає «Опублікувати?».
3. Після «✅ Опублікувати» бот постить оголошення в групу, надсилає посилання
   і додає об'єкт у список (закріплене повідомлення-зміст), якщо він увімкнений.

Команди (лише для адміністраторів):
/start, /help — довідка
/cancel       — скасувати поточну чернетку
/list         — показати список об'єктів
/remove 2842  — прибрати об'єкт зі списку (номер поста або посилання)
/index        — створити (або створити заново) закріплений список у групі

Змінні середовища:
BOT_TOKEN   — токен від @BotFather
CHANNEL_ID  — група, напр. @benidorm_rent_sale
ADMIN_IDS   — Telegram ID адмінів через кому (якщо не задано — Олена, 289414548)
PORT        — порт (Render задає сам)
RENDER_EXTERNAL_URL — адреса сервісу (Render задає сам). Якщо є — працюємо
              через webhook, і Render "будить" бота, коли приходить повідомлення.
              Якщо нема — звичайний polling (для запуску на комп'ютері).
"""

import os
import re
import json
import html
import hashlib
import logging
import asyncio
import time

from aiohttp import web
import httpx
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("benidorm-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = os.environ.get("CHANNEL_ID", "@benidorm_rent_sale")
ADMIN_IDS = {int(x) for x in re.findall(r"-?\d+", os.environ.get("ADMIN_IDS") or "289414548")}
PORT = int(os.environ.get("PORT", 8080))
EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
SEED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed_items.json")
STATE_FILENAME = "state.json"

DRAFT_WAIT_SECONDS = 3      # скільки чекати "тиші", поки докидаються фото/текст
CAPTION_LIMIT = 1024        # ліміт підпису до фото в Telegram
MESSAGE_LIMIT = 4096        # ліміт звичайного повідомлення


def post_url(message_id: int) -> str:
    return f"https://t.me/{CHANNEL_ID.lstrip('@')}/{message_id}"


def is_admin(user_id) -> bool:
    return user_id in ADMIN_IDS


# ── Розбір оголошення ─────────────────────────────────────────────────────────

EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF☀-➿️‍⭐⬆↔-↪]+"
)
PRICE_RE = re.compile(r"(\d{1,3}(?:[  .,]\d{3})+|\d+)\s*(?:€|євро|eur)", re.IGNORECASE)
BEDS_RE = re.compile(r"(\d+)\s*(?:-?\s*х)?\s*(?:спал|-?\s*кімн|кімн)", re.IGNORECASE)

WORD_NUMS = {"одна": 1, "одну": 1, "дві": 2, "два": 2, "три": 3, "чотири": 4, "п'ять": 5, "п’ять": 5}
WORD_BEDS_RE = re.compile(r"(одна|одну|дві|два|три|чотири|п'ять|п’ять)\s+спал")

TYPES = [
    ("вілл", "вілла"),
    ("таунхаус", "таунхаус"),
    ("дуплекс", "дуплекс"),
    ("пентхаус", "пентхаус"),
    ("бунгало", "бунгало"),
    ("будин", "будинок"),
    ("дворівнев", "дворівнева"),
]


def clean_line(s: str) -> str:
    s = EMOJI_RE.sub("", s)
    s = re.sub(r"^\s*(локація|location|адреса)\s*:\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\(?\s*іспанія\s*\)?", "", s, flags=re.IGNORECASE)
    s = s.replace(" | ", ", ").replace("|", ",")
    s = re.sub(r"\s+", " ", s).strip(" ,.-–")
    return s


def parse_listing(text: str):
    """Повертає dict з ціною, кімнатами, районом — або None, якщо ціни не знайшли."""
    if not text:
        return None
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        return None
    head = " ".join(lines[:3]).lower()
    kind = "sale" if "продаж" in head or "продає" in head else "rent"

    # Ціна: беремо перший рядок, де є "ціна", інакше перший рядок з €
    price_line = next((l for l in lines if "ціна" in l.lower() and PRICE_RE.search(l)), None)
    if price_line is None:
        price_line = next((l for l in lines if PRICE_RE.search(l)), None)
    if price_line is None:
        return None
    price = int(re.sub(r"\D", "", PRICE_RE.search(price_line).group(1)))
    if price <= 0:
        return None
    if price >= 50000:  # такі суми — точно продаж, навіть якщо слова "продаж" нема
        kind = "sale"

    # Кімнати
    low = text.lower()
    m = BEDS_RE.search(low)
    beds = None
    if m:
        beds = int(m.group(1))
    elif "студі" in low:
        beds = 0
    else:
        w = WORD_BEDS_RE.search(low)
        if w:
            beds = WORD_NUMS[w.group(1)]
    if beds == 0:
        beds_txt = "студія"
    elif beds:
        beds_txt = f"{beds} " + ("спальня" if beds == 1 else "спальні" if beds < 5 else "спалень")
    else:
        beds_txt = ""
    title_low = " ".join(lines[:2]).lower()
    typ = next((lab for key, lab in TYPES if key in title_low), "")
    rooms = ", ".join(x for x in (typ, beds_txt) if x) or "—"

    # Район: рядок з 📍, інакше рядок з "Іспанія"/"Локація", інакше другий рядок
    loc_line = next((l for l in lines if "📍" in l), None)
    if loc_line is None:
        loc_line = next(
            (l for l in lines if re.search(r"іспанія|локація|costa blanca", l, re.IGNORECASE)),
            None,
        )
    if loc_line is None and len(lines) > 1:
        loc_line = lines[1]
    location = clean_line(loc_line or "")[:70] or "—"
    if PRICE_RE.search(location):
        location = "—"

    return {"kind": kind, "price": price, "rooms": rooms, "location": location}


def fmt_price(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def item_label(item: dict) -> str:
    suffix = "/міс" if item.get("kind") == "rent" else ""
    return f"{fmt_price(item['price'])} €{suffix} | {item['rooms']} | {item['location']}"


def build_index_text(items: list) -> str:
    parts = ["🏠 <b>Актуальні об'єкти</b>"]
    for kind, title in (("rent", "🔑 <b>Оренда</b>"), ("sale", "🏡 <b>Продаж</b>")):
        group = sorted((i for i in items if i.get("kind", "rent") == kind), key=lambda i: i["price"])
        if not group:
            continue
        parts.append("")
        parts.append(title)
        for i in group:
            parts.append(f'• <a href="{i["url"]}">{html.escape(item_label(i))}</a>')
    parts.append("")
    parts.append(f"<i>Всього: {len(items)}. Натисніть на рядок, щоб відкрити оголошення.</i>")
    text = "\n".join(parts)
    # Захист від ліміту Telegram: якщо задовго — відрізаємо найдорожчі
    while len(re.sub(r"<[^>]+>", "", text)) > MESSAGE_LIMIT - 100 and len(items) > 1:
        items = sorted(items, key=lambda i: i["price"])[:-1]
        text = build_index_text(items)
    return text


# ── Стан (список об'єктів) ────────────────────────────────────────────────────
# Диск на Render безкоштовному тарифі стирається при кожному перезапуску,
# тому стан зберігаємо в самому Telegram: файлом state.json, закріпленим
# в особистому чаті бота з першим адміністратором.

def storage_chat_id():
    return min(ADMIN_IDS) if ADMIN_IDS else None


def load_seed() -> dict:
    try:
        with open(SEED_FILE, encoding="utf-8") as f:
            items = json.load(f)
    except Exception:
        items = []
    return {"index_id": None, "items": items}


async def load_state(app: Application) -> dict:
    chat_id = storage_chat_id()
    if chat_id:
        try:
            chat = await app.bot.get_chat(chat_id)
            pm = chat.pinned_message
            if pm and pm.document and pm.document.file_name == STATE_FILENAME:
                f = await pm.document.get_file()
                data = await f.download_as_bytearray()
                state = json.loads(bytes(data).decode("utf-8"))
                app.bot_data["state_msg_id"] = pm.message_id
                logger.info("Стан завантажено з Telegram: %d об'єктів", len(state.get("items", [])))
                return state
        except Exception as e:
            logger.warning("Не вдалося завантажити стан з Telegram: %s", e)
    state = load_seed()
    logger.info("Стан узято зі стартового файлу: %d об'єктів", len(state["items"]))
    return state


async def save_state(context: ContextTypes.DEFAULT_TYPE):
    state = context.bot_data["state"]
    chat_id = storage_chat_id()
    if not chat_id:
        return
    payload = json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8")
    try:
        msg = await context.bot.send_document(
            chat_id=chat_id,
            document=payload,
            filename=STATE_FILENAME,
            caption="🗂 Службовий файл бота зі списком об'єктів. Не видаляйте і не відкріплюйте.",
            disable_notification=True,
        )
        await context.bot.pin_chat_message(chat_id, msg.message_id, disable_notification=True)
        old = context.bot_data.get("state_msg_id")
        context.bot_data["state_msg_id"] = msg.message_id
        if old:
            try:
                await context.bot.delete_message(chat_id, old)
            except Exception:
                pass
    except Exception as e:
        logger.warning("Не вдалося зберегти стан: %s", e)


async def refresh_index(context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Оновлює закріплений список у групі. False — якщо його нема або не вийшло."""
    state = context.bot_data["state"]
    if not state.get("index_id"):
        return False
    try:
        await context.bot.edit_message_text(
            chat_id=CHANNEL_ID,
            message_id=state["index_id"],
            text=build_index_text(state["items"]),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return True
    except Exception as e:
        if "not modified" in str(e).lower():
            return True
        logger.warning("Не вдалося оновити список: %s", e)
        return False


async def add_item(context, parsed: dict, message_id: int) -> dict:
    state = context.bot_data["state"]
    url = post_url(message_id)
    state["items"] = [i for i in state["items"] if i["url"] != url]
    item = dict(parsed, url=url)
    state["items"].append(item)
    await save_state(context)
    await refresh_index(context)
    return item


# ── Переписування тексту під шаблон (Claude API) ───────────────────────────

DEFAULT_TEMPLATE = """🏡 ОРЕНДА НА 11 МІСЯЦІВ | АПАРТАМЕНТИ З 1 СПАЛЬНЕЮ

📍 Benidorm, Levante (Іспанія)
💰 Ціна: 1 100 € / місяць + комунальні платежі

❗️Вільна з 15.12.2026❗️

ХАРАКТЕРИСТИКИ:
Площа — 70 м²
1 спальня
1 санвузол
Повністю мебльована
Побутова техніка
Кухня-вітальня з виходом на простору закриту терасу

УРБАНІЗАЦІЯ:
Закрита озеленена територія
Спільний басейн
Корти для паделу
Тенісний корт
Дитячий майданчик
Тренажерний зал

РОЗТАШУВАННЯ:
Відстань до моря — 800 м
Відстань до аеропорту Alicante — 45 км"""

# Блок контактів бот додає сам (з посиланнями), модель його не пише
FOOTER_HTML = (
    "📞 Контакти для звʼязку:\n"
    "📱 Телефон: +34684735652\n"
    '💬WhatsApp: <a href="https://wa.me/34684735652">Olena_Benidorm</a>\n'
    "✈️ Telegram: @Olena_Benidorm\n"
    '📸 Instagram:<a href="https://www.instagram.com/benidorm_rent_sale?igsh=MXBxZDJhZG90NWg2MQ==">benidorm_rent_sale</a>\n'
    "\n"
    "Більше об'єктів в каналі: https://t.me/benidorm_rent_sale"
)
FOOTER_PLAIN = re.sub(r"<[^>]+>", "", FOOTER_HTML)

# Приклад від Олени: як вона отримує оголошення і як має вийти
EXAMPLE_SOURCE = """#Аренда на 11 месяцев
1к #апартаменты 70м2
📍#Benidorm 📍#levante
❗️сводна с 15.12.2026❗️
Цена: 1100€ + коммунальные платежи
Комнаты: 1 спальня;
Сан узел:1;
Мебель , техника ✔️
Кухня-гостиная с выходом на закрытую, просторную террасу ✔️
Урбанизация: закрытая, зеленая территория, бассейн, падел, теннис,детская площадка , тренажерный зал✔️
Расстояние к морю : 800 м
Условия:
Возвратный депозит: 2 месяца;
Оплата каждый месяц вперед,
Расстояние от аэропорта Alicante 45 км.
Для, просмотра объектов бронируй!
#️⃣ Contactos:
📞 Teléfono:
- 📱 +34624122008
📱 WhatsApp:
- 💬 http://wa.me/34624122008
📱 Telegram:
- ✈️ @Slava_spaen
📱 Instagram:
https://www.instagram.com/sudestinoespana
#benidormbeach #playadelevante #playadeponiente"""

FORMAT_MODEL = os.environ.get("FORMAT_MODEL", "claude-sonnet-5-5")

FORMAT_RULES = """Ти допомагаєш рієлторці Олені з Бенідорма оформлювати оголошення для її Telegram-групи.
Тобі дають сирий текст оголошення будь-якою мовою (іспанською, англійською, російською, українською тощо).
Перепиши його УКРАЇНСЬКОЮ точно за структурою зразка нижче.
Вхідний текст може бути в будь-якому форматі: з хештегами, списками, крапками з комою, різним порядком полів, з помилками. Результат — ЗАВЖДИ за шаблоном Олени, незалежно від того, як виглядав вхідний текст.

Правила:
- Структура, емодзі, порядок блоків і ВЕЛИКІ ЛІТЕРИ в заголовках — як у зразку.
- Перший рядок: 🏡 ТИП УГОДИ | ТИП ОБ'ЄКТА З КІЛЬКІСТЮ СПАЛЕНЬ (великими літерами). Тип угоди: «ОРЕНДА НА 11 МІСЯЦІВ», «ДОВГОСТРОКОВА ОРЕНДА», «ЗИМОВА ОРЕНДА», «ПРОДАЖ» — залежно від тексту. Якщо строк оренди не вказано — «ДОВГОСТРОКОВА ОРЕНДА».
- 📍 Місто, район (Іспанія). Назви міст, районів, ЖК пиши латиницею, як у джерелі (Benidorm, La Cala, Poniente, Finestrat…).
- 💰 Ціна: числа з пробілом між тисячами (1 100 €, 349 000 €). Для оренди — «€ / місяць», і «+ комунальні платежі», якщо комуналка не включена або не сказано, що включена.
- Рядок «❗️Вільна з …❗️» додавай, лише якщо в джерелі є дата.
- Використовуй ТІЛЬКИ факти з джерела. Нічого не вигадуй. Якщо даних для рядка чи блоку немає — пропусти його.
- Умови оплати і депозит (депозит 2 місяці, оплата наперед тощо) НЕ пиши — Олена обговорює їх з клієнтом окремо. Важливі обмеження на кшталт «без тварин» / «можна з тваринами» можна додати рядком у ХАРАКТЕРИСТИКИ.
- Заклики («бронюйте перегляд»), хештеги, референс-номери — прибирай.
- Стиль простий і живий, без рекламних слів на кшталт «неймовірний», «розкішний», «унікальна пропозиція».
- Іспанські терміни можна лишати там, де так природніше (urbanización, trastero, empadronamiento — з українським поясненням у дужках за потреби).
- НЕ пиши блок контактів і жодних телефонів, імен агентів, посилань, Instagram/Telegram з джерела — свої контакти бот додасть сам наприкінці. Закінчуй текст блоком РОЗТАШУВАННЯ (або останнім блоком, для якого є дані).
- Увесь текст — не довше 750 символів.
- Відповідай ЛИШЕ готовим текстом оголошення, без пояснень."""


def text_of(s):
    return s or ""


def with_footer(text: str, as_html: bool) -> str:
    """Додає блок контактів, якщо його ще нема в тексті."""
    if "Контакти для зв" in text:
        return html.escape(text) if as_html else text
    body = html.escape(text) if as_html else text
    return body + "\n\n" + (FOOTER_HTML if as_html else FOOTER_PLAIN)


def body_limit() -> int:
    """Скільки символів може мати текст, щоб разом з контактами влізти в підпис до фото."""
    return CAPTION_LIMIT - len(FOOTER_PLAIN) - 4


def shrink_to_fit(text: str, limit: int) -> str:
    """Якщо текст задовгий — прибираємо дрібні пункти зі списків (з кінця), поки не влізе."""
    lines = text.split("\n")
    def size(ls):
        return len("\n".join(ls))
    while size(lines) > limit:
        # кандидати: пункти списку (не заголовки, не перші 6 рядків, не порожні)
        cand = [
            i for i, l in enumerate(lines)
            if i > 5 and l.strip() and not l.strip().endswith(":") and not l.isupper()
            and not l.startswith(("📍", "💰", "❗"))
        ]
        if not cand:
            break
        # блок = група пунктів під одним заголовком; ріжемо з найдовшого блоку
        blocks, cur = [], []
        for i in cand:
            if cur and i != cur[-1] + 1:
                blocks.append(cur); cur = []
            cur.append(i)
        if cur:
            blocks.append(cur)
        biggest = max(blocks, key=len)
        lines.pop(biggest[-1])
    out = "\n".join(lines)
    out = re.sub(r"\n[^\n]*:\n(?=\n|$)", "\n", out)  # прибрати заголовок, якщо під ним нічого не лишилось
    return out[:limit]


def get_api_key(context) -> str:
    return os.environ.get("ANTHROPIC_API_KEY") or context.bot_data["state"].get("anthropic_key") or ""


def get_template(context) -> str:
    return context.bot_data["state"].get("template") or DEFAULT_TEMPLATE


async def format_listing(context, raw: str) -> str:
    system = FORMAT_RULES + "\n\nЗРАЗОК ОФОРМЛЕННЯ:\n" + get_template(context)
    if "Контакти для зв" in text_of(get_template(context)):
        system += "\n\n(Блок контактів зі зразка не повторюй — його додасть бот.)"
    return await call_claude(context, system, [
        {"role": "user", "content": "Сирий текст оголошення:\n\n" + EXAMPLE_SOURCE},
        {"role": "assistant", "content": DEFAULT_TEMPLATE},
        {"role": "user", "content": "Сирий текст оголошення:\n\n" + raw},
    ])


async def format_to_fit(context, raw: str) -> str:
    """Переписує під шаблон і гарантує, що текст влізе в один підпис до фото."""
    limit = body_limit()
    text = await format_listing(context, raw)
    if len(text) > limit:
        try:
            text = await format_listing(
                context,
                raw + f"\n\n(ВАЖЛИВО: готовий текст має бути НЕ довше {limit - 60} символів — "
                      "скороти списки, залиш найважливіше.)",
            )
        except Exception:
            pass
    if len(text) > limit:
        text = shrink_to_fit(text, limit)
    return text


# ── Чернетка оголошення ───────────────────────────────────────────────────────

NEW_DRAFT_AFTER_SECONDS = 30  # якщо після показу чернетки пройшло стільки часу і прийшли нові фото — це нове оголошення


def new_draft() -> dict:
    return {"media": [], "seen": set(), "html": "", "plain": "", "prompt_id": None,
            "preview_ids": [], "last_ts": 0.0}


def get_draft(context, user_id) -> dict:
    drafts = context.bot_data.setdefault("drafts", {})
    return drafts.setdefault(user_id, new_draft())


def drop_draft(context, user_id):
    context.bot_data.setdefault("drafts", {}).pop(user_id, None)


async def clear_draft_messages(context, chat_id, draft):
    ids = list(draft.get("preview_ids") or [])
    if draft.get("prompt_id"):
        ids.append(draft["prompt_id"])
    for mid in ids:
        try:
            await context.bot.delete_message(chat_id, mid)
        except Exception:
            pass
    draft["preview_ids"], draft["prompt_id"] = [], None


def media_ids(draft) -> list:
    """Короткі номери для кожного фото (щоб кнопки знали, яке саме фото)."""
    ids = draft.setdefault("ids", [])
    while len(ids) < len(draft["media"]):
        draft["next_id"] = draft.get("next_id", 0) + 1
        ids.append(draft["next_id"])
    del ids[len(draft["media"]):]
    return ids


def add_media(draft, kind, file_id, unique_id):
    if unique_id in draft["seen"]:
        return
    draft["seen"].add(unique_id)
    ids = media_ids(draft)
    rid = draft.get("replace_id")
    if rid is not None and rid in ids:
        # «Замінити» конкретне фото: ставимо нове на його місце
        i = ids.index(rid)
        draft["media"][i] = (kind, file_id)
        draft["next_id"] = draft.get("next_id", 0) + 1
        ids[i] = draft["next_id"]
        draft["replace_id"] = None
        draft["photo_mode"] = "add"
        return
    draft["media"].append((kind, file_id))
    media_ids(draft)


async def clear_manage_messages(context, chat_id, draft):
    for mid in draft.get("manage_ids") or []:
        try:
            await context.bot.delete_message(chat_id, mid)
        except Exception:
            pass
    draft["manage_ids"] = []


def photo_buttons(pid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("❌ Видалити", callback_data=f"ph:del:{pid}"),
        InlineKeyboardButton("🔄 Замінити", callback_data=f"ph:rep:{pid}"),
        InlineKeyboardButton("⭐ Першим", callback_data=f"ph:top:{pid}"),
    ]])


async def show_photo_manager(context, chat_id, draft):
    """Показує фото по одному, під кожним — кнопки."""
    await clear_draft_messages(context, chat_id, draft)
    await clear_manage_messages(context, chat_id, draft)
    ids = media_ids(draft)
    sent = []
    for n, ((kind, fid), pid) in enumerate(zip(draft["media"], ids), start=1):
        send = context.bot.send_photo if kind == "photo" else context.bot.send_video
        try:
            m = await send(chat_id, fid, caption=f"Фото {n}" + (" — обкладинка" if n == 1 else ""),
                           reply_markup=photo_buttons(pid))
            sent.append(m.message_id)
        except Exception as e:
            logger.warning("photo manager: %s", e)
    m = await context.bot.send_message(
        chat_id,
        f"🖼 Фото: {len(draft['media'])}" + (" (у пост підуть перші 10)" if len(draft["media"]) > 10 else "")
        + "\nПід кожним фото — кнопки. Перше фото буде обкладинкою поста.\nКоли закінчите — «Готово».",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Готово", callback_data="ph:done")]]),
    )
    sent.append(m.message_id)
    draft["manage_ids"] = sent


def schedule_draft(context, chat_id, user_id, delay=0):
    for job in context.job_queue.get_jobs_by_name(f"draft_{user_id}"):
        job.schedule_removal()
    context.job_queue.run_once(show_draft_prompt, delay, chat_id=chat_id, user_id=user_id,
                               name=f"draft_{user_id}")


async def on_photo_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    uid = update.effective_user.id
    if not is_admin(uid):
        await query.answer("Немає доступу", show_alert=True)
        return
    chat_id = query.message.chat_id
    draft = context.bot_data.get("drafts", {}).get(uid)
    if not draft:
        await query.answer("Ця чернетка вже неактуальна", show_alert=True)
        return
    parts = query.data.split(":")
    action = parts[1]
    if action == "manage":
        await query.answer()
        if not draft["media"]:
            await context.bot.send_message(chat_id, "У чернетці ще немає фото.")
            return
        await show_photo_manager(context, chat_id, draft)
        return
    if action == "done":
        await query.answer()
        await clear_manage_messages(context, chat_id, draft)
        schedule_draft(context, chat_id, uid)
        return

    pid = int(parts[2])
    ids = media_ids(draft)
    if pid not in ids:
        await query.answer("Цього фото вже немає", show_alert=True)
        return
    i = ids.index(pid)
    if action == "del":
        draft["media"].pop(i)
        ids.pop(i)
        await query.answer(f"Фото {i + 1} видалено")
        if draft["media"]:
            await show_photo_manager(context, chat_id, draft)  # оновлюємо нумерацію
        else:
            await clear_manage_messages(context, chat_id, draft)
            await context.bot.send_message(chat_id, "Усі фото видалено. Надішліть нові фото — я додам їх до оголошення.")
            draft["photo_mode"] = "add"
    elif action == "top":
        draft["media"].insert(0, draft["media"].pop(i))
        ids.insert(0, ids.pop(i))
        await query.answer("Тепер це фото — перше (обкладинка)")
        await show_photo_manager(context, chat_id, draft)
    elif action == "rep":
        draft["replace_id"] = pid
        draft["photo_mode"] = "replace_one"
        await query.answer()
        await context.bot.send_message(chat_id, f"🔄 Надішліть одне нове фото — воно стане на місце фото {i + 1}.")


async def on_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not is_admin(user.id):
        await msg.reply_text(
            "Вибачте, цей бот лише для адміністраторів групи.\n"
            f"Ваш Telegram ID: {user.id}"
        )
        return

    if await handle_adapt_input(update, context):
        return

    now = time.time()
    draft = get_draft(context, user.id)
    reply_to = msg.reply_to_message.message_id if msg.reply_to_message else None
    is_edit_reply = reply_to and (reply_to == draft.get("prompt_id") or reply_to in draft.get("preview_ids", []))

    # Чернетку вже показали, минуло трохи часу, і прийшло щось нове (не правка) — починаємо нове оголошення
    is_media = bool(msg.photo or msg.video)
    if draft.get("photo_mode") == "replace" and is_media:
        # «Замінити фото»: перше нове фото прибирає старі, далі — додаємо
        draft["media"], draft["seen"], draft["ids"] = [], set(), []
        draft["photo_mode"] = "add"
    if (draft.get("prompt_id") and not is_edit_reply and not draft.get("photo_mode")
            and now - draft["last_ts"] > NEW_DRAFT_AFTER_SECONDS):
        await clear_draft_messages(context, msg.chat_id, draft)
        drop_draft(context, user.id)
        draft = get_draft(context, user.id)
    draft["last_ts"] = now

    if msg.photo:
        add_media(draft, "photo", msg.photo[-1].file_id, msg.photo[-1].file_unique_id)
    elif msg.video:
        add_media(draft, "video", msg.video.file_id, msg.video.file_unique_id)

    text_html = msg.caption_html if (msg.photo or msg.video) else msg.text_html
    text_plain = msg.caption if (msg.photo or msg.video) else msg.text
    if text_plain and text_plain.strip() and is_edit_reply:
        # Олена відповіла на чернетку виправленим текстом — беремо його як є
        draft["final"] = text_plain.strip()
        draft["locked"] = True
    elif text_plain and text_plain.strip() and text_plain.strip() not in draft["plain"]:
        draft["locked"] = False
        draft["final"] = None
        if draft["plain"]:
            draft["html"] += "\n\n" + text_html
            draft["plain"] += "\n\n" + text_plain
        else:
            draft["html"], draft["plain"] = text_html, text_plain

    # Чекаємо, поки долетять усі фото з альбому, і тоді показуємо чернетку
    for job in context.job_queue.get_jobs_by_name(f"draft_{user.id}"):
        job.schedule_removal()
    context.job_queue.run_once(
        show_draft_prompt, DRAFT_WAIT_SECONDS, chat_id=msg.chat_id, user_id=user.id,
        name=f"draft_{user.id}",
    )


async def show_draft_prompt(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    draft = get_draft(context, job.user_id)
    draft["photo_mode"] = None
    draft["replace_id"] = None
    await clear_draft_messages(context, job.chat_id, draft)
    await clear_manage_messages(context, job.chat_id, draft)

    format_note = None
    if draft["plain"] and not draft.get("locked") and not draft.get("final"):
        try:
            await context.bot.send_chat_action(job.chat_id, "typing")
            draft["final"] = await format_to_fit(context, draft["plain"])
        except RuntimeError as e:
            if str(e) == "no_key":
                format_note = ("ℹ️ Переписування під шаблон вимкнене: немає ключа Claude API. "
                               "Як увімкнути — /format")
            else:
                format_note = f"⚠️ Не вдалося переписати текст ({html.escape(str(e)[:150])}) — можна опублікувати оригінал"
            logger.warning("format: %s", e)
        except Exception as e:
            format_note = "⚠️ Не вдалося переписати текст — можна опублікувати оригінал"
            logger.warning("format: %s", e)

    # Попередній перегляд — точно так, як буде в групі (фото + опис одним постом)
    if draft["media"] or draft["plain"]:
        try:
            sent = await publish_draft(context, draft, chat_id=job.chat_id)
            draft["preview_ids"] = [m.message_id for m in sent]
        except Exception as e:
            logger.warning("preview: %s", e)

    n_all = len(draft["media"])
    n_video = sum(1 for t, _ in draft["media"] if t == "video")
    parsed = parse_listing(draft.get("final") or draft["plain"])
    lines = ["📝 <b>Чернетка</b> ☝️ — так пост виглядатиме в групі" + (" (ваш текст)" if draft.get("locked") else "")]
    if format_note:
        lines.append(format_note)
    if n_all:
        bits = f"{n_all - n_video} фото" + (f", {n_video} відео" if n_video else "")
        lines.append("Медіа: " + bits + (" — опублікую перші 10 (ліміт Telegram)" if n_all > 10 else ""))
    else:
        lines.append("Медіа: немає — можна докинути фото")
    if not draft["plain"]:
        lines.append("Текст: ще немає — можна докинути наступним повідомленням")
    elif parsed:
        lines.append("У список піде: <b>" + html.escape(item_label(parsed)) + "</b>")
    else:
        lines.append("⚠️ Не знайшла ціну в тексті — опублікую, але в список не додам")
    final_len = len(with_footer(draft["final"], False)) if draft.get("final") else len(draft["plain"])
    if draft["media"] and final_len > CAPTION_LIMIT:
        lines.append(
            f"⚠️ Текст задовгий для підпису до фото на {final_len - CAPTION_LIMIT} симв. "
            "(ліміт Telegram — 1024). Скоротіть його через «Відповісти», "
            "інакше опис піде окремим повідомленням під фото."
        )
    lines.append("")
    lines.append("Докинути фото чи текст — просто надішліть. Виправити текст — «Відповісти» на фото з описом.")

    buttons = [[
        InlineKeyboardButton("✅ Опублікувати", callback_data="publish"),
        InlineKeyboardButton("❌ Скасувати", callback_data="cancel"),
    ], [
        InlineKeyboardButton("➕ Додати фото", callback_data="photos_add"),
        InlineKeyboardButton("🔄 Замінити всі фото", callback_data="photos_replace"),
    ], [
        InlineKeyboardButton("🖼 Видалити / замінити окреме фото", callback_data="ph:manage"),
    ], [
        InlineKeyboardButton("🎯 Адаптувати під правила іншої групи", callback_data="ad:draft"),
    ]]
    if draft.get("final") and not draft.get("locked"):
        buttons.append([InlineKeyboardButton("📄 Опублікувати оригінал без змін", callback_data="publish_raw")])
    m = await context.bot.send_message(
        job.chat_id, "\n".join(lines), parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    draft["prompt_id"] = m.message_id


async def publish_draft(context, draft: dict, chat_id=None) -> list:
    """Надсилає пост (у групу або, для перегляду, в особистий чат). Повертає надіслані повідомлення."""
    chat_id = chat_id or CHANNEL_ID
    media = draft["media"][:10]  # один пост = один альбом, максимум 10 фото
    if draft.get("final") and not draft.get("use_raw"):
        plain = with_footer(draft["final"], as_html=False)
        text_html = with_footer(draft["final"], as_html=True)
    else:
        text_html, plain = draft["html"], draft["plain"]
    fits_caption = bool(plain) and len(plain) <= CAPTION_LIMIT
    sent = []

    if not media:
        if not plain:
            raise ValueError("Чернетка порожня")
        sent.append(await context.bot.send_message(
            chat_id, text_html, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        ))
        return sent

    def make(kind, file_id, caption=None):
        cls = InputMediaPhoto if kind == "photo" else InputMediaVideo
        if caption:
            return cls(file_id, caption=caption, parse_mode=ParseMode.HTML)
        return cls(file_id)

    if len(media) == 1:
        kind, fid = media[0]
        send = context.bot.send_photo if kind == "photo" else context.bot.send_video
        sent.append(await send(
            chat_id, fid,
            caption=text_html if fits_caption else None,
            parse_mode=ParseMode.HTML if fits_caption else None,
        ))
    else:
        group = [
            make(k, f, text_html if (i == 0 and fits_caption) else None)
            for i, (k, f) in enumerate(media)
        ]
        sent.extend(await context.bot.send_media_group(chat_id, group))

    if plain and not fits_caption:
        sent.append(await context.bot.send_message(
            chat_id, text_html, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        ))
    return sent


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id):
        await query.answer("Немає доступу", show_alert=True)
        return
    drafts = context.bot_data.setdefault("drafts", {})
    draft = drafts.get(user.id)
    chat_id = query.message.chat_id

    if query.data == "cancel":
        if draft:
            await clear_draft_messages(context, chat_id, {"preview_ids": draft.get("preview_ids", [])})
        drop_draft(context, user.id)
        await query.answer("Скасовано")
        await query.edit_message_text("❌ Чернетку скасовано. Можна надсилати нове оголошення.")
        return

    if query.data in ("photos_add", "photos_replace"):
        if not draft:
            await query.answer("Ця чернетка вже неактуальна", show_alert=True)
            return
        draft["photo_mode"] = "add" if query.data == "photos_add" else "replace"
        await query.answer()
        await context.bot.send_message(
            chat_id,
            "📷 Надішліть фото — " + ("додам їх до цього оголошення." if query.data == "photos_add"
                                     else "вони замінять усі попередні фото цього оголошення.")
            + "\nТекст лишиться той самий. Потім я покажу оновлену чернетку.",
        )
        return

    if query.data in ("publish", "publish_raw"):
        if not draft or (not draft["media"] and not draft["plain"]):
            await query.answer("Ця чернетка вже неактуальна", show_alert=True)
            return
        draft["use_raw"] = query.data == "publish_raw"
        await query.answer("Публікую…")
        drop_draft(context, user.id)  # щоб подвійне натискання не опублікувало двічі
        try:
            sent = await publish_draft(context, draft)
        except Exception as e:
            logger.exception("Помилка публікації")
            drafts[user.id] = draft
            await query.edit_message_text(
                f"⚠️ Не вдалося опублікувати: {html.escape(str(e))}\n\n"
                "Перевірте, що бот — адміністратор групи з правом публікувати повідомлення, "
                "і натисніть кнопку ще раз.",
                parse_mode=ParseMode.HTML,
                reply_markup=query.message.reply_markup,
            )
            return

        await clear_draft_messages(context, chat_id, {"preview_ids": draft.get("preview_ids", [])})
        first_id = sent[0].message_id
        lines = [f'✅ Опубліковано: <a href="{post_url(first_id)}">{post_url(first_id)}</a>']
        used = draft["plain"] if draft.get("use_raw") or not draft.get("final") else draft["final"]
        parsed = parse_listing(used)
        if parsed:
            item = await add_item(context, parsed, first_id)
            lines.append("Додано в список: " + html.escape(item_label(item)))
            if not context.bot_data["state"].get("index_id"):
                lines.append("ℹ️ Закріпленого списку в групі ще нема — створіть його командою /index")
        else:
            lines.append("⚠️ Ціну не знайшла, тож у список не додала.")
        remember_last_listing(context, draft)
        await save_state(context)
        lines.append("\nМожна надсилати наступне оголошення.")
        await query.edit_message_text(
            "\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "🎯 Адаптувати під правила іншої групи", callback_data="ad:last")]]),
        )


# ── Адаптація оголошення під правила іншої групи ─────────────────────────────
# Олена натискає «🎯 Адаптувати під правила групи» (у чернетці або після публікації)
# або пише /adapt → вставляє правила групи → бот переписує оголошення під них →
# показує результат → можна опублікувати в Telegram-групу (якщо там є бот)
# або взяти готовий текст для Facebook / WhatsApp / інших груп.

ADAPT_RULES = """Ти допомагаєш рієлторці Олені з Бенідорма публікувати оголошення про нерухомість у різних групах
(Telegram, Facebook, WhatsApp). У кожної групи свої правила. Твоє завдання — адаптувати готове оголошення
під правила конкретної групи.

Як працювати:
- Суворо дотримуйся правил групи: мова, довжина, формат заголовка, обов'язкові хештеги чи слова,
  заборона емодзі / посилань / контактів, формат ціни, кількість фото, обов'язкові поля тощо.
- Зберігай усі факти з оголошення. НІЧОГО не вигадуй: якщо правила вимагають поле, якого в оголошенні немає
  (номер ліцензії, точна адреса, рік будівлі тощо) — не вигадуй його, а напиши про це в notes.
- Мова: якщо правила вимагають певну мову — пиши нею. Інакше залишай мову оголошення.
- Стиль простий і живий, без рекламних слів на кшталт «неймовірний», «розкішний».
- Контакти Олени залишай, якщо правила не забороняють. Якщо заборонені посилання — залиш номер телефону
  без посилань. Якщо заборонені будь-які контакти в пості — прибери їх і напиши в notes, як група радить
  зв'язуватися (наприклад, «пишіть у коментарях»), якщо це сказано в правилах.
- Якщо правила обмежують кількість фото — вкажи це в max_photos.

Відповідай ЛИШЕ JSON-об'єктом без пояснень довкола:
{"text": "готовий текст поста", "max_photos": число або null,
 "notes": ["коротко українською: що змінено під правила і що Олені треба зробити самій"]}"""

TARGET_RE = re.compile(r"(?:https?://)?(?:t\.me/|telegram\.me/|@)([A-Za-z][A-Za-z0-9_]{3,31})|(-100\d{6,})")


async def call_claude(context, system: str, messages: list, max_tokens: int = 1500) -> str:
    key = get_api_key(context)
    if not key:
        raise RuntimeError("no_key")
    async with httpx.AsyncClient(timeout=90) as client:
        r = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": FORMAT_MODEL, "max_tokens": max_tokens,
                  "system": system, "messages": messages},
        )
    if r.status_code != 200:
        raise RuntimeError(f"API {r.status_code}: {r.text[:200]}")
    data = r.json()
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    if not text:
        raise RuntimeError("порожня відповідь")
    return text


def parse_adapt_answer(answer: str) -> dict:
    try:
        start, end = answer.index("{"), answer.rindex("}") + 1
        data = json.loads(answer[start:end])
        text = str(data.get("text") or "").strip()
        if not text:
            raise ValueError
        mp = data.get("max_photos")
        mp = int(mp) if isinstance(mp, (int, float, str)) and str(mp).strip().isdigit() else None
        notes = [str(n) for n in (data.get("notes") or []) if str(n).strip()]
        return {"text": text, "max_photos": mp, "notes": notes}
    except Exception:
        return {"text": answer.strip(), "max_photos": None, "notes": []}


async def adapt_listing(context, listing_text: str, rules: str) -> dict:
    answer = await call_claude(context, ADAPT_RULES, [{
        "role": "user",
        "content": f"ПРАВИЛА ГРУПИ:\n{rules}\n\nОГОЛОШЕННЯ:\n{listing_text}",
    }], max_tokens=2500)
    return parse_adapt_answer(answer)


def draft_as_listing(draft: dict):
    if not draft or (not draft.get("media") and not draft.get("plain")):
        return None
    text = with_footer(draft["final"], as_html=False) if draft.get("final") else draft["plain"]
    return {"media": list(draft["media"]), "text": text}


def remember_last_listing(context, draft: dict):
    listing = draft_as_listing(dict(draft, use_raw=False))
    if draft.get("use_raw") and listing:
        listing["text"] = draft["plain"]
    if listing:
        context.bot_data["state"]["last_listing"] = {
            "media": [list(m) for m in listing["media"][:10]], "text": listing["text"],
        }


async def send_plain_post(context, chat_id, media: list, text: str) -> list:
    """Пост без HTML-розмітки: альбом з підписом або текст. Повертає надіслані повідомлення."""
    media = media[:10]
    fits = bool(text) and len(text) <= CAPTION_LIMIT
    sent = []
    if not media:
        sent.append(await context.bot.send_message(chat_id, text, disable_web_page_preview=True))
        return sent
    if len(media) == 1:
        kind, fid = media[0][0], media[0][1]
        send = context.bot.send_photo if kind == "photo" else context.bot.send_video
        sent.append(await send(chat_id, fid, caption=text if fits else None))
    else:
        group = []
        for i, m in enumerate(media):
            cls = InputMediaPhoto if m[0] == "photo" else InputMediaVideo
            group.append(cls(m[1], caption=text) if (i == 0 and fits) else cls(m[1]))
        sent.extend(await context.bot.send_media_group(chat_id, group))
    if text and not fits:
        sent.append(await context.bot.send_message(chat_id, text, disable_web_page_preview=True))
    return sent


def adapt_store(context, user_id) -> dict:
    return context.bot_data.setdefault("adapt", {}).setdefault(user_id, {})


async def clear_adapt_messages(context, chat_id, st: dict):
    for mid in list(st.get("preview_ids") or []) + ([st["prompt_id"]] if st.get("prompt_id") else []):
        try:
            await context.bot.delete_message(chat_id, mid)
        except Exception:
            pass
    st["preview_ids"], st["prompt_id"] = [], None


async def start_adapt(context, chat_id, user_id, listing):
    if not listing:
        await context.bot.send_message(
            chat_id, "Спершу надішліть мені оголошення (фото й текст) — або опублікуйте його, "
                     "і тоді я зможу адаптувати його під іншу групу.")
        return
    if not get_api_key(context):
        await context.bot.send_message(chat_id, "Для адаптації потрібен ключ Claude API — див. /format")
        return
    st = adapt_store(context, user_id)
    st.clear()
    st.update({"source": listing, "awaiting": "rules"})
    n = len(listing["media"])
    await context.bot.send_message(
        chat_id,
        "🎯 <b>Адаптація під правила групи</b>\n"
        f"Оголошення: {n} фото, текст {len(listing['text'])} симв.\n\n"
        "Вставте сюди <b>правила групи</b> одним повідомленням — я перепишу оголошення під них.\n"
        "Скасувати: /cancel",
        parse_mode=ParseMode.HTML,
    )


async def show_adapted(context, chat_id, user_id):
    st = adapt_store(context, user_id)
    await clear_adapt_messages(context, chat_id, st)
    res = st["result"]
    media = st["source"]["media"]
    if res.get("max_photos"):
        media = media[:max(1, res["max_photos"])]
    st["media"] = media
    try:
        sent = await send_plain_post(context, chat_id, media, res["text"])
        st["preview_ids"] = [m.message_id for m in sent]
    except Exception as e:
        logger.warning("adapt preview: %s", e)

    lines = ["🎯 <b>Адаптовано під правила групи</b> ☝️" + (" (ваш текст)" if st.get("edited") else "")]
    if res.get("notes"):
        lines.append("")
        lines += ["• " + html.escape(n) for n in res["notes"][:8]]
    if media and len(res["text"]) > CAPTION_LIMIT:
        lines.append(f"\nℹ️ Текст довший за 1024 симв., тож у Telegram піде окремим повідомленням під фото.")
    lines.append("")
    lines.append("Виправити текст — «Відповісти» на нього і надіслати свою версію.")
    lines.append("Для Facebook / WhatsApp — натисніть «📋 Тільки текст» і скопіюйте.")

    targets = context.bot_data["state"].get("adapt_targets", [])
    rows = [[InlineKeyboardButton("📤 Опублікувати в Telegram-групу", callback_data="ad:pub")]]
    for i, t in enumerate(targets[:4]):
        rows.append([InlineKeyboardButton(f"📤 В {t['title']}"[:60], callback_data=f"ad:tg:{i}")])
    rows.append([
        InlineKeyboardButton("📋 Тільки текст", callback_data="ad:text"),
        InlineKeyboardButton("🔁 Інші правила", callback_data="ad:again"),
    ])
    rows.append([InlineKeyboardButton("✖️ Закрити", callback_data="ad:close")])
    m = await context.bot.send_message(chat_id, "\n".join(lines), parse_mode=ParseMode.HTML,
                                       reply_markup=InlineKeyboardMarkup(rows))
    st["prompt_id"] = m.message_id


async def publish_adapted(context, chat_id, user_id, target):
    """target — @username або числовий id групи."""
    st = adapt_store(context, user_id)
    if not st.get("result"):
        await context.bot.send_message(chat_id, "Ця адаптація вже неактуальна — почніть заново /adapt")
        return
    try:
        chat = await context.bot.get_chat(target)
        sent = await send_plain_post(context, chat.id, st.get("media", []), st["result"]["text"])
    except Exception as e:
        await context.bot.send_message(
            chat_id,
            f"⚠️ Не вдалося опублікувати в {target}: {str(e)[:150]}\n\n"
            "Щоб бот міг публікувати в чужій групі, його треба туди додати (попросіть адміна групи, "
            "якщо це не ваша група) і дозволити писати повідомлення. "
            "Або натисніть «📋 Тільки текст» і опублікуйте вручну.",
        )
        return
    title = chat.title or str(target)
    targets = context.bot_data["state"].setdefault("adapt_targets", [])
    targets[:] = [t for t in targets if t["id"] != chat.id]
    targets.insert(0, {"id": chat.id, "title": title, "username": chat.username})
    del targets[5:]
    await save_state(context)
    link = f"https://t.me/{chat.username}/{sent[0].message_id}" if chat.username else ""
    await clear_adapt_messages(context, chat_id, st)
    st.clear()
    await context.bot.send_message(
        chat_id, f"✅ Опубліковано в «{title}»" + (f": {link}" if link else ""),
        disable_web_page_preview=True,
    )


async def handle_adapt_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Повертає True, якщо повідомлення стосувалося адаптації і вже оброблене."""
    msg = update.effective_message
    uid = update.effective_user.id
    st = context.bot_data.get("adapt", {}).get(uid)
    if not st:
        return False
    text = (msg.text or "").strip()
    reply_to = msg.reply_to_message.message_id if msg.reply_to_message else None

    # Ручна правка адаптованого тексту
    if text and reply_to and st.get("result") and (reply_to in (st.get("preview_ids") or []) or reply_to == st.get("prompt_id")):
        st["result"]["text"] = text
        st["edited"] = True
        await show_adapted(context, msg.chat_id, uid)
        return True

    if st.get("awaiting") == "rules" and text:
        st["awaiting"] = None
        st["rules"] = text
        await context.bot.send_chat_action(msg.chat_id, "typing")
        try:
            st["result"] = await adapt_listing(context, st["source"]["text"], text)
        except Exception as e:
            st["awaiting"] = "rules"
            await msg.reply_text(f"⚠️ Не вдалося адаптувати: {str(e)[:200]}\nСпробуйте надіслати правила ще раз.")
            return True
        st["edited"] = False
        await show_adapted(context, msg.chat_id, uid)
        return True

    if st.get("awaiting") == "target" and text:
        m = TARGET_RE.search(text)
        if not m:
            await msg.reply_text("Не бачу посилання на групу. Надішліть, наприклад, @назва_групи або https://t.me/назва_групи")
            return True
        st["awaiting"] = None
        target = "@" + m.group(1) if m.group(1) else int(m.group(2))
        await publish_adapted(context, msg.chat_id, uid, target)
        return True
    return False


async def on_adapt_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    uid = update.effective_user.id
    if not is_admin(uid):
        await query.answer("Немає доступу", show_alert=True)
        return
    chat_id = query.message.chat_id
    data = query.data
    if data == "ad:draft":
        await query.answer()
        await start_adapt(context, chat_id, uid, draft_as_listing(context.bot_data.get("drafts", {}).get(uid)))
        return
    if data == "ad:last":
        await query.answer()
        await start_adapt(context, chat_id, uid, context.bot_data["state"].get("last_listing"))
        return

    st = context.bot_data.get("adapt", {}).get(uid)
    if not st or not st.get("result"):
        await query.answer("Ця адаптація вже неактуальна", show_alert=True)
        return
    if data == "ad:text":
        await query.answer()
        await context.bot.send_message(chat_id, st["result"]["text"], disable_web_page_preview=True)
    elif data == "ad:again":
        await query.answer()
        await clear_adapt_messages(context, chat_id, st)
        st.update({"awaiting": "rules", "result": None, "edited": False})
        await context.bot.send_message(chat_id, "Надішліть правила іншої групи — адаптую те саме оголошення під них.")
    elif data == "ad:pub":
        await query.answer()
        st["awaiting"] = "target"
        await context.bot.send_message(
            chat_id, "Надішліть посилання на Telegram-групу: @назва_групи або https://t.me/назва_групи\n"
                     "(бот має бути учасником цієї групи з правом писати)")
    elif data.startswith("ad:tg:"):
        targets = context.bot_data["state"].get("adapt_targets", [])
        i = int(data.rsplit(":", 1)[1])
        if i >= len(targets):
            await query.answer("Групу не знайдено", show_alert=True)
            return
        await query.answer("Публікую…")
        await publish_adapted(context, chat_id, uid, targets[i]["id"])
    elif data == "ad:close":
        await query.answer()
        await clear_adapt_messages(context, chat_id, st)
        context.bot_data.get("adapt", {}).pop(uid, None)


# ── Щотижнева перевірка списку ───────────────────────────────────────────────

REVIEW_EVERY_SECONDS = 7 * 24 * 3600
REVIEW_PAGE = 40  # кнопок в одному повідомленні


def review_keyboard(items: list) -> InlineKeyboardMarkup:
    rows = []
    for i in sorted(items, key=lambda x: (x.get("kind", "rent"), x["price"]))[:REVIEW_PAGE]:
        num = i["url"].rsplit("/", 1)[-1]
        label = item_label(i)
        rows.append([InlineKeyboardButton("❌ " + label[:60], callback_data=f"rm:{num}")])
    rows.append([InlineKeyboardButton("✅ Готово, все актуально", callback_data="review_done")])
    return InlineKeyboardMarkup(rows)


async def send_review(context, chat_id):
    state = context.bot_data["state"]
    state["last_review_ts"] = time.time()
    await save_state(context)
    items = state["items"]
    if not items:
        await context.bot.send_message(chat_id, "🗓 Щотижнева перевірка: список порожній.")
        return
    await context.bot.send_message(
        chat_id,
        f"🗓 <b>Щотижнева перевірка списку</b> ({len(items)} об'єктів)\n\n"
        "Натисніть на об'єкт, який уже зданий чи проданий, — я приберу його зі списку в групі. "
        "Коли все перевірите — «Готово».",
        parse_mode=ParseMode.HTML,
        reply_markup=review_keyboard(items),
    )


async def maybe_weekly_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Бот на безкоштовному Render «спить», тож перевіряємо при будь-якій активності."""
    state = context.bot_data.get("state")
    chat_id = storage_chat_id()
    if not state or not chat_id or context.bot_data.get("review_lock"):
        return
    last = state.get("last_review_ts")
    if last is None:
        state["last_review_ts"] = time.time()  # перший запуск — відлік з сьогодні
        return
    if time.time() - last < REVIEW_EVERY_SECONDS:
        return
    context.bot_data["review_lock"] = True
    try:
        await send_review(context, chat_id)
    except Exception as e:
        logger.warning("review: %s", e)
    finally:
        context.bot_data["review_lock"] = False


async def on_review_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("Немає доступу", show_alert=True)
        return
    state = context.bot_data["state"]
    if query.data == "review_done":
        await query.answer("Дякую!")
        await query.edit_message_text(
            f"✅ Перевірку завершено. У списку {len(state['items'])} об'єктів. Наступна — через тиждень."
        )
        return
    num = query.data.split(":", 1)[1]
    url = post_url(int(num))
    removed = [i for i in state["items"] if i["url"] == url]
    state["items"] = [i for i in state["items"] if i["url"] != url]
    if removed:
        await save_state(context)
        await refresh_index(context)
        await query.answer("Прибрала: " + item_label(removed[0])[:150])
    else:
        await query.answer("Вже прибрано")
    await query.edit_message_reply_markup(review_keyboard(state["items"]))


# ── Пости, опубліковані в групі вручну ───────────────────────────────────────

async def on_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Якщо адмін постить оголошення в групу сам — теж додаємо його в список."""
    msg = update.effective_message
    sender_ok = (
        (msg.from_user and is_admin(msg.from_user.id))
        or (msg.sender_chat and msg.sender_chat.id == msg.chat_id)  # анонімний адмін
    )
    if not sender_ok:
        return
    text = msg.caption or msg.text or ""
    if len(text) < 80:  # короткі репліки на кшталт "ціна знижена" пропускаємо
        return
    parsed = parse_listing(text)
    if not parsed:
        return
    await add_item(context, parsed, msg.message_id)
    logger.info("Додано з групи: %s", item_label(parsed))


# ── Команди ───────────────────────────────────────────────────────────────────

HELP = (
    "Привіт! Я публікую оголошення в групу {chan}.\n\n"
    "Як користуватись:\n"
    "1. Надішліть мені фото (можна альбомом) і текст оголошення — разом або окремо, "
    "можна переслати з іншого чату.\n"
    "2. Я покажу чернетку і спитаю «Опублікувати?».\n"
    "3. Натисніть ✅ — і оголошення з'явиться в групі.\n\n"
    "Команди:\n"
    "/list — список об'єктів\n"
    "/remove 2842 — прибрати об'єкт зі списку (номер поста або посилання)\n"
    "/adapt — адаптувати останнє оголошення під правила іншої групи\n"
    "/review — перевірити список: що вже здано/продано (бот і сам нагадує раз на тиждень)\n"
    "/index — створити закріплений список у групі\n"
    "/format — переписування під ваш шаблон (будь-яка мова → українська)\n"
    "/cancel — скасувати чернетку"
)


def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user or not is_admin(user.id):
            if update.effective_chat.type == "private":
                await update.effective_message.reply_text(
                    "Цей бот лише для адміністраторів.\n"
                    f"Ваш Telegram ID: {user.id if user else '?'}\n"
                    "Додайте його в налаштування бота (ADMIN_IDS), щоб отримати доступ."
                )
            return
        return await func(update, context)
    return wrapper


@admin_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(HELP.format(chan=CHANNEL_ID))


FORMAT_HELP = (
    "✍️ <b>Переписування під ваш шаблон</b>\n\n"
    "Я перекладаю оголошення з будь-якої мови українською і оформлюю за вашим зразком.\n"
    "Стан: {status}\n\n"
    "<b>Як увімкнути</b> (один раз):\n"
    "1. Зайдіть на console.anthropic.com, зареєструйтесь і поповніть баланс (вистачить $5 — "
    "одне оголошення коштує приблизно 1–2 центи).\n"
    "2. Розділ API Keys → Create Key → скопіюйте ключ (починається з sk-ant-).\n"
    "3. Надішліть мені: <code>/setkey ваш_ключ</code>. Я одразу видалю це повідомлення з чату.\n\n"
    "<b>Шаблон</b>\n"
    "/template — показати поточний зразок\n"
    "/settemplate — надішліть цю команду у відповідь (Reply) на повідомлення з новим зразком, "
    "або <code>/settemplate</code> і текст зразка в тому ж повідомленні\n"
    "/resettemplate — повернути стандартний зразок"
)


@admin_only
async def cmd_format(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status = "✅ увімкнено" if get_api_key(context) else "❌ вимкнено (немає ключа)"
    await update.effective_message.reply_text(
        FORMAT_HELP.format(status=status), parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


@admin_only
async def cmd_setkey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    key = (context.args[0].strip() if context.args else "")
    try:
        await msg.delete()
    except Exception:
        pass
    if not key.startswith("sk-"):
        await context.bot.send_message(msg.chat_id, "Не схоже на ключ. Він має починатися з sk-ant-… Спробуйте ще раз: /setkey ключ")
        return
    context.bot_data["state"]["anthropic_key"] = key
    try:
        await format_listing(context, "Оренда квартира 1 спальня Benidorm 900 eur")
    except Exception as e:
        context.bot_data["state"].pop("anthropic_key", None)
        await context.bot.send_message(msg.chat_id, f"⚠️ Ключ не спрацював: {str(e)[:200]}\nПеревірте ключ і баланс на console.anthropic.com")
        return
    await save_state(context)
    await context.bot.send_message(msg.chat_id, "✅ Ключ збережено і перевірено. Тепер я переписуватиму оголошення під ваш шаблон.")


@admin_only
async def cmd_template(update: Update, context: ContextTypes.DEFAULT_TYPE):
    custom = bool(context.bot_data["state"].get("template"))
    await update.effective_message.reply_text(
        ("Ваш зразок:" if custom else "Стандартний зразок (з вашого оголошення №2842):") + "\n\n" + get_template(context),
        disable_web_page_preview=True,
    )


@admin_only
async def cmd_settemplate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    text = ""
    if msg.reply_to_message:
        text = msg.reply_to_message.text or msg.reply_to_message.caption or ""
    else:
        text = (msg.text or "").split(None, 1)[1] if len((msg.text or "").split(None, 1)) > 1 else ""
    if len(text.strip()) < 50:
        await msg.reply_text("Надішліть /settemplate у відповідь (Reply) на повідомлення зі зразком оголошення.")
        return
    context.bot_data["state"]["template"] = text.strip()
    await save_state(context)
    await msg.reply_text("✅ Новий зразок збережено. Наступні оголошення оформлюватиму так.")


@admin_only
async def cmd_resettemplate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.bot_data["state"].pop("template", None)
    await save_state(context)
    await update.effective_message.reply_text("✅ Повернула стандартний зразок.")


@admin_only
async def cmd_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_review(context, update.effective_chat.id)


@admin_only
async def cmd_adapt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    listing = draft_as_listing(context.bot_data.get("drafts", {}).get(uid)) \
        or context.bot_data["state"].get("last_listing")
    await start_adapt(context, update.effective_chat.id, uid, listing)


@admin_only
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.bot_data.get("adapt", {}).pop(update.effective_user.id, None)
    drop_draft(context, update.effective_user.id)
    await update.effective_message.reply_text("Чернетку скасовано.")


@admin_only
async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    items = context.bot_data["state"]["items"]
    if not items:
        await update.effective_message.reply_text("Список порожній.")
        return
    await update.effective_message.reply_text(
        build_index_text(items), parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


@admin_only
async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text("Напишіть номер поста, напр.: /remove 2842")
        return
    nums = re.findall(r"(\d+)\s*$", context.args[0])
    if not nums:
        await update.effective_message.reply_text("Не бачу номера поста. Приклад: /remove 2842")
        return
    url = post_url(int(nums[0]))
    state = context.bot_data["state"]
    before = len(state["items"])
    state["items"] = [i for i in state["items"] if i["url"] != url]
    if len(state["items"]) == before:
        await update.effective_message.reply_text(f"❌ Об'єкта №{nums[0]} у списку нема.")
        return
    await save_state(context)
    await refresh_index(context)
    await update.effective_message.reply_text(
        f"✅ Прибрала №{nums[0]}. У списку тепер {len(state['items'])}."
    )


@admin_only
async def cmd_index(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.bot_data["state"]
    try:
        msg = await context.bot.send_message(
            CHANNEL_ID, build_index_text(state["items"]),
            parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )
    except Exception as e:
        await update.effective_message.reply_text(f"⚠️ Не вдалося надіслати в групу: {e}")
        return
    pinned = True
    try:
        await context.bot.pin_chat_message(CHANNEL_ID, msg.message_id, disable_notification=True)
    except Exception as e:
        pinned = False
        logger.warning("Не вдалося закріпити: %s", e)
    old = state.get("index_id")
    state["index_id"] = msg.message_id
    await save_state(context)
    if old:
        try:
            await context.bot.unpin_chat_message(CHANNEL_ID, old)
            await context.bot.delete_message(CHANNEL_ID, old)
        except Exception:
            pass
    note = "і закріпила" if pinned else "але закріпити не вийшло — дайте боту право закріплювати повідомлення"
    await update.effective_message.reply_text(
        f"✅ Список надіслала в групу {note}: {post_url(msg.message_id)}\n"
        "Далі я оновлюватиму його сама після кожного нового оголошення."
    )


# ── Запуск ────────────────────────────────────────────────────────────────────

async def post_init(app: Application):
    app.bot_data["state"] = await load_state(app)
    if not ADMIN_IDS:
        logger.warning("ADMIN_IDS не задано — бот відповідатиме всім лише їхнім Telegram ID")


def build_app() -> Application:
    builder = Application.builder().token(BOT_TOKEN).post_init(post_init)
    if EXTERNAL_URL:
        builder = builder.updater(None)
    app = builder.build()

    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler(["start", "help"], cmd_start, filters=private))
    app.add_handler(CommandHandler("cancel", cmd_cancel, filters=private))
    app.add_handler(CommandHandler("list", cmd_list, filters=private))
    app.add_handler(CommandHandler("remove", cmd_remove, filters=private))
    app.add_handler(CommandHandler("index", cmd_index, filters=private))
    app.add_handler(CommandHandler("format", cmd_format, filters=private))
    app.add_handler(CommandHandler("setkey", cmd_setkey, filters=private))
    app.add_handler(CommandHandler("template", cmd_template, filters=private))
    app.add_handler(CommandHandler("settemplate", cmd_settemplate, filters=private))
    app.add_handler(CommandHandler("resettemplate", cmd_resettemplate, filters=private))
    app.add_handler(TypeHandler(Update, maybe_weekly_review), group=-1)
    app.add_handler(CommandHandler("review", cmd_review, filters=private))
    app.add_handler(CommandHandler("adapt", cmd_adapt, filters=private))
    app.add_handler(CallbackQueryHandler(on_adapt_button, pattern=r"^ad:"))
    app.add_handler(CallbackQueryHandler(on_photo_button, pattern=r"^ph:"))
    app.add_handler(CallbackQueryHandler(on_review_button, pattern=r"^(rm:\d+|review_done)$"))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(
        private & (filters.PHOTO | filters.VIDEO | (filters.TEXT & ~filters.COMMAND)),
        on_private_message,
    ))
    app.add_handler(MessageHandler(
        filters.ChatType.GROUPS & ~filters.COMMAND & (filters.TEXT | filters.CAPTION),
        on_group_message,
    ))
    return app


async def run_webhook(app: Application):
    """Власний маленький веб-сервер: / — для перевірки Render, /tg — для Telegram."""
    secret = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]

    async def health(_request):
        return web.Response(text="OK")

    async def telegram(request: web.Request):
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
            return web.Response(status=403)
        data = await request.json()
        await app.update_queue.put(Update.de_json(data, app.bot))
        return web.Response(text="ok")

    webapp = web.Application()
    webapp.router.add_get("/", health)
    webapp.router.add_get("/health", health)
    webapp.router.add_post("/tg", telegram)

    async with app:
        await post_init(app)  # у власному webhook-режимі PTB сам post_init не викликає
        await app.start()
        await app.bot.set_webhook(
            url=f"{EXTERNAL_URL}/tg",
            secret_token=secret,
            allowed_updates=Update.ALL_TYPES,
        )
        runner = web.AppRunner(webapp)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", PORT).start()
        logger.info("Бот працює через webhook: %s/tg (порт %d)", EXTERNAL_URL, PORT)
        try:

            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
            await app.stop()


def main():
    app = build_app()
    if EXTERNAL_URL:

        asyncio.run(run_webhook(app))
    else:
        logger.info("RENDER_EXTERNAL_URL не задано — запускаю polling")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
