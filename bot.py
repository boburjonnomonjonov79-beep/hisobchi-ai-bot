import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3
import urllib.request
from aiohttp import web
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    WebAppInfo,
)
import anthropic

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://boburjonnomonjonov79-beep.github.io/HISOBLAGICH-AI/?v=2")
FIREBASE_DB_URL = os.getenv("FIREBASE_DB_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
TZ_TASHKENT = timezone(timedelta(hours=5))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

conn = sqlite3.connect("hisobchi_ai.db", check_same_thread=False)
cursor = conn.cursor()
cursor.execute("""
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    tx_type TEXT NOT NULL,
    amount INTEGER NOT NULL,
    category TEXT NOT NULL,
    note TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
""")
conn.commit()

SYSTEM_PROMPT = """
Sen moliyaviy yordamchi AI parserisan. Foydalanuvchi xabaridan moliyaviy amalni ajratib ol.
Faqat quyidagi JSON formatda javob qaytar (hech qanday qo'shimcha matnsiz):
{
  "is_transaction": true,
  "tx_type": "expense",
  "amount": 25000,
  "category": "Oziq-ovqat",
  "note": "Tushlik"
}

Qoidalar:
1. "25 ming" -> 25000, "1.5 mln" yoki "1,5m" -> 1500000, "18k" -> 18000.
2. Kirim so'zlari: maosh, oylik, tushdi, foyda, bonus, qaytdi -> "income". Aks holda -> "expense".
3. Kategoriyalar: "Oziq-ovqat", "Transport", "Kommunal / Uy", "Ta'lim", "Kiyim / Shaxsiy", "Maosh / Daromad", "Boshqa".
4. Agar xabar moliyaviy amal bo'lmasa, "is_transaction": false deb qaytar.
"""


def fmt_sum(val: int) -> str:
    return f"{int(val):,}".replace(",", " ")


def sync_tx_to_firebase(user_id: int, tx_id: int, data: dict | None):
    if not FIREBASE_DB_URL:
        return
    url = f"{FIREBASE_DB_URL}/users/{user_id}/transactions/{tx_id}.json"
    if data is None:
        req = urllib.request.Request(url, method="DELETE")
    else:
        created_at = datetime.now(TZ_TASHKENT).isoformat()
        payload = json.dumps({
            "id": tx_id,
            "tx_type": data.get("tx_type", "expense"),
            "amount": int(data.get("amount", 0)),
            "category": data.get("category", "Boshqa"),
            "note": data.get("note", ""),
            "created_at": created_at,
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="PUT",
            headers={"Content-Type": "application/json"},
        )
    try:
        urllib.request.urlopen(req, timeout=5)
    except Exception as e:
        print("Firebase sync xatosi:", e)


def fetch_user_txs_from_firebase(user_id: int) -> list[dict]:
    if not FIREBASE_DB_URL:
        return []
    url = f"{FIREBASE_DB_URL}/users/{user_id}/transactions.json"
    try:
        with urllib.request.urlopen(url, timeout=6) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw) if raw and raw != "null" else None
    except Exception as e:
        print("Firebase o'qish xatosi:", e)
        return []

    items: list[dict] = []
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, dict):
                row = dict(v)
                row.setdefault("id", k)
                items.append(row)
    elif isinstance(data, list):
        for idx, v in enumerate(data):
            if isinstance(v, dict):
                row = dict(v)
                row.setdefault("id", idx)
                items.append(row)
    return items


def _parse_tx_date_local(row: dict) -> str | None:
    for field in ("created_at", "date", "timestamp", "time"):
        val = row.get(field)
        if not val:
            continue
        if isinstance(val, (int, float)):
            ts = val / 1000.0 if val > 1e12 else float(val)
            return datetime.fromtimestamp(ts, tz=TZ_TASHKENT).strftime("%Y-%m-%d")
        s = str(val).strip()
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return s[:10]
    return None


def parse_text_with_claude(user_text: str) -> dict:
    msg = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=300,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_text}],
    )
    raw = (msg.content[0].text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.MULTILINE).strip()

    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    candidate = match.group(0) if match else raw

    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else {"is_transaction": False}
    except json.JSONDecodeError:
        return {"is_transaction": False}


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 Ilovani ochish", web_app=WebAppInfo(url=WEBAPP_URL))],
            [
                KeyboardButton(text="📊 Bugungi hisobot"),
                KeyboardButton(text="📅 Oylik hisobot"),
            ],
        ],
        resize_keyboard=True,
    )


def tx_actions_keyboard(tx_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🗑 O‘chirish", callback_data=f"del:{tx_id}"),
            ]
        ]
    )


