import os
import sqlite3
import uuid
import re
import hmac
import hashlib
import base64
import asyncio
import requests
from threading import Thread
from flask import Flask, request, jsonify
from telegram import Update, ReplyKeyboardMarkup, InlineKeyboardButton, InlineKeyboardMarkup, Bot
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    CallbackQueryHandler,
    filters,
)
import openai
from dotenv import load_dotenv
from datetime import datetime, timedelta
import json

# ---------------- CONFIG ----------------
load_dotenv()
TG_TOKEN = os.getenv("TG_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
DB_FILE = "products.db"
EATEN_DB = "eaten.db"
USERS_DB = "users.db"

YOO_TEST_SHOP_ID = os.getenv("YOO_TEST_SHOP_ID")
YOO_TEST_SECRET = os.getenv("YOO_TEST_SECRET")
YOO_BASE_URL = "https://api.yookassa.ru/v3/payments"

client = openai.OpenAI(api_key=OPENAI_API_KEY)

# ---------------- USER DATA ----------------
user_mode = {}
user_dishes = {}
pending_weights = {}

# ---------------- PROMPT ----------------
BASE_INSTRUCTION = (
    "Ты кулинарный помощник.\n"
    "Составляй рецепты и рассчитывай КБЖУ только для реальных продуктов и блюд.\n"
    "Разрешены все обычные продукты и спортивное питание.\n"
    "Запрещены: кошки, собаки, хомяки, крысы, мыши, насекомые, ядовитые растения.\n"
    "Если пользователь указал запрещённый продукт, ответь только:❌ Этот продукт запрещён для расчёта КБЖУ.\n"
    "Если один продукт — выдай его КБЖУ одной стандартной порции, без рецептов и слов 'Пример'.\n"
    "Если блюдо — дай рецепт и КБЖУ.\n\n"
    "Отвечай в формате:\n\n"
    "{Название продукта или блюда}:\n\n"
    "Ингредиенты:\n"
    "- {ингредиент} {граммы} г\n"
    "- ...\n\n"
    "Итого:\n"
    "Калорийность - {кКал} кКал\n"
    "Белки - {Б} г\n"
    "Жиры - {Ж} г\n"
    "Углеводы - {У} г\n"
    "Вес готового блюда - {граммы} г\n\n"
    "Приятного аппетита!"
)

FORBIDDEN = ["кошка", "собака", "хомяк", "крыса", "мышь", "насекомое", "ядовитое растение"]

# ---------------- HELPERS ----------------
def is_forbidden(text: str) -> bool:
    text_lower = text.lower()
    return any(f in text_lower for f in FORBIDDEN)

def create_prompt(user_text: str, detailed: bool = False, daily_menu: int = None) -> str:
    extra = (
        "Не демонстрируй примеры формата, всегда давай готовый ответ.\n"
        "Если продукт один — только КБЖУ для стандартной порции.\n"
        "Никаких предупреждений и слов 'Пример'.\n"
        "Строка 'Приятного аппетита!' последняя.\n"
        "Название блюда/продукта всегда первой строкой."
    )
    if daily_menu:
        return (
            f"{BASE_INSTRUCTION}\n"
            f"Составь пример обычного повседневного рациона на день "
            f"с 3–4 приёмами пищи общей калорийностью около {daily_menu} кКал (±10%). "
            f"Это не медицинская диета. "
            f"Дай рецепты и КБЖУ для каждого приёма пищи, суммарно примерно {daily_menu} кКал. {extra}"
        )
    if detailed:
        return f"{BASE_INSTRUCTION}\nСоставь ПОДРОБНЫЙ пошаговый рецепт для: {user_text}. {extra} Добавь пошаговое приготовление после КБЖУ."
    return f"{BASE_INSTRUCTION}\nСоставь КРАТКИЙ рецепт для: {user_text}. {extra} Если один продукт, просто КБЖУ одной порции."

def parse_total_weight(reply_text: str) -> float:
    patterns = [
        r"Вес готового блюда\s*[:\-–]\s*([\d\.]+)\s*г",
        r"Вес блюда\s*[:\-–]\s*([\d\.]+)\s*г",
        r"Общий вес блюда\s*[:\-–]\s*([\d\.]+)\s*г",
        r"Общий вес\s*[:\-–]\s*([\d\.]+)\s*г",
    ]
    for p in patterns:
        m = re.search(p, reply_text, re.IGNORECASE)
        if m:
            return float(m.group(1))
    return 100.0

def extract_dish_name(reply_text: str, default_name: str) -> str:
    m = re.match(r'^([^:\n]+)[:\n]', reply_text.strip())
    return m.group(1).strip() if m else default_name

# ---------------- DB ----------------
def lookup_kbju(ingredients: list) -> dict:
    kbju = {}
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        for ing in ingredients:
            cursor.execute(
                "SELECT name, kcal, protein, fat, carbs FROM products WHERE name LIKE ?",
                (f"%{ing}%",)
            )
            row = cursor.fetchone()
            if row:
                name, kcal, protein, fat, carbs = row
                kbju[name] = {"kcal": kcal, "protein": protein, "fat": fat, "carbs": carbs}
    return kbju

# ---------------- EATEN DB ----------------
def init_eaten_db():
    with sqlite3.connect(EATEN_DB) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS eaten_food (
                user_id INTEGER,
                dish_name TEXT,
                grams REAL,
                kcal REAL,
                protein REAL,
                fat REAL,
                carbs REAL,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()

def save_eaten_dish(user_id, dish_name, grams, kcal, protein, fat, carbs):
    with sqlite3.connect(EATEN_DB) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO eaten_food (user_id, dish_name, grams, kcal, protein, fat, carbs)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (user_id, dish_name, grams, kcal, protein, fat, carbs))
        conn.commit()

# ---------------- USERS DB ----------------
def init_users_db():
    with sqlite3.connect(USERS_DB) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                free_requests_left INTEGER DEFAULT 5,
                is_subscribed INTEGER DEFAULT 0,
                subscription_expiry TEXT
            )
        """)
        conn.commit()

def get_user(user_id):
    with sqlite3.connect(USERS_DB) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT free_requests_left, is_subscribed FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if row:
            return {"free_requests_left": row[0], "is_subscribed": bool(row[1])}
        cursor.execute("INSERT INTO users (user_id, free_requests_left, is_subscribed) VALUES (?, 5, 0)", (user_id,))
        conn.commit()
        return {"free_requests_left": 5, "is_subscribed": False}

def update_user_requests(user_id, delta):
    with sqlite3.connect(USERS_DB) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE users SET free_requests_left = free_requests_left + ? WHERE user_id = ?",
            (delta, user_id)
        )
        conn.commit()

def set_subscription(user_id, status=True):
    with sqlite3.connect(USERS_DB) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE users SET is_subscribed = ? WHERE user_id = ?",
            (1 if status else 0, user_id)
        )
        conn.commit()

# ---------------- PAYMENT ----------------
def create_yoo_payment(user_id, amount=199, test=True):
    payment_data = {
        "amount": {"value": str(amount), "currency": "RUB"},
        "confirmation": {"type": "redirect", "return_url": "https://example.com/"},
        "capture": True,
        "description": f"Подписка на бота, user_id {user_id}"
    }
    shop_id = YOO_TEST_SHOP_ID if test else os.getenv("YOO_REAL_SHOP_ID")
    secret = YOO_TEST_SECRET if test else os.getenv("YOO_REAL_SECRET")
    auth = (shop_id, secret)
    headers = {"Idempotence-Key": str(uuid.uuid4())}
    response = requests.post(YOO_BASE_URL, json=payment_data, auth=auth, headers=headers)
    if response.status_code in (200, 201):
        return response.json().get("confirmation", {}).get("confirmation_url", "")
    print("YooKassa error:", response.status_code, response.text)
    return ""

from datetime import datetime

def subscription_keyboard(user_id: int, test=True):
    """Возвращает InlineKeyboardMarkup для оплаты, если подписка неактивна."""
    with sqlite3.connect(USERS_DB) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT is_subscribed, subscription_expiry
            FROM users
            WHERE user_id = ?
        """, (user_id,))
        row = cursor.fetchone()

    if row:
        is_subscribed, expiry_str = row
        if is_subscribed and expiry_str:
            try:
                expiry_date = datetime.fromisoformat(expiry_str)
                if expiry_date > datetime.now():
                    # Подписка активна
                    return f"✅ У вас уже есть активная подписка до {expiry_date.strftime('%d.%m.%Y %H:%M')}"
            except Exception:
                pass

    # Если подписки нет или она просрочена
    url = create_yoo_payment(user_id, test=test)
    if url:
        keyboard = [[InlineKeyboardButton("💳 Оплатить / Продлить подписку 199 руб/месяц", url=url)]]
        return InlineKeyboardMarkup(keyboard)
    return None

