import asyncio
import os
import logging
from datetime import datetime, date
import asyncpg
from aiohttp import web
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
pool: asyncpg.Pool = None


# --- KLAVIATURALAR ---
def main_menu(role: str) -> ReplyKeyboardMarkup:
    buttons = [
        [
            KeyboardButton(text="🟢 Ishga keldim", request_location=True),
            KeyboardButton(text="🔴 Ishdan ketdim", request_location=True),
        ],
        [KeyboardButton(text="📊 Mening davomatim va oyligim")],
    ]
    if role in ("admin", "manager"):
        buttons.append([KeyboardButton(text="📋 Bugungi davomat (Rahbar)")])
        buttons.append([KeyboardButton(text="📦 Ombor qoldig'i")])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


# --- BAZA BILAN ISHLASH ---
async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL)
    # Admin bazada bo'lmasa, avtomatik yaratib qo'yamiz
    if ADMIN_ID:
        async with pool.acquire() as conn:
            exists = await conn.fetchval(
                "SELECT id FROM employees WHERE telegram_id = $1", ADMIN_ID
            )
            if not exists:
                await conn.execute(
                    """
                    INSERT INTO employees (full_name, phone, telegram_id, role, salary_type, base_rate)
                    VALUES ('Bosh Admin', '998000000000', $1, 'admin', 'fixed', 0)
                    ON CONFLICT DO NOTHING
                    """,
                    ADMIN_ID,
                )


# --- HANDLERLAR ---
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    tg_id = message.from_user.id
    async with pool.acquire() as conn:
        emp = await conn.fetchrow(
            "SELECT id, full_name, role, is_active FROM employees WHERE telegram_id = $1",
            tg_id,
        )

    if not emp:
        await message.answer(
            f"Assalomu alaykum, {message.from_user.full_name}!\n\n"
            f"Siz hali korxona bazasiga kiritilmagansiz.\n"
            f"Rahbarga ushbu Telegram ID raqamingizni yuboring:\n"
            f"<code>{tg_id}</code>",
            parse_mode="HTML",
        )
        return

    if not emp["is_active"]:
        await message.answer("Sizning akkauntingiz faolsizlantirilgan. Rahbariyatga murojaat qiling.")
        return

    await message.answer(
        f"Xush kelibsiz, <b>{emp['full_name']}</b>!\n"
        f"Lavozim: <b>{emp['role'].upper()}</b>\n\n"
        f"Ishga kelganingiz yoki ketayotganingizni belgilash uchun quyidagi tugmalarni bosing (GPS yoqilgan bo'lishi kerak):",
        reply_markup=main_menu(emp["role"]),
        parse_mode="HTML",
    )


# Xodim lokatsiya yuborganda keldi-ketdini qayd etish
@dp.message(F.location)
async def handle_location(message: types.Message):
    tg_id = message.from_user.id
    lat = message.location.latitude
    lon = message.location.longitude
    now = datetime.now()
    today = date.today()

    async with pool.acquire() as conn:
        emp = await conn.fetchrow(
            "SELECT id, full_name, role FROM employees WHERE telegram_id = $1 AND is_active = TRUE",
            tg_id,
        )
        if not emp:
            return

        log = await conn.fetchrow(
            "SELECT id, check_in, check_out FROM attendance_logs WHERE employee_id = $1 AND work_date = $2",
            emp["id"],
            today,
        )

        # Agar bugun hali kelmagan bo'lsa -> CHECK IN
        if not log:
            await conn.execute(
                """
                INSERT INTO attendance_logs (employee_id, work_date, check_in, status, source, note)
                VALUES ($1, $2, $3, 'present', 'telegram', $4)
                """,
                emp["id"],
                today,
                now,
                f"In GPS: {lat:.5f}, {lon:.5f}",
            )
            await message.answer(
                f"🟢 <b>Ishga kelish qayd etildi!</b>\n"
                f"Vaqt: <b>{now.strftime('%H:%M')}</b>\n"
                f"Joylashuv saqlandi. Samarali ish kuni tilaymiz!",
                parse_mode="HTML",
            )

        # Agar kelgan bo'lsa, lekin hali ketmagan bo'lsa -> CHECK OUT
        elif log["check_in"] and not log["check_out"]:
            await conn.execute(
                """
                UPDATE attendance_logs
                SET check_out = $1, note = COALESCE(note, '') || $2
                WHERE id = $3
                """,
                now,
                f" | Out GPS: {lat:.5f}, {lon:.5f}",
                log["id"],
            )
            worked = await conn.fetchval(
                "SELECT worked_minutes FROM attendance_logs WHERE id = $1", log["id"]
            )
            hours, mins = divmod(worked or 0, 60)
            await message.answer(
                f"🔴 <b>Ishdan ketish qayd etildi!</b>\n"
                f"Chiqish vaqti: <b>{now.strftime('%H:%M')}</b>\n"
                f"Bugungi sof ish vaqti: <b>{hours} soat {mins} daqiqa</b>",
                parse_mode="HTML",
            )
        else:
            await message.answer("ℹ️ Siz bugun uchun kelish va ketishni allaqachon belgilagansiz.")