def save_tx(user_id: int, data: dict) -> int:
    cursor.execute(
        "INSERT INTO transactions (user_id, tx_type, amount, category, note) VALUES (?, ?, ?, ?, ?)",
        (
            user_id,
            data.get("tx_type", "expense"),
            int(data.get("amount", 0)),
            data.get("category", "Boshqa"),
            data.get("note", ""),
        ),
    )
    conn.commit()
    tx_id = cursor.lastrowid
    sync_tx_to_firebase(user_id, tx_id, data)
    return tx_id


@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "Assalomu alaykum! <b>Hisobchi AI</b> bot ishga tayyor.\nMasalan: <code>tushlik 25 ming</code> deb yozing.",
        parse_mode="HTML",
        reply_markup=main_menu_keyboard(),
    )


@router.message(F.text == "📊 Bugungi hisobot")
async def today_report(message: Message):
    today_str = datetime.now(TZ_TASHKENT).strftime("%Y-%m-%d")
    txs = fetch_user_txs_from_firebase(message.from_user.id)

    inc = 0
    exp = 0
    for row in txs:
        tx_date = _parse_tx_date_local(row)
        if tx_date is not None and tx_date != today_str:
            continue
        amt = int(row.get("amount") or 0)
        if amt <= 0:
            continue
        if row.get("tx_type") == "income":
            inc += amt
        else:
            exp += amt

    await message.answer(
        f"📊 <b>Bugungi hisobot</b>\n📈 Kirim: <b>{fmt_sum(inc)} so'm</b>\n📉 Chiqim: <b>{fmt_sum(exp)} so'm</b>",
        parse_mode="HTML",
    )


@router.message(Command("month"))
@router.message(F.text == "📅 Oylik hisobot")
async def monthly_report(message: Message):
    month_str = datetime.now(TZ_TASHKENT).strftime("%Y-%m")
    txs = fetch_user_txs_from_firebase(message.from_user.id)

    inc = 0
    exp = 0
    cat_totals: dict[str, int] = {}

    for row in txs:
        tx_date = _parse_tx_date_local(row)
        if tx_date is not None and not tx_date.startswith(month_str):
            continue
        amt = int(row.get("amount") or 0)
        if amt <= 0:
            continue
        tx_type = row.get("tx_type", "expense")
        if tx_type == "income":
            inc += amt
        else:
            exp += amt
            cat = str(row.get("category") or "Boshqa")
            cat_totals[cat] = cat_totals.get(cat, 0) + amt

    balance = inc - exp
    sorted_cats = sorted(cat_totals.items(), key=lambda x: x[1], reverse=True)
    if sorted_cats:
        cat_lines = "\n".join(
            f"• {cat}: <b>{fmt_sum(amt)} so'm</b>" for cat, amt in sorted_cats
        )
    else:
        cat_lines = "• Bu oyda hali chiqim qayd etilmagan."

    text = (
        f"📅 <b>Joriy oy hisoboti</b>\n"
        f"📈 Jami kirim: <b>{fmt_sum(inc)} so'm</b>\n"
        f"📉 Jami chiqim: <b>{fmt_sum(exp)} so'm</b>\n"
        f"💰 Farq (Kirim - Chiqim): <b>{fmt_sum(balance)} so'm</b>\n\n"
        f"📂 <b>Chiqimlar kategoriyalar bo'yicha:</b>\n{cat_lines}"
    )
    await message.answer(text, parse_mode="HTML")


@router.message(F.text)
async def handle_text(message: Message):
    data = parse_text_with_claude(message.text)
    if not data.get("is_transaction") or int(data.get("amount", 0)) <= 0:
        await message.answer("Kirim yoki chiqim summasini topolmadim. Masalan: <code>tushlik 25 ming</code>", parse_mode="HTML")
        return
    tx_id = save_tx(message.from_user.id, data)
    sign = "📉 Chiqim" if data["tx_type"] == "expense" else "📈 Kirim"
    amt = fmt_sum(data["amount"])
    await message.answer(
        f"✅ <b>Qo‘shildi!</b>\n{sign}: <b>{amt} so'm</b>\n📂 {data['category']}\n📝 {data.get('note') or '-'}",
        parse_mode="HTML",
        reply_markup=tx_actions_keyboard(tx_id),
    )


@router.callback_query(F.data.startswith("del:"))
async def cb_delete(callback: CallbackQuery):
    tx_id = int(callback.data.split(":")[1])
    cursor.execute("DELETE FROM transactions WHERE id = ? AND user_id = ?", (tx_id, callback.from_user.id))
    conn.commit()
    sync_tx_to_firebase(callback.from_user.id, tx_id, None)
    await callback.message.edit_text("🗑 Yozuv o‘chirildi.")
    await callback.answer()


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", lambda req: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()


async def main():
    await start_web_server()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
