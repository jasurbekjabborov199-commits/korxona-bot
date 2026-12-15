import asyncio
import os
import logging
from datetime import datetime, date
from zoneinfo import ZoneInfo
import asyncpg
from aiohttp import web
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
WEB_PIN = os.getenv("WEB_PIN", str(ADMIN_ID) if ADMIN_ID else "1234")
UZ_TZ = ZoneInfo("Asia/Tashkent")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
pool: asyncpg.Pool = None


def uz_now() -> datetime:
    """O'zbekiston (Toshkent, UTC+5) bo'yicha joriy naive vaqt (asyncpg TIMESTAMP uchun)."""
    return datetime.now(UZ_TZ).replace(tzinfo=None)


def uz_today() -> date:
    """O'zbekiston bo'yicha bugungi sana."""
    return datetime.now(UZ_TZ).date()


# --- KLAVIATURALAR ---
def main_menu(role: str) -> ReplyKeyboardMarkup:
    buttons = [
        [
            KeyboardButton(text="🟢 Ishga keldim", request_location=True),
            KeyboardButton(text="🔴 Ishdan ketdim", request_location=True),
        ],
        [KeyboardButton(text="📊 Mening davomatim va oyligim")],
    ]
    if role in ("admin", "manager", "storekeeper"):
        buttons.append([
            KeyboardButton(text="📦 Ombor qoldig'i"),
            KeyboardButton(text="🏭 Ombor va Ishlab chiqarish"),
        ])
    if role in ("admin", "manager"):
        buttons.append([
            KeyboardButton(text="📋 Bugungi davomat (Rahbar)"),
            KeyboardButton(text="💰 Kassa va Sotuv hisoboti"),
        ])
        buttons.append([
            KeyboardButton(text="💵 Oylik hisob-kitob (Rahbar)"),
            KeyboardButton(text="📲 Avto-hisobot sozlamalari"),
        ])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


def settings_inline_kb(settings: dict) -> InlineKeyboardMarkup:
    dr_lbl = "🟢 Kunlik hisobot: YOQILGAN" if settings["daily_report_enabled"] else "🔴 Kunlik hisobot: O'CHIQ"
    ls_lbl = "🟢 Ombor ogohlantirish: YOQILGAN" if settings["low_stock_alert_enabled"] else "🔴 Ombor ogohlantirish: O'CHIQ"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 Hozir test hisobot yuborish", callback_data="send_now_report")],
        [InlineKeyboardButton(text=dr_lbl, callback_data="toggle_daily_report")],
        [InlineKeyboardButton(text=ls_lbl, callback_data="toggle_low_stock")],
    ])


