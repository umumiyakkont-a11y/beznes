import asyncio
import io
import os
import re
import sqlite3
from datetime import datetime

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from aiohttp import web

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
)
from aiogram.enums import ChatMemberStatus

# === SOZLAMALAR (YASHIRILGAN) ===
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("❌ BOT_TOKEN topilmadi! Uni Render Environment Variables yoki .env fayliga qo'shing.")

_raw_admins = os.getenv("ADMIN_IDS", "")
ADMIN_IDS = [int(x.strip()) for x in _raw_admins.split(",") if x.strip().isdigit()]
if not ADMIN_IDS:
    raise ValueError("❌ ADMIN_IDS topilmadi! Uni Render Environment Variables yoki .env fayliga qo'shing.")

PORT = int(os.getenv("PORT", 8080))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

DEFAULT_INFO_TEXT = (
    "ℹ️ <b>Bot haqida ma'lumot</b>\n\n"
    "Ushbu bot sizning oylik maoshingiz va kundalik xarajatlaringizni "
    "oson nazorat qilishingiz uchun yaratilgan.\n\n"
    "<b>Imkoniyatlari:</b>\n"
    "• 💰 Oylik daromadni kiritib borish\n"
    "• ➕ Tayyor yoki o'zingiz qo'shgan kategoriyalar bo'yicha xarajat yozish\n"
    "• 📊 Oy oxirida xarajatlar hisobotini diagramma ko'rinishida ko'rish\n"
    "• 🔄 Yangi oyda hisobni tozalab, boshidan boshlash\n\n"
    "<i>Admin panel orqali bu matnni istalgancha o'zgartirishingiz mumkin.</i>"
)

# === MA'LUMOTLAR BAZASI (SQLite) ===
conn = sqlite3.connect("finance.db")
cur = conn.cursor()

cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        income REAL DEFAULT 0
    )
""")
cur.execute("""
    CREATE TABLE IF NOT EXISTS expenses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        category TEXT,
        amount REAL,
        created_at TEXT
    )
""")
cur.execute("""
    CREATE TABLE IF NOT EXISTS user_categories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        name TEXT,
        UNIQUE(user_id, name)
    )
""")
cur.execute("""
    CREATE TABLE IF NOT EXISTS channels (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel_id TEXT UNIQUE,
        title TEXT,
        url TEXT
    )
""")
cur.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )
""")
cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('info_text', ?)", (DEFAULT_INFO_TEXT,))
conn.commit()

def get_info_text() -> str:
    cur.execute("SELECT value FROM settings WHERE key = 'info_text'")
    row = cur.fetchone()
    return row[0] if row else DEFAULT_INFO_TEXT

def set_info_text(text: str):
    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('info_text', ?)", (text,))
    conn.commit()

# === DIAGRAMMA (PIE CHART) ===
def strip_emojis(text: str) -> str:
    cleaned = re.sub(r"[^\w\s\-'().,/]", "", text, flags=re.UNICODE).strip()
    return cleaned if cleaned else text

def generate_pie_chart(rows: list, total_spent: float, income: float) -> io.BytesIO:
    labels = [strip_emojis(r[0]) for r in rows]
    amounts = [r[1] for r in rows]
    colors = [
        "#FF6384", "#36A2EB", "#FFCE56", "#4BC0C0",
        "#9966FF", "#FF9F40", "#2ECC71", "#E74C3C",
        "#1ABC9C", "#F39C12", "#8E44AD", "#34495E"
    ]

    fig, ax = plt.subplots(figsize=(8, 6), dpi=150)
    fig.patch.set_facecolor("#FFFFFF")

    wedges, texts, autotexts = ax.pie(
        amounts,
        labels=labels,
        autopct="%1.1f%%",
        startangle=140,
        colors=colors[:len(amounts)],
        pctdistance=0.78,
        wedgeprops=dict(width=0.45, edgecolor="white", linewidth=2),
        textprops=dict(fontsize=10, color="#2C3E50")
    )

    for autotext in autotexts:
        autotext.set_color("white")
        autotext.set_fontweight("bold")
        autotext.set_fontsize(9)

    ax.text(
        0, 0,
        f"Jami xarajat\n{total_spent:,.0f} so'm",
        ha="center", va="center",
        fontsize=11, fontweight="bold", color="#2C3E50"
    )

    title_text = "Oylik xarajatlar diagrammasi"
    if income > 0:
        title_text += f"\n(Maosh: {income:,.0f} so'm)"
    ax.set_title(title_text, fontsize=13, fontweight="bold", color="#1A252F", pad=16)

    plt.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    return buf

