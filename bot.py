import os
import io
import csv
import json
import math
import asyncio
import logging
from datetime import datetime, date, timedelta, timezone

import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, BufferedInputFile

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)
WEB_PIN = (os.environ.get("WEB_PIN") or str(ADMIN_ID)).strip()

UZ_TZ = timezone(timedelta(hours=5))


def uz_now() -> datetime:
    return datetime.now(UZ_TZ)


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


async def get_settings_map(conn) -> dict:
    rows = await conn.fetch("SELECT key, value FROM bot_settings")
    return {r["key"]: r["value"] for r in rows}


async def set_setting(conn, key: str, value: str):
    await conn.execute(
        """
        INSERT INTO bot_settings (key, value)
        VALUES ($1, $2)
        ON CONFLICT (key) DO UPDATE SET value = $2
        """,
        key,
        value,
    )


def main_menu(role: str) -> ReplyKeyboardMarkup:
    buttons = [
        [KeyboardButton(text="📍 Ishga keldim / Ketdim", request_location=True)],
        [KeyboardButton(text="📊 Mening davomatim va oyligim")],
    ]
    if role in ("admin", "manager", "storekeeper"):
        buttons.append([
            KeyboardButton(text="📦 Ombor qoldig'i"),
            KeyboardButton(text="🏭 Ombor va Ishlab chiqarish"),
        ])
    if role in ("admin", "manager"):
        buttons.append([
            KeyboardButton(text="💰 Kassa va Sotuv hisoboti"),
            KeyboardButton(text="💵 Oylik hisob-kitob (Rahbar)"),
        ])
        buttons.append([
            KeyboardButton(text="📋 Bugungi davomat (Rahbar)"),
            KeyboardButton(text="📈 Kunlik yakuniy hisobot"),
        ])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
pool: asyncpg.Pool = None


