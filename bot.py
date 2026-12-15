import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import time
from datetime import date, datetime, timedelta, timezone

import asyncpg
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from aiohttp import web

logging.basicConfig(level=logging.INFO)

# --- MUHIT O'ZGARUVCHILARI (RENDER ENVIRONMENT VARIABLES) ---
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)

ADMIN_LOGIN = os.environ.get("ADMIN_LOGIN", "admin").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
CERT_SECRET = (
    os.environ.get("CERT_SECRET", "").strip()
    or hashlib.sha256(f"{BOT_TOKEN}:{ADMIN_PASSWORD}:osytems-cert-v1".encode("utf-8")).hexdigest()
)

TZ_UZ = timezone(timedelta(hours=5))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
pool: asyncpg.Pool = None
_pending_att_action: dict[int, str] = {}


def uz_now() -> datetime:
    return datetime.now(TZ_UZ)


# --- SERTIFIKAT VA SESSIYA KRIPTOGRAFIYASI ---
def _sign_cert_payload(login: str, version: str, issued_at: int, nonce: str) -> str:
    msg = f"OSYTEMS-CERT-V1|{login}|{version}|{issued_at}|{nonce}".encode("utf-8")
    return hmac.new(CERT_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def generate_certificate_bytes(login: str, version: str) -> bytes:
    issued_at = int(time.time())
    nonce = secrets.token_hex(16)
    sig = _sign_cert_payload(login, str(version), issued_at, nonce)
    payload = {
        "system": "Osytems ERP",
        "login": login,
        "version": str(version),
        "issued_at": issued_at,
        "nonce": nonce,
        "signature": sig,
    }
    cert_text = (
        "-----BEGIN OSYTEMS ACCESS CERTIFICATE-----\n"
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + "\n-----END OSYTEMS ACCESS CERTIFICATE-----\n"
    )
    return cert_text.encode("utf-8")


def verify_certificate_text(cert_text: str, expected_version: str) -> tuple[bool, str]:
    raw = (cert_text or "").strip()
    if not raw:
        return False, "Sertifikat fayli bo'sh!"

    lines = [
        ln.strip()
        for ln in raw.splitlines()
        if ln.strip() and not ln.strip().startswith("-----")
    ]
    if not lines:
        return False, "Sertifikat formati noto'g'ri!"

    try:
        data = json.loads("".join(lines))
    except Exception:
        return False, "Sertifikat fayli buzilgan yoki noto'g'ri formatda!"

    login = str(data.get("login", "")).strip()
    version = str(data.get("version", "")).strip()
    issued_at = int(data.get("issued_at", 0) or 0)
    nonce = str(data.get("nonce", "")).strip()
    sig = str(data.get("signature", "")).strip()

    if not login or not version or not issued_at or not nonce or not sig:
        return False, "Sertifikat ma'lumotlari to'liq emas!"

    expected_sig = _sign_cert_payload(login, version, issued_at, nonce)
    if not hmac.compare_digest(sig, expected_sig):
        return False, "Sertifikat imzosi yaroqsiz!"

    if not hmac.compare_digest(login, ADMIN_LOGIN):
        return False, "Ushbu sertifikat boshqa login uchun chiqarilgan!"

    if not hmac.compare_digest(version, str(expected_version)):
        return False, "Bu sertifikat bekor qilingan! Telegram botdan yangi sertifikat oling."

    return True, "OK"


def create_session_token(login: str, version: str, ttl_seconds: int = 43200) -> str:
    exp = int(time.time()) + ttl_seconds
    raw_payload = f"{login}|{version}|{exp}".encode("utf-8")
    b64_payload = base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")
    sig = hmac.new(CERT_SECRET.encode("utf-8"), b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64_payload}.{sig}"


def verify_session_token(token: str, expected_version: str) -> bool:
    if not token or "." not in token:
        return False
    try:
        b64_payload, sig = token.split(".", 1)
        expected_sig = hmac.new(
            CERT_SECRET.encode("utf-8"), b64_payload.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return False

        padding = "=" * (-len(b64_payload) % 4)
        decoded = base64.urlsafe_b64decode((b64_payload + padding).encode("ascii")).decode("utf-8")
        login, version, exp_str = decoded.split("|", 2)

        if int(exp_str) < int(time.time()):
            return False
        if not hmac.compare_digest(login, ADMIN_LOGIN):
            return False
        if not hmac.compare_digest(version, str(expected_version)):
            return False
        return True
    except Exception:
        return False


# --- MA'LUMOTLAR BAZASI VA SOZLAMALAR ---
async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS employees (
                id SERIAL PRIMARY KEY,
                full_name TEXT NOT NULL,
                phone TEXT,
                telegram_id BIGINT UNIQUE,
                role TEXT NOT NULL DEFAULT 'worker',
                salary_type TEXT NOT NULL DEFAULT 'hourly',
                base_rate NUMERIC(14, 2) NOT NULL DEFAULT 0,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS attendance_logs (
                id SERIAL PRIMARY KEY,
                employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
                work_date DATE NOT NULL,
                check_in TIMESTAMP,
                check_out TIMESTAMP,
                worked_minutes INTEGER NOT NULL DEFAULT 0,
                in_lat DOUBLE PRECISION,
                in_lon DOUBLE PRECISION,
                out_lat DOUBLE PRECISION,
                out_lon DOUBLE PRECISION,
                UNIQUE(employee_id, work_date)
            );

            CREATE TABLE IF NOT EXISTS items (
                id SERIAL PRIMARY KEY,
                sku TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                item_type TEXT NOT NULL DEFAULT 'raw_material',
                unit TEXT NOT NULL DEFAULT 'kg',
                min_stock_alert NUMERIC(14, 4) NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS stock_balances (
                warehouse_id INTEGER NOT NULL DEFAULT 1,
                item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                quantity NUMERIC(14, 4) NOT NULL DEFAULT 0,
                PRIMARY KEY (warehouse_id, item_id)
            );

            CREATE TABLE IF NOT EXISTS stock_movements (
                id SERIAL PRIMARY KEY,
                warehouse_id INTEGER NOT NULL DEFAULT 1,
                item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                movement_type TEXT NOT NULL,
                quantity NUMERIC(14, 4) NOT NULL,
                unit_price NUMERIC(14, 2) NOT NULL DEFAULT 0,
                reference_type TEXT,
                reference_id INTEGER,
                created_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS bom_recipes (
                id SERIAL PRIMARY KEY,
                finished_item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                material_item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                quantity_required NUMERIC(14, 4) NOT NULL,
                waste_percent NUMERIC(8, 2) NOT NULL DEFAULT 0,
                UNIQUE(finished_item_id, material_item_id)
            );

            CREATE TABLE IF NOT EXISTS production_orders (
                id SERIAL PRIMARY KEY,
                order_number TEXT UNIQUE NOT NULL,
                finished_item_id INTEGER NOT NULL REFERENCES items(id),
                planned_qty NUMERIC(14, 4) NOT NULL DEFAULT 0,
                produced_qty NUMERIC(14, 4) NOT NULL DEFAULT 0,
                defect_qty NUMERIC(14, 4) NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'completed',
                supervisor_id INTEGER REFERENCES employees(id) ON DELETE SET NULL,
                worker_id INTEGER REFERENCES employees(id) ON DELETE SET NULL,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS sales (
                id SERIAL PRIMARY KEY,
                sale_number TEXT UNIQUE NOT NULL,
                item_id INTEGER NOT NULL REFERENCES items(id),
                customer_name TEXT NOT NULL DEFAULT 'Naqd mijoz',
                quantity NUMERIC(14, 4) NOT NULL,
                unit_price NUMERIC(14, 2) NOT NULL,
                total_amount NUMERIC(14, 2) NOT NULL,
                cost_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                profit_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                payment_type TEXT NOT NULL DEFAULT 'naqd',
                paid_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS cash_transactions (
                id SERIAL PRIMARY KEY,
                tx_type TEXT NOT NULL,
                category TEXT NOT NULL,
                payment_method TEXT NOT NULL DEFAULT 'naqd',
                amount NUMERIC(14, 2) NOT NULL,
                description TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS payroll_transactions (
                id SERIAL PRIMARY KEY,
                employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
                period_month TEXT NOT NULL,
                tx_type TEXT NOT NULL,
                amount NUMERIC(14, 2) NOT NULL,
                payment_method TEXT NOT NULL DEFAULT 'naqd',
                note TEXT,
                cash_tx_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )

        await conn.execute(
            """
            CREATE OR REPLACE FUNCTION fn_sync_stock_balance() RETURNS TRIGGER AS $$
            DECLARE
                delta NUMERIC(14, 4);
            BEGIN
                IF NEW.movement_type IN ('IN', 'PRODUCTION_IN') THEN
                    delta := NEW.quantity;
                ELSE
                    delta := -NEW.quantity;
                END IF;

                INSERT INTO stock_balances (warehouse_id, item_id, quantity)
                VALUES (NEW.warehouse_id, NEW.item_id, delta)
                ON CONFLICT (warehouse_id, item_id)
                DO UPDATE SET quantity = stock_balances.quantity + delta;

                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;

            DROP TRIGGER IF EXISTS trg_sync_stock_balance ON stock_movements;
            CREATE TRIGGER trg_sync_stock_balance
            AFTER INSERT ON stock_movements
            FOR EACH ROW
            EXECUTE FUNCTION fn_sync_stock_balance();
            """
        )

        defaults = {
            "company_name": "Osytems",
            "company_tagline": "ERP Boshqaruv Tizimi",
            "admin_name": "Rahbar (Admin)",
            "admin_role": "Bosh direktor / Admin",
            "office_lat": "",
            "office_lon": "",
            "office_radius_m": "200",
            "daily_report_time": "20:00",
            "cert_version": "1",
        }
        for k, v in defaults.items():
            await conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING",
                k,
                v,
            )

        if ADMIN_ID:
            await conn.execute(
                """
                INSERT INTO employees (full_name, phone, telegram_id, role, salary_type, base_rate)
                VALUES ('Rahbar (Admin)', '', $1, 'admin', 'fixed', 0)
                ON CONFLICT (telegram_id) DO NOTHING
                """,
                ADMIN_ID,
            )


async def get_settings_map(conn) -> dict:
    rows = await conn.fetch("SELECT key, value FROM bot_settings")
    return {r["key"]: r["value"] for r in rows}


async def set_setting(conn, key: str, value: str):
    await conn.execute(
        """
        INSERT INTO bot_settings (key, value) VALUES ($1, $2)
        ON CONFLICT (key) DO UPDATE SET value = $2
        """,
        key,
        value,
    )


async def get_cert_version(conn) -> str:
    val = await conn.fetchval("SELECT value FROM bot_settings WHERE key = 'cert_version'")
    return str(val or "1")


async def get_employee(telegram_id: int):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM employees WHERE telegram_id = $1 AND is_active = TRUE",
            telegram_id,
        )


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# --- HISOB-KITOB VA ANALITIKA FUNKSIYALARI ---
async def calc_unit_cost(conn, item_id: int, visited: set | None = None) -> float:
    if visited is None:
        visited = set()
    if item_id in visited:
        return 0.0
    visited.add(item_id)

    recipes = await conn.fetch(
        "SELECT material_item_id, quantity_required, waste_percent FROM bom_recipes WHERE finished_item_id = $1",
        item_id,
    )
    if recipes:
        total_cost = 0.0
        for r in recipes:
            mat_cost = await calc_unit_cost(conn, r["material_item_id"], visited.copy())
            eff_qty = float(r["quantity_required"]) * (1.0 + float(r["waste_percent"]) / 100.0)
            total_cost += eff_qty * mat_cost
        return round(total_cost, 4)

    avg_price = await conn.fetchval(
        """
        SELECT COALESCE(
            SUM(quantity * unit_price) / NULLIF(SUM(quantity), 0),
            0
        )
        FROM stock_movements
        WHERE item_id = $1 AND movement_type = 'IN' AND unit_price > 0
        """,
        item_id,
    )
    return float(avg_price or 0.0)


async def compute_payroll(conn, period_month: str) -> list[dict]:
    employees = await conn.fetch(
        "SELECT id, full_name, role, salary_type, base_rate FROM employees WHERE is_active = TRUE ORDER BY id ASC"
    )
    y_str, m_str = period_month.split("-")
    year_i, month_i = int(y_str), int(m_str)
    start_d = date(year_i, month_i, 1)
    end_d = date(year_i + 1, 1, 1) if month_i == 12 else date(year_i, month_i + 1, 1)

    result = []
    for e in employees:
        emp_id = e["id"]
        s_type = e["salary_type"]
        rate = float(e["base_rate"] or 0)

        if s_type == "hourly":
            mins = await conn.fetchval(
                """
                SELECT COALESCE(SUM(worked_minutes), 0)
                FROM attendance_logs
                WHERE employee_id = $1 AND work_date >= $2 AND work_date < $3
                """,
                emp_id,
                start_d,
                end_d,
            )
            hours = round(float(mins or 0) / 60.0, 2)
            base_earned = round(hours * rate, 2)
            work_summary = f"{hours:g} soat"
        elif s_type == "piecework":
            qty = await conn.fetchval(
                """
                SELECT COALESCE(SUM(produced_qty), 0)
                FROM production_orders
                WHERE worker_id = $1
                  AND (completed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date >= $2
                  AND (completed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date < $3
                """,
                emp_id,
                start_d,
                end_d,
            )
            qty_f = float(qty or 0)
            base_earned = round(qty_f * rate, 2)
            work_summary = f"{qty_f:g} birlik"
        else:
            days = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM attendance_logs
                WHERE employee_id = $1 AND work_date >= $2 AND work_date < $3 AND check_in IS NOT NULL
                """,
                emp_id,
                start_d,
                end_d,
            )
            days_i = int(days or 0)
            base_earned = round((rate / 26.0) * min(days_i, 26), 2) if days_i > 0 else 0.0
            work_summary = f"{days_i} kun"

        tx_rows = await conn.fetch(
            """
            SELECT tx_type, COALESCE(SUM(amount), 0) AS total
            FROM payroll_transactions
            WHERE employee_id = $1 AND period_month = $2
            GROUP BY tx_type
            """,
            emp_id,
            period_month,
        )
        tx_map = {r["tx_type"]: float(r["total"]) for r in tx_rows}
        bonus = tx_map.get("bonus", 0.0)
        penalty = tx_map.get("penalty", 0.0)
        advance = tx_map.get("advance", 0.0)
        payout = tx_map.get("payout", 0.0)

        net_salary = round(base_earned + bonus - penalty, 2)
        remaining_due = round(max(0.0, net_salary - advance - payout), 2)

        result.append(
            {
                "employee_id": emp_id,
                "full_name": e["full_name"],
                "role": e["role"],
                "salary_type": s_type,
                "base_rate": rate,
                "work_summary": work_summary,
                "base_earned": base_earned,
                "bonus": bonus,
                "penalty": penalty,
                "advance": advance,
                "payout": payout,
                "net_salary": net_salary,
                "remaining_due": remaining_due,
            }
        )
    return result


async def notify_managers(text: str, conn=None):
    chat_ids = set()
    if ADMIN_ID:
        chat_ids.add(ADMIN_ID)

    if conn is not None:
        rows = await conn.fetch(
            "SELECT telegram_id FROM employees WHERE is_active = TRUE AND role IN ('admin', 'manager') AND telegram_id IS NOT NULL"
        )
        for r in rows:
            if r["telegram_id"]:
                chat_ids.add(int(r["telegram_id"]))
    elif pool is not None:
        async with pool.acquire() as c:
            rows = await c.fetch(
                "SELECT telegram_id FROM employees WHERE is_active = TRUE AND role IN ('admin', 'manager') AND telegram_id IS NOT NULL"
            )
            for r in rows:
                if r["telegram_id"]:
                    chat_ids.add(int(r["telegram_id"]))

    for cid in chat_ids:
        try:
            await bot.send_message(cid, text, parse_mode="HTML")
        except Exception as e:
            logging.warning(f"Telegram xabar yuborilmadi ({cid}): {e}")


async def check_low_stock_alerts(conn, item_ids: list[int]):
    if not item_ids:
        return
    rows = await conn.fetch(
        """
        SELECT i.sku, i.name, i.unit, i.min_stock_alert, COALESCE(SUM(sb.quantity), 0) AS qty
        FROM items i
        LEFT JOIN stock_balances sb ON i.id = sb.item_id
        WHERE i.id = ANY($1::int[]) AND i.min_stock_alert > 0
        GROUP BY i.id, i.sku, i.name, i.unit, i.min_stock_alert
        """,
        list(set(item_ids)),
    )
    alerts = []
    for r in rows:
        if float(r["qty"]) <= float(r["min_stock_alert"]):
            alerts.append(
                f"⚠️ <code>[{r['sku']}]</code> <b>{r['name']}</b>: qoldiq <b>{float(r['qty']):g} {r['unit']}</b> "
                f"(min: {float(r['min_stock_alert']):g})"
            )
    if alerts:
        await notify_managers("🚨 <b>OMBORDA KAM QOLDIQ OGOHLANTIRISHI!</b>\n\n" + "\n".join(alerts), conn=conn)


async def build_daily_report_text(conn, report_date: date) -> str:
    cfg = await get_settings_map(conn)
    comp = cfg.get("company_name", "Osytems")

    total_emp = await conn.fetchval("SELECT COUNT(*) FROM employees WHERE is_active = TRUE")
    present_emp = await conn.fetchval(
        "SELECT COUNT(*) FROM attendance_logs WHERE work_date = $1 AND check_in IS NOT NULL",
        report_date,
    )
    sales_sum = await conn.fetchval(
        """
        SELECT COALESCE(SUM(total_amount), 0) FROM sales
        WHERE (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date = $1
        """,
        report_date,
    )
    profit_sum = await conn.fetchval(
        """
        SELECT COALESCE(SUM(profit_amount), 0) FROM sales
        WHERE (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date = $1
        """,
        report_date,
    )
    exp_sum = await conn.fetchval(
        """
        SELECT COALESCE(SUM(amount), 0) FROM cash_transactions
        WHERE tx_type = 'OUT' AND (created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date = $1
        """,
        report_date,
    )
    cash_in = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'IN'")
    cash_out = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM cash_transactions WHERE tx_type = 'OUT'")
    debt_all = await conn.fetchval("SELECT COALESCE(SUM(total_amount - paid_amount), 0) FROM sales WHERE total_amount > paid_amount")

    return (
        f"📊 <b>{comp} — KUNLIK HISOBOT ({report_date.strftime('%d.%m.%Y')})</b>\n\n"
        f"👥 Davomat: <b>{present_emp} / {total_emp}</b> xodim\n"
        f"🛒 Bugungi sotuv: <b>{float(sales_sum):,.0f} so'm</b>\n"
        f"📈 Bugungi yalpi foyda: <b>{float(profit_sum):,.0f} so'm</b>\n"
        f"💸 Bugungi xarajatlar: <b>{float(exp_sum):,.0f} so'm</b>\n"
        f"💵 Kassadagi umumiy qoldiq: <b>{float(cash_in) - float(cash_out):,.0f} so'm</b>\n"
        f"⏳ Jami mijozlar qarzi: <b>{float(debt_all):,.0f} so'm</b>"
    )


async def daily_report_scheduler():
    last_sent_date = None
    while True:
        try:
            await asyncio.sleep(30)
            if pool is None:
                continue
            now_uz = uz_now()
            today_d = now_uz.date()
            if last_sent_date == today_d:
                continue
            async with pool.acquire() as conn:
                target_time = await conn.fetchval("SELECT value FROM bot_settings WHERE key = 'daily_report_time'") or "20:00"
                if now_uz.strftime("%H:%M") == target_time.strip():
                    report = await build_daily_report_text(conn, today_d)
                    await notify_managers(report, conn=conn)
                    last_sent_date = today_d
        except Exception as e:
            logging.error(f"Scheduler xatosi: {e}")


# --- TELEGRAM BOT MENYUSI VA BUYRUG'LARI ---
def build_main_keyboard(user_id: int, role: str) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="📍 Ishga keldim"), KeyboardButton(text="🏁 Ishdan ketdim")],
    ]
    if role in ("admin", "manager", "storekeeper") or user_id == ADMIN_ID:
        rows.append([KeyboardButton(text="📦 Ombor qoldig'i"), KeyboardButton(text="🏭 Ombor va Ishlab chiqarish")])
    if role in ("admin", "manager") or user_id == ADMIN_ID:
        rows.append([KeyboardButton(text="💰 Kassa va Sotuv hisoboti"), KeyboardButton(text="💵 Oylik hisob-kitob (Rahbar)")])
    if user_id == ADMIN_ID:
        rows.append([KeyboardButton(text="🔐 Kirish sertifikati (.cert)")])

    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    uid = message.from_user.id
    emp = await get_employee(uid)
    if not emp and uid != ADMIN_ID:
        await message.answer(
            "⛔ Siz tizimda xodim sifatida ro'yxatdan o'tmagansiz.\n"
            f"Sizning Telegram ID raqamingiz: <code>{uid}</code>\n"
            "Rahbarga ushbu ID raqamni yuboring.",
            parse_mode="HTML",
        )
        return

    role = emp["role"] if emp else "admin"
    name = emp["full_name"] if emp else "Rahbar (Admin)"
    kb = build_main_keyboard(uid, role)
    extra = (
        "\n\n🔐 Veb-panelga kirish uchun <b>/sertifikat</b> buyrug'ini bosing va <code>osytems_admin.cert</code> faylini yuklab oling."
        if uid == ADMIN_ID
        else ""
    )
    await message.answer(
        f"👋 Assalomu alaykum, <b>{name}</b>!\n"
        f"Osytems ERP tizimiga xush kelibsiz.{extra}",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.message(Command("sertifikat"))
@dp.message(F.text == "🔐 Kirish sertifikati (.cert)")
async def cmd_send_certificate(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    if not ADMIN_PASSWORD:
        await message.answer(
            "⚠️ Render sozlamalarida (Environment Variables) hali <b>ADMIN_PASSWORD</b> o'rnatilmagan!",
            parse_mode="HTML",
        )
        return

    async with pool.acquire() as conn:
        ver = await get_cert_version(conn)

    cert_bytes = generate_certificate_bytes(ADMIN_LOGIN, ver)
    doc = BufferedInputFile(cert_bytes, filename="osytems_admin.cert")
    await message.answer_document(
        document=doc,
        caption=(
            f"🔐 <b>Osytems Veb-Panel Kirish Sertifikati (v{ver})</b>\n\n"
            f"👤 Login: <code>{ADMIN_LOGIN}</code>\n"
            "🔑 Parol: <i>Render sozlamasidagi ADMIN_PASSWORD</i>\n"
            "📄 Fayl: <b>osytems_admin.cert</b>\n\n"
            "⚠️ Ushbu faylni begonalarga bermang! Agar fayl begona qo'liga tushsa, "
            "<b>/yangi_sertifikat</b> buyrug'ini yuboring — eski fayl darhol bloklanadi."
        ),
        parse_mode="HTML",
    )


@dp.message(Command("yangi_sertifikat"))
async def cmd_rotate_certificate(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    async with pool.acquire() as conn:
        cur_ver = int(await get_cert_version(conn))
        new_ver = str(cur_ver + 1)
        await set_setting(conn, "cert_version", new_ver)

    cert_bytes = generate_certificate_bytes(ADMIN_LOGIN, new_ver)
    doc = BufferedInputFile(cert_bytes, filename="osytems_admin.cert")
    await message.answer_document(
        document=doc,
        caption=(
            f"♻️ <b>Yangi kirish sertifikati yaratildi (v{new_ver})!</b>\n\n"
            "🚫 Oldingi barcha sertifikatlar va ochiq veb-sessiyalar darhol bekor qilindi.\n"
            "Endi faqat mana shu yangi <b>osytems_admin.cert</b> fayli bilan tizimga kirish mumkin."
        ),
        parse_mode="HTML",
    )


@dp.message(F.text.in_({"📍 Ishga keldim", "🏁 Ishdan ketdim"}))
async def ask_attendance_location(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp:
        return
    action = "in" if message.text == "📍 Ishga keldim" else "out"
    _pending_att_action[message.from_user.id] = action

    loc_kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📡 Joylashuvni (GPS) yuborish", request_location=True)],
            [KeyboardButton(text="🔙 Bekor qilish")],
        ],
        resize_keyboard=True,
    )
    await message.answer(
        "📍 Davomatni tasdiqlash uchun pastdagi <b>«📡 Joylashuvni (GPS) yuborish»</b> tugmasini bosing:",
        reply_markup=loc_kb,
        parse_mode="HTML",
    )


@dp.message(F.text == "🔙 Bekor qilish")
async def cancel_location(message: types.Message):
    _pending_att_action.pop(message.from_user.id, None)
    emp = await get_employee(message.from_user.id)
    role = emp["role"] if emp else "worker"
    await message.answer("Bekor qilindi.", reply_markup=build_main_keyboard(message.from_user.id, role))


@dp.message(F.location)
async def handle_attendance_location(message: types.Message):
    uid = message.from_user.id
    emp = await get_employee(uid)
    if not emp:
        return

    action = _pending_att_action.pop(uid, "in")
    kb = build_main_keyboard(uid, emp["role"])
    lat = message.location.latitude
    lon = message.location.longitude

    async with pool.acquire() as conn:
        cfg = await get_settings_map(conn)
        off_lat_s = cfg.get("office_lat", "").strip()
        off_lon_s = cfg.get("office_lon", "").strip()
        rad_m = float(cfg.get("office_radius_m", "200") or 200)

        if off_lat_s and off_lon_s:
            dist = haversine_meters(lat, lon, float(off_lat_s), float(off_lon_s))
            if dist > rad_m:
                await message.answer(
                    f"🚫 <b>Siz ishxona hududidan tashqaridasiz!</b>\n"
                    f"📏 Masofa: <b>{dist:.0f} metr</b> (Ruxsat etilgan radius: {rad_m:.0f} m).\n"
                    "Ishxonaga yaqinlashib qaytadan urinib ko'ring.",
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                return

        now_local = uz_now()
        today_d = now_local.date()
        now_naive = now_local.replace(tzinfo=None)

        row = await conn.fetchrow(
            "SELECT * FROM attendance_logs WHERE employee_id = $1 AND work_date = $2",
            emp["id"],
            today_d,
        )

        if action == "in":
            if row and row["check_in"]:
                await message.answer(
                    f"ℹ️ Siz bugun soat <b>{row['check_in'].strftime('%H:%M')}</b> da ishga kelganingizni qayd etgansiz.",
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                return
            await conn.execute(
                """
                INSERT INTO attendance_logs (employee_id, work_date, check_in, in_lat, in_lon)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (employee_id, work_date)
                DO UPDATE SET check_in = $3, in_lat = $4, in_lon = $5
                """,
                emp["id"],
                today_d,
                now_naive,
                lat,
                lon,
            )
            await message.answer(
                f"✅ <b>Ishga kelganingiz qayd etildi!</b>\n🕒 Vaqt: <b>{now_local.strftime('%H:%M')}</b>",
                reply_markup=kb,
                parse_mode="HTML",
            )
        else:
            if not row or not row["check_in"]:
                await message.answer(
                    "⚠️ Avval <b>«📍 Ishga keldim»</b> tugmasini bosishingiz kerak!",
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                return
            mins = max(1, int((now_naive - row["check_in"]).total_seconds() // 60))
            await conn.execute(
                """
                UPDATE attendance_logs
                SET check_out = $1, worked_minutes = $2, out_lat = $3, out_lon = $4
                WHERE id = $5
                """,
                now_naive,
                mins,
                lat,
                lon,
                row["id"],
            )
            hrs, rem_m = divmod(mins, 60)
            await message.answer(
                f"🏁 <b>Ishdan ketganingiz qayd etildi!</b>\n"
                f"🕒 Vaqt: <b>{now_local.strftime('%H:%M')}</b>\n"
                f"⏱ Bugungi ish vaqti: <b>{hrs} soat {rem_m} daqiqa</b>",
                reply_markup=kb,
                parse_mode="HTML",
            )


@dp.message(Command("hisobot_vaqti"))
async def set_report_time_cmd(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        _, raw_time = message.text.split(" ", 1)
        h_str, m_str = raw_time.strip().split(":")
        h_int, m_int = int(h_str), int(m_str)
        if not (0 <= h_int <= 23 and 0 <= m_int <= 59):
            raise ValueError("Vaqt diapazoni xato")
        formatted = f"{h_int:02d}:{m_int:02d}"
        async with pool.acquire() as conn:
            await set_setting(conn, "daily_report_time", formatted)
        await message.answer(
            f"✅ Kunlik avtomat hisobot vaqti <b>{formatted}</b> (Toshkent vaqti) ga sozlandi!",
            parse_mode="HTML",
        )
    except Exception:
        await message.answer("❌ Format xato. Namuna: <code>/hisobot_vaqti 20:00</code>", parse_mode="HTML")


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
        "<code>/add_item XM-01 | Quruq sut | raw_material | kg | 50</code>\n"
        "<code>/add_item TM-01 | Yog'li suzma | finished | kg | 30</code>\n\n"
        "<b>2. Omborga kirim qilish:</b>\n"
        "<code>/kirim XM-01 | 500 | 8500</code>\n\n"
        "<b>3. Retseptura (BOM) bog'lash:</b>\n"
        "<code>/bom TM-01 | XM-01 | 0.4 | 2</code>\n\n"
        "<b>4. Ishlab chiqarishni qayd etish:</b>\n"
        "<code>/ishlab_chiqar TM-01 | 200 | 0</code>"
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
        qty, price = float(qty_str), float(price_str)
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
                    needed = round(total_processed * float(r["quantity_required"]) * (1 + float(r["waste_percent"]) / 100.0), 4)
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


# --- WEB DASHBOARD, PWA VA REST API ---
async def check_auth(request: web.Request) -> bool:
    token = request.headers.get("X-Session-Token") or request.query.get("token")
    if not token:
        return False
    async with pool.acquire() as conn:
        ver = await get_cert_version(conn)
    return verify_session_token(token, ver)


async def api_login(request: web.Request):
    if not ADMIN_PASSWORD:
        return web.json_response(
            {"error": "Render sozlamalarida ADMIN_PASSWORD o'rnatilmagan!"},
            status=403,
        )
    try:
        data = await request.json()
        login = str(data.get("login", "")).strip()
        password = str(data.get("password", "")).strip()
        cert_text = str(data.get("certificate", ""))

        if not hmac.compare_digest(login, ADMIN_LOGIN) or not hmac.compare_digest(password, ADMIN_PASSWORD):
            await asyncio.sleep(0.5)
            return web.json_response({"error": "Login yoki parol noto'g'ri!"}, status=401)

        async with pool.acquire() as conn:
            ver = await get_cert_version(conn)

        ok, msg = verify_certificate_text(cert_text, ver)
        if not ok:
            await asyncio.sleep(0.5)
            return web.json_response({"error": msg}, status=401)

        token = create_session_token(login, ver)
        return web.json_response({"ok": True, "token": token})
    except Exception as e:
        return web.json_response({"error": f"Kirish xatosi: {e}"}, status=400)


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
    return web.json_response(
        {
            "company_name": cfg.get("company_name", "Osytems"),
            "company_tagline": cfg.get("company_tagline", "ERP Boshqaruv Tizimi"),
        }
    )


async def api_update_settings(request: web.Request):
    if not await check_auth(request):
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
    if not await check_auth(request):
        return web.json_response({"error": "Sessiya tugagan yoki ruxsat yo'q"}, status=401)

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
        daily_chart.append(
            {
                "label": cur_d.strftime("%d.%m"),
                "sales": round(sv, 2),
                "expenses": round(ev, 2),
                "profit": round(gpv - ev, 2),
            }
        )

    emp_list = [
        {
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
        }
        for e in employees
    ]

    item_list = [
        {
            "id": it["id"],
            "sku": it["sku"],
            "name": it["name"],
            "item_type": it["item_type"],
            "unit": it["unit"],
            "min_stock_alert": float(it["min_stock_alert"] or 0),
            "quantity": float(it["quantity"] or 0),
        }
        for it in items
    ]

    rec_list = [dict(r) for r in recipes]
    for r in rec_list:
        r["quantity_required"] = float(r["quantity_required"])
        r["waste_percent"] = float(r["waste_percent"])

    ord_list = [
        {
            "id": o["id"],
            "order_number": o["order_number"],
            "item_name": o["item_name"],
            "unit": o["unit"],
            "produced_qty": float(o["produced_qty"]),
            "defect_qty": float(o["defect_qty"]),
            "worker_name": o["worker_name"] or "—",
            "completed_at": o["completed_at"].strftime("%d.%m %H:%M") if o["completed_at"] else "",
        }
        for o in orders
    ]

    sales_list = [
        {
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
        }
        for s in sales_rows
    ]

    cash_list = [
        {
            "id": c["id"],
            "tx_type": c["tx_type"],
            "category": c["category"],
            "payment_method": c["payment_method"],
            "amount": float(c["amount"]),
            "description": c["description"] or "",
            "created_at": c["created_at"].strftime("%d.%m %H:%M") if c["created_at"] else "",
        }
        for c in cash_rows
    ]

    debtors_list = [
        {
            "customer_name": d["customer_name"],
            "unpaid_count": int(d["unpaid_count"]),
            "total_billed": float(d["total_billed"]),
            "total_paid": float(d["total_paid"]),
            "remaining_debt": float(d["remaining_debt"]),
        }
        for d in debtor_rows
    ]

    ptx_list = [
        {
            "id": pt["id"],
            "full_name": pt["full_name"],
            "period_month": pt["period_month"],
            "tx_type": pt["tx_type"],
            "amount": float(pt["amount"]),
            "payment_method": pt["payment_method"],
            "note": pt["note"] or "",
            "created_at": pt["created_at"].strftime("%d.%m %H:%M") if pt["created_at"] else "",
        }
        for pt in payroll_txs
    ]

    return web.json_response(
        {
            "period_month": period_month,
            "settings": {
                "company_name": cfg.get("company_name", "Osytems"),
                "company_tagline": cfg.get("company_tagline", "ERP Boshqaruv Tizimi"),
                "admin_name": cfg.get("admin_name", "Rahbar (Admin)"),
                "admin_role": cfg.get("admin_role", "Bosh direktor / Admin"),
                "office_lat": cfg.get("office_lat", ""),
                "office_lon": cfg.get("office_lon", ""),
                "office_radius_m": cfg.get("office_radius_m", "200"),
                "daily_report_time": cfg.get("daily_report_time", "20:00"),
            },
            "employees": emp_list,
            "items": item_list,
            "recipes": rec_list,
            "orders": ord_list,
            "sales": sales_list,
            "debtors": debtors_list,
            "cash_transactions": cash_list,
            "finance": {
                "cash_balance": float(cash_in_all) - float(cash_out_all),
                "total_debt": float(total_debt_all),
                "total_sales": float(period_sales),
                "gross_profit": float(period_gross),
                "cash_out": float(period_out),
                "net_profit": float(period_gross) - float(period_out),
            },
            "daily_chart": daily_chart,
            "payroll": payroll_rows,
            "payroll_transactions": ptx_list,
        }
    )


async def api_send_daily_report(request: web.Request):
    if not await check_auth(request):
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
    if not await check_auth(request):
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
    if not await check_auth(request):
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
    if not await check_auth(request):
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
    if not await check_auth(request):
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
    if not await check_auth(request):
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
    if not await check_auth(request):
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
    if not await check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    bom_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM bom_recipes WHERE id = $1", bom_id)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_produce(request: web.Request):
    if not await check_auth(request):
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
    if not await check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    order_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                order = await conn.fetchrow("SELECT id FROM production_orders WHERE id = $1", order_id)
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


async def api_sell(request: web.Request):
    if not await check_auth(request):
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

        return web.json_response({"ok": True, "sale_number": sale_num, "profit_amount": profit_amount})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_delete_sale(request: web.Request):
    if not await check_auth(request):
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
    if not await check_auth(request):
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
    if not await check_auth(request):
        return web.json_response({"error": "Ruxsat yo'q"}, status=401)
    cash_id = int(request.match_info["id"])
    try:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM cash_transactions WHERE id = $1", cash_id)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def api_pay_debt(request: web.Request):
    if not await check_auth(request):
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

                await conn.execute("UPDATE sales SET paid_amount = $1 WHERE id = $2", new_paid, sale_id)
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


async def api_payroll_tx(request: web.Request):
    if not await check_auth(request):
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
    if not await check_auth(request):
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
    app.router.add_post("/api/login", api_login)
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