# --- BAZA BILAN ISHLASH ---
async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO warehouses (id, name, location)
            VALUES (1, 'Asosiy ombor', 'Sex')
            ON CONFLICT (id) DO NOTHING
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sales (
                id SERIAL PRIMARY KEY,
                sale_number VARCHAR(40) UNIQUE NOT NULL,
                item_id INT REFERENCES items(id),
                customer_name VARCHAR(150) DEFAULT 'Naqd mijoz',
                quantity NUMERIC(14, 4) NOT NULL,
                unit_price NUMERIC(14, 2) NOT NULL,
                total_amount NUMERIC(14, 2) NOT NULL,
                cost_amount NUMERIC(14, 2) DEFAULT 0,
                profit_amount NUMERIC(14, 2) DEFAULT 0,
                payment_type VARCHAR(20) NOT NULL DEFAULT 'naqd',
                paid_amount NUMERIC(14, 2) DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cash_transactions (
                id SERIAL PRIMARY KEY,
                tx_type VARCHAR(10) NOT NULL,
                category VARCHAR(60) NOT NULL,
                payment_method VARCHAR(20) DEFAULT 'naqd',
                amount NUMERIC(14, 2) NOT NULL,
                description TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await conn.execute(
            """
            ALTER TABLE production_orders
            ADD COLUMN IF NOT EXISTS worker_id INT REFERENCES employees(id)
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payroll_transactions (
                id SERIAL PRIMARY KEY,
                employee_id INT REFERENCES employees(id) ON DELETE CASCADE,
                period_month VARCHAR(7) NOT NULL,
                tx_type VARCHAR(20) NOT NULL,
                amount NUMERIC(14, 2) NOT NULL,
                payment_method VARCHAR(20) DEFAULT 'naqd',
                note TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                id INT PRIMARY KEY DEFAULT 1,
                daily_report_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                daily_report_time VARCHAR(5) NOT NULL DEFAULT '20:00',
                last_report_date DATE,
                low_stock_alert_enabled BOOLEAN NOT NULL DEFAULT TRUE
            )
            """
        )
        await conn.execute(
            """
            INSERT INTO bot_settings (id, daily_report_enabled, daily_report_time, low_stock_alert_enabled)
            VALUES (1, TRUE, '20:00', TRUE)
            ON CONFLICT (id) DO NOTHING
            """
        )
        if ADMIN_ID:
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


async def get_employee(tg_id: int):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT id, full_name, role, is_active, salary_type, base_rate FROM employees WHERE telegram_id = $1",
            tg_id,
        )


async def get_bot_settings(conn=None) -> dict:
    if conn is not None:
        row = await conn.fetchrow("SELECT * FROM bot_settings WHERE id = 1")
    else:
        async with pool.acquire() as c:
            row = await c.fetchrow("SELECT * FROM bot_settings WHERE id = 1")
    if not row:
        return {
            "daily_report_enabled": True,
            "daily_report_time": "20:00",
            "last_report_date": None,
            "low_stock_alert_enabled": True,
        }
    return {
        "daily_report_enabled": bool(row["daily_report_enabled"]),
        "daily_report_time": row["daily_report_time"] or "20:00",
        "last_report_date": row["last_report_date"].isoformat() if row["last_report_date"] else None,
        "low_stock_alert_enabled": bool(row["low_stock_alert_enabled"]),
    }


async def get_manager_chat_ids(conn) -> list[int]:
    rows = await conn.fetch(
        """
        SELECT DISTINCT telegram_id FROM employees
        WHERE is_active = TRUE AND role IN ('admin', 'manager') AND telegram_id IS NOT NULL AND telegram_id > 0
        """
    )
    ids = {int(r["telegram_id"]) for r in rows}
    if ADMIN_ID:
        ids.add(ADMIN_ID)
    return list(ids)


async def check_and_notify_low_stock(item_ids: list[int]):
    """Berilgan mahsulot/xomashyolar qoldig'i minimumdan tushsa, rahbarlarga darhol xabar yuboradi."""
    if not item_ids:
        return
    try:
        async with pool.acquire() as conn:
            settings = await get_bot_settings(conn)
            if not settings["low_stock_alert_enabled"]:
                return

            rows = await conn.fetch(
                """
                SELECT i.id, i.sku, i.name, i.unit, i.min_stock_alert,
                       COALESCE(SUM(sb.quantity), 0) AS qty
                FROM items i
                LEFT JOIN stock_balances sb ON i.id = sb.item_id
                WHERE i.id = ANY($1::int[])
                GROUP BY i.id, i.sku, i.name, i.unit, i.min_stock_alert
                """,
                list(set(item_ids)),
            )

            low_items = [
                r for r in rows
                if float(r["min_stock_alert"] or 0) > 0 and float(r["qty"] or 0) <= float(r["min_stock_alert"])
            ]
            if not low_items:
                return

            chat_ids = await get_manager_chat_ids(conn)
            if not chat_ids:
                return

        lines = ["🚨 <b>OMBORDA ZAXIRA KAMAYDI!</b>\n"]
        for it in low_items:
            lines.append(
                f"⚠️ <code>[{it['sku']}]</code> <b>{it['name']}</b>\n"
                f"   Qolgan zaxira: <b>{float(it['qty']):g} {it['unit']}</b> "
                f"(Min. chegara: {float(it['min_stock_alert']):g} {it['unit']})"
            )
        lines.append("\n📦 O'z vaqtida yangi kirim qilishni unutmang!")
        msg_text = "\n".join(lines)

        for cid in chat_ids:
            try:
                await bot.send_message(cid, msg_text, parse_mode="HTML")
            except Exception as send_err:
                logging.warning(f"Low stock alert yuborilmadi ({cid}): {send_err}")
    except Exception as e:
        logging.error(f"check_and_notify_low_stock xatosi: {e}")


async def build_daily_report_text(conn) -> str:
    """Bugungi kun bo'yicha yakuniy moliyaviy, ishlab chiqarish, ombor va davomat hisobotini tuzadi."""
    today_uz = uz_today()
    today_str = today_uz.strftime("%d.%m.%Y")

    sales_today = await conn.fetchrow(
        """
        SELECT COUNT(*) AS cnt,
               COALESCE(SUM(total_amount), 0) AS total_rev,
               COALESCE(SUM(profit_amount), 0) AS total_prof
        FROM sales
        WHERE DATE(created_at) = $1
        """,
        today_uz,
    )
    cash_in_today = await conn.fetchval(
        "SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'IN' AND DATE(created_at) = $1",
        today_uz,
    )
    cash_out_today = await conn.fetchval(
        "SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'OUT' AND DATE(created_at) = $1",
        today_uz,
    )
    all_in = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'IN'")
    all_out = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'OUT'")
    total_debt = await conn.fetchval(
        "SELECT COALESCE(SUM(total_amount - paid_amount), 0) FROM sales WHERE total_amount > paid_amount"
    )
    cash_balance = float(all_in) - float(all_out)

    prod_today = await conn.fetchrow(
        """
        SELECT COUNT(*) AS batches,
               COALESCE(SUM(produced_qty), 0) AS good_qty,
               COALESCE(SUM(defect_qty), 0) AS bad_qty
        FROM production_orders
        WHERE DATE(completed_at) = $1
        """,
        today_uz,
    )

    emp_rows = await conn.fetch(
        """
        SELECT e.full_name, a.check_in, a.check_out
        FROM employees e
        LEFT JOIN attendance_logs a ON e.id = a.employee_id AND a.work_date = $1
        WHERE e.is_active = TRUE
        ORDER BY a.check_in ASC NULLS LAST
        """,
        today_uz,
    )
    present_cnt = sum(1 for r in emp_rows if r["check_in"])
    absent_names = [r["full_name"] for r in emp_rows if not r["check_in"]]

    low_rows = await conn.fetch(
        """
        SELECT i.sku, i.name, i.unit, i.min_stock_alert,
               COALESCE(SUM(sb.quantity), 0) AS qty
        FROM items i
        LEFT JOIN stock_balances sb ON i.id = sb.item_id
        GROUP BY i.id, i.sku, i.name, i.unit, i.min_stock_alert
        HAVING i.min_stock_alert > 0 AND COALESCE(SUM(sb.quantity), 0) <= i.min_stock_alert
        ORDER BY i.name ASC
        """
    )

    lines = [
        f"📊 <b>KUNLIK YAKUNIY HISOBOT ({today_str})</b>\n",
        "💰 <b>MOLIYA VA KASSA:</b>",
        f"• Bugungi savdo ({sales_today['cnt']} ta): <b>{float(sales_today['total_rev']):,.0f} so'm</b>",
        f"• Bugungi sof foyda: <b>+{float(sales_today['total_prof']):,.0f} so'm</b>",
        f"• Bugungi kassa kirimi: <b>{float(cash_in_today):,.0f} so'm</b>",
        f"• Bugungi kassa chiqimi: <b>{float(cash_out_today):,.0f} so'm</b>",
        f"• 💵 <b>Joriy kassa qoldig'i: {cash_balance:,.0f} so'm</b>",
        f"• ⏳ Mijozlar umumiy qarzi: <b>{float(total_debt):,.0f} so'm</b>\n",
        "🏭 <b>ISHLAB CHIQARISH (BUGUN):</b>",
        f"• Partiyalar: <b>{prod_today['batches']} ta</b> | Tayyor: <b>{float(prod_today['good_qty']):g}</b> | Brakk: <b>{float(prod_today['bad_qty']):g}</b>\n",
        "👥 <b>DAVOMAT:</b>",
        f"• Ishga kelganlar: <b>{present_cnt} / {len(emp_rows)} nafar</b>",
    ]
    if absent_names:
        lines.append(f"• Kelmaganlar: {', '.join(absent_names[:8])}")

    lines.append("\n📦 <b>OMBOR ZAXIRASI:</b>")
    if low_rows:
        for lr in low_rows:
            lines.append(
                f"⚠️ <code>[{lr['sku']}]</code> {lr['name']}: <b>{float(lr['qty']):g} {lr['unit']}</b> (min: {float(lr['min_stock_alert']):g})"
            )
    else:
        lines.append("✅ Barcha xomashyo va mahsulotlar yetarli.")

    return "\n".join(lines)


async def send_daily_report_to_managers(mark_sent_today: bool = False) -> int:
    """Kunlik hisobotni barcha rahbarlarga yuboradi va nechta odamga yuborilganini qaytaradi."""
    async with pool.acquire() as conn:
        if mark_sent_today:
            await conn.execute(
                "UPDATE bot_settings SET last_report_date = $1 WHERE id = 1",
                uz_today(),
            )
        report_text = await build_daily_report_text(conn)
        chat_ids = await get_manager_chat_ids(conn)

    sent_count = 0
    for cid in chat_ids:
        try:
            await bot.send_message(cid, report_text, parse_mode="HTML")
            sent_count += 1
        except Exception as e:
            logging.warning(f"Kunlik hisobot yuborilmadi ({cid}): {e}")
    return sent_count


async def daily_report_scheduler():
    """Har 30 soniyada O'zbekiston vaqtini tekshiradi va belgilangan soatda kunlik hisobot yuboradi."""
    await asyncio.sleep(5)
    while True:
        try:
            now_uz = uz_now()
            today_uz = now_uz.date()
            current_hhmm = now_uz.strftime("%H:%M")

            async with pool.acquire() as conn:
                row = await conn.fetchrow("SELECT * FROM bot_settings WHERE id = 1")
                if row and row["daily_report_enabled"]:
                    target_time = row["daily_report_time"] or "20:00"
                    last_date = row["last_report_date"]
                    if last_date != today_uz and current_hhmm >= target_time:
                        await send_daily_report_to_managers(mark_sent_today=True)
        except Exception as e:
            logging.error(f"daily_report_scheduler xatosi: {e}")
        await asyncio.sleep(30)


async def calc_unit_cost(conn, item_id: int) -> float:
    """BOM retsepturasi va oxirgi xomashyo narxi asosida 1 birlik tannarxni hisoblaydi."""
    recipes = await conn.fetch(
        """
        SELECT b.material_item_id, b.quantity_required, b.waste_percent,
               COALESCE((
                   SELECT unit_price FROM stock_movements
                   WHERE item_id = b.material_item_id AND movement_type = 'IN' AND unit_price > 0
                   ORDER BY id DESC LIMIT 1
               ), 0) AS last_price
        FROM bom_recipes b
        WHERE b.finished_item_id = $1
        """,
        item_id,
    )
    if recipes:
        total_cost = 0.0
        for r in recipes:
            qty_with_waste = float(r["quantity_required"]) * (1 + float(r["waste_percent"]) / 100.0)
            total_cost += qty_with_waste * float(r["last_price"])
        return round(total_cost, 2)

    direct_price = await conn.fetchval(
        """
        SELECT unit_price FROM stock_movements
        WHERE item_id = $1 AND movement_type = 'IN' AND unit_price > 0
        ORDER BY id DESC LIMIT 1
        """,
        item_id,
    )
    return float(direct_price or 0)


async def compute_payroll(conn, period_month: str):
    """Berilgan oy (YYYY-MM) uchun barcha faol xodimlarning oylik maoshini hisoblaydi."""
    year_str, month_str = period_month.split("-")
    year_num = int(year_str)
    month_num = int(month_str)

    employees = await conn.fetch(
        """
        SELECT id, full_name, phone, role, salary_type, base_rate
        FROM employees
        WHERE is_active = TRUE
        ORDER BY id ASC
        """
    )

    payroll_rows = []
    for emp in employees:
        emp_id = emp["id"]
        s_type = emp["salary_type"]
        rate = float(emp["base_rate"] or 0)

        att = await conn.fetchrow(
            """
            SELECT COUNT(*) AS days_count,
                   COALESCE(SUM(worked_minutes), 0) AS total_mins
            FROM attendance_logs
            WHERE employee_id = $1
              AND EXTRACT(YEAR FROM work_date) = $2
              AND EXTRACT(MONTH FROM work_date) = $3
            """,
            emp_id,
            year_num,
            month_num,
        )
        days_count = int(att["days_count"] or 0)
        total_mins = int(att["total_mins"] or 0)
        worked_hours = round(total_mins / 60.0, 2)

        produced_units = await conn.fetchval(
            """
            SELECT COALESCE(SUM(produced_qty), 0)
            FROM production_orders
            WHERE worker_id = $1
              AND EXTRACT(YEAR FROM completed_at) = $2
              AND EXTRACT(MONTH FROM completed_at) = $3
            """,
            emp_id,
            year_num,
            month_num,
        )
        produced_units = float(produced_units or 0)

        if s_type == "hourly":
            base_earned = round((total_mins / 60.0) * rate, 2)
            work_summary = f"{worked_hours} soat ({days_count} kun)"
        elif s_type == "fixed":
            base_earned = round((rate / 26.0) * days_count, 2) if days_count > 0 else 0.0
            work_summary = f"{days_count} / 26 kun"
        elif s_type == "piecework":
            base_earned = round(produced_units * rate, 2)
            work_summary = f"{produced_units:g} birlik mahsulot"
        else:
            base_earned = 0.0
            work_summary = f"{days_count} kun"

        txs = await conn.fetch(
            """
            SELECT tx_type, COALESCE(SUM(amount), 0) AS total
            FROM payroll_transactions
            WHERE employee_id = $1 AND period_month = $2
            GROUP BY tx_type
            """,
            emp_id,
            period_month,
        )
        tx_map = {t["tx_type"]: float(t["total"]) for t in txs}
        bonus = tx_map.get("bonus", 0.0)
        penalty = tx_map.get("penalty", 0.0)
        advance = tx_map.get("advance", 0.0)
        payout = tx_map.get("payout", 0.0)

        net_salary = round(base_earned + bonus - penalty, 2)
        remaining_due = round(max(0.0, net_salary - advance - payout), 2)

        payroll_rows.append({
            "employee_id": emp_id,
            "full_name": emp["full_name"],
            "phone": emp["phone"],
            "role": emp["role"],
            "salary_type": s_type,
            "base_rate": rate,
            "days_count": days_count,
            "worked_hours": worked_hours,
            "produced_units": produced_units,
            "work_summary": work_summary,
            "base_earned": base_earned,
            "bonus": bonus,
            "penalty": penalty,
            "advance": advance,
            "payout": payout,
            "net_salary": net_salary,
            "remaining_due": remaining_due,
        })

    return payroll_rows


# --- TELEGRAM BOT HANDLERLAR ---
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    tg_id = message.from_user.id
    emp = await get_employee(tg_id)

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
        f"Kerakli bo'limni tanlang:",
        reply_markup=main_menu(emp["role"]),
        parse_mode="HTML",
    )


