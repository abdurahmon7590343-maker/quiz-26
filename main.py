import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import random
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp
import docx
import fitz  # PyMuPDF
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder
from google import genai
from google.genai import types as gtypes

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("quiz-bot")

# ----------------------------------------------------------------------------
# Sozlamalar
# ----------------------------------------------------------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "7860"))
KEEPALIVE = os.environ.get("KEEPALIVE", "1") != "0"

if not BOT_TOKEN or not GEMINI_API_KEY:
    raise SystemExit("XATO: BOT_TOKEN va GEMINI_API_KEY muhit o'zgaruvchilari kiritilmagan!")

# Birinchisi ishlamasa (limit yoki model o'chirilgan bo'lsa) keyingisi sinab ko'riladi
_models = [os.environ.get("GEMINI_MODEL", "").strip(), "gemini-3.6-flash",
           "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
MODEL_CHAIN = list(dict.fromkeys(m for m in _models if m))

BASE_DIR = Path(__file__).resolve().parent
ALLOWED_EXT = {"pdf", "docx", "txt"}
MAX_FILE_BYTES = 15 * 1024 * 1024
TEST_SIZE = 20  # bitta testdagi savollar soni
MAX_TEXT_CHARS = 400000
CHUNK_SIZE = 12000
CHUNK_OVERLAP = 800
QUIZ_CACHE_SIZE = 100

ai_client = genai.Client(api_key=GEMINI_API_KEY)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
AI_SEM = asyncio.Semaphore(2)

USER_SESSIONS: dict = {}
BOT_USERNAME = ""
LETTERS = ["A", "B", "C", "D", "E", "F"]


def esc(s) -> str:
    return html.escape(str(s), quote=False)


# ----------------------------------------------------------------------------
# Ma'lumotlar bazasi: DATABASE_URL bo'lsa Postgres, bo'lmasa SQLite
# ----------------------------------------------------------------------------
SCHEMA = [
    "CREATE TABLE IF NOT EXISTS quizzes (id TEXT PRIMARY KEY, title TEXT, data TEXT, created_at BIGINT)",
]


def _clean_dsn(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _to_pg(sql: str) -> str:
    n = 0

    def repl(_):
        nonlocal n
        n += 1
        return f"${n}"

    return re.sub(r"\?", repl, sql)


class Database:
    def __init__(self):
        self.url = os.environ.get("DATABASE_URL", "").strip()
        self.pool = None
        self.conn = None
        self.lock = threading.Lock()

    async def init(self):
        if self.url:
            import asyncpg
            self.pool = await asyncpg.create_pool(
                _clean_dsn(self.url), min_size=1, max_size=5, statement_cache_size=0
            )
            log.info("Postgres bazasiga ulandi")
        else:
            path = os.environ.get("DB_PATH", str(BASE_DIR / "quiz.db"))
            self.conn = sqlite3.connect(path, check_same_thread=False)
            log.warning("DATABASE_URL yo'q: SQLite ishlatilmoqda. Render bepul tarifida restartda "
                        "reyting o'chib ketadi! Doimiy saqlash uchun DATABASE_URL kiriting.")
        for stmt in SCHEMA:
            await self.execute(stmt)

    def _run_sqlite(self, sql, params, fetch):
        with self.lock:
            cur = self.conn.execute(sql, params)
            rows = cur.fetchall() if fetch else None
            self.conn.commit()
            return rows

    async def execute(self, sql: str, params=()):
        if self.pool:
            await self.pool.execute(_to_pg(sql), *params)
        else:
            await asyncio.to_thread(self._run_sqlite, sql, tuple(params), False)

    async def fetch(self, sql: str, params=()) -> list:
        if self.pool:
            rows = await self.pool.fetch(_to_pg(sql), *params)
            return [tuple(r) for r in rows]
        return await asyncio.to_thread(self._run_sqlite, sql, tuple(params), True)


db = Database()
QUIZ_CACHE: "OrderedDict[str, dict]" = OrderedDict()


async def save_quiz(title: str, questions: list) -> str:
    quiz_id = uuid.uuid4().hex[:10]
    await db.execute(
        "INSERT INTO quizzes (id, title, data, created_at) VALUES (?, ?, ?, ?)",
        (quiz_id, title, json.dumps(questions, ensure_ascii=False), int(time.time())),
    )
    QUIZ_CACHE[quiz_id] = {"title": title, "questions": questions}
    while len(QUIZ_CACHE) > QUIZ_CACHE_SIZE:
        QUIZ_CACHE.popitem(last=False)
    return quiz_id


async def get_quiz(quiz_id: str):
    if quiz_id in QUIZ_CACHE:
        QUIZ_CACHE.move_to_end(quiz_id)
        return QUIZ_CACHE[quiz_id]
    rows = await db.fetch("SELECT title, data FROM quizzes WHERE id = ?", (quiz_id,))
    if not rows:
        return None
    quiz = {"title": rows[0][0], "questions": json.loads(rows[0][1])}
    QUIZ_CACHE[quiz_id] = quiz
    while len(QUIZ_CACHE) > QUIZ_CACHE_SIZE:
        QUIZ_CACHE.popitem(last=False)
    return quiz


# ----------------------------------------------------------------------------
# Testlarni almashtirish: har bir foydalanuvchi uchun fayldagi savollar "navbati".
# Yangi test so'ralganda hali berilmagan savollar olinadi; hammasi tugasa, qaytadan aralashtiriladi.
# ----------------------------------------------------------------------------
DECKS: "OrderedDict[tuple, list]" = OrderedDict()
MAX_DECKS = 3000


def next_batch(user_id: int, quiz_id: str, total: int) -> list:
    key = (user_id, quiz_id)
    size = min(TEST_SIZE, total)
    deck = [i for i in DECKS.get(key, []) if i < total]
    if len(deck) < size:
        have = set(deck)
        rest = [i for i in range(total) if i not in have]
        random.shuffle(rest)
        deck += rest
    batch, deck = deck[:size], deck[size:]
    random.shuffle(batch)
    DECKS[key] = deck
    DECKS.move_to_end(key)
    while len(DECKS) > MAX_DECKS:
        DECKS.popitem(last=False)
    return batch


# ----------------------------------------------------------------------------
# Fayldan matn olish
# ----------------------------------------------------------------------------
def extract_text(file_path: str) -> str:
    ext = file_path.rsplit(".", 1)[-1].lower()
    parts = []
    if ext == "pdf":
        with fitz.open(file_path) as pdf:
            for page in pdf:
                parts.append(page.get_text())
    elif ext == "docx":
        d = docx.Document(file_path)
        parts.extend(p.text for p in d.paragraphs)
        for table in d.tables:  # testlar ko'pincha jadvalda bo'ladi
            for row in table.rows:
                parts.append(" | ".join(c.text.strip() for c in row.cells))
    elif ext == "txt":
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            parts.append(f.read())
    return "\n".join(parts)


# ----------------------------------------------------------------------------
# Gemini orqali test tuzish (matn bo'laklarga bo'linadi — hamma savol olinadi)
# ----------------------------------------------------------------------------
EXTRACT_PROMPT = """Quyida test savollari bor matn boʻlagi berilgan. Shu boʻlakdagi BARCHA test savollarini birortasini ham tashlab ketmasdan ajratib ol.
Qoidalar:
- Savol va variantlar matnini oʻzgartirma, qisqartirma, oʻzingdan savol toʻqima.
- Toʻgʻri javob belgilangan boʻlsa (✓, *, qalin, tagiga chizilgan, "javob: B" kabi), shuni ishlat. Belgilanmagan boʻlsa, mantiqan toʻgʻri javobni oʻzing aniqla.
- Variantlar sonini matndagidek qoldir (odatda 4 ta). Variantlardagi "A)", "B)" kabi harflarni olib tashla.
- Boʻlakning boshida yoki oxirida kesilib qolgan, variantlari toʻliq boʻlmagan savolni QOʻSHMA.
- Agar boʻlakda test savollari boʻlmasa, boʻsh roʻyxat [] qaytar.
- "correct" — toʻgʻri variantning 0 dan boshlanadigan tartib raqami.
- Oʻzbek lotin alifbosida oʻ va gʻ harflarini toʻgʻri yoz.

Javobni FAQAT JSON formatida qaytar (hech qanday qoʻshimcha soʻz va markdown belgilarisiz):
[
  {"question": "Savol matni?", "options": ["variant 1", "variant 2", "variant 3", "variant 4"], "correct": 0, "explanation": "Qisqa izoh (1 jumla)"}
]

Matn boʻlagi:
"""

GENERATE_PROMPT = """Quyidagi matnda tayyor test savollari yoʻq. Shu matn asosida 20 ta sifatli test tuz (har birida 4 tadan variant, bittasi toʻgʻri).
Oʻzbek lotin alifbosida oʻ va gʻ harflarini toʻgʻri yoz. "correct" — toʻgʻri variantning 0 dan boshlanadigan tartib raqami.

Javobni FAQAT JSON formatida qaytar (hech qanday qoʻshimcha soʻz va markdown belgilarisiz):
[
  {"question": "Savol matni?", "options": ["variant 1", "variant 2", "variant 3", "variant 4"], "correct": 0, "explanation": "Qisqa izoh"}
]

Matn:
"""


def _extract_json(text: str):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def clean_questions(raw) -> list:
    """AI qaytargan ma'lumotni tekshiradi: noto'g'ri savollarni tashlab yuboradi."""
    if isinstance(raw, dict):
        raw = next((v for v in raw.values() if isinstance(v, list)), [])
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        q = str(item.get("question", "")).strip()
        opts = item.get("options")
        if not q or not isinstance(opts, list):
            continue
        opts = [str(o).strip()[:300] for o in opts][: len(LETTERS)]
        if len(opts) < 2 or any(not o for o in opts):
            continue
        c = item.get("correct")
        if isinstance(c, str):
            c = c.strip()
            if c.isdigit():
                c = int(c)
            elif len(c) == 1 and c.upper() in LETTERS:
                c = ord(c.upper()) - 65
        if isinstance(c, bool) or not isinstance(c, int) or not 0 <= c < len(opts):
            continue
        out.append({
            "question": q[:1000],
            "options": opts,
            "correct": c,
            "explanation": str(item.get("explanation", "")).strip()[:400],
        })
    return out


def split_chunks(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list:
    """Matnni qator chegarasida bo'laklarga bo'ladi; bo'laklar orasida ozgina ustma-ust tushish bor."""
    lines = []
    for ln in text.splitlines():
        while len(ln) > size:
            lines.append(ln[:size])
            ln = ln[size:]
        lines.append(ln)

    chunks, cur, cur_len, fresh = [], [], 0, 0
    for ln in lines:
        cur.append(ln)
        cur_len += len(ln) + 1
        fresh += len(ln) + 1
        if cur_len >= size:
            chunks.append("\n".join(cur))
            keep, total = [], 0
            for prev in reversed(cur):
                total += len(prev) + 1
                if total > overlap:
                    break
                keep.insert(0, prev)
            cur, cur_len, fresh = keep, sum(len(x) + 1 for x in keep), 0
    if cur and fresh > 0:
        chunks.append("\n".join(cur))
    return chunks


def _norm(s: str) -> str:
    return re.sub(r"\W+", "", s.lower())


def dedupe_questions(questions: list) -> list:
    best, order = {}, []
    for q in questions:
        key = _norm(q["question"])[:150] + "|" + _norm(q["options"][0])[:60]
        if key not in best:
            best[key] = q
            order.append(key)
        elif len(q["options"]) > len(best[key]["options"]):
            best[key] = q
    return [best[k] for k in order]


def _is_quota_error(msg: str) -> bool:
    return "429" in msg or "RESOURCE_EXHAUSTED" in msg


async def call_ai(prompt: str) -> list:
    """Bitta so'rov. Modellar ketma-ketligi va limit bo'lsa kutib qayta urinish bilan."""
    last_err = None
    for _round in range(3):
        quota_hit = False
        for model in MODEL_CHAIN:
            for attempt in range(2):
                try:
                    resp = await ai_client.aio.models.generate_content(
                        model=model,
                        contents=prompt,
                        config=gtypes.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=0.2,
                            max_output_tokens=32000,
                        ),
                    )
                    return clean_questions(_extract_json(resp.text or ""))
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    msg = str(e)
                    log.warning("Gemini xatosi (%s, urinish %d): %s", model, attempt + 1, msg[:200])
                    if _is_quota_error(msg):
                        quota_hit = True
                        break
                    if "404" in msg or "NOT_FOUND" in msg:
                        break
                    await asyncio.sleep(1.5)
        if not quota_hit:
            break
        await asyncio.sleep(20)
    raise last_err or RuntimeError("AI javob bermadi")


async def parse_quiz_with_ai(raw_text: str):
    """(savollar, o'qilmay qolgan bo'laklar soni) qaytaradi."""
    raw_text = raw_text[:MAX_TEXT_CHARS]
    chunks = split_chunks(raw_text)
    sem = asyncio.Semaphore(3)

    async def run(chunk):
        async with sem:
            return await call_ai(EXTRACT_PROMPT + chunk)

    results = await asyncio.gather(*(run(c) for c in chunks), return_exceptions=True)
    questions, failed, last_err = [], 0, None
    for r in results:
        if isinstance(r, Exception):
            failed += 1
            last_err = r
        else:
            questions.extend(r)
    questions = dedupe_questions(questions)

    if len(questions) < 3 and failed == 0:
        # Faylda tayyor testlar yo'q — matn asosida o'zi tuzadi
        questions = dedupe_questions(await call_ai(GENERATE_PROMPT + raw_text[:60000]))
    if not questions:
        raise last_err or ValueError("AI savol qaytarmadi")
    return questions, failed


# ----------------------------------------------------------------------------
# Bot: test kartasi va testni boshlash / almashtirish
# ----------------------------------------------------------------------------
def quiz_card(quiz_id: str, title: str, total: int, with_link: bool = False):
    size = min(TEST_SIZE, total)
    lines = [
        f"📄 <b>{esc(title)}</b>",
        f"🔢 Faylda jami: <b>{total} ta</b> savol",
        f"📝 Har bir test: <b>{size} ta</b> savol (aralash tartibda)",
    ]
    if with_link and BOT_USERNAME:
        lines.append(f"\n🔗 Testni ulashish havolasi:\nhttps://t.me/{BOT_USERNAME}?start=q_{quiz_id}")
    lines.append(f"\nOʻzingizga qulay usulni tanlang. «🔄 Testni almashtirish» bosilsa, shu fayldan yangi {size} ta savol olinadi.")

    rows = []
    if WEBAPP_URL.startswith("https://"):
        rows.append([InlineKeyboardButton(
            text="🚀 Mini App orqali ishlash",
            web_app=WebAppInfo(url=f"{WEBAPP_URL}/webapp?quiz_id={quiz_id}"),
        )])
    rows.append([InlineKeyboardButton(text="💬 Bot ichida ishlash", callback_data=f"sb:{quiz_id}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def result_text(score: int, total: int) -> str:
    percent = round(score / total * 100, 1) if total else 0
    return (
        f"🏁 <b>Test yakunlandi!</b>\n\n"
        f"✅ Toʻgʻri javoblar: <b>{score} / {total}</b>\n"
        f"📊 Natija: <b>{percent}%</b>"
    )


def after_result_markup(quiz_id: str) -> InlineKeyboardMarkup:
    rows = []
    if WEBAPP_URL.startswith("https://"):
        rows.append([InlineKeyboardButton(
            text="🚀 Yangi test (Mini App)",
            web_app=WebAppInfo(url=f"{WEBAPP_URL}/webapp?quiz_id={quiz_id}"),
        )])
    rows.append([InlineKeyboardButton(text="🔄 Testni almashtirish", callback_data=f"swap:{quiz_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(CommandStart(deep_link=True))
async def start_deeplink(message: types.Message, command: CommandObject):
    arg = command.args or ""
    quiz = await get_quiz(arg[2:]) if arg.startswith("q_") else None
    if not quiz:
        return await message.answer("❌ Bu test topilmadi yoki oʻchirilgan. Faylni qayta yuboring.")
    text, markup = quiz_card(arg[2:], quiz["title"], len(quiz["questions"]))
    await message.answer(f"📝 <b>Sizga test ulashildi!</b>\n\n{text}", reply_markup=markup)


@dp.message(CommandStart())
async def start_cmd(message: types.Message):
    await message.answer(
        "👋 <b>Assalomu alaykum!</b>\n\n"
        "Menga istalgan koʻrinishdagi <b>PDF, DOCX yoki TXT</b> savolnoma yoki maʼruza faylini yuboring.\n"
        f"Men undagi <b>barcha savollarni</b> ajratib olaman va <b>{TEST_SIZE} talik testlar</b> koʻrinishida beraman. "
        "«🔄 Testni almashtirish» tugmasi bilan shu fayldan yangi savollar olish mumkin."
    )


@dp.message(F.document)
async def handle_document(message: types.Message):
    doc = message.document
    file_name = doc.file_name or "fayl"
    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""

    if ext not in ALLOWED_EXT:
        return await message.answer("⚠️ Iltimos, faqat PDF, DOCX yoki TXT formatdagi fayl yuboring.")
    if doc.file_size and doc.file_size > MAX_FILE_BYTES:
        return await message.answer("⚠️ Fayl juda katta (15 MB dan oshmasligi kerak).")

    wait_msg = await message.answer("⏳ Fayl yuklanmoqda va AI orqali barcha savollar tahlil qilinmoqda...\nKatta fayllarda bu 1–2 daqiqa olishi mumkin.")
    path = Path(tempfile.gettempdir()) / f"{uuid.uuid4().hex}.{ext}"

    try:
        await bot.download(doc, destination=path)
        raw_text = await asyncio.to_thread(extract_text, str(path))
    except Exception:  # noqa: BLE001
        log.exception("Faylni o'qishda xatolik")
        return await wait_msg.edit_text("❌ Faylni o'qib bo'lmadi. Fayl buzilgan bo'lishi mumkin.")
    finally:
        path.unlink(missing_ok=True)

    if len(raw_text.strip()) < 30:
        return await wait_msg.edit_text(
            "❌ Fayl ichida yetarli matn topilmadi (skaner qilingan rasm-PDF boʻlishi mumkin)."
        )

    try:
        async with AI_SEM:
            questions, failed = await parse_quiz_with_ai(raw_text)
    except Exception as e:  # noqa: BLE001
        log.exception("AI xatosi")
        if _is_quota_error(str(e)):
            return await wait_msg.edit_text("⌛ AI limiti vaqtincha tugadi. Bir necha daqiqadan keyin qayta urinib koʻring.")
        return await wait_msg.edit_text("❌ Test tuzishda xatolik yuz berdi. Birozdan soʻng qayta urinib koʻring.")

    title = (file_name.rsplit(".", 1)[0] or "Test")[:60]
    quiz_id = await save_quiz(title, questions)

    text, markup = quiz_card(quiz_id, title, len(questions), with_link=True)
    warn = f"\n\n⚠️ Faylning {failed} ta qismi AI limiti sabab oʻqilmadi, ayrim savollar tushib qolgan boʻlishi mumkin." if failed else ""
    await wait_msg.edit_text(f"✅ <b>Test tayyor!</b>\n\n{text}{warn}", reply_markup=markup)


@dp.callback_query(F.data.startswith("sb:") | F.data.startswith("swap:"))
async def start_inline_quiz(call: types.CallbackQuery):
    """Testni boshlash yoki almashtirish: fayldan navbatdagi yangi savollar olinadi."""
    quiz_id = call.data.split(":")[1]
    quiz = await get_quiz(quiz_id)
    if not quiz:
        return await call.answer("Bu test eskirgan! Faylni qayta yuboring.", show_alert=True)

    order = next_batch(call.from_user.id, quiz_id, len(quiz["questions"]))
    USER_SESSIONS[call.from_user.id] = {"quiz_id": quiz_id, "order": order, "pos": 0, "score": 0}
    await call.answer("🔄 Yangi test tayyor!" if call.data.startswith("swap:") else None)
    await send_inline_question(call.message, call.from_user)


async def send_inline_question(message: types.Message, user: types.User):
    session = USER_SESSIONS[user.id]
    quiz = await get_quiz(session["quiz_id"])
    pos, order = session["pos"], session["order"]

    if pos >= len(order):
        score, total = session["score"], len(order)
        USER_SESSIONS.pop(user.id, None)
        return await _edit(message, result_text(score, total), after_result_markup(session["quiz_id"]))

    q = quiz["questions"][order[pos]]
    builder = InlineKeyboardBuilder()
    options_text = ""
    for i, opt in enumerate(q["options"]):
        options_text += f"<b>{LETTERS[i]})</b> {esc(opt)}\n"
        builder.button(text=LETTERS[i], callback_data=f"ans:{pos}:{i}")
    builder.adjust(3)
    builder.row(InlineKeyboardButton(text="🔄 Testni almashtirish", callback_data=f"swap:{session['quiz_id']}"))

    text = f"❓ <b>Savol {pos + 1}/{len(order)}</b>\n\n{esc(q['question'])}\n\n{options_text}"
    await _edit(message, text, builder.as_markup())


async def _edit(message: types.Message, text: str, markup):
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


@dp.callback_query(F.data.startswith("ans:"))
async def check_inline_answer(call: types.CallbackQuery):
    user = call.from_user
    try:
        _, pos_s, opt_s = call.data.split(":")
        pos, chosen = int(pos_s), int(opt_s)
    except ValueError:
        return await call.answer()

    session = USER_SESSIONS.get(user.id)
    quiz = await get_quiz(session["quiz_id"]) if session else None
    if not session or not quiz:
        return await call.answer("Sessiya topilmadi! Testni qaytadan boshlang.", show_alert=True)
    if pos != session["pos"]:
        return await call.answer("Bu savolga allaqachon javob berilgan.")

    q = quiz["questions"][session["order"][pos]]
    if chosen == q["correct"]:
        session["score"] += 1
        await call.answer("✅ Toʻgʻri javob!")
    else:
        correct_opt = f"{LETTERS[q['correct']]}) {q['options'][q['correct']]}"
        await call.answer(f"❌ Notoʻgʻri!\nToʻgʻri javob: {correct_opt}"[:200], show_alert=True)

    session["pos"] += 1
    await send_inline_question(call.message, user)


@dp.message(F.text & ~F.text.startswith("/"))
async def other_text(message: types.Message):
    await message.answer("📎 Test tuzish uchun menga PDF, DOCX yoki TXT fayl yuboring.")


# ----------------------------------------------------------------------------
# Web server (Mini App)
# ----------------------------------------------------------------------------
def verify_init_data(init_data: str, max_age: int = 86400):
    """Telegram WebApp initData imzosini tekshiradi. To'g'ri bo'lsa user dict qaytaradi."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received = pairs.pop("hash", None)
        if not received:
            return None
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        return json.loads(pairs.get("user", "{}"))
    except (ValueError, TypeError):
        return None


async def serve_webapp(request):
    return web.FileResponse(BASE_DIR / "index.html", headers={"Cache-Control": "no-store"})


async def health(request):
    return web.Response(text="OK")


async def api_batch(request):
    """Mini App uchun navbatdagi yangi testni (TEST_SIZE ta savol) beradi."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "bad json"}, status=400)
    user = verify_init_data(str(body.get("initData", "")))
    if not user or "id" not in user:
        return web.json_response({"error": "unauthorized"}, status=403)
    quiz = await get_quiz(str(body.get("quiz_id", "")))
    if quiz is None:
        return web.json_response({"error": "Not found"}, status=404)

    ids = next_batch(user["id"], str(body["quiz_id"]), len(quiz["questions"]))
    return web.json_response({
        "title": quiz["title"],
        "total": len(quiz["questions"]),
        "ids": ids,
        "questions": [quiz["questions"][i] for i in ids],
    })


async def api_result(request):
    """Mini App natijani shu yerga yuboradi (sendData inline tugmada ishlamaydi)."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "bad json"}, status=400)

    user = verify_init_data(str(body.get("initData", "")))
    if not user or "id" not in user:
        return web.json_response({"error": "unauthorized"}, status=403)

    quiz_id = str(body.get("quiz_id", ""))
    quiz = await get_quiz(quiz_id)
    ids, answers = body.get("ids"), body.get("answers")
    if quiz is None:
        return web.json_response({"error": "not found"}, status=404)
    questions = quiz["questions"]
    if (not isinstance(ids, list) or not isinstance(answers, list)
            or not ids or len(ids) > len(questions) or len(set(ids)) != len(ids)
            or not all(isinstance(o, int) and not isinstance(o, bool) and 0 <= o < len(questions) for o in ids)):
        return web.json_response({"error": "bad data"}, status=400)

    score = sum(1 for o, a in zip(ids, answers) if a == questions[o]["correct"])
    total = len(ids)
    try:
        await bot.send_message(user["id"], result_text(score, total), reply_markup=after_result_markup(quiz_id))
    except Exception:  # noqa: BLE001
        log.exception("Natijani yuborib bo'lmadi")
    return web.json_response({"ok": True, "score": score, "total": total})


def build_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_get("/webapp", serve_webapp)
    app.router.add_post("/api/batch", api_batch)
    app.router.add_post("/api/result", api_result)
    return app


async def keep_alive():
    """Server uxlab qolmasligi uchun o'z-o'ziga vaqti-vaqti bilan so'rov yuboradi."""
    if not WEBAPP_URL.startswith("https://"):
        return
    await asyncio.sleep(60)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        while True:
            try:
                async with session.get(f"{WEBAPP_URL}/health") as r:
                    await r.read()
            except Exception as e:  # noqa: BLE001
                log.warning("keep-alive xatosi: %s", e)
            await asyncio.sleep(240)


async def main():
    global BOT_USERNAME
    await db.init()

    runner = web.AppRunner(build_app())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Web server %s-portda ishga tushdi. Modellar: %s", PORT, MODEL_CHAIN)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        BOT_USERNAME = (await bot.get_me()).username or ""
    except Exception as e:  # noqa: BLE001
        log.warning("Bot sozlashda xatolik: %s", e)

    ka_task = asyncio.create_task(keep_alive()) if KEEPALIVE else None
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        if ka_task:
            ka_task.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