async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS warehouses (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) NOT NULL
            )
            """
        )
        await conn.execute(
            """
            INSERT INTO warehouses (id, name)
            VALUES (1, 'Asosiy ombor')
            ON CONFLICT (id) DO NOTHING
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS employees (
                id SERIAL PRIMARY KEY,
                full_name VARCHAR(150) NOT NULL,
                phone VARCHAR(50),
                telegram_id BIGINT UNIQUE,
                role VARCHAR(30) DEFAULT 'worker',
                salary_type VARCHAR(30) DEFAULT 'hourly',
                base_rate NUMERIC(15, 2) DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS attendance_logs (
                id SERIAL PRIMARY KEY,
                employee_id INT REFERENCES employees(id) ON DELETE CASCADE,
                work_date DATE NOT NULL,
                check_in TIMESTAMP,
                check_out TIMESTAMP,
                worked_minutes INT DEFAULT 0,
                status VARCHAR(30) DEFAULT 'present',
                source VARCHAR(30) DEFAULT 'telegram',
                note TEXT,
                UNIQUE (employee_id, work_date)
            )
            """
        )

        await conn.execute(
            """
            CREATE OR REPLACE FUNCTION calc_worked_minutes_fn() RETURNS TRIGGER AS $$
            BEGIN
                IF NEW.check_in IS NOT NULL AND NEW.check_out IS NOT NULL THEN
                    NEW.worked_minutes := GREATEST(0, EXTRACT(EPOCH FROM (NEW.check_out - NEW.check_in))::int / 60);
                ELSE
                    NEW.worked_minutes := 0;
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;

            DROP TRIGGER IF EXISTS trg_calc_worked_minutes ON attendance_logs;
            CREATE TRIGGER trg_calc_worked_minutes
            BEFORE INSERT OR UPDATE ON attendance_logs
            FOR EACH ROW EXECUTE FUNCTION calc_worked_minutes_fn();
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id SERIAL PRIMARY KEY,
                sku VARCHAR(50) UNIQUE NOT NULL,
                name VARCHAR(150) NOT NULL,
                item_type VARCHAR(30) NOT NULL,
                unit VARCHAR(30) NOT NULL,
                min_stock_alert NUMERIC(15, 4) DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_balances (
                warehouse_id INT DEFAULT 1,
                item_id INT REFERENCES items(id) ON DELETE CASCADE,
                quantity NUMERIC(15, 4) DEFAULT 0,
                PRIMARY KEY (warehouse_id, item_id)
            )
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_movements (
                id SERIAL PRIMARY KEY,
                warehouse_id INT DEFAULT 1,
                item_id INT REFERENCES items(id) ON DELETE CASCADE,
                movement_type VARCHAR(30) NOT NULL,
                quantity NUMERIC(15, 4) NOT NULL,
                unit_price NUMERIC(15, 2) DEFAULT 0,
                reference_type VARCHAR(50),
                reference_id INT,
                created_by INT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        await conn.execute(
            """
            CREATE OR REPLACE FUNCTION update_stock_balance_fn() RETURNS TRIGGER AS $$
            DECLARE
                delta NUMERIC(15, 4);
            BEGIN
                IF NEW.movement_type IN ('IN', 'PRODUCTION_IN') THEN
                    delta := NEW.quantity;
                ELSIF NEW.movement_type IN ('OUT', 'SALE_OUT', 'PRODUCTION_OUT') THEN
                    delta := -NEW.quantity;
                ELSE
                    delta := 0;
                END IF;

                INSERT INTO stock_balances (warehouse_id, item_id, quantity)
                VALUES (COALESCE(NEW.warehouse_id, 1), NEW.item_id, delta)
                ON CONFLICT (warehouse_id, item_id)
                DO UPDATE SET quantity = stock_balances.quantity + EXCLUDED.quantity;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;

            DROP TRIGGER IF EXISTS trg_update_stock_balance ON stock_movements;
            CREATE TRIGGER trg_update_stock_balance
            AFTER INSERT ON stock_movements
            FOR EACH ROW EXECUTE FUNCTION update_stock_balance_fn();
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bom_recipes (
                id SERIAL PRIMARY KEY,
                finished_item_id INT REFERENCES items(id) ON DELETE CASCADE,
                material_item_id INT REFERENCES items(id) ON DELETE CASCADE,
                quantity_required NUMERIC(15, 4) NOT NULL,
                waste_percent NUMERIC(8, 2) DEFAULT 0,
                UNIQUE (finished_item_id, material_item_id)
            )
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS production_orders (
                id SERIAL PRIMARY KEY,
                order_number VARCHAR(50) UNIQUE NOT NULL,
                finished_item_id INT REFERENCES items(id),
                planned_qty NUMERIC(15, 4) DEFAULT 0,
                produced_qty NUMERIC(15, 4) DEFAULT 0,
                defect_qty NUMERIC(15, 4) DEFAULT 0,
                status VARCHAR(30) DEFAULT 'completed',
                supervisor_id INT,
                worker_id INT,
                started_at TIMESTAMP,
                completed_at TIMESTAMP
            )
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sales (
                id SERIAL PRIMARY KEY,
                sale_number VARCHAR(50) UNIQUE NOT NULL,
                item_id INT REFERENCES items(id),
                customer_name VARCHAR(150) DEFAULT 'Naqd mijoz',
                quantity NUMERIC(15, 4) NOT NULL,
                unit_price NUMERIC(15, 2) NOT NULL,
                total_amount NUMERIC(15, 2) NOT NULL,
                cost_amount NUMERIC(15, 2) DEFAULT 0,
                profit_amount NUMERIC(15, 2) DEFAULT 0,
                payment_type VARCHAR(30) DEFAULT 'naqd',
                paid_amount NUMERIC(15, 2) DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cash_transactions (
                id SERIAL PRIMARY KEY,
                tx_type VARCHAR(10) NOT NULL,
                category VARCHAR(100) NOT NULL,
                payment_method VARCHAR(30) DEFAULT 'naqd',
                amount NUMERIC(15, 2) NOT NULL,
                description TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payroll_transactions (
                id SERIAL PRIMARY KEY,
                employee_id INT REFERENCES employees(id) ON DELETE CASCADE,
                period_month VARCHAR(10) NOT NULL,
                tx_type VARCHAR(30) NOT NULL,
                amount NUMERIC(15, 2) NOT NULL,
                payment_method VARCHAR(30) DEFAULT 'naqd',
                note TEXT,
                cash_tx_id INT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key VARCHAR(50) PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        defaults = {
            "daily_report_time": "20:00",
            "company_name": "Osytems",
            "company_tagline": "ERP Boshqaruv Tizimi",
            "admin_name": "Rahbar (Admin)",
            "admin_role": "Bosh direktor / Admin",
            "office_lat": "",
            "office_lon": "",
            "office_radius_m": "200",
        }
        for k, v in defaults.items():
            await conn.execute(
                """
                INSERT INTO bot_settings (key, value)
                VALUES ($1, $2)
                ON CONFLICT (key) DO NOTHING
                """,
                k,
                v,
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


async def get_recipient_tg_ids(conn) -> list[int]:
    ids = set()
    if ADMIN_ID:
        ids.add(ADMIN_ID)
    rows = await conn.fetch(
        """
        SELECT telegram_id FROM employees
        WHERE is_active = TRUE AND role IN ('admin', 'manager') AND telegram_id IS NOT NULL
        """
    )
    for r in rows:
        tg = int(r["telegram_id"] or 0)
        if tg > 10000:
            ids.add(tg)
    return list(ids)


async def notify_managers(text: str, conn=None):
    try:
        if conn is not None:
            recipients = await get_recipient_tg_ids(conn)
        else:
            async with pool.acquire() as c:
                recipients = await get_recipient_tg_ids(c)
        for chat_id in recipients:
            try:
                await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
            except Exception as send_err:
                logging.warning(f"Telegram xabar yuborilmadi ({chat_id}): {send_err}")
    except Exception as e:
        logging.error(f"notify_managers xatosi: {e}")


async def check_low_stock_alerts(conn, item_ids: list[int]):
    if not item_ids:
        return
    unique_ids = list(set(int(x) for x in item_ids if x))
    rows = await conn.fetch(
        """
        SELECT i.id, i.sku, i.name, i.unit, i.min_stock_alert,
               COALESCE(SUM(sb.quantity), 0) AS current_qty
        FROM items i
        LEFT JOIN stock_balances sb ON i.id = sb.item_id
        WHERE i.id = ANY($1::int[]) AND i.min_stock_alert > 0
        GROUP BY i.id, i.sku, i.name, i.unit, i.min_stock_alert
        HAVING COALESCE(SUM(sb.quantity), 0) <= i.min_stock_alert
        """,
        unique_ids,
    )
    if not rows:
        return

    lines = ["⚠️ <b>OMBOR MINIMUM OGOHLANTIRISHI!</b>\n"]
    for r in rows:
        lines.append(
            f"• <code>[{r['sku']}]</code> <b>{r['name']}</b>\n"
            f"  Qoldiq: <b>{float(r['current_qty']):g} {r['unit']}</b> "
            f"(Minimum chegara: {float(r['min_stock_alert']):g} {r['unit']})"
        )
    lines.append("\n📦 O'z vaqtida xarid/kirim qilishni unutmang!")
    await notify_managers("\n".join(lines), conn=conn)


async def build_daily_report_text(conn, target_date: date) -> str:
    cfg = await get_settings_map(conn)
    comp_name = cfg.get("company_name", "Osytems")

    sales_stat = await conn.fetchrow(
        """
        SELECT COUNT(*) AS cnt,
               COALESCE(SUM(total_amount), 0) AS total_sales,
               COALESCE(SUM(profit_amount), 0) AS gross_profit,
               COALESCE(SUM(total_amount - paid_amount), 0) AS new_debt
        FROM sales
        WHERE (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date = $1
        """,
        target_date,
    )

    today_in = await conn.fetchval(
        """
        SELECT COALESCE(SUM(amount), 0) FROM cash_transactions
        WHERE tx_type = 'IN'
          AND (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date = $1
        """,
        target_date,
    )
    today_out = await conn.fetchval(
        """
        SELECT COALESCE(SUM(amount), 0) FROM cash_transactions
        WHERE tx_type = 'OUT'
          AND (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date = $1
        """,
        target_date,
    )

    all_cash_in = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'IN'")
    all_cash_out = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'OUT'")
    total_debt = await conn.fetchval("SELECT COALESCE(SUM(total_amount - paid_amount), 0) FROM sales WHERE total_amount > paid_amount")

    cash_balance = float(all_cash_in) - float(all_cash_out)
    today_net_profit = float(sales_stat["gross_profit"]) - float(today_out)

    prod_rows = await conn.fetch(
        """
        SELECT i.name, i.unit, COALESCE(SUM(p.produced_qty), 0) AS prod_qty, COALESCE(SUM(p.defect_qty), 0) AS def_qty
        FROM production_orders p
        JOIN items i ON p.finished_item_id = i.id
        WHERE (p.completed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date = $1
        GROUP BY i.name, i.unit
        """,
        target_date,
    )

    emp_rows = await conn.fetch(
        """
        SELECT e.full_name, a.check_in, a.check_out
        FROM employees e
        LEFT JOIN attendance_logs a ON e.id = a.employee_id AND a.work_date = $1
        WHERE e.is_active = TRUE
        ORDER BY a.check_in ASC NULLS LAST
        """,
        target_date,
    )
    present_list = [r for r in emp_rows if r["check_in"]]
    absent_list = [r for r in emp_rows if not r["check_in"]]

    low_items = await conn.fetch(
        """
        SELECT i.sku, i.name, i.unit, i.min_stock_alert, COALESCE(SUM(sb.quantity), 0) AS qty
        FROM items i
        LEFT JOIN stock_balances sb ON i.id = sb.item_id
        WHERE i.min_stock_alert > 0
        GROUP BY i.id, i.sku, i.name, i.unit, i.min_stock_alert
        HAVING COALESCE(SUM(sb.quantity), 0) <= i.min_stock_alert
        ORDER BY i.name ASC
        """
    )

    lines = [
        f"🏢 <b>{comp_name.upper()}</b>",
        f"📊 <b>KUNLIK YAKUNIY HISOBOT ({target_date.strftime('%d.%m.%Y')})</b>\n",
        "💰 <b>MOLIYA VA SAVDO (BUGUN):</b>",
        f"• Sotuvlar soni: <b>{sales_stat['cnt']} ta</b>",
        f"• Bugungi savdo: <b>{float(sales_stat['total_sales']):,.0f} so'm</b>",
        f"• Bugungi yalpi foyda: <b>{float(sales_stat['gross_profit']):,.0f} so'm</b>",
        f"• Bugungi xarajatlar: <b>{float(today_out):,.0f} so'm</b>",
        f"• Bugungi sof foyda: <b>{today_net_profit:,.0f} so'm</b>",
        f"• Kassaga bugun tushdi: <b>{float(today_in):,.0f} so'm</b>",
        f"• 💵 <b>Joriy kassa qoldig'i: {cash_balance:,.0f} so'm</b>",
        f"• ⏳ <b>Jami mijozlar qarzi: {float(total_debt):,.0f} so'm</b>\n",
    ]

    lines.append("🏭 <b>ISHLAB CHIQARISH (BUGUN):</b>")
    if prod_rows:
        for pr in prod_rows:
            lines.append(
                f"• {pr['name']}: <b>+{float(pr['prod_qty']):g} {pr['unit']}</b> (brakk: {float(pr['def_qty']):g})"
            )
    else:
        lines.append("• Bugun ishlab chiqarish qayd etilmagan")

    lines.append(f"\n👥 <b>DAVOMAT ({len(present_list)} / {len(emp_rows)} keldi):</b>")
    for p in present_list:
        in_t = p["check_in"].strftime("%H:%M")
        out_t = p["check_out"].strftime("%H:%M") if p["check_out"] else "ishda"
        lines.append(f"✅ {p['full_name']} ({in_t} – {out_t})")
    if absent_list:
        names = ", ".join(a["full_name"] for a in absent_list)
        lines.append(f"❌ Kelmaganlar: {names}")

    if low_items:
        lines.append("\n⚠️ <b>OMBORDAGI KAM QOLGAN POZITSIYALAR:</b>")
        for li in low_items:
            lines.append(
                f"• <code>[{li['sku']}]</code> {li['name']}: <b>{float(li['qty']):g} {li['unit']}</b> (min: {float(li['min_stock_alert']):g})"
            )

    return "\n".join(lines)


async def daily_report_scheduler():
    await asyncio.sleep(10)
    while True:
        try:
            now_uz = uz_now()
            today_str = now_uz.strftime("%Y-%m-%d")
            current_hhmm = now_uz.strftime("%H:%M")

            async with pool.acquire() as conn:
                target_hhmm = await conn.fetchval(
                    "SELECT value FROM bot_settings WHERE key = 'daily_report_time'"
                ) or "20:00"
                last_sent = await conn.fetchval(
                    "SELECT value FROM bot_settings WHERE key = 'last_daily_report_date'"
                )

                if current_hhmm >= target_hhmm and last_sent != today_str:
                    report_text = await build_daily_report_text(conn, now_uz.date())
                    await notify_managers(report_text, conn=conn)
                    await set_setting(conn, "last_daily_report_date", today_str)
                    logging.info(f"Kunlik avtomat hisobot yuborildi: {today_str} {current_hhmm}")
        except Exception as e:
            logging.error(f"daily_report_scheduler xatosi: {e}")

        await asyncio.sleep(30)


async def calc_unit_cost(conn, item_id: int) -> float:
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

    async with pool.acquire() as conn:
        cfg = await get_settings_map(conn)
    comp_name = cfg.get("company_name", "Osytems")

    if not emp:
        await message.answer(
            f"Assalomu alaykum, {message.from_user.full_name}!\n\n"
            f"Siz hali <b>{comp_name}</b> bazasiga kiritilmagansiz.\n"
            f"Rahbarga ushbu Telegram ID raqamingizni yuboring:\n"
            f"<code>{tg_id}</code>",
            parse_mode="HTML",
        )
        return

    if not emp["is_active"]:
        await message.answer("Sizning akkauntingiz faolsizlantirilgan. Rahbariyatga murojaat qiling.")
        return

    await message.answer(
        f"🏢 <b>{comp_name}</b>\n"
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
    now_local = uz_now().replace(tzinfo=None)
    today_local = now_local.date()

    emp = await get_employee(tg_id)
    if not emp or not emp["is_active"]:
        return

    async with pool.acquire() as conn:
        cfg = await get_settings_map(conn)
        off_lat_raw = (cfg.get("office_lat") or "").strip()
        off_lon_raw = (cfg.get("office_lon") or "").strip()
        off_rad_raw = (cfg.get("office_radius_m") or "200").strip()

        dist_info = ""
        if off_lat_raw and off_lon_raw:
            try:
                off_lat = float(off_lat_raw)
                off_lon = float(off_lon_raw)
                max_rad = float(off_rad_raw or 200)
                dist = haversine_meters(lat, lon, off_lat, off_lon)
                if dist > max_rad:
                    await message.answer(
                        f"❌ <b>Siz ishxona hududidan tashqaridasiz!</b>\n\n"
                        f"📍 Ishxonagacha masofa: <b>{dist:,.0f} metr</b>\n"
                        f"✅ Ruxsat etilgan radius: <b>{max_rad:,.0f} metr</b>\n\n"
                        f"Ishxona hududiga yetib kelib qayta urinib ko'ring.",
                        parse_mode="HTML",
                    )
                    return
                dist_info = f" ({dist:.0f}m)"
            except ValueError:
                pass

        log = await conn.fetchrow(
            "SELECT id, check_in, check_out FROM attendance_logs WHERE employee_id = $1 AND work_date = $2",
            emp["id"],
            today_local,
        )

        if not log:
            await conn.execute(
                """
                INSERT INTO attendance_logs (employee_id, work_date, check_in, status, source, note)
                VALUES ($1, $2, $3, 'present', 'telegram', $4)
                """,
                emp["id"],
                today_local,
                now_local,
                f"In GPS: {lat:.5f}, {lon:.5f}{dist_info}",
            )
            await message.answer(
                f"🟢 <b>Ishga kelish qayd etildi!</b>\n"
                f"Vaqt: <b>{now_local.strftime('%H:%M')}</b>{dist_info}",
                parse_mode="HTML",
            )
        elif log["check_in"] and not log["check_out"]:
            await conn.execute(
                """
                UPDATE attendance_logs
                SET check_out = $1, note = COALESCE(note, '') || $2
                WHERE id = $3
                """,
                now_local,
                f" | Out GPS: {lat:.5f}, {lon:.5f}{dist_info}",
                log["id"],
            )
            worked = await conn.fetchval(
                "SELECT worked_minutes FROM attendance_logs WHERE id = $1", log["id"]
            )
            hours, mins = divmod(worked or 0, 60)
            await message.answer(
                f"🔴 <b>Ishdan ketish qayd etildi!</b>\n"
                f"Chiqish vaqti: <b>{now_local.strftime('%H:%M')}</b>\n"
                f"Bugungi sof ish vaqti: <b>{hours} soat {mins} daqiqa</b>",
                parse_mode="HTML",
            )
        else:
            await message.answer("ℹ️ Siz bugun uchun kelish va ketishni allaqachon belgilagansiz.")


@dp.message(Command("ishxona_gps"))
async def set_office_gps(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return
    try:
        _, raw = message.text.strip().split(" ", 1)
        if raw.strip().lower() == "off":
            async with pool.acquire() as conn:
                await set_setting(conn, "office_lat", "")
                await set_setting(conn, "office_lon", "")
            await message.answer("✅ GPS radius nazorati o'chirildi.")
            return
        parts = [x.strip() for x in raw.split("|")]
        lat_s, lon_s = [x.strip() for x in parts[0].split(",")]
        rad_s = parts[1] if len(parts) > 1 else "200"
        lat_v, lon_v, rad_v = float(lat_s), float(lon_s), float(rad_s)
        async with pool.acquire() as conn:
            await set_setting(conn, "office_lat", str(lat_v))
            await set_setting(conn, "office_lon", str(lon_v))
            await set_setting(conn, "office_radius_m", str(rad_v))
        await message.answer(
            f"✅ Ishxona GPS markazi saqlandi!\n"
            f"📍 Koordinata: <code>{lat_v}, {lon_v}</code>\n"
            f"📏 Radius: <b>{rad_v:g} metr</b>",
            parse_mode="HTML",
        )
    except Exception:
        await message.answer(
            "❌ Format xato. Namuna:\n"
            "<code>/ishxona_gps 37.2242, 67.2783 | 200</code>\n"
            "Yoki o'chirish uchun: <code>/ishxona_gps off</code>",
            parse_mode="HTML",
        )


@dp.message(Command("excel"))
async def send_excel_csv(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return
    period_month = uz_now().strftime("%Y-%m")
    async with pool.acquire() as conn:
        payroll = await compute_payroll(conn, period_month)
        sales = await conn.fetch(
            """
            SELECT s.sale_number, i.name, s.customer_name, s.quantity, s.total_amount, s.profit_amount, s.payment_type, s.created_at
            FROM sales s JOIN items i ON s.item_id = i.id
            ORDER BY s.id DESC LIMIT 100
            """
        )

    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["=== OYLIK HISOB-KITOB ===", period_month])
    writer.writerow(["Xodim", "Lavozim", "Ish ko'rsatkichi", "Asosiy", "Mukofot", "Jarima", "Avans/To'lov", "Qoldiq"])
    for p in payroll:
        writer.writerow([
            p["full_name"], p["role"], p["work_summary"],
            p["base_earned"], p["bonus"], p["penalty"],
            p["advance"] + p["payout"], p["remaining_due"]
        ])
    writer.writerow([])
    writer.writerow(["=== OXIRGI SOTUVLAR ==="])
    writer.writerow(["Chek", "Mahsulot", "Mijoz", "Miqdor", "Jami summa", "Foyda", "To'lov", "Sana"])
    for s in sales:
        writer.writerow([
            s["sale_number"], s["name"], s["customer_name"],
            float(s["quantity"]), float(s["total_amount"]), float(s["profit_amount"]),
            s["payment_type"], s["created_at"].strftime("%d.%m.%Y %H:%M") if s["created_at"] else ""
        ])

    data_bytes = buf.getvalue().encode("utf-8-sig")
    doc = BufferedInputFile(data_bytes, filename=f"Hisobot_{period_month}.csv")
    await message.answer_document(doc, caption=f"📊 <b>{period_month}</b> oyi uchun Excel (CSV) hisobot", parse_mode="HTML")


@dp.message(F.text == "📊 Mening davomatim va oyligim")
async def my_stats(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp:
        return

    period_month = uz_now().strftime("%Y-%m")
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

    today_local = uz_now().date()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT e.full_name, a.check_in, a.check_out
            FROM employees e
            LEFT JOIN attendance_logs a ON e.id = a.employee_id AND a.work_date = $1
            WHERE e.is_active = TRUE
            ORDER BY a.check_in ASC NULLS LAST
            """,
            today_local,
        )

    lines = [f"📋 <b>Bugungi davomat ({today_local.strftime('%d.%m.%Y')}):</b>\n"]
    for r in rows:
        if r["check_in"]:
            in_t = r["check_in"].strftime("%H:%M")
            out_t = r["check_out"].strftime("%H:%M") if r["check_out"] else "ishda..."
            lines.append(f"✅ {r['full_name']} — {in_t} / {out_t}")
        else:
            lines.append(f"❌ {r['full_name']} — kelmagan")

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(F.text == "📈 Kunlik yakuniy hisobot")
@dp.message(Command("kunlik_hisobot"))
async def manual_daily_report(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return

    today_local = uz_now().date()
    async with pool.acquire() as conn:
        report_text = await build_daily_report_text(conn, today_local)
        rep_time = await conn.fetchval(
            "SELECT value FROM bot_settings WHERE key = 'daily_report_time'"
        ) or "20:00"

    report_text += f"\n\n⏰ <i>Avtomat yuborish vaqti: har kuni soat {rep_time} (O'zgartirish: /hisobot_vaqti 20:00)</i>"
    await message.answer(report_text, parse_mode="HTML")


@dp.message(Command("hisobot_vaqti"))
async def set_report_time(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return
    try:
        _, raw_time = message.text.strip().split(" ", 1)
        hh, mm = raw_time.strip().split(":")
        h_int, m_int = int(hh), int(mm)
        if not (0 <= h_int <= 23 and 0 <= m_int <= 59):
            raise ValueError("Vaqt xato")
        formatted = f"{h_int:02d}:{m_int:02d}"
        async with pool.acquire() as conn:
            await set_setting(conn, "daily_report_time", formatted)
        await message.answer(
            f"✅ Kunlik avtomat hisobot vaqti <b>{formatted}</b> (Toshkent vaqti) ga sozlandi!",
            parse_mode="HTML",
        )
    except Exception:
        await message.answer(
            "❌ Format xato. Namuna: <code>/hisobot_vaqti 20:00</code>",
            parse_mode="HTML",
        )


@dp.message(F.text == "💵 Oylik hisob-kitob (Rahbar)")
async def payroll_report_cmd(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return

    period_month = uz_now().strftime("%Y-%m")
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

        affected_materials = []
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

                order_num = f"PRD-{uz_now().strftime('%Y%m%d%H%M%S')}"
                order_id = await conn.fetchval(
                    """
                    INSERT INTO production_orders (order_number, finished_item_id, planned_qty, produced_qty, defect_qty, status, supervisor_id, worker_id, started_at, completed_at)
                    VALUES ($1, $2, $3, $4, $5, 'completed', $6, $6, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    RETURNING id
                    """,
                    order_num,
                    fin["id"],
                    total_processed,
                    produced_qty,
                    defect_qty,
                    emp["id"],
                )

                deducted_lines = []
                for r in recipes:
                    needed = total_processed * float(r["quantity_required"]) * (1 + float(r["waste_percent"]) / 100.0)
                    needed = round(needed, 4)
                    affected_materials.append(r["material_item_id"])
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

            await check_low_stock_alerts(conn, affected_materials)

        report = (
            f"🏭 <b>Ishlab chiqarish yakunlandi!</b> (<code>{order_num}</code>)\n\n"
            f"✅ Tayyor mahsulot: <b>{fin['name']} — +{produced_qty:g} {fin['unit']}</b>\n"
            f"🗑 Brakk: <b>{defect_qty:g} {fin['unit']}</b>\n\n"
            f"📉 <b>Ombordan avtomat ayrilgan xomashyolar:</b>\n" + "\n".join(deducted_lines)
        )
        await message.answer(report, parse_mode="HTML")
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


# --- WEB DASHBOARD, PWA & REST API ---
def check_auth(request: web.Request) -> bool:
    pin = request.headers.get("X-Admin-Pin") or request.query.get("pin")
    return pin == WEB_PIN


async def serve_dashboard(request: web.Request):
    html_path = os.path.join(os.path.dirname(__file__), "index.html")
    if os.path.exists(html_path):
        return web.FileResponse(html_path)
    return web.Response(text="index.html topilmadi", status=404)


async def serve_manifest(request: web.Request):
    comp_name = "Osytems"
    try:
        async with pool.acquire() as conn:
            val = await conn.fetchval("SELECT value FROM bot_settings WHERE key = 'company_name'")
            if val:
                comp_name = val
    except Exception:
        pass
    letter = comp_name.strip()[:1].upper() or "O"
    svg_icon = (
        f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 512 512'>"
        f"<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
        f"<stop offset='0%' stop-color='#2563eb'/><stop offset='100%' stop-color='#7c3aed'/>"
        f"</linearGradient></defs>"
        f"<rect width='512' height='512' rx='112' fill='url(#g)'/>"
        f"<text x='50%' y='54%' dominant-baseline='middle' text-anchor='middle' "
        f"fill='white' font-family='sans-serif' font-size='260' font-weight='bold'>{letter}</text>"
        f"</svg>"
    )
    icon_uri = "data:image/svg+xml;utf8," + svg_icon.replace("#", "%23")
    manifest = {
        "name": f"{comp_name} — Korxona Boshqaruvi",
        "short_name": comp_name,
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#2563eb",
        "icons": [
            {"src": icon_uri, "sizes": "192x192", "type": "image/svg+xml"},
            {"src": icon_uri, "sizes": "512x512", "type": "image/svg+xml"},
        ],
    }
    return web.Response(text=json.dumps(manifest), content_type="application/manifest+json")


async def serve_sw(request: web.Request):
    sw_js = """
    self.addEventListener('install', (e) => { self.skipWaiting(); });
    self.addEventListener('activate', (e) => { e.waitUntil(self.clients.claim()); });
    self.addEventListener('fetch', (e) => {
      e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));
    });
    """
    return web.Response(text=sw_js, content_type="application/javascript")


async def api_public_branding(request: web.Request):
    async with pool.acquire() as conn:
        cfg = await get_settings_map(conn)
    return web.json_response({
        "company_name": cfg.get("company_name", "Osytems"),
        "company_tagline": cfg.get("company_tagline", "ERP Boshqaruv Tizimi"),
    })


async def api_update_settings(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    allowed = {
        "company_name",
        "company_tagline",
        "admin_name",
        "admin_role",
        "office_lat",
        "office_lon",
        "office_radius_m",
        "daily_report_time",
    }
    try:
        async with pool.acquire() as conn:
            for k, v in data.items():
                if k in allowed:
                    await set_setting(conn, k, str(v).strip())
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_overview(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Noto'g'ri PIN kod"}, status=401)

    now_local = uz_now()
    period_month = request.query.get("month") or now_local.strftime("%Y-%m")
    today_local = now_local.date()

    d_from_str = (request.query.get("date_from") or "").strip()
    d_to_str = (request.query.get("date_to") or "").strip()
    d_from = date.fromisoformat(d_from_str) if d_from_str else None
    d_to = date.fromisoformat(d_to_str) if d_to_str else None

    async with pool.acquire() as conn:
        cfg = await get_settings_map(conn)

        employees = await conn.fetch(
            """
            SELECT e.id, e.full_name, e.phone, e.telegram_id, e.role, e.salary_type, e.base_rate,
                   a.check_in, a.check_out, a.worked_minutes
            FROM employees e
            LEFT JOIN attendance_logs a ON e.id = a.employee_id AND a.work_date = $1
            WHERE e.is_active = TRUE
            ORDER BY e.id ASC
            """,
            today_local,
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
            SELECT p.id, p.order_number, i.name AS item_name, i.unit, p.produced_qty, p.defect_qty, p.completed_at,
                   e.full_name AS worker_name
            FROM production_orders p
            JOIN items i ON p.finished_item_id = i.id
            LEFT JOIN employees e ON p.worker_id = e.id
            WHERE ($1::date IS NULL OR (p.completed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date >= $1::date)
              AND ($2::date IS NULL OR (p.completed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date <= $2::date)
            ORDER BY p.id DESC LIMIT 60
            """,
            d_from,
            d_to,
        )
        sales_rows = await conn.fetch(
            """
            SELECT s.id, s.sale_number, i.name AS item_name, i.unit, s.customer_name,
                   s.quantity, s.unit_price, s.total_amount, s.cost_amount, s.profit_amount,
                   s.payment_type, s.paid_amount, s.created_at
            FROM sales s
            JOIN items i ON s.item_id = i.id
            WHERE ($1::date IS NULL OR (s.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date >= $1::date)
              AND ($2::date IS NULL OR (s.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date <= $2::date)
            ORDER BY s.id DESC LIMIT 100
            """,
            d_from,
            d_to,
        )
        cash_rows = await conn.fetch(
            """
            SELECT id, tx_type, category, payment_method, amount, description, created_at
            FROM cash_transactions
            WHERE ($1::date IS NULL OR (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date >= $1::date)
              AND ($2::date IS NULL OR (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date <= $2::date)
            ORDER BY id DESC LIMIT 100
            """,
            d_from,
            d_to,
        )
        debtor_rows = await conn.fetch(
            """
            SELECT customer_name,
                   COUNT(*) AS unpaid_count,
                   COALESCE(SUM(total_amount), 0) AS total_billed,
                   COALESCE(SUM(paid_amount), 0) AS total_paid,
                   COALESCE(SUM(total_amount - paid_amount), 0) AS remaining_debt
            FROM sales
            WHERE total_amount > paid_amount
            GROUP BY customer_name
            ORDER BY remaining_debt DESC
            """
        )
        payroll_rows = await compute_payroll(conn, period_month)
        payroll_txs = await conn.fetch(
            """
            SELECT pt.id, e.full_name, pt.period_month, pt.tx_type, pt.amount, pt.payment_method, pt.note, pt.created_at
            FROM payroll_transactions pt
            JOIN employees e ON pt.employee_id = e.id
            WHERE pt.period_month = $1
            ORDER BY pt.id DESC LIMIT 50
            """,
            period_month,
        )

        cash_in_all = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'IN'")
        cash_out_all = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'OUT'")
        total_debt_all = await conn.fetchval("SELECT COALESCE(SUM(total_amount - paid_amount), 0) FROM sales WHERE total_amount > paid_amount")

        period_sales = await conn.fetchval(
            """
            SELECT COALESCE(SUM(total_amount), 0) FROM sales
            WHERE ($1::date IS NULL OR (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date >= $1::date)
              AND ($2::date IS NULL OR (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date <= $2::date)
            """,
            d_from,
            d_to,
        )
        period_gross = await conn.fetchval(
            """
            SELECT COALESCE(SUM(profit_amount), 0) FROM sales
            WHERE ($1::date IS NULL OR (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date >= $1::date)
              AND ($2::date IS NULL OR (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date <= $2::date)
            """,
            d_from,
            d_to,
        )
        period_out = await conn.fetchval(
            """
            SELECT COALESCE(SUM(amount), 0) FROM cash_transactions
            WHERE tx_type = 'OUT'
              AND ($1::date IS NULL OR (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date >= $1::date)
              AND ($2::date IS NULL OR (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date <= $2::date)
            """,
            d_from,
            d_to,
        )

        chart_end = d_to or today_local
        chart_start = chart_end - timedelta(days=13)
        chart_sales_rows = await conn.fetch(
            """
            SELECT (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date AS d,
                   COALESCE(SUM(total_amount), 0) AS s_sum,
                   COALESCE(SUM(profit_amount), 0) AS gp_sum
            FROM sales
            WHERE (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date BETWEEN $1 AND $2
            GROUP BY d
            """,
            chart_start,
            chart_end,
        )
        chart_exp_rows = await conn.fetch(
            """
            SELECT (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date AS d,
                   COALESCE(SUM(amount), 0) AS e_sum
            FROM cash_transactions
            WHERE tx_type = 'OUT'
              AND (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date BETWEEN $1 AND $2
            GROUP BY d
            """,
            chart_start,
            chart_end,
        )

    s_map = {r["d"]: (float(r["s_sum"]), float(r["gp_sum"])) for r in chart_sales_rows}
    e_map = {r["d"]: float(r["e_sum"]) for r in chart_exp_rows}
    daily_chart = []
    for i in range(14):
        cur_d = chart_start + timedelta(days=i)
        sv, gpv = s_map.get(cur_d, (0.0, 0.0))
        ev = e_map.get(cur_d, 0.0)
        daily_chart.append({
            "label": cur_d.strftime("%d.%m"),
            "sales": round(sv, 2),
            "expenses": round(ev, 2),
            "profit": round(gpv - ev, 2),
        })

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
            "id": o["id"],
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

    debtors_list = []
    for d in debtor_rows:
        debtors_list.append({
            "customer_name": d["customer_name"],
            "unpaid_count": int(d["unpaid_count"]),
            "total_billed": float(d["total_billed"]),
            "total_paid": float(d["total_paid"]),
            "remaining_debt": float(d["remaining_debt"]),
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
        "cash_balance": float(cash_in_all) - float(cash_out_all),
        "total_debt": float(total_debt_all),
        "total_sales": float(period_sales),
        "gross_profit": float(period_gross),
        "cash_out": float(period_out),
        "net_profit": float(period_gross) - float(period_out),
    }

    settings_out = {
        "company_name": cfg.get("company_name", "Osytems"),
        "company_tagline": cfg.get("company_tagline", "ERP Boshqaruv Tizimi"),
        "admin_name": cfg.get("admin_name", "Rahbar (Admin)"),
        "admin_role": cfg.get("admin_role", "Bosh direktor / Admin"),
        "office_lat": cfg.get("office_lat", ""),
        "office_lon": cfg.get("office_lon", ""),
        "office_radius_m": cfg.get("office_radius_m", "200"),
        "daily_report_time": cfg.get("daily_report_time", "20:00"),
    }

    return web.json_response({
        "period_month": period_month,
        "settings": settings_out,
        "employees": emp_list,
        "items": item_list,
        "recipes": rec_list,
        "orders": ord_list,
        "sales": sales_list,
        "debtors": debtors_list,
        "cash_transactions": cash_list,
        "finance": finance_summary,
        "daily_chart": daily_chart,
        "payroll": payroll_rows,
        "payroll_transactions": ptx_list,
    })


async def api_send_daily_report(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    try:
        today_local = uz_now().date()
        async with pool.acquire() as conn:
            report_text = await build_daily_report_text(conn, today_local)
            await notify_managers(report_text, conn=conn)
        return web.json_response({"ok": True})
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


async def api_delete_employee(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    emp_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            emp = await conn.fetchrow("SELECT telegram_id FROM employees WHERE id = $1", emp_id)
            if not emp:
                return web.json_response({"error": "Xodim topilmadi"}, status=404)
            if ADMIN_ID and int(emp["telegram_id"] or 0) == ADMIN_ID:
                return web.json_response({"error": "Asosiy Adminni o'chirib bo'lmaydi!"}, status=400)
            await conn.execute("UPDATE employees SET is_active = FALSE WHERE id = $1", emp_id)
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


async def api_delete_item(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    item_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            used_sales = await conn.fetchval("SELECT COUNT(*) FROM sales WHERE item_id = $1", item_id)
            used_prod = await conn.fetchval("SELECT COUNT(*) FROM production_orders WHERE finished_item_id = $1", item_id)
            used_bom = await conn.fetchval(
                "SELECT COUNT(*) FROM bom_recipes WHERE finished_item_id = $1 OR material_item_id = $1", item_id
            )
            if used_sales or used_prod or used_bom:
                return web.json_response(
                    {"error": "Bu mahsulotga bog'langan sotuv, retseptura yoki ishlab chiqarish bor. Avval o'shalarni o'chiring."},
                    status=400,
                )
            async with conn.transaction():
                await conn.execute("DELETE FROM stock_balances WHERE item_id = $1", item_id)
                await conn.execute("DELETE FROM stock_movements WHERE item_id = $1", item_id)
                await conn.execute("DELETE FROM items WHERE id = $1", item_id)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_stock_in(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        item_id = int(data["item_id"])
        qty = float(data["quantity"])
        unit_price = float(data.get("unit_price", 0))
        deduct_cash = bool(data.get("deduct_cash", False))
        payment_method = data.get("payment_method", "naqd")

        if qty <= 0 or unit_price < 0:
            return web.json_response({"error": "Miqdor musbat bo'lishi kerak"}, status=400)

        async with pool.acquire() as conn:
            async with conn.transaction():
                item = await conn.fetchrow("SELECT name, unit FROM items WHERE id = $1", item_id)
                if not item:
                    return web.json_response({"error": "Pozitsiya topilmadi"}, status=404)

                await conn.execute(
                    """
                    INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, unit_price, reference_type)
                    VALUES (1, $1, 'IN', $2, $3, 'purchase_web')
                    """,
                    item_id,
                    qty,
                    unit_price,
                )

                total_cost = round(qty * unit_price, 2)
                if deduct_cash and total_cost > 0:
                    await conn.execute(
                        """
                        INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description)
                        VALUES ('OUT', 'Xomashyo xaridi', $1, $2, $3)
                        """,
                        payment_method,
                        total_cost,
                        f"Ombor kirimi: {item['name']} ({qty:g} {item['unit']})",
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


async def api_delete_bom(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    bom_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM bom_recipes WHERE id = $1", bom_id)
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

        affected_materials = []
        async with pool.acquire() as conn:
            async with conn.transaction():
                recipes = await conn.fetch(
                    "SELECT material_item_id, quantity_required, waste_percent FROM bom_recipes WHERE finished_item_id = $1",
                    fin_id,
                )
                if not recipes:
                    return web.json_response({"error": "Ushbu mahsulotga retseptura (BOM) biriktirilmagan!"}, status=400)

                order_num = f"PRD-{uz_now().strftime('%Y%m%d%H%M%S')}"
                order_id = await conn.fetchval(
                    """
                    INSERT INTO production_orders (order_number, finished_item_id, planned_qty, produced_qty, defect_qty, status, worker_id, started_at, completed_at)
                    VALUES ($1, $2, $3, $4, $5, 'completed', $6, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    RETURNING id
                    """,
                    order_num,
                    fin_id,
                    total_processed,
                    produced_qty,
                    defect_qty,
                    worker_id,
                )

                for r in recipes:
                    needed = round(total_processed * float(r["quantity_required"]) * (1 + float(r["waste_percent"]) / 100.0), 4)
                    affected_materials.append(r["material_item_id"])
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

            await check_low_stock_alerts(conn, affected_materials)

        return web.json_response({"ok": True, "order_number": order_num})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_delete_production(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    order_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                order = await conn.fetchrow("SELECT id, order_number FROM production_orders WHERE id = $1", order_id)
                if not order:
                    return web.json_response({"error": "Ishlab chiqarish partiyasi topilmadi"}, status=404)

                movs = await conn.fetch(
                    """
                    SELECT item_id, movement_type, quantity
                    FROM stock_movements
                    WHERE reference_type = 'production_order' AND reference_id = $1
                    """,
                    order_id,
                )
                for m in movs:
                    rev_type = "IN" if m["movement_type"] == "PRODUCTION_OUT" else "OUT"
                    await conn.execute(
                        """
                        INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, reference_type, reference_id)
                        VALUES (1, $1, $2, $3, 'production_cancel', $4)
                        """,
                        m["item_id"],
                        rev_type,
                        m["quantity"],
                        order_id,
                    )

                await conn.execute("DELETE FROM production_orders WHERE id = $1", order_id)
        return web.json_response({"ok": True})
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
                sale_num = f"SAL-{uz_now().strftime('%Y%m%d%H%M%S')}"

                sale_id = await conn.fetchval(
                    """
                    INSERT INTO sales (sale_number, item_id, customer_name, quantity, unit_price, total_amount, cost_amount, profit_amount, payment_type, paid_amount)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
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
                        INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description)
                        VALUES ('IN', 'Sotuv tushumi', $1, $2, $3)
                        """,
                        payment_type,
                        paid_amount,
                        f"{sale_num}: {item['name']} ({qty:g} {item['unit']}) — {customer_name}",
                    )

            await check_low_stock_alerts(conn, [item_id])

        return web.json_response({
            "ok": True,
            "sale_number": sale_num,
            "profit_amount": profit_amount,
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_delete_sale(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    sale_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                sale = await conn.fetchrow(
                    "SELECT id, sale_number, item_id, quantity, unit_price FROM sales WHERE id = $1",
                    sale_id,
                )
                if not sale:
                    return web.json_response({"error": "Sotuv topilmadi"}, status=404)

                await conn.execute(
                    """
                    INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, unit_price, reference_type, reference_id)
                    VALUES (1, $1, 'IN', $2, $3, 'sale_cancel', $4)
                    """,
                    sale["item_id"],
                    sale["quantity"],
                    sale["unit_price"],
                    sale_id,
                )

                await conn.execute(
                    "DELETE FROM cash_transactions WHERE description LIKE $1",
                    f"{sale['sale_number']}%",
                )

                await conn.execute("DELETE FROM sales WHERE id = $1", sale_id)
        return web.json_response({"ok": True})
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

        if amount <= 0:
            return web.json_response({"error": "Summa musbat bo'lishi kerak"}, status=400)

        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description)
                VALUES ($1, $2, $3, $4, $5)
                """,
                tx_type,
                category,
                payment_method,
                amount,
                description,
            )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_delete_cash(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    cash_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM cash_transactions WHERE id = $1", cash_id)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_pay_debt(request: web.Request):
    """Nasiya qarzini to'liq yoki qisman (bo'lib-bo'lib) yopadi."""
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        sale_id = int(data["sale_id"])
        method = data.get("payment_method", "naqd")
        raw_amount = data.get("amount")

        async with pool.acquire() as conn:
            async with conn.transaction():
                sale = await conn.fetchrow(
                    "SELECT sale_number, customer_name, total_amount, paid_amount FROM sales WHERE id = $1",
                    sale_id,
                )
                if not sale:
                    return web.json_response({"error": "Sotuv topilmadi"}, status=404)
                debt = round(float(sale["total_amount"]) - float(sale["paid_amount"]), 2)
                if debt <= 0:
                    return web.json_response({"error": "Bu sotuvda qarz qolmagan"}, status=400)

                if raw_amount is not None and str(raw_amount).strip() != "":
                    pay_amt = round(float(raw_amount), 2)
                    if pay_amt <= 0:
                        return web.json_response({"error": "To'lov summasi musbat bo'lishi kerak"}, status=400)
                    if pay_amt > debt:
                        pay_amt = debt
                else:
                    pay_amt = debt

                new_paid = round(float(sale["paid_amount"]) + pay_amt, 2)
                rem_after = round(float(sale["total_amount"]) - new_paid, 2)

                await conn.execute(
                    "UPDATE sales SET paid_amount = $1 WHERE id = $2",
                    new_paid,
                    sale_id,
                )
                status_note = "to'liq yopildi" if rem_after <= 0 else f"qisman to'lov (qoldiq: {rem_after:,.0f} so'm)"
                await conn.execute(
                    """
                    INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description)
                    VALUES ('IN', 'Nasiya qarz tolovi', $1, $2, $3)
                    """,
                    method,
                    pay_amt,
                    f"{sale['sale_number']} ({sale['customer_name']}) — {status_note}",
                )
        return web.json_response({"ok": True, "paid": pay_amt, "remaining": rem_after})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


# --- OYLIK MAOSH (PAYROLL) API ---
async def api_payroll_tx(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    data = await request.json()
    try:
        employee_id = int(data["employee_id"])
        period_month = (data.get("period_month") or uz_now().strftime("%Y-%m")).strip()
        tx_type = data["tx_type"]
        amount = float(data["amount"])
        payment_method = data.get("payment_method", "naqd")
        note = (data.get("note") or "").strip()
        deduct_cash = bool(data.get("deduct_cash", True))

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

                cash_tx_id = None
                if tx_type in ("advance", "payout") and deduct_cash:
                    desc = f"{emp_name} ({period_month}) — {type_names[tx_type]}"
                    if note:
                        desc += f" ({note})"
                    cash_tx_id = await conn.fetchval(
                        """
                        INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description)
                        VALUES ('OUT', 'Oylik va avans', $1, $2, $3)
                        RETURNING id
                        """,
                        payment_method,
                        amount,
                        desc,
                    )

                await conn.execute(
                    """
                    INSERT INTO payroll_transactions (employee_id, period_month, tx_type, amount, payment_method, note, cash_tx_id)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                    employee_id,
                    period_month,
                    tx_type,
                    amount,
                    payment_method,
                    note,
                    cash_tx_id,
                )

        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_delete_payroll_tx(request: web.Request):
    if not check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    pt_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT pt.id, pt.period_month, pt.tx_type, pt.amount, pt.cash_tx_id, e.full_name
                    FROM payroll_transactions pt
                    JOIN employees e ON pt.employee_id = e.id
                    WHERE pt.id = $1
                    """,
                    pt_id,
                )
                if not row:
                    return web.json_response({"error": "Oylik operatsiyasi topilmadi"}, status=404)

                if row["cash_tx_id"]:
                    await conn.execute("DELETE FROM cash_transactions WHERE id = $1", row["cash_tx_id"])
                elif row["tx_type"] in ("advance", "payout"):
                    await conn.execute(
                        """
                        DELETE FROM cash_transactions
                        WHERE id = (
                            SELECT id FROM cash_transactions
                            WHERE tx_type = 'OUT'
                              AND category = 'Oylik va avans'
                              AND amount = $1
                              AND description LIKE $2
                            ORDER BY id DESC LIMIT 1
                        )
                        """,
                        row["amount"],
                        f"{row['full_name']} ({row['period_month']})%",
                    )

                await conn.execute("DELETE FROM payroll_transactions WHERE id = $1", pt_id)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", serve_dashboard)
    app.router.add_get("/manifest.json", serve_manifest)
    app.router.add_get("/sw.js", serve_sw)
    app.router.add_get("/api/public-branding", api_public_branding)
    app.router.add_post("/api/settings", api_update_settings)
    app.router.add_get("/api/overview", api_overview)
    app.router.add_post("/api/employees", api_add_employee)
    app.router.add_delete("/api/employees/{id}", api_delete_employee)
    app.router.add_post("/api/items", api_add_item)
    app.router.add_delete("/api/items/{id}", api_delete_item)
    app.router.add_post("/api/stock-in", api_stock_in)
    app.router.add_post("/api/bom", api_add_bom)
    app.router.add_delete("/api/bom/{id}", api_delete_bom)
    app.router.add_post("/api/produce", api_produce)
    app.router.add_delete("/api/production/{id}", api_delete_production)
    app.router.add_post("/api/sell", api_sell)
    app.router.add_delete("/api/sales/{id}", api_delete_sale)
    app.router.add_post("/api/expense", api_expense)
    app.router.add_delete("/api/cash/{id}", api_delete_cash)
    app.router.add_post("/api/pay-debt", api_pay_debt)
    app.router.add_post("/api/payroll/tx", api_payroll_tx)
    app.router.add_delete("/api/payroll/tx/{id}", api_delete_payroll_tx)
    app.router.add_post("/api/send-daily-report", api_send_daily_report)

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