# === HOLATLAR (FSM) ===
class FinanceState(StatesGroup):
    waiting_income = State()
    waiting_amount = State()
    waiting_new_category = State()

class AdminState(StatesGroup):
    waiting_channel = State()
    waiting_info_text = State()

DEFAULT_CATEGORIES = ["🛒 Bozor", "🚕 Transport", "💡 Kommunal", "🍔 Oziq-ovqat", "👕 Kiyim", "📦 Boshqa"]

# === KLAVIATURALAR ===
def get_main_menu(user_id: int):
    keyboard = [
        [KeyboardButton(text="➕ Xarajat qo'shish"), KeyboardButton(text="💰 Oylik kiritish")],
        [KeyboardButton(text="📊 Oylik hisobot"), KeyboardButton(text="🔄 Yangi oy")],
        [KeyboardButton(text="ℹ️ Ma'lumot")]
    ]
    if user_id in ADMIN_IDS:
        keyboard.append([KeyboardButton(text="🛠 Admin panel")])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)

cancel_reply_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="❌ Bekor qilish")]],
    resize_keyboard=True
)

def get_cancel_inline_kb(callback_data: str = "cancel_action"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Bekor qilish", callback_data=callback_data)]
    ])

def get_admin_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Statistika", callback_data="admin_stats")],
        [InlineKeyboardButton(text="📝 Ma'lumot matnini o'zgartirish", callback_data="admin_edit_info")],
        [InlineKeyboardButton(text="➕ Majburiy obuna qo'shish", callback_data="admin_add_channel")],
        [InlineKeyboardButton(text="📋 Kanallar ro'yxati / O'chirish", callback_data="admin_list_channels")],
        [InlineKeyboardButton(text="❌ Yopish", callback_data="admin_close")]
    ])