async def send_payment_link(update: Update, context: ContextTypes.DEFAULT_TYPE, test=True):
    user_id = update.effective_user.id
    keyboard_or_message = subscription_keyboard(user_id, test=test)
    if isinstance(keyboard_or_message, str):
        # Подписка активна, просто сообщение
        await update.message.reply_text(keyboard_or_message)
    elif keyboard_or_message:
        await update.message.reply_text("Перейдите по ссылке для оплаты подписки:", reply_markup=keyboard_or_message)
    else:
        await update.message.reply_text("❌ Ошибка создания платежа. Попробуйте позже.")

async def check_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user_id = update.effective_user.id
    user = get_user(user_id)
    if user["is_subscribed"]:
        return True
    if user["free_requests_left"] > 0:
        update_user_requests(user_id, -1)
        return True
    await send_payment_link(update, context, test=True)
    return False

# ---------------- PAYMENT CONFIRMATION ----------------
async def confirm_payment(user_id: int, bot: Bot):
    set_subscription(user_id, True)
    try:
        await bot.send_message(chat_id=user_id, text="✅ Оплата успешно проведена! Подписка активирована.")
    except Exception as e:
        print("Ошибка отправки сообщения об оплате:", e)

# ---------------- HANDLERS ----------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        ["🥗 КБЖУ блюда или ингридиента", "🍲 Подробный рецепт"],
        ["📊 Дневной рацион (test)", "🍽 Подсчет съеденных КБЖУ"],
        ["💳 Оплатить / Продлить подписку 199 рублей"]
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, resize_keyboard=True)
    await update.message.reply_text("Привет! Выбери, что хочешь сделать:", reply_markup=reply_markup)
    user_mode[update.effective_user.id] = "short"