# Xodimning shaxsiy hisoboti
@dp.message(F.text == "📊 Mening davomatim va oyligim")
async def my_stats(message: types.Message):
    tg_id = message.from_user.id
    async with pool.acquire() as conn:
        emp = await conn.fetchrow(
            "SELECT id, full_name, salary_type, base_rate FROM employees WHERE telegram_id = $1",
            tg_id,
        )
        if not emp:
            return

        days_count = await conn.fetchval(
            """
            SELECT COUNT(*) FROM attendance_logs
            WHERE employee_id = $1 AND DATE_TRUNC('month', work_date) = DATE_TRUNC('month', CURRENT_DATE)
            """,
            emp["id"],
        )
        total_mins = await conn.fetchval(
            """
            SELECT COALESCE(SUM(worked_minutes), 0) FROM attendance_logs
            WHERE employee_id = $1 AND DATE_TRUNC('month', work_date) = DATE_TRUNC('month', CURRENT_DATE)
            """,
            emp["id"],
        )

    hours = round(total_mins / 60, 1)
    await message.answer(
        f"👤 <b>{emp['full_name']}</b> (Joriy oy)\n\n"
        f"📅 Ishga kelgan kunlar: <b>{days_count} kun</b>\n"
        f"⏱ Jami ishlagan vaqt: <b>{hours} soat</b>\n"
        f"💰 Stavka turi: <b>{emp['salary_type']}</b> ({emp['base_rate']:,.0f} so'm)",
        parse_mode="HTML",
    )


# Rahbar uchun bugungi davomat hisoboti
@dp.message(F.text == "📋 Bugungi davomat (Rahbar)")
async def today_report(message: types.Message):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT e.full_name, a.check_in, a.check_out, a.worked_minutes
            FROM employees e
            LEFT JOIN attendance_logs a ON e.id = a.employee_id AND a.work_date = CURRENT_DATE
            WHERE e.is_active = TRUE
            ORDER BY a.check_in ASC NULLS LAST
            """
        )

    lines = [f"📋 <b>Bugungi davomat ({date.today().strftime('%d.%m.%Y')}):</b>\n"]
    for r in rows:
        if r["check_in"]:
            in_t = r["check_in"].strftime("%H:%M")
            out_t = r["check_out"].strftime("%H:%M") if r["check_out"] else "ishda..."
            lines.append(f"✅ {r['full_name']} — {in_t} / {out_t}")
        else:
            lines.append(f"❌ {r['full_name']} — kelmagan")

    await message.answer("\n".join(lines), parse_mode="HTML")


# Ombor qoldig'ini ko'rish
@dp.message(F.text == "📦 Ombor qoldig'i")
async def warehouse_stock(message: types.Message):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT i.name, i.unit, COALESCE(SUM(sb.quantity), 0) AS total_qty
            FROM items i
            LEFT JOIN stock_balances sb ON i.id = sb.item_id
            GROUP BY i.id, i.name, i.unit
            ORDER BY i.name ASC
            """
        )

    if not rows:
        await message.answer("📦 Omborda hali mahsulotlar ro'yxati kiritilmagan.")
        return

    lines = ["📦 <b>Ombor qoldig'i:</b>\n"]
    for r in rows:
        lines.append(f"• {r['name']}: <b>{r['total_qty']} {r['unit']}</b>")
    await message.answer("\n".join(lines), parse_mode="HTML")


# Yangi xodim qo'shish komandasi: /add_emp Ism | Telefon | TG_ID | Lavozim | Stavka_turi | Narx
@dp.message(Command("add_emp"))
async def add_employee_cmd(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        _, raw = message.text.split(" ", 1)
        full_name, phone, tg_id, role, s_type, rate = [x.strip() for x in raw.split("|")]
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO employees (full_name, phone, telegram_id, role, salary_type, base_rate)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                full_name,
                phone,
                int(tg_id),
                role,
                s_type,
                float(rate),
            )
        await message.answer(f"✅ Xodim <b>{full_name}</b> bazaga qo'shildi!", parse_mode="HTML")
    except Exception:
        await message.answer(
            "❌ Format xato. Namuna:\n"
            "<code>/add_emp Ali Valiyev | 998901234567 | 555666777 | worker | hourly | 25000</code>",
            parse_mode="HTML",
        )


# Render Free Web Service uchun health-check server
async def health_check(request):
    return web.Response(text="Bot ishlamoqda!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    await init_db()
    await start_web_server()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
    