def get_categories_kb(user_id: int):
    cur.execute("SELECT name FROM user_categories WHERE user_id = ?", (user_id,))
    custom_cats = [row[0] for row in cur.fetchall()]
    all_cats = DEFAULT_CATEGORIES + custom_cats

    buttons = []
    for i in range(0, len(all_cats), 2):
        row = [InlineKeyboardButton(text=cat, callback_data=f"cat_{cat[:40]}") for cat in all_cats[i:i+2]]
        buttons.append(row)

    buttons.append([InlineKeyboardButton(text="➕ Kategoriya qo'shish", callback_data="add_new_cat")])
    buttons.append([InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_action")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

# === UMUMIY BEKOR QILISH HANDLERLARI ===
@dp.message(F.text == "❌ Bekor qilish")
async def cancel_via_reply(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "❌ Amal bekor qilindi. Asosiy menyudasiz:",
        reply_markup=get_main_menu(message.from_user.id)
    )

@dp.callback_query(F.data == "cancel_action")
async def cancel_via_inline(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.delete()
    await callback.message.answer(
        "❌ Amal bekor qilindi. Asosiy menyudasiz:",
        reply_markup=get_main_menu(callback.from_user.id)
    )
    await callback.answer()

# === MAJBURIY OBUNANI TEKSHIRISH ===
async def check_sub(user_id: int):
    if user_id in ADMIN_IDS:
        return True, []
    cur.execute("SELECT channel_id, title, url FROM channels")
    channels = cur.fetchall()
    not_joined = []

    for ch_id, title, url in channels:
        try:
            member = await bot.get_chat_member(chat_id=ch_id, user_id=user_id)
            if member.status in [ChatMemberStatus.LEFT, ChatMemberStatus.KICKED]:
                not_joined.append((title, url))
        except Exception:
            continue

    return len(not_joined) == 0, not_joined

def get_sub_kb(not_joined: list):
    buttons = [[InlineKeyboardButton(text=f"📢 {title}", url=url)] for title, url in not_joined]
    buttons.append([InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data="check_sub_again")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

# === /START HANDLER ===
@dp.message(CommandStart())
async def start_cmd(message: types.Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    cur.execute("INSERT OR IGNORE INTO users (user_id, income) VALUES (?, 0)", (user_id,))
    conn.commit()

    is_sub, not_joined = await check_sub(user_id)
    if not is_sub:
        await message.answer(
            "Botdan foydalanish uchun quyidagi kanal(lar)ga obuna bo'ling:",
            reply_markup=get_sub_kb(not_joined)
        )
        return

    await message.answer(
        "Assalomu alaykum! Oylik maoshingiz va xarajatlaringizni nazorat qiluvchi botga xush kelibsiz.\n\n"
        "Kerakli bo'limni tanlang:",
        reply_markup=get_main_menu(user_id)
    )

@dp.callback_query(F.data == "check_sub_again")
async def recheck_sub(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    is_sub, not_joined = await check_sub(user_id)
    if not is_sub:
        await callback.answer("❌ Hali barcha kanallarga obuna bo'lmadingiz!", show_alert=True)
        await callback.message.edit_reply_markup(reply_markup=get_sub_kb(not_joined))
        return

    await callback.message.delete()
    await callback.message.answer(
        "✅ Obuna tasdiqlandi! Botdan foydalanishingiz mumkin:",
        reply_markup=get_main_menu(user_id)
    )
    await callback.answer()

# === ADMIN PANEL ===
@dp.message(F.text == "🛠 Admin panel")
async def open_admin_panel(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    await state.clear()
    await message.answer(
        "🛠 <b>Admin paneliga xush kelibsiz!</b>\nKerakli bo'limni tanlang:",
        parse_mode="HTML",
        reply_markup=get_admin_menu()
    )

@dp.callback_query(F.data == "admin_close")
async def close_admin(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.delete()
    await callback.answer()

@dp.callback_query(F.data == "admin_stats")
async def admin_stats(callback: types.CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    cur.execute("SELECT COUNT(*) FROM users")
    users_count = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM channels")
    channels_count = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM expenses")
    exp_count = cur.fetchone()[0]

    text = (
        f"📊 <b>Bot statistikasi:</b>\n\n"
        f"👥 Foydalanuvchilar: <b>{users_count}</b> ta\n"
        f"💸 Kiritilgan xarajatlar: <b>{exp_count}</b> ta\n"
        f"📢 Majburiy obuna kanallari: <b>{channels_count}</b> ta"
    )
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=get_admin_menu())
    await callback.answer()

@dp.callback_query(F.data == "admin_edit_info")
async def admin_edit_info_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return
    current_text = get_info_text()
    await callback.message.edit_text(
        f"📝 <b>Ma'lumot menyusining hozirgi matni:</b>\n\n{current_text}\n\n"
        "──────────────\n"
        "Yangi matnni yuboring (HTML teglari: <code>&lt;b&gt;qalin&lt;/b&gt;</code>, <code>&lt;i&gt;kursiv&lt;/i&gt;</code> ishlaydi).",
        parse_mode="HTML",
        reply_markup=get_cancel_inline_kb("admin_back")
    )
    await state.set_state(AdminState.waiting_info_text)
    await callback.answer()

@dp.message(AdminState.waiting_info_text)
async def admin_save_info_text(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    if not message.text:
        await message.answer("Iltimos, faqat matn yuboring!")
        return

    new_text = message.html_text or message.text
    set_info_text(new_text)
    await state.clear()
    await message.answer(
        f"✅ <b>Ma'lumot matni yangilandi!</b>\n\nKo'rinishi:\n\n{new_text}",
        parse_mode="HTML",
        reply_markup=get_admin_menu()
    )

@dp.callback_query(F.data == "admin_add_channel")
async def admin_add_channel_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return
    await callback.message.edit_text(
        "📢 <b>Majburiy obuna kanali qo'shish:</b>\n\n"
        "1. Avval botni kanalga <b>admin</b> qilib qo'ying.\n"
        "2. Keyin kanalning <b>@username</b> sini yuboring (masalan: <code>@MeningKanalim</code>)\n"
        "Yoki yopiq kanal bo'lsa, o'sha kanaldan bitta xabarni shu yerga <b>forward</b> qiling.",
        parse_mode="HTML",
        reply_markup=get_cancel_inline_kb("admin_back")
    )
    await state.set_state(AdminState.waiting_channel)
    await callback.answer()

@dp.message(AdminState.waiting_channel)
async def admin_save_channel(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return

    channel_id = None
    if message.forward_from_chat and message.forward_from_chat.type == "channel":
        channel_id = str(message.forward_from_chat.id)
    elif message.text and message.text.startswith("@"):
        channel_id = message.text.strip()
    elif message.text and message.text.lstrip("-").isdigit():
        channel_id = message.text.strip()
    else:
        await message.answer("Iltimos, kanal @username sini yuboring yoki kanaldan xabar forward qiling.")
        return

    try:
        chat = await bot.get_chat(channel_id)
        if chat.username:
            url = f"https://t.me/{chat.username}"
        else:
            url = chat.invite_link
            if not url:
                invite = await bot.create_chat_invite_link(chat.id)
                url = invite.invite_link

        cur.execute(
            "INSERT INTO channels (channel_id, title, url) VALUES (?, ?, ?)",
            (str(chat.id), chat.title, url)
        )
        conn.commit()
        await state.clear()
        await message.answer(
            f"✅ <b>{chat.title}</b> kanali majburiy obunaga qo'shildi!",
            parse_mode="HTML",
            reply_markup=get_admin_menu()
        )
    except sqlite3.IntegrityError:
        await message.answer("Bu kanal allaqachon ro'yxatda bor!", reply_markup=get_admin_menu())
        await state.clear()
    except Exception as e:
        await message.answer(
            f"❌ Xatolik! Bot ushbu kanalda admin ekanligiga va kanal ID/username to'g'riligiga ishonch hosil qiling.\n\n<i>Texnik xato: {e}</i>",
            parse_mode="HTML"
        )

@dp.callback_query(F.data == "admin_list_channels")
async def admin_list_channels(callback: types.CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    cur.execute("SELECT id, title, url FROM channels")
    rows = cur.fetchall()
    if not rows:
        await callback.answer("Hozircha majburiy obuna kanallari yo'q.", show_alert=True)
        return

    buttons = []
    for row_id, title, url in rows:
        buttons.append([
            InlineKeyboardButton(text=f"📢 {title}", url=url),
            InlineKeyboardButton(text="🗑 O'chirish", callback_data=f"del_ch_{row_id}")
        ])
    buttons.append([InlineKeyboardButton(text="⬅️ Orqaga", callback_data="admin_back")])

    await callback.message.edit_text("📋 <b>Majburiy obuna kanallari:</b>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()

@dp.callback_query(F.data.startswith("del_ch_"))
async def admin_delete_channel(callback: types.CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return
    row_id = int(callback.data.replace("del_ch_", ""))
    cur.execute("DELETE FROM channels WHERE id = ?", (row_id,))
    conn.commit()
    await callback.answer("🗑 Kanal o'chirildi!", show_alert=True)
    await admin_list_channels(callback)

@dp.callback_query(F.data == "admin_back")
async def admin_back(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(
        "🛠 <b>Admin paneliga xush kelibsiz!</b>\nKerakli bo'limni tanlang:",
        parse_mode="HTML",
        reply_markup=get_admin_menu()
    )
    await callback.answer()

# === 1. OYLIK KIRITISH ===
@dp.message(F.text == "💰 Oylik kiritish")
async def ask_income(message: types.Message, state: FSMContext):
    is_sub, not_joined = await check_sub(message.from_user.id)
    if not is_sub:
        await message.answer("Avval kanal(lar)ga obuna bo'ling:", reply_markup=get_sub_kb(not_joined))
        return
    await message.answer(
        "Oylik maoshingiz (yoki daromadingiz) summasini kiriting (masalan: 5000000):",
        reply_markup=cancel_reply_kb
    )
    await state.set_state(FinanceState.waiting_income)

@dp.message(FinanceState.waiting_income)
async def save_income(message: types.Message, state: FSMContext):
    if not message.text or not message.text.isdigit():
        await message.answer("Iltimos, faqat raqam kiriting yoki «❌ Bekor qilish» tugmasini bosing!")
        return
    amount = float(message.text)
    cur.execute("UPDATE users SET income = ? WHERE user_id = ?", (amount, message.from_user.id))
    conn.commit()
    await state.clear()
    await message.answer(
        f"✅ Oylik maosh saqlandi: {amount:,.0f} so'm",
        reply_markup=get_main_menu(message.from_user.id)
    )

# === 2. XARAJAT QO'SHISH ===
@dp.message(F.text == "➕ Xarajat qo'shish")
async def choose_category(message: types.Message, state: FSMContext):
    is_sub, not_joined = await check_sub(message.from_user.id)
    if not is_sub:
        await message.answer("Avval kanal(lar)ga obuna bo'ling:", reply_markup=get_sub_kb(not_joined))
        return
    await state.clear()
    await message.answer(
        "Pul qayerga sarflandi? Kategoriyani tanlang:",
        reply_markup=get_categories_kb(message.from_user.id)
    )

@dp.callback_query(F.data == "add_new_cat")
async def ask_new_category(callback: types.CallbackQuery, state: FSMContext):
    await callback.message.edit_text(
        "Yangi kategoriya nomini yozing (masalan: 💊 Dorixona yoki 🚗 Mashina):",
        reply_markup=get_cancel_inline_kb("cancel_action")
    )
    await state.set_state(FinanceState.waiting_new_category)
    await callback.answer()

@dp.message(FinanceState.waiting_new_category)
async def save_new_category(message: types.Message, state: FSMContext):
    new_cat = message.text.strip()
    if len(new_cat) > 30:
        await message.answer("Kategoriya nomi juda uzun! 30 ta belgidan qisqaroq yozing.")
        return

    if new_cat in DEFAULT_CATEGORIES:
        await message.answer("Bu kategoriya allaqachon mavjud. Boshqa nom kiriting:")
        return

    try:
        cur.execute("INSERT INTO user_categories (user_id, name) VALUES (?, ?)", (message.from_user.id, new_cat))
        conn.commit()
        await state.clear()
        await message.answer(
            f"✅ <b>{new_cat}</b> kategoriyasi qo'shildi!\n\nEndi xarajat kiritish uchun tanlang:",
            parse_mode="HTML",
            reply_markup=get_categories_kb(message.from_user.id)
        )
    except sqlite3.IntegrityError:
        await message.answer("Siz bu kategoriyani allaqachon qo'shgansiz! Boshqa nom kiriting:")

@dp.callback_query(F.data.startswith("cat_"))
async def ask_amount(callback: types.CallbackQuery, state: FSMContext):
    category = callback.data.replace("cat_", "")
    await state.update_data(category=category)
    await callback.message.edit_text(
        f"<b>{category}</b> uchun qancha sarfladingiz? (Faqat raqam kiriting):",
        parse_mode="HTML",
        reply_markup=get_cancel_inline_kb("cancel_action")
    )
    await state.set_state(FinanceState.waiting_amount)
    await callback.answer()

@dp.message(FinanceState.waiting_amount)
async def save_expense(message: types.Message, state: FSMContext):
    if not message.text or not message.text.isdigit():
        await message.answer("Iltimos, faqat raqam kiriting yoki «❌ Bekor qilish» tugmasini bosing!")
        return
    amount = float(message.text)
    data = await state.get_data()
    category = data["category"]
    today = datetime.now().strftime("%Y-%m-%d %H:%M")

    cur.execute(
        "INSERT INTO expenses (user_id, category, amount, created_at) VALUES (?, ?, ?, ?)",
        (message.from_user.id, category, amount, today)
    )
    conn.commit()
    await state.clear()
    await message.answer(
        f"✅ Saqlandi!\n{category}: {amount:,.0f} so'm",
        reply_markup=get_main_menu(message.from_user.id)
    )

# === 3. HISOBOT VA DIAGRAMMA ===
@dp.message(F.text == "📊 Oylik hisobot")
async def show_report(message: types.Message):
    is_sub, not_joined = await check_sub(message.from_user.id)
    if not is_sub:
        await message.answer("Avval kanal(lar)ga obuna bo'ling:", reply_markup=get_sub_kb(not_joined))
        return

    user_id = message.from_user.id
    cur.execute("SELECT income FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    income = row[0] if row else 0

    cur.execute(
        "SELECT category, SUM(amount) FROM expenses WHERE user_id = ? GROUP BY category ORDER BY SUM(amount) DESC",
        (user_id,)
    )
    rows = cur.fetchall()

    if not rows:
        await message.answer("Hozircha xarajatlar kiritilmagan.")
        return

    total_spent = sum(r[1] for r in rows)
    remaining = income - total_spent

    text = f"📊 <b>Sizning moliyaviy hisobotingiz:</b>\n\n"
    text += f"💰 Oylik maosh: {income:,.0f} so'm\n"
    text += f"💸 Jami xarajat: {total_spent:,.0f} so'm\n"
    text += f"💵 Qoldiq: {remaining:,.0f} so'm\n\n"
    text += "<b>Xarajatlar tafsiloti:</b>\n"

    for cat, amt in rows:
        percent = (amt / total_spent * 100) if total_spent > 0 else 0
        text += f"• {cat}: {amt:,.0f} so'm ({percent:.1f}%)\n"

    chart_buf = generate_pie_chart(rows, total_spent, income)
    photo = BufferedInputFile(chart_buf.getvalue(), filename="hisobot.png")

    await message.answer_photo(
        photo=photo,
        caption=text,
        parse_mode="HTML",
        reply_markup=get_main_menu(user_id)
    )

# === 4. YANGI OY ===
@dp.message(F.text == "🔄 Yangi oy")
async def reset_month(message: types.Message):
    cur.execute("DELETE FROM expenses WHERE user_id = ?", (message.from_user.id,))
    cur.execute("UPDATE users SET income = 0 WHERE user_id = ?", (message.from_user.id,))
    conn.commit()
    await message.answer(
        "🔄 Oylik xarajatlar tozalandi (o'zingiz qo'shgan kategoriyalar saqlanib qoldi). "
        "Yangi oy uchun oyligingizni kiritishingiz mumkin!",
        reply_markup=get_main_menu(message.from_user.id)
    )

# === 5. MA'LUMOT ===
@dp.message(F.text == "ℹ️ Ma'lumot")
async def show_info(message: types.Message):
    is_sub, not_joined = await check_sub(message.from_user.id)
    if not is_sub:
        await message.answer("Avval kanal(lar)ga obuna bo'ling:", reply_markup=get_sub_kb(not_joined))
        return

    await message.answer(get_info_text(), parse_mode="HTML", reply_markup=get_main_menu(message.from_user.id))

# === AIOHTTP WEB SERVER (RENDER UCHUN) ===
async def health_check(request: web.Request):
    return web.Response(text="Bot ishlayapti!", status=200)

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"Web server {PORT}-portda ishga tushdi.")

async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await asyncio.gather(
        start_web_server(),
        dp.start_polling(bot)
    )

if __name__ == "__main__":
    asyncio.run(main())