async def handle_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text.strip()
    if "Оплатить / Продлить подписку" in text:
        await send_payment_link(update, context, test=True)
        return
    if not await check_access(update, context):
        return
    if "Подсчет съеденных" in text:
        await summary(update, context)
        return
    if "Дневной рацион" in text:
        user_mode[user_id] = "daily_menu_request"
        await update.message.reply_text("Введите желаемую калорийность на день, например: 1800")
        return
    if "Подробный" in text:
        user_mode[user_id] = "detailed"
        await update.message.reply_text("Отправь название блюда или ингредиенты для ПОДРОБНОГО рецепта.")
        return
    if "КБЖУ" in text:
        user_mode[user_id] = "kbju"
        await update.message.reply_text("Отправь название блюда или продукта для расчета КБЖУ.")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text.strip()
    if not await check_access(update, context):
        return

    if user_id in pending_weights:
        await eaten_weight(update, context)
        return

    if user_mode.get(user_id) == "daily_menu_request":
        try:
            kcal = int(re.findall(r'\d+', text)[0])
            prompt = create_prompt("", daily_menu=kcal)
            response = client.chat.completions.create(
                model="gpt-3.5-turbo",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                max_tokens=900
            )
            reply = response.choices[0].message.content
            await update.message.reply_text(reply)
            user_mode[user_id] = "short"
        except Exception:
            await update.message.reply_text("Введите корректное число калорий, например: 1800")
        return

    if is_forbidden(text):
        await update.message.reply_text(
            "❌ Этот продукт запрещён для расчёта КБЖУ. Пожалуйста, выберите допустимый продукт."
        )
        return

    detailed = user_mode.get(user_id, "short") == "detailed"
    prompt = create_prompt(text, detailed=detailed)
    response = client.chat.completions.create(
        model="gpt-3.5-turbo",
        messages=[{"role": "user", "content": prompt}],
        temperature=0.3,
        max_tokens=700 if detailed else 400,
    )
    reply = response.choices[0].message.content

    values = {"kcal": 0.0, "protein": 0.0, "fat": 0.0, "carbs": 0.0}
    patterns = {
        "kcal": r"Калорийность\s*[-–]\s*([\d\.]+)",
        "protein": r"Белки\s*[-–]\s*([\d\.]+)",
        "fat": r"Жиры\s*[-–]\s*([\d\.]+)",
        "carbs": r"Углеводы\s*[-–]\s*([\d\.]+)"
    }
    for key, pattern in patterns.items():
        m = re.search(pattern, reply, re.IGNORECASE)
        if m:
            values[key] = float(m.group(1).replace(",", "."))

    total_weight = parse_total_weight(reply)
    dish_name = extract_dish_name(reply, text)
    dish_id = str(uuid.uuid4())
    user_dishes.setdefault(user_id, {})[dish_id] = {
        "name": text,
        "dish_name": dish_name,
        "kcal": values["kcal"],
        "protein": values["protein"],
        "fat": values["fat"],
        "carbs": values["carbs"],
        "total_weight": total_weight
    }

    keyboard = [
        [
            InlineKeyboardButton("✅ Съел", callback_data=f"eaten|{dish_id}"),
            InlineKeyboardButton("❌ Не съел", callback_data="not_eaten")
        ]
    ]
    await update.message.reply_text(reply, reply_markup=InlineKeyboardMarkup(keyboard))


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data

    if data.startswith("eaten|"):
        _, dish_id = data.split("|", 1)
        if dish_id in user_dishes.get(user_id, {}):
            pending_weights[user_id] = dish_id
            await query.edit_message_text("✅ Вы выбрали блюдо. Сколько грамм вы съели? Введите число, например: 150")
        else:
            await query.edit_message_text("❌ Ошибка: блюдо не найдено.")
    elif data == "not_eaten":
        await query.edit_message_text("❌ Блюдо не добавлено.")


