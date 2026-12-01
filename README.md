# AI Telegram Quiz Bot & Mini App

PDF, DOCX yoki TXT faylni tahlil qilib, Gemini yordamida test tuzadi. Testni bot ichida yoki Telegram Mini App orqali ishlash mumkin.

## Muhit o'zgaruvchilari

| Nomi | Izoh |
|------|------|
| `BOT_TOKEN` | @BotFather bergan token |
| `GEMINI_API_KEY` | aistudio.google.com dan olingan kalit |
| `WEBAPP_URL` | Serverning ochiq https manzili, oxirida `/` siz (masalan `https://telegram-quiz-bot.onrender.com`) |
| `DATABASE_URL` | Postgres manzili (ixtiyoriy; testlar server restartidan keyin ham saqlanishi uchun, masalan Neon'dan). Bo'lmasa SQLite ishlatiladi va Render'da restartda testlar o'chadi, faylni qayta yuborish kerak bo'ladi |
| `GEMINI_MODEL` | Ixtiyoriy. Asosiy model nomi (standart: `gemini-3.6-flash`) |

## Imkoniyatlar

- Fayldagi **barcha** savollar olinadi (matn bo'laklarga bo'linib tahlil qilinadi).
- Har bir test **20 ta** savoldan iborat, savollar aralash tartibda beriladi.
- **🔄 Testni almashtirish** tugmasi (bot va Mini App'da) shu fayldan hali berilmagan yangi 20 ta savol beradi. Fayldagi hamma savol tugagach, qaytadan aylanadi.
- Testni havola orqali boshqalarga ulashish mumkin.

## Render'ga joylash

1. Fayllarni GitHub repozitoriyga yuklang.
2. Render → New → Blueprint (yoki Web Service → Docker) → repozitoriyni tanlang.
3. `BOT_TOKEN`, `GEMINI_API_KEY` ni kiriting. `WEBAPP_URL` ni birinchi deploydan keyin Render bergan manzil bilan to'ldirib, qayta deploy qiling.
4. Uxlab qolmasligi uchun cron-job.org yoki UptimeRobot orqali `WEBAPP_URL/health` ga har 5 daqiqada so'rov yuboring.

## Lokal ishga tushirish

```bash
pip install -r requirements.txt
export BOT_TOKEN="..." GEMINI_API_KEY="..." WEBAPP_URL="https://sizning-manzil"
python main.py
```
