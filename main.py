import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import tempfile
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from urllib.parse import parse_qsl

import aiohttp
import docx
import fitz  # PyMuPDF
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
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
MAX_TEXT_CHARS = 60000
MAX_QUIZZES = 300  # xotirada saqlanadigan testlar soni

ai_client = genai.Client(api_key=GEMINI_API_KEY)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
AI_SEM = asyncio.Semaphore(3)

QUIZ_DB: "OrderedDict[str, list]" = OrderedDict()
USER_SESSIONS: dict = {}
LETTERS = ["A", "B", "C", "D", "E", "F"]


def esc(s) -> str:
    return html.escape(str(s), quote=False)


def save_quiz(questions: list) -> str:
    quiz_id = uuid.uuid4().hex[:10]
    QUIZ_DB[quiz_id] = questions
    while len(QUIZ_DB) > MAX_QUIZZES:
        QUIZ_DB.popitem(last=False)
    return quiz_id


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
# Gemini orqali test tuzish
# ----------------------------------------------------------------------------
PROMPT = """Quyidagi matndan test savollarini ajratib ol. Agar matnda faqat maʼruza yoki maʼlumot boʻlsa, oʻzing shu matn asosida 10 ta sifatli test tuzib ber.
Agar toʻgʻri javoblar belgilanmagan boʻlsa, mantiqan toʻgʻri javobni oʻzing topib belgilab ber.
Har bir savolda 4 tadan variant boʻlsin (matnda boshqacha boʻlsa, oʻshanga mos). Eng koʻpi bilan 40 ta savol qaytar.
Oʻzbek lotin alifbosida oʻ va gʻ harflarini toʻgʻri yoz.
"correct" — toʻgʻri variantning 0 dan boshlanadigan tartib raqami.

Javobni FAQAT quyidagi JSON formatida qaytar (hech qanday qoʻshimcha soʻz va markdown belgilarisiz):
[
  {
    "question": "Savol matni?",
    "options": ["A variant", "B variant", "C variant", "D variant"],
    "correct": 0,
    "explanation": "Qisqa izoh"
  }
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


async def parse_quiz_with_ai(raw_text: str) -> list:
    prompt = PROMPT + raw_text[:MAX_TEXT_CHARS]
    last_err = None
    for model in MODEL_CHAIN:
        for attempt in range(2):
            try:
                resp = await ai_client.aio.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=gtypes.GenerateContentConfig(
                        response_mime_type="application/json", temperature=0.3
                    ),
                )
                questions = clean_questions(_extract_json(resp.text or ""))
                if questions:
                    return questions
                last_err = ValueError("AI savol qaytarmadi")
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("Gemini xatosi (%s, urinish %d): %s", model, attempt + 1, e)
                msg = str(e)
                if any(k in msg for k in ("429", "RESOURCE_EXHAUSTED", "404", "NOT_FOUND")):
                    break  # keyingi modelga o'tamiz
                await asyncio.sleep(1.5)
    raise last_err or RuntimeError("AI javob bermadi")


# ----------------------------------------------------------------------------
# Bot handlerlari
# ----------------------------------------------------------------------------
@dp.message(CommandStart())
async def start_cmd(message: types.Message):
    await message.answer(
        "👋 <b>Assalomu alaykum!</b>\n\n"
        "Menga istalgan koʻrinishdagi <b>PDF, DOCX yoki TXT</b> savolnoma yoki maʼruza faylini yuboring.\n"
        "Men uni tahlil qilib, <b>interaktiv tugmali test</b> hamda <b>Mini App</b> koʻrinishida tayyorlab beraman!"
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

    wait_msg = await message.answer("⏳ Fayl yuklanmoqda va AI orqali savollar tahlil qilinmoqda...")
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
            questions = await parse_quiz_with_ai(raw_text)
    except Exception as e:  # noqa: BLE001
        log.exception("AI xatosi")
        if any(k in str(e) for k in ("429", "RESOURCE_EXHAUSTED")):
            return await wait_msg.edit_text("⌛ AI limiti vaqtincha tugadi. Bir necha daqiqadan keyin qayta urinib koʻring.")
        return await wait_msg.edit_text("❌ Test tuzishda xatolik yuz berdi. Birozdan soʻng qayta urinib koʻring.")

    quiz_id = save_quiz(questions)
    rows = []
    if WEBAPP_URL.startswith("https://"):
        rows.append([InlineKeyboardButton(
            text="🚀 Mini App orqali ishlash",
            web_app=WebAppInfo(url=f"{WEBAPP_URL}/webapp?quiz_id={quiz_id}"),
        )])
    rows.append([InlineKeyboardButton(text="💬 Bot ichida ishlash", callback_data=f"start_bot:{quiz_id}")])

    await wait_msg.edit_text(
        f"✅ <b>Test tayyor!</b>\n\n"
        f"📄 Fayl: <code>{esc(file_name)}</code>\n"
        f"🔢 Jami savollar: <b>{len(questions)} ta</b>\n\n"
        f"Oʻzingizga qulay usulni tanlang:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@dp.callback_query(F.data.startswith("start_bot:"))
async def start_inline_quiz(call: types.CallbackQuery):
    quiz_id = call.data.split(":", 1)[1]
    if quiz_id not in QUIZ_DB:
        return await call.answer("Bu test eskirgan! Faylni qayta yuboring.", show_alert=True)
    USER_SESSIONS[call.from_user.id] = {"quiz_id": quiz_id, "index": 0, "score": 0}
    await call.answer()
    await send_inline_question(call.message, call.from_user.id)


async def send_inline_question(message: types.Message, user_id: int):
    session = USER_SESSIONS[user_id]
    questions = QUIZ_DB[session["quiz_id"]]
    idx = session["index"]

    if idx >= len(questions):
        score, total = session["score"], len(questions)
        USER_SESSIONS.pop(user_id, None)
        text = (
            f"🏁 <b>Test yakunlandi!</b>\n\n"
            f"✅ Toʻgʻri javoblar: <b>{score} / {total}</b>\n"
            f"📊 Natija: <b>{round(score / total * 100, 1)}%</b>"
        )
        return await _edit(message, text, None)

    q = questions[idx]
    builder = InlineKeyboardBuilder()
    options_text = ""
    for i, opt in enumerate(q["options"]):
        options_text += f"<b>{LETTERS[i]})</b> {esc(opt)}\n"
        builder.button(text=LETTERS[i], callback_data=f"ans:{idx}:{i}")
    builder.adjust(3)

    text = f"❓ <b>Savol {idx + 1}/{len(questions)}</b>\n\n{esc(q['question'])}\n\n{options_text}"
    await _edit(message, text, builder.as_markup())


async def _edit(message: types.Message, text: str, markup):
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


@dp.callback_query(F.data.startswith("ans:"))
async def check_inline_answer(call: types.CallbackQuery):
    user_id = call.from_user.id
    try:
        _, idx_s, opt_s = call.data.split(":")
        idx, chosen = int(idx_s), int(opt_s)
    except ValueError:
        return await call.answer()

    session = USER_SESSIONS.get(user_id)
    if not session or session["quiz_id"] not in QUIZ_DB:
        return await call.answer("Sessiya topilmadi! Testni qaytadan boshlang.", show_alert=True)
    if idx != session["index"]:
        return await call.answer("Bu savolga allaqachon javob berilgan.")

    q = QUIZ_DB[session["quiz_id"]][idx]
    if chosen == q["correct"]:
        session["score"] += 1
        await call.answer("✅ Toʻgʻri javob!")
    else:
        correct_opt = f"{LETTERS[q['correct']]}) {q['options'][q['correct']]}"
        await call.answer(f"❌ Notoʻgʻri!\nToʻgʻri javob: {correct_opt}"[:200], show_alert=True)

    session["index"] += 1
    await send_inline_question(call.message, user_id)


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


async def api_get_quiz(request):
    questions = QUIZ_DB.get(request.query.get("quiz_id", ""))
    if questions is None:
        return web.json_response({"error": "Not found"}, status=404)
    return web.json_response({"questions": questions})


async def api_result(request):
    """Mini App natijani shu yerga yuboradi (sendData inline tugmada ishlamaydi)."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "bad json"}, status=400)

    user = verify_init_data(str(body.get("initData", "")))
    if not user or "id" not in user:
        return web.json_response({"error": "unauthorized"}, status=403)

    questions = QUIZ_DB.get(str(body.get("quiz_id", "")))
    answers = body.get("answers")
    if questions is None or not isinstance(answers, list):
        return web.json_response({"error": "not found"}, status=404)

    score = sum(1 for q, a in zip(questions, answers) if a == q["correct"])
    total = len(questions)
    percent = round(score / total * 100, 1) if total else 0
    try:
        await bot.send_message(
            user["id"],
            f"🏆 <b>Mini App test natijangiz:</b>\n\n"
            f"✅ Toʻgʻri javoblar: <b>{score} / {total}</b>\n"
            f"📈 Koʻrsatkich: <b>{percent}%</b>",
        )
    except Exception:  # noqa: BLE001
        log.exception("Natijani yuborib bo'lmadi")
    return web.json_response({"ok": True, "score": score, "total": total})


def build_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_get("/webapp", serve_webapp)
    app.router.add_get("/api/quiz", api_get_quiz)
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
    runner = web.AppRunner(build_app())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Web server %s-portda ishga tushdi. Modellar: %s", PORT, MODEL_CHAIN)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception as e:  # noqa: BLE001
        log.warning("delete_webhook xatosi: %s", e)

    ka_task = asyncio.create_task(keep_alive()) if KEEPALIVE else None
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        if ka_task:
            ka_task.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