async def eaten_weight(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    dish_id = pending_weights.pop(user_id, None)
    if not dish_id or dish_id not in user_dishes.get(user_id, {}):
        await update.message.reply_text("❌ Ошибка: блюдо не найдено.")
        return

    try:
        eaten_grams = float(update.message.text.replace(",", "."))
        if eaten_grams <= 0: raise ValueError
    except ValueError:
        pending_weights[user_id] = dish_id
        await update.message.reply_text("Введите корректное число грамм (>0), например: 150")
        return

    dish = user_dishes[user_id][dish_id]
    factor = eaten_grams / max(dish.get("total_weight", 100.0), 1)
    kcal = round(dish["kcal"] * factor, 2)
    protein = round(dish["protein"] * factor, 2)
    fat = round(dish["fat"] * factor, 2)
    carbs = round(dish["carbs"] * factor, 2)

    save_eaten_dish(user_id, dish["dish_name"], eaten_grams, kcal, protein, fat, carbs)

    await update.message.reply_text(
        f"✅ {dish['dish_name']} {eaten_grams} г добавлено!\n"
        f"Калории: {kcal} кКал\nБелки: {protein} г\nЖиры: {fat} г\nУглеводы: {carbs} г"
    )


async def summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    with sqlite3.connect(EATEN_DB) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT dish_name, grams, kcal, protein, fat, carbs
            FROM eaten_food
            WHERE user_id = ? AND DATE(timestamp) = DATE('now')
            ORDER BY timestamp ASC
        """, (user_id,))
        rows = cursor.fetchall()

    if rows:
        reply_lines = ["Сегодня ты съел:"]
        total = {"kcal": 0, "protein": 0, "fat": 0, "carbs": 0}
        for dish_name, grams, kcal, protein, fat, carbs in rows:
            reply_lines.append(f"- {dish_name} - {round(grams)} г")
            total["kcal"] += kcal or 0
            total["protein"] += protein or 0
            total["fat"] += fat or 0
            total["carbs"] += carbs or 0
        reply_lines.append("\nСуммарно:")
        reply_lines.append(f"Калории: {round(total['kcal'])} кКал")
        reply_lines.append(f"Белки: {round(total['protein'])} г")
        reply_lines.append(f"Жиры: {round(total['fat'])} г")
        reply_lines.append(f"Углеводы: {round(total['carbs'])} г")
        reply = "\n".join(reply_lines)
    else:
        reply = "Сегодня ты ещё не добавлял съеденные блюда."

    await update.message.reply_text(reply)

# ---------------- FLASK WEBHOOK ----------------
from flask import Flask, request, jsonify
import sqlite3
from datetime import datetime, timedelta
import asyncio
from telegram import Bot

app = Flask(__name__)
TG_TOKEN = os.getenv("TG_TOKEN")
bot = Bot(token=TG_TOKEN)
USERS_DB = "users.db"

def ensure_subscription_column():
    """Добавляет колонку subscription_expiry, если её нет."""
    with sqlite3.connect(USERS_DB) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(users)")
        columns = [col[1] for col in cursor.fetchall()]
        if "subscription_expiry" not in columns:
            cursor.execute("ALTER TABLE users ADD COLUMN subscription_expiry TEXT")
            conn.commit()

def activate_subscription(user_id: int) -> datetime:
    """Обновляет подписку пользователя в БД и возвращает дату окончания."""
    expiry_date = datetime.now() + timedelta(days=30)
    with sqlite3.connect(USERS_DB) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE users
            SET is_subscribed = 1,
                subscription_expiry = ?
            WHERE user_id = ?
        """, (expiry_date.isoformat(), user_id))
        if cursor.rowcount == 0:
            cursor.execute("""
                INSERT INTO users (user_id, free_requests_left, is_subscribed, subscription_expiry)
                VALUES (?, 0, 1, ?)
            """, (user_id, expiry_date.isoformat()))
        conn.commit()
    return expiry_date