@dp.message(F.location)
async def handle_location(message: types.Message):
    tg_id = message.from_user.id
    lat = message.location.latitude
    lon = message.location.longitude
    now = uz_now()
    today = uz_today()

    emp = await get_employee(tg_id)
    if not emp or not emp["is_active"]:
        return

    async with pool.acquire() as conn:
        log = await conn.fetchrow(
            "SELECT id, check_in, check_out FROM attendance_logs WHERE employee_id = $1 AND work_date = $2",
            emp["id"],
            today,
        )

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
                f"Vaqt: <b>{now.strftime('%H:%M')}</b>",
                parse_mode="HTML",
            )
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


@dp.message(F.text == "📲 Avto-hisobot sozlamalari")
async def cmd_auto_report_settings(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return

    settings = await get_bot_settings()
    text = (
        "📲 <b>AVTOMAT HISOBOT VA OGOHLANTIRISHLAR</b>\n\n"
        f"🕒 Kunlik hisobot vaqti: <b>{settings['daily_report_time']}</b> (Toshkent vaqti)\n"
        f"📅 Oxirgi yuborilgan sana: <b>{settings['last_report_date'] or 'Hali yuborilmagan'}</b>\n\n"
        "<i>Vaqtni o'zgartirish uchun buyruq yuboring:</i>\n"
        "<code>/hisobot_vaqti 20:00</code>"
    )
    await message.answer(text, reply_markup=settings_inline_kb(settings), parse_mode="HTML")


@dp.message(Command("hisobot_vaqti"))
async def cmd_set_report_time(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return
    try:
        _, raw_time = message.text.strip().split(" ", 1)
        parts = raw_time.strip().split(":")
        hh = int(parts[0])
        mm = int(parts[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("Vaqt xato")
        formatted = f"{hh:02d}:{mm:02d}"
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE bot_settings SET daily_report_time = $1 WHERE id = 1",
                formatted,
            )
        settings = await get_bot_settings()
        await message.answer(
            f"✅ Kunlik hisobot vaqti <b>{formatted}</b> ga o'zgartirildi!",
            reply_markup=settings_inline_kb(settings),
            parse_mode="HTML",
        )
    except Exception:
        await message.answer("❌ Format xato. Namuna: <code>/hisobot_vaqti 20:30</code>", parse_mode="HTML")


@dp.callback_query(F.data == "send_now_report")
async def cb_send_now_report(callback: types.CallbackQuery):
    emp = await get_employee(callback.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    await callback.answer("Hisobot tayyorlanmoqda...")
    async with pool.acquire() as conn:
        report_text = await build_daily_report_text(conn)
    await callback.message.answer(report_text, parse_mode="HTML")


@dp.callback_query(F.data == "toggle_daily_report")
async def cb_toggle_daily(callback: types.CallbackQuery):
    emp = await get_employee(callback.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE bot_settings SET daily_report_enabled = NOT daily_report_enabled WHERE id = 1"
        )
    settings = await get_bot_settings()
    await callback.message.edit_reply_markup(reply_markup=settings_inline_kb(settings))
    await callback.answer("Kunlik hisobot holati yangilandi!")


@dp.callback_query(F.data == "toggle_low_stock")
async def cb_toggle_low_stock(callback: types.CallbackQuery):
    emp = await get_employee(callback.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE bot_settings SET low_stock_alert_enabled = NOT low_stock_alert_enabled WHERE id = 1"
        )
    settings = await get_bot_settings()
    await callback.message.edit_reply_markup(reply_markup=settings_inline_kb(settings))
    await callback.answer("Ombor ogohlantirishi yangilandi!")


@dp.message(F.text == "📊 Mening davomatim va oyligim")
async def my_stats(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp:
        return

    period_month = uz_today().strftime("%Y-%m")
    async with pool.acquire() as conn:
        rows = await compute_payroll(conn, period_month)

    me = next((r for r in rows if r["employee_id"] == emp["id"]), None)
    if not me:
        return

    await message.answer(
        f"👤 <b>{me['full_name']}</b> ({period_month})\n\n"
        f"📅 Ish ko'rsatkichi: <b>{me['work_summary']}</b>\n"
        f"💰 Stavka: <b>{me['base_rate']:,.0f} so'm</b> ({me['salary_type']})\n"
        f"💵 Asosiy hisoblangan: <b>{me['base_earned']:,.0f} so'm</b>\n"
        f"🎁 Mukofot: <b>+{me['bonus']:,.0f} so'm</b> | ⚠️ Jarima: <b>-{me['penalty']:,.0f} so'm</b>\n"
        f"💸 Olingan avans/to'lov: <b>{me['advance'] + me['payout']:,.0f} so'm</b>\n"
        f"✅ <b>Qo'lga tegadigan qoldiq: {me['remaining_due']:,.0f} so'm</b>",
        parse_mode="HTML",
    )


@dp.message(F.text == "📋 Bugungi davomat (Rahbar)")
async def today_report(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return

    today_uz = uz_today()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT e.full_name, a.check_in, a.check_out
            FROM employees e
            LEFT JOIN attendance_logs a ON e.id = a.employee_id AND a.work_date = $1
            WHERE e.is_active = TRUE
            ORDER BY a.check_in ASC NULLS LAST
            """,
            today_uz,
        )

    lines = [f"📋 <b>Bugungi davomat ({today_uz.strftime('%d.%m.%Y')}):</b>\n"]
    for r in rows:
        if r["check_in"]:
            in_t = r["check_in"].strftime("%H:%M")
            out_t = r["check_out"].strftime("%H:%M") if r["check_out"] else "ishda..."
            lines.append(f"✅ {r['full_name']} — {in_t} / {out_t}")
        else:
            lines.append(f"❌ {r['full_name']} — kelmagan")

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(F.text == "💵 Oylik hisob-kitob (Rahbar)")
async def payroll_report_cmd(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return

    period_month = uz_today().strftime("%Y-%m")
    async with pool.acquire() as conn:
        rows = await compute_payroll(conn, period_month)

    total_net = sum(r["net_salary"] for r in rows)
    total_rem = sum(r["remaining_due"] for r in rows)

    lines = [f"💵 <b>OYLIK HISOB-KITOB ({period_month})</b>\n"]
    for r in rows:
        lines.append(
            f"👤 <b>{r['full_name']}</b> ({r['work_summary']})\n"
            f"   Jami: <b>{r['net_salary']:,.0f}</b> | Avans: {r['advance']:,.0f} | Qoldiq: <b>{r['remaining_due']:,.0f} so'm</b>"
        )
    lines.append(f"\n📊 <b>Jami hisoblangan:</b> {total_net:,.0f} so'm")
    lines.append(f"⏳ <b>To'lanishi kerak qoldiq:</b> {total_rem:,.0f} so'm")

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(F.text == "💰 Kassa va Sotuv hisoboti")
async def finance_report_cmd(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return

    async with pool.acquire() as conn:
        cash_in = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'IN'")
        cash_out = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'OUT'")
        total_sales = await conn.fetchval("SELECT COALESCE(SUM(total_amount), 0) FROM sales")
        gross_profit = await conn.fetchval("SELECT COALESCE(SUM(profit_amount), 0) FROM sales")
        total_debt = await conn.fetchval("SELECT COALESCE(SUM(total_amount - paid_amount), 0) FROM sales WHERE total_amount > paid_amount")

    balance = float(cash_in) - float(cash_out)
    net_profit = float(gross_profit) - float(cash_out)
    await message.answer(
        f"💰 <b>MOLIYA VA KASSA HOLATI</b>\n\n"
        f"💵 Kassadagi qoldiq: <b>{balance:,.0f} so'm</b>\n"
        f"🛒 Jami sotuvlar: <b>{float(total_sales):,.0f} so'm</b>\n"
        f"📈 Yalpi foyda (sotuv - tannarx): <b>{float(gross_profit):,.0f} so'm</b>\n"
        f"📉 Jami xarajatlar: <b>{float(cash_out):,.0f} so'm</b>\n"
        f"💎 Sof foyda: <b>{net_profit:,.0f} so'm</b>\n"
        f"⏳ Mijozlar qarzi (Nasiya): <b>{float(total_debt):,.0f} so'm</b>",
        parse_mode="HTML",
    )


@dp.message(F.text == "📦 Ombor qoldig'i")
async def warehouse_stock(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager", "storekeeper"):
        return

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT i.sku, i.name, i.item_type, i.unit, i.min_stock_alert,
                   COALESCE(SUM(sb.quantity), 0) AS total_qty
            FROM items i
            LEFT JOIN stock_balances sb ON i.id = sb.item_id
            GROUP BY i.id, i.sku, i.name, i.item_type, i.unit, i.min_stock_alert
            ORDER BY i.item_type DESC, i.name ASC
            """
        )

    if not rows:
        await message.answer(
            "📦 Omborda hali mahsulotlar katalogi bo'sh.\n"
            "Qo'shish uchun <b>🏭 Ombor va Ishlab chiqarish</b> tugmasini bosing.",
            parse_mode="HTML",
        )
        return

    type_labels = {
        "raw_material": "🧱 Xomashyo",
        "semi_finished": "⚙️ Yarim tayyor",
        "finished": "✅ Tayyor mahsulot",
    }
    lines = ["📦 <b>OMBOR QOLDIG'I:</b>\n"]
    for r in rows:
        warn = " ⚠️ KAM!" if r["total_qty"] <= r["min_stock_alert"] and r["min_stock_alert"] > 0 else ""
        t_lbl = type_labels.get(r["item_type"], r["item_type"])
        lines.append(
            f"• <code>[{r['sku']}]</code> <b>{r['name']}</b> ({t_lbl}): "
            f"<b>{float(r['total_qty']):g} {r['unit']}</b>{warn}"
        )

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(F.text == "🏭 Ombor va Ishlab chiqarish")
async def warehouse_help(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager", "storekeeper"):
        return

    text = (
        "🏭 <b>OMBOR VA ISHLAB CHIQARISH BUYRUQLARI</b>\n\n"
        "<b>1. Yangi xomashyo yoki mahsulot yaratish:</b>\n"
        "<code>/add_item ARTIKUL | Nomi | Turi | O'lchov | Min_qoldiq</code>\n"
        "<i>Namuna:</i>\n"
        "<code>/add_item XM-01 | Makkajo'xori doni | raw_material | kg | 50</code>\n"
        "<code>/add_item TM-01 | Popkorn Qadoq 100g | finished | dona | 100</code>\n\n"
        "<b>2. Omborga kirim qilish:</b>\n"
        "<code>/kirim XM-01 | 500 | 8500</code>\n\n"
        "<b>3. Retseptura (BOM) bog'lash:</b>\n"
        "<code>/bom TM-01 | XM-01 | 0.1 | 2</code>\n\n"
        "<b>4. Ishlab chiqarishni qayd etish:</b>\n"
        "<code>/ishlab_chiqar TM-01 | 200 | 3</code>"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("add_item"))
async def cmd_add_item(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager", "storekeeper"):
        return
    try:
        _, raw = message.text.split(" ", 1)
        sku, name, item_type, unit, min_alert = [x.strip() for x in raw.split("|")]
        if item_type not in ("raw_material", "semi_finished", "finished"):
            raise ValueError("Tur xato")
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO items (sku, name, item_type, unit, min_stock_alert)
                VALUES ($1, $2, $3, $4, $5)
                """,
                sku.upper(),
                name,
                item_type,
                unit,
                float(min_alert),
            )
        await message.answer(f"✅ Katalogga qo'shildi: <code>[{sku.upper()}]</code> <b>{name}</b>", parse_mode="HTML")
    except Exception as e:
        await message.answer(f"❌ Xato: {e}", parse_mode="HTML")


@dp.message(Command("kirim"))
async def cmd_stock_in(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager", "storekeeper"):
        return
    try:
        _, raw = message.text.split(" ", 1)
        sku, qty_str, price_str = [x.strip() for x in raw.split("|")]
        qty = float(qty_str)
        price = float(price_str)
        async with pool.acquire() as conn:
            item = await conn.fetchrow("SELECT id, name, unit FROM items WHERE sku = $1", sku.upper())
            if not item:
                await message.answer(f"❌ <code>{sku.upper()}</code> artikuli topilmadi.", parse_mode="HTML")
                return
            await conn.execute(
                """
                INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, unit_price, reference_type, created_by)
                VALUES (1, $1, 'IN', $2, $3, 'purchase', $4)
                """,
                item["id"],
                qty,
                price,
                emp["id"],
            )
            new_bal = await conn.fetchval(
                "SELECT quantity FROM stock_balances WHERE warehouse_id = 1 AND item_id = $1",
                item["id"],
            )
        await message.answer(
            f"📥 <b>Kirim qilindi:</b> {item['name']}\n"
            f"➕ Qo'shildi: <b>{qty:g} {item['unit']}</b>\n"
            f"📦 Joriy qoldiq: <b>{float(new_bal):g} {item['unit']}</b>",
            parse_mode="HTML",
        )
    except Exception as e:
        await message.answer(f"❌ Xato: {e}", parse_mode="HTML")


@dp.message(Command("bom"))
async def cmd_add_bom(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return
    try:
        _, raw = message.text.split(" ", 1)
        fin_sku, mat_sku, req_qty, waste = [x.strip() for x in raw.split("|")]
        async with pool.acquire() as conn:
            fin = await conn.fetchrow("SELECT id, name FROM items WHERE sku = $1", fin_sku.upper())
            mat = await conn.fetchrow("SELECT id, name, unit FROM items WHERE sku = $1", mat_sku.upper())
            if not fin or not mat:
                await message.answer("❌ Tayyor mahsulot yoki xomashyo artikuli topilmadi.")
                return
            await conn.execute(
                """
                INSERT INTO bom_recipes (finished_item_id, material_item_id, quantity_required, waste_percent)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (finished_item_id, material_item_id)
                DO UPDATE SET quantity_required = $3, waste_percent = $4
                """,
                fin["id"],
                mat["id"],
                float(req_qty),
                float(waste),
            )
        await message.answer(
            f"🔗 <b>Retseptura saqlandi!</b>\n"
            f"1 birlik <b>{fin['name']}</b> uchun → <b>{req_qty} {mat['unit']} {mat['name']}</b> (+{waste}% yo'qotish).",
            parse_mode="HTML",
        )
    except Exception as e:
        await message.answer(f"❌ Xato: {e}", parse_mode="HTML")


@dp.message(Command("ishlab_chiqar"))
async def cmd_produce(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager", "storekeeper"):
        return
    try:
        _, raw = message.text.split(" ", 1)
        parts = [x.strip() for x in raw.split("|")]
        fin_sku = parts[0].upper()
        produced_qty = float(parts[1])
        defect_qty = float(parts[2]) if len(parts) > 2 else 0.0
        total_processed = produced_qty + defect_qty
        now_uz = uz_now()
        deducted_ids = []

        async with pool.acquire() as conn:
            async with conn.transaction():
                fin = await conn.fetchrow("SELECT id, name, unit FROM items WHERE sku = $1", fin_sku)
                if not fin:
                    await message.answer(f"❌ <code>{fin_sku}</code> mahsuloti topilmadi.", parse_mode="HTML")
                    return

                recipes = await conn.fetch(
                    """
                    SELECT b.material_item_id, b.quantity_required, b.waste_percent, i.name, i.unit
                    FROM bom_recipes b
                    JOIN items i ON b.material_item_id = i.id
                    WHERE b.finished_item_id = $1
                    """,
                    fin["id"],
                )
                if not recipes:
                    await message.answer(
                        f"⚠️ <b>{fin['name']}</b> uchun retseptura (/bom) kiritilmagan!",
                        parse_mode="HTML",
                    )
                    return

                order_num = f"PRD-{now_uz.strftime('%Y%m%d%H%M%S')}"
                order_id = await conn.fetchval(
                    """
                    INSERT INTO production_orders (order_number, finished_item_id, planned_qty, produced_qty, defect_qty, status, supervisor_id, worker_id, started_at, completed_at)
                    VALUES ($1, $2, $3, $4, $5, 'completed', $6, $6, $7, $7)
                    RETURNING id
                    """,
                    order_num,
                    fin["id"],
                    total_processed,
                    produced_qty,
                    defect_qty,
                    emp["id"],
                    now_uz,
                )

                deducted_lines = []
                for r in recipes:
                    needed = total_processed * float(r["quantity_required"]) * (1 + float(r["waste_percent"]) / 100.0)
                    needed = round(needed, 4)
                    deducted_ids.append(r["material_item_id"])
                    await conn.execute(
                        """
                        INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, reference_type, reference_id, created_by)
                        VALUES (1, $1, 'PRODUCTION_OUT', $2, 'production_order', $3, $4)
                        """,
                        r["material_item_id"],
                        needed,
                        order_id,
                        emp["id"],
                    )
                    deducted_lines.append(f"  ➖ {r['name']}: <b>{needed:g} {r['unit']}</b>")

                if produced_qty > 0:
                    await conn.execute(
                        """
                        INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, reference_type, reference_id, created_by)
                        VALUES (1, $1, 'PRODUCTION_IN', $2, 'production_order', $3, $4)
                        """,
                        fin["id"],
                        produced_qty,
                        order_id,
                        emp["id"],
                    )

        report = (
            f"🏭 <b>Ishlab chiqarish yakunlandi!</b> (<code>{order_num}</code>)\n\n"
            f"✅ Tayyor mahsulot: <b>{fin['name']} — +{produced_qty:g} {fin['unit']}</b>\n"
            f"🗑 Brakk: <b>{defect_qty:g} {fin['unit']}</b>\n\n"
            f"📉 <b>Ombordan avtomat ayrilgan xomashyolar:</b>\n" + "\n".join(deducted_lines)
        )
        await message.answer(report, parse_mode="HTML")
        asyncio.create_task(check_and_notify_low_stock(deducted_ids))
    except Exception as e:
        await message.answer(f"❌ Xato: {e}", parse_mode="HTML")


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
        await message.answer(f"✅ Xodim <b>{full_name}</b> ({role}) bazaga qo'shildi!", parse_mode="HTML")
    except Exception:
        await message.answer(
            "❌ Format xato. Namuna:\n"
            "<code>/add_emp Ali Valiyev | 998901234567 | 555666777 | worker | hourly | 25000</code>",
            parse_mode="HTML",
        )


# --- WEB DASHBOARD & REST API ---
def check_auth(request: web.Request) -> bool:
    pin = request.headers.get("X-Admin-Pin") or request.query.get("pin")
    return pin == WEB_PIN


async def serve_dashboard(request: web.Request):
    html_path = os.path.join(os.path.dirname(__file__), "index.html")
    if os.path.exists(html_path):
        return web.FileResponse(html_path)
    return web.Response(text="index.html topilmadi", status=404)


async def api_overview(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Noto'g'ri PIN kod"}, status=401)

    today_uz = uz_today()
    period_month = request.query.get("month") or today_uz.strftime("%Y-%m")

    async with pool.acquire() as conn:
        employees = await conn.fetch(
            """
            SELECT e.id, e.full_name, e.phone, e.telegram_id, e.role, e.salary_type, e.base_rate,
                   a.check_in, a.check_out, a.worked_minutes
            FROM employees e
            LEFT JOIN attendance_logs a ON e.id = a.employee_id AND a.work_date = $1
            WHERE e.is_active = TRUE
            ORDER BY e.id ASC
            """,
            today_uz,
        )
        items = await conn.fetch(
            """
            SELECT i.id, i.sku, i.name, i.item_type, i.unit, i.min_stock_alert,
                   COALESCE(SUM(sb.quantity), 0) AS quantity
            FROM items i
            LEFT JOIN stock_balances sb ON i.id = sb.item_id
            GROUP BY i.id, i.sku, i.name, i.item_type, i.unit, i.min_stock_alert
            ORDER BY i.item_type DESC, i.name ASC
            """
        )
        recipes = await conn.fetch(
            """
            SELECT b.id, f.sku AS fin_sku, f.name AS fin_name, f.unit AS fin_unit,
                   m.sku AS mat_sku, m.name AS mat_name, m.unit AS mat_unit,
                   b.quantity_required, b.waste_percent
            FROM bom_recipes b
            JOIN items f ON b.finished_item_id = f.id
            JOIN items m ON b.material_item_id = m.id
            ORDER BY f.name ASC
            """
        )
        orders = await conn.fetch(
            """
            SELECT p.order_number, i.name AS item_name, i.unit, p.produced_qty, p.defect_qty, p.completed_at,
                   e.full_name AS worker_name
            FROM production_orders p
            JOIN items i ON p.finished_item_id = i.id
            LEFT JOIN employees e ON p.worker_id = e.id
            ORDER BY p.id DESC LIMIT 15
            """
        )
        sales_rows = await conn.fetch(
            """
            SELECT s.id, s.sale_number, i.name AS item_name, i.unit, s.customer_name,
                   s.quantity, s.unit_price, s.total_amount, s.cost_amount, s.profit_amount,
                   s.payment_type, s.paid_amount, s.created_at
            FROM sales s
            JOIN items i ON s.item_id = i.id
            ORDER BY s.id DESC LIMIT 25
            """
        )
        cash_rows = await conn.fetch(
            """
            SELECT id, tx_type, category, payment_method, amount, description, created_at
            FROM cash_transactions
            ORDER BY id DESC LIMIT 25
            """
        )
        payroll_rows = await compute_payroll(conn, period_month)
        payroll_txs = await conn.fetch(
            """
            SELECT pt.id, e.full_name, pt.period_month, pt.tx_type, pt.amount, pt.payment_method, pt.note, pt.created_at
            FROM payroll_transactions pt
            JOIN employees e ON pt.employee_id = e.id
            WHERE pt.period_month = $1
            ORDER BY pt.id DESC LIMIT 30
            """,
            period_month,
        )
        settings = await get_bot_settings(conn)

        cash_in = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'IN'")
        cash_out = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'OUT'")
        total_sales = await conn.fetchval("SELECT COALESCE(SUM(total_amount), 0) FROM sales")
        gross_profit = await conn.fetchval("SELECT COALESCE(SUM(profit_amount), 0) FROM sales")
        total_debt = await conn.fetchval("SELECT COALESCE(SUM(total_amount - paid_amount), 0) FROM sales WHERE total_amount > paid_amount")

    emp_list = []
    for e in employees:
        emp_list.append({
            "id": e["id"],
            "full_name": e["full_name"],
            "phone": e["phone"],
            "telegram_id": e["telegram_id"],
            "role": e["role"],
            "salary_type": e["salary_type"],
            "base_rate": float(e["base_rate"] or 0),
            "check_in": e["check_in"].strftime("%H:%M") if e["check_in"] else None,
            "check_out": e["check_out"].strftime("%H:%M") if e["check_out"] else None,
            "worked_minutes": e["worked_minutes"] or 0,
        })

    item_list = []
    for it in items:
        item_list.append({
            "id": it["id"],
            "sku": it["sku"],
            "name": it["name"],
            "item_type": it["item_type"],
            "unit": it["unit"],
            "min_stock_alert": float(it["min_stock_alert"] or 0),
            "quantity": float(it["quantity"] or 0),
        })

    rec_list = [dict(r) for r in recipes]
    for r in rec_list:
        r["quantity_required"] = float(r["quantity_required"])
        r["waste_percent"] = float(r["waste_percent"])

    ord_list = []
    for o in orders:
        ord_list.append({
            "order_number": o["order_number"],
            "item_name": o["item_name"],
            "unit": o["unit"],
            "produced_qty": float(o["produced_qty"]),
            "defect_qty": float(o["defect_qty"]),
            "worker_name": o["worker_name"] or "—",
            "completed_at": o["completed_at"].strftime("%d.%m %H:%M") if o["completed_at"] else "",
        })

    sales_list = []
    for s in sales_rows:
        sales_list.append({
            "id": s["id"],
            "sale_number": s["sale_number"],
            "item_name": s["item_name"],
            "unit": s["unit"],
            "customer_name": s["customer_name"],
            "quantity": float(s["quantity"]),
            "unit_price": float(s["unit_price"]),
            "total_amount": float(s["total_amount"]),
            "cost_amount": float(s["cost_amount"]),
            "profit_amount": float(s["profit_amount"]),
            "payment_type": s["payment_type"],
            "paid_amount": float(s["paid_amount"]),
            "debt_amount": max(0.0, float(s["total_amount"]) - float(s["paid_amount"])),
            "created_at": s["created_at"].strftime("%d.%m %H:%M") if s["created_at"] else "",
        })

    cash_list = []
    for c in cash_rows:
        cash_list.append({
            "id": c["id"],
            "tx_type": c["tx_type"],
            "category": c["category"],
            "payment_method": c["payment_method"],
            "amount": float(c["amount"]),
            "description": c["description"] or "",
            "created_at": c["created_at"].strftime("%d.%m %H:%M") if c["created_at"] else "",
        })

    ptx_list = []
    for pt in payroll_txs:
        ptx_list.append({
            "id": pt["id"],
            "full_name": pt["full_name"],
            "period_month": pt["period_month"],
            "tx_type": pt["tx_type"],
            "amount": float(pt["amount"]),
            "payment_method": pt["payment_method"],
            "note": pt["note"] or "",
            "created_at": pt["created_at"].strftime("%d.%m %H:%M") if pt["created_at"] else "",
        })

    finance_summary = {
        "cash_balance": float(cash_in) - float(cash_out),
        "cash_in": float(cash_in),
        "cash_out": float(cash_out),
        "total_sales": float(total_sales),
        "gross_profit": float(gross_profit),
        "net_profit": float(gross_profit) - float(cash_out),
        "total_debt": float(total_debt),
    }

    return web.json_response({
        "period_month": period_month,
        "employees": emp_list,
        "items": item_list,
        "recipes": rec_list,
        "orders": ord_list,
        "sales": sales_list,
        "cash_transactions": cash_list,
        "finance": finance_summary,
        "payroll": payroll_rows,
        "payroll_transactions": ptx_list,
        "bot_settings": settings,
    })


async def api_save_settings(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        daily_enabled = bool(data.get("daily_report_enabled", True))
        low_enabled = bool(data.get("low_stock_alert_enabled", True))
        raw_time = (data.get("daily_report_time") or "20:00").strip()
        hh, mm = [int(x) for x in raw_time.split(":")[:2]]
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("Vaqt noto'g'ri")
        formatted_time = f"{hh:02d}:{mm:02d}"

        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE bot_settings
                SET daily_report_enabled = $1,
                    daily_report_time = $2,
                    low_stock_alert_enabled = $3
                WHERE id = 1
                """,
                daily_enabled,
                formatted_time,
                low_enabled,
            )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_send_test_report(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    try:
        sent = await send_daily_report_to_managers(mark_sent_today=False)
        return web.json_response({"ok": True, "sent_count": sent})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_add_employee(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO employees (full_name, phone, telegram_id, role, salary_type, base_rate)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                data["full_name"].strip(),
                data["phone"].strip(),
                int(data["telegram_id"]),
                data["role"],
                data["salary_type"],
                float(data["base_rate"]),
            )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_add_item(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO items (sku, name, item_type, unit, min_stock_alert)
                VALUES ($1, $2, $3, $4, $5)
                """,
                data["sku"].strip().upper(),
                data["name"].strip(),
                data["item_type"],
                data["unit"].strip(),
                float(data.get("min_stock_alert", 0)),
            )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_stock_in(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, unit_price, reference_type)
                VALUES (1, $1, 'IN', $2, $3, 'purchase_web')
                """,
                int(data["item_id"]),
                float(data["quantity"]),
                float(data.get("unit_price", 0)),
            )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_add_bom(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO bom_recipes (finished_item_id, material_item_id, quantity_required, waste_percent)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (finished_item_id, material_item_id)
                DO UPDATE SET quantity_required = $3, waste_percent = $4
                """,
                int(data["finished_item_id"]),
                int(data["material_item_id"]),
                float(data["quantity_required"]),
                float(data.get("waste_percent", 0)),
            )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_produce(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        fin_id = int(data["finished_item_id"])
        produced_qty = float(data["produced_qty"])
        defect_qty = float(data.get("defect_qty", 0))
        worker_raw = data.get("worker_id")
        worker_id = int(worker_raw) if worker_raw else None
        total_processed = produced_qty + defect_qty
        now_uz = uz_now()
        deducted_ids = []

        async with pool.acquire() as conn:
            async with conn.transaction():
                recipes = await conn.fetch(
                    "SELECT material_item_id, quantity_required, waste_percent FROM bom_recipes WHERE finished_item_id = $1",
                    fin_id,
                )
                if not recipes:
                    return web.json_response({"error": "Ushbu mahsulotga retseptura (BOM) biriktirilmagan!"}, status=400)

                order_num = f"PRD-{now_uz.strftime('%Y%m%d%H%M%S')}"
                order_id = await conn.fetchval(
                    """
                    INSERT INTO production_orders (order_number, finished_item_id, planned_qty, produced_qty, defect_qty, status, worker_id, started_at, completed_at)
                    VALUES ($1, $2, $3, $4, $5, 'completed', $6, $7, $7)
                    RETURNING id
                    """,
                    order_num,
                    fin_id,
                    total_processed,
                    produced_qty,
                    defect_qty,
                    worker_id,
                    now_uz,
                )

                for r in recipes:
                    needed = round(total_processed * float(r["quantity_required"]) * (1 + float(r["waste_percent"]) / 100.0), 4)
                    deducted_ids.append(r["material_item_id"])
                    await conn.execute(
                        """
                        INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, reference_type, reference_id)
                        VALUES (1, $1, 'PRODUCTION_OUT', $2, 'production_order', $3)
                        """,
                        r["material_item_id"],
                        needed,
                        order_id,
                    )

                if produced_qty > 0:
                    await conn.execute(
                        """
                        INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, reference_type, reference_id)
                        VALUES (1, $1, 'PRODUCTION_IN', $2, 'production_order', $3)
                        """,
                        fin_id,
                        produced_qty,
                        order_id,
                    )

        asyncio.create_task(check_and_notify_low_stock(deducted_ids))
        return web.json_response({"ok": True, "order_number": order_num})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


# --- SOTUV VA MOLIYA API ---
async def api_sell(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        item_id = int(data["item_id"])
        qty = float(data["quantity"])
        unit_price = float(data["unit_price"])
        payment_type = data.get("payment_type", "naqd")
        customer_name = (data.get("customer_name") or "").strip() or "Naqd mijoz"
        now_uz = uz_now()

        if qty <= 0 or unit_price < 0:
            return web.json_response({"error": "Miqdor va narx musbat bo'lishi kerak"}, status=400)

        async with pool.acquire() as conn:
            async with conn.transaction():
                item = await conn.fetchrow("SELECT id, name, unit FROM items WHERE id = $1", item_id)
                if not item:
                    return web.json_response({"error": "Mahsulot topilmadi"}, status=404)

                avail = await conn.fetchval(
                    "SELECT COALESCE(SUM(quantity), 0) FROM stock_balances WHERE item_id = $1",
                    item_id,
                )
                if float(avail) < qty:
                    return web.json_response(
                        {"error": f"Omborda yetarli qoldiq yo'q! Mavjud: {float(avail):g} {item['unit']}"},
                        status=400,
                    )

                unit_cost = await calc_unit_cost(conn, item_id)
                total_amount = round(qty * unit_price, 2)
                cost_amount = round(qty * unit_cost, 2)
                profit_amount = round(total_amount - cost_amount, 2)
                paid_amount = 0.0 if payment_type == "nasiya" else total_amount
                sale_num = f"SAL-{now_uz.strftime('%Y%m%d%H%M%S')}"

                sale_id = await conn.fetchval(
                    """
                    INSERT INTO sales (sale_number, item_id, customer_name, quantity, unit_price, total_amount, cost_amount, profit_amount, payment_type, paid_amount, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                    RETURNING id
                    """,
                    sale_num,
                    item_id,
                    customer_name,
                    qty,
                    unit_price,
                    total_amount,
                    cost_amount,
                    profit_amount,
                    payment_type,
                    paid_amount,
                    now_uz,
                )

                await conn.execute(
                    """
                    INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, unit_price, reference_type, reference_id)
                    VALUES (1, $1, 'SALE_OUT', $2, $3, 'sale', $4)
                    """,
                    item_id,
                    qty,
                    unit_price,
                    sale_id,
                )

                if paid_amount > 0:
                    await conn.execute(
                        """
                        INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description, created_at)
                        VALUES ('IN', 'Sotuv tushumi', $1, $2, $3, $4)
                        """,
                        payment_type,
                        paid_amount,
                        f"{sale_num}: {item['name']} ({qty:g} {item['unit']}) — {customer_name}",
                        now_uz,
                    )

        asyncio.create_task(check_and_notify_low_stock([item_id]))
        return web.json_response({
            "ok": True,
            "sale_number": sale_num,
            "profit_amount": profit_amount,
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_expense(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        tx_type = data.get("tx_type", "OUT")
        category = (data.get("category") or "Boshqa xarajat").strip()
        payment_method = data.get("payment_method", "naqd")
        amount = float(data["amount"])
        description = (data.get("description") or "").strip()
        now_uz = uz_now()

        if amount <= 0:
            return web.json_response({"error": "Summa musbat bo'lishi kerak"}, status=400)

        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description, created_at)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                tx_type,
                category,
                payment_method,
                amount,
                description,
                now_uz,
            )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_pay_debt(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        sale_id = int(data["sale_id"])
        method = data.get("payment_method", "naqd")
        now_uz = uz_now()
        async with pool.acquire() as conn:
            async with conn.transaction():
                sale = await conn.fetchrow(
                    "SELECT sale_number, customer_name, total_amount, paid_amount FROM sales WHERE id = $1",
                    sale_id,
                )
                if not sale:
                    return web.json_response({"error": "Sotuv topilmadi"}, status=404)
                debt = float(sale["total_amount"]) - float(sale["paid_amount"])
                if debt <= 0:
                    return web.json_response({"error": "Bu sotuvda qarz qolmagan"}, status=400)

                await conn.execute(
                    "UPDATE sales SET paid_amount = total_amount WHERE id = $1",
                    sale_id,
                )
                await conn.execute(
                    """
                    INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description, created_at)
                    VALUES ('IN', 'Nasiya qarz tolovi', $1, $2, $3, $4)
                    """,
                    method,
                    debt,
                    f"{sale['sale_number']} ({sale['customer_name']}) qarzi yopildi",
                    now_uz,
                )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


# --- OYLIK MAOSH (PAYROLL) API ---
async def api_payroll_tx(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        employee_id = int(data["employee_id"])
        period_month = (data.get("period_month") or uz_today().strftime("%Y-%m")).strip()
        tx_type = data["tx_type"]
        amount = float(data["amount"])
        payment_method = data.get("payment_method", "naqd")
        note = (data.get("note") or "").strip()
        deduct_cash = bool(data.get("deduct_cash", True))
        now_uz = uz_now()

        if tx_type not in ("advance", "bonus", "penalty", "payout"):
            return web.json_response({"error": "Noto'g'ri operatsiya turi"}, status=400)
        if amount <= 0:
            return web.json_response({"error": "Summa musbat bo'lishi kerak"}, status=400)

        type_names = {
            "advance": "Avans berildi",
            "bonus": "Mukofot yozildi",
            "penalty": "Jarima ushlandi",
            "payout": "Oylik maosh to'landi",
        }

        async with pool.acquire() as conn:
            async with conn.transaction():
                emp_name = await conn.fetchval("SELECT full_name FROM employees WHERE id = $1", employee_id)
                if not emp_name:
                    return web.json_response({"error": "Xodim topilmadi"}, status=404)

                await conn.execute(
                    """
                    INSERT INTO payroll_transactions (employee_id, period_month, tx_type, amount, payment_method, note, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                    employee_id,
                    period_month,
                    tx_type,
                    amount,
                    payment_method,
                    note,
                    now_uz,
                )

                if tx_type in ("advance", "payout") and deduct_cash:
                    desc = f"{emp_name} ({period_month}) — {type_names[tx_type]}"
                    if note:
                        desc += f" ({note})"
                    await conn.execute(
                        """
                        INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description, created_at)
                        VALUES ('OUT', 'Oylik va avans', $1, $2, $3, $4)
                        """,
                        payment_method,
                        amount,
                        desc,
                        now_uz,
                    )

        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", serve_dashboard)
    app.router.add_get("/api/overview", api_overview)
    app.router.add_post("/api/employees", api_add_employee)
    app.router.add_post("/api/items", api_add_item)
    app.router.add_post("/api/stock-in", api_stock_in)
    app.router.add_post("/api/bom", api_add_bom)
    app.router.add_post("/api/produce", api_produce)
    app.router.add_post("/api/sell", api_sell)
    app.router.add_post("/api/expense", api_expense)
    app.router.add_post("/api/pay-debt", api_pay_debt)
    app.router.add_post("/api/payroll/tx", api_payroll_tx)
    app.router.add_post("/api/settings", api_save_settings)
    app.router.add_post("/api/report/test", api_send_test_report)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    await init_db()
    await start_web_server()
    asyncio.create_task(daily_report_scheduler())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