def send_async_message(user_id: int, text: str):
    """Асинхронно отправляет сообщение пользователю из синхронного Flask."""
    async def send():
        try:
            await bot.send_message(chat_id=user_id, text=text)
        except Exception as e:
            print("Ошибка отправки сообщения:", e)

    try:
        # Если нет текущего event loop, создаём его
        loop = asyncio.get_running_loop()
        loop.create_task(send())
    except RuntimeError:  # Нет активного event loop
        asyncio.run(send())

@app.route("/yookassa_webhook", methods=["POST"])
def yookassa_webhook():
    """Webhook для YooKassa. Активирует подписку после успешной оплаты."""
    data = request.json
    print("🔔 Webhook получен:", data)

    if data.get("event") == "payment.succeeded":
        try:
            desc = data["object"].get("description", "")
            if "user_id" not in desc:
                print("⚠️ В description нет user_id")
                return jsonify({"status": "ok"})

            user_id = int(desc.split("user_id")[-1].strip())
            print(f"✅ Успешный платёж от user_id {user_id}")

            expiry_date = activate_subscription(user_id)
            print(f"💾 Подписка обновлена для user_id {user_id} до {expiry_date}")

            # Отправляем уведомление через асинхронную функцию
            send_async_message(
                user_id,
                f"✅ Оплата успешно проведена! Подписка активирована до {expiry_date.strftime('%d.%m.%Y %H:%M')}."
            )

        except Exception as e:
            print("❌ Ошибка обработки webhook:", e)
    else:
        print("⚠️ Неизвестное событие или неуспешный платёж:", data)

    return jsonify({"status": "ok"})

# ---------------- MAIN ----------------
def main():
    init_eaten_db()
    init_users_db()
    ensure_subscription_column()

    telegram_app = ApplicationBuilder().token(TG_TOKEN).build()
    telegram_app.add_handler(CommandHandler("start", start))
    telegram_app.add_handler(CommandHandler("summary", summary))
    telegram_app.add_handler(MessageHandler(
        filters.Regex("КБЖУ|Подробный|Дневной рацион|Подсчет съеденных|Оплатить / Продлить подписку"),
        handle_choice
    ))
    telegram_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    telegram_app.add_handler(CallbackQueryHandler(button_handler))

    Thread(target=lambda: app.run(host="0.0.0.0", port=5050, debug=False)).start()

    print("Бот запущен...")
    telegram_app.run_polling()

if __name__ == "__main__":
    main()
