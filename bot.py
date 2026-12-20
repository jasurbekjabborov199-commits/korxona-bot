import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import asyncpg
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, KeyboardButton, ReplyKeyboardMarkup
from aiohttp import web

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("korxona-erp")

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
SESSION_COOKIE_NAME = "erp_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 kun

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
pool: asyncpg.Pool | None = None
_pending_att_action: dict[int, str] = {}

ALLOWED_SETTINGS = {
    "company_name",
    "company_tagline",
    "admin_name",
    "admin_role",
    "office_lat",
    "office_lon",
    "office_radius_m",
    "work_start",
    "work_end",
    "late_grace_min",
    "max_accuracy_m",
    "daily_report_time",
    "tax_enabled",
    "tax_label",
    "tax_rate",
    "tax_mode",
    "company_tin",
    "company_address",
    "company_phone",
    "receipt_footer",
    "currency_label",
    "default_theme",
}

ROLE_LABELS = {
    "admin": "Admin",
    "manager": "Menejer",
    "storekeeper": "Omborchi",
    "cashier": "Kassir",
    "worker": "Ishchi",
}


# --- YORDAMCHI FUNKSIYALAR ---
def uz_now() -> datetime:
    return datetime.now(TZ_UZ)


def to_dec(val, default: str = "0") -> Decimal:
    if val is None or val == "":
        return Decimal(default)
    try:
        return Decimal(str(val).replace(",", ".").replace(" ", "").strip())
    except (InvalidOperation, ValueError):
        return Decimal(default)


def q_money(val) -> Decimal:
    return to_dec(val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def q_qty(val) -> Decimal:
    return to_dec(val).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def is_true(val) -> bool:
    return str(val or "").strip().lower() in ("1", "true", "yes", "on", "ha")


def fmt_num(val) -> str:
    return f"{float(val or 0):,.0f}".replace(",", " ")


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def friendly_error(e: Exception) -> tuple[str, int]:
    if isinstance(e, asyncpg.UniqueViolationError):
        c = (getattr(e, "constraint_name", "") or "").lower()
        msg = str(e).lower()
        if "telegram_id" in c or "telegram_id" in msg:
            return "Bu Telegram ID allaqachon boshqa faol xodimga biriktirilgan.", 409
        if "sku" in c or "items_sku" in msg:
            return "Bu artikul (SKU) bilan mahsulot allaqachon mavjud. Boshqa artikul kiriting.", 409
        if "receipt_no" in c or "sale_number" in c:
            return "Hujjat raqami takrorlandi, qayta urinib ko'ring.", 409
        return "Bunday yozuv tizimda allaqachon mavjud.", 409
    if isinstance(e, asyncpg.ForeignKeyViolationError):
        return "Bu ma'lumot boshqa bo'limlarga bog'langan — avval bog'liq yozuvlarni o'chiring.", 400
    if isinstance(e, asyncpg.DataError):
        return "Kiritilgan qiymat formati noto'g'ri (son yoki sana formatini tekshiring).", 400
    if isinstance(e, (ValueError, KeyError)):
        return f"Ma'lumot to'liq emas yoki noto'g'ri: {e}", 400
    logger.exception("Kutilmagan server xatosi: %s", e)
    return "So'rovni bajarishda xatolik yuz berdi. Qayta urinib ko'ring.", 500


def json_ok(data: dict, status: int = 200) -> web.Response:
    return web.Response(
        text=json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        status=status,
        content_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


def json_err(message: str, status: int = 400) -> web.Response:
    return json_ok({"ok": False, "error": message}, status=status)


def parse_device_info(ua: str) -> tuple[str, str, str]:
    ua_l = (ua or "").lower()
    if "iphone" in ua_l:
        os_name = "iPhone (iOS)"
    elif "ipad" in ua_l:
        os_name = "iPad (iPadOS)"
    elif "android" in ua_l:
        os_name = "Android"
    elif "windows" in ua_l:
        os_name = "Windows"
    elif "macintosh" in ua_l or "mac os" in ua_l:
        os_name = "macOS"
    elif "linux" in ua_l:
        os_name = "Linux"
    else:
        os_name = "Qurilma"

    if "telegram" in ua_l or "tgwebview" in ua_l:
        browser = "Telegram"
    elif "edg/" in ua_l or "edga/" in ua_l:
        browser = "Edge"
    elif "opr/" in ua_l or "opera" in ua_l:
        browser = "Opera"
    elif "samsungbrowser" in ua_l:
        browser = "Samsung Internet"
    elif "chrome/" in ua_l or "crios/" in ua_l:
        browser = "Chrome"
    elif "firefox/" in ua_l or "fxios/" in ua_l:
        browser = "Firefox"
    elif "safari/" in ua_l:
        browser = "Safari"
    else:
        browser = "Brauzer"

    return f"{os_name} · {browser}", browser, os_name


def get_client_ip(request: web.Request) -> str:
    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        return xff.split(",")[0].strip()[:64]
    if request.headers.get("X-Real-IP"):
        return request.headers["X-Real-IP"].strip()[:64]
    if request.remote:
        return request.remote[:64]
    return ""


def is_https_request(request: web.Request) -> bool:
    proto = (request.headers.get("X-Forwarded-Proto") or "").lower()
    return proto == "https" or request.secure


def extract_session_token(request: web.Request) -> str:
    header_tok = (request.headers.get("X-Session-Token") or "").strip()
    if header_tok:
        return header_tok
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    cookie_tok = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
    if cookie_tok:
        return cookie_tok
    return (request.query.get("token") or "").strip()


# --- SERTIFIKAT KRIPTOGRAFIYASI ---
def _sign_cert_payload(login: str, version: str, issued_at: int, nonce: str) -> str:
    msg = f"OSYTEMS-CERT-V1|{login}|{version}|{issued_at}|{nonce}".encode("utf-8")
    return hmac.new(CERT_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def generate_certificate_bytes(login: str, version: str, system_name: str = "ERP System") -> bytes:
    issued_at = int(time.time())
    nonce = secrets.token_hex(16)
    sig = _sign_cert_payload(login, str(version), issued_at, nonce)
    payload = {
        "system": system_name,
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
        return False, "Sertifikat faylini (.cert) yuklang."

    lines = [
        ln.strip()
        for ln in raw.splitlines()
        if ln.strip() and not ln.strip().startswith("-----")
    ]
    if not lines:
        return False, "Sertifikat formati noto'g'ri."

    try:
        data = json.loads("".join(lines))
    except Exception:
        return False, "Sertifikat fayli buzilgan yoki noto'g'ri formatda."

    login = str(data.get("login", "")).strip()
    version = str(data.get("version", "")).strip()
    issued_at = int(data.get("issued_at", 0) or 0)
    nonce = str(data.get("nonce", "")).strip()
    sig = str(data.get("signature", "")).strip()

    if not login or not version or not issued_at or not nonce or not sig:
        return False, "Sertifikat ma'lumotlari to'liq emas."

    expected_sig = _sign_cert_payload(login, version, issued_at, nonce)
    if not hmac.compare_digest(sig, expected_sig):
        return False, "Sertifikat imzosi yaroqsiz."

    if not hmac.compare_digest(login, ADMIN_LOGIN):
        return False, "Ushbu sertifikat boshqa login uchun chiqarilgan."

    if not hmac.compare_digest(version, str(expected_version)):
        return False, "Bu sertifikat bekor qilingan. Botdan yangi sertifikat oling (/sertifikat)."

    return True, "OK"


# --- MA'LUMOTLAR BAZASI VA MIGRATSIYALAR ---
async def init_db():
    global pool
    pool = await asyncpg.create_pool(
        DATABASE_URL,
        min_size=1,
        max_size=8,
        command_timeout=30,
    )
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

            CREATE TABLE IF NOT EXISTS user_sessions (
                id TEXT PRIMARY KEY,
                user_login TEXT NOT NULL,
                token_hash TEXT UNIQUE NOT NULL,
                device_name TEXT NOT NULL,
                browser TEXT NOT NULL DEFAULT '',
                os_name TEXT NOT NULL DEFAULT '',
                ip_address TEXT NOT NULL DEFAULT '',
                user_agent TEXT NOT NULL DEFAULT '',
                cert_version TEXT NOT NULL DEFAULT '1',
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_active_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMPTZ NOT NULL,
                revoked_at TIMESTAMPTZ
            );

            CREATE TABLE IF NOT EXISTS cash_shifts (
                id SERIAL PRIMARY KEY,
                shift_number TEXT UNIQUE NOT NULL,
                opened_by TEXT NOT NULL,
                opened_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                closed_at TIMESTAMPTZ,
                opening_cash NUMERIC(14, 2) NOT NULL DEFAULT 0,
                expected_cash NUMERIC(14, 2) NOT NULL DEFAULT 0,
                closing_cash NUMERIC(14, 2),
                diff_cash NUMERIC(14, 2),
                sales_count INTEGER NOT NULL DEFAULT 0,
                sales_total NUMERIC(14, 2) NOT NULL DEFAULT 0,
                cash_total NUMERIC(14, 2) NOT NULL DEFAULT 0,
                card_total NUMERIC(14, 2) NOT NULL DEFAULT 0,
                debt_total NUMERIC(14, 2) NOT NULL DEFAULT 0,
                debt_collected_cash NUMERIC(14, 2) NOT NULL DEFAULT 0,
                expenses_cash NUMERIC(14, 2) NOT NULL DEFAULT 0,
                tax_total NUMERIC(14, 2) NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open'
            );

            CREATE TABLE IF NOT EXISTS receipts (
                id SERIAL PRIMARY KEY,
                receipt_no TEXT UNIQUE NOT NULL,
                shift_id INTEGER REFERENCES cash_shifts(id) ON DELETE SET NULL,
                customer_name TEXT NOT NULL DEFAULT 'Naqd mijoz',
                payment_type TEXT NOT NULL DEFAULT 'naqd',
                subtotal_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                tax_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                tax_label TEXT NOT NULL DEFAULT '',
                tax_rate NUMERIC(5, 2) NOT NULL DEFAULT 0,
                tax_mode TEXT NOT NULL DEFAULT 'inclusive',
                tax_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                total_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                cost_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                profit_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                paid_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                cash_received NUMERIC(14, 2) NOT NULL DEFAULT 0,
                change_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                is_fiscal BOOLEAN NOT NULL DEFAULT FALSE,
                fiscal_status TEXT NOT NULL DEFAULT 'none',
                fiscal_sign TEXT,
                fiscal_qr TEXT,
                company_tin TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )

        # Mavjud jadvallarga yangi ustunlarni xavfsiz qo'shish
        await conn.execute(
            """
            ALTER TABLE items
                ADD COLUMN IF NOT EXISTS sale_price NUMERIC(14, 2) NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS manual_cost NUMERIC(14, 2) NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS extra_cost NUMERIC(14, 2) NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS ikpu_code TEXT NOT NULL DEFAULT '',
                ADD COLUMN IF NOT EXISTS package_code TEXT NOT NULL DEFAULT '',
                ADD COLUMN IF NOT EXISTS barcode TEXT NOT NULL DEFAULT '';

            ALTER TABLE stock_movements
                ADD COLUMN IF NOT EXISTS extra_cost NUMERIC(14, 2) NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS note TEXT NOT NULL DEFAULT '';

            ALTER TABLE sales
                ADD COLUMN IF NOT EXISTS receipt_id INTEGER REFERENCES receipts(id) ON DELETE SET NULL,
                ADD COLUMN IF NOT EXISTS shift_id INTEGER REFERENCES cash_shifts(id) ON DELETE SET NULL,
                ADD COLUMN IF NOT EXISTS subtotal_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(5, 2) NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS is_fiscal BOOLEAN NOT NULL DEFAULT FALSE,
                ADD COLUMN IF NOT EXISTS ikpu_code TEXT NOT NULL DEFAULT '';

            ALTER TABLE cash_transactions
                ADD COLUMN IF NOT EXISTS shift_id INTEGER REFERENCES cash_shifts(id) ON DELETE SET NULL,
                ADD COLUMN IF NOT EXISTS receipt_id INTEGER REFERENCES receipts(id) ON DELETE SET NULL;

            UPDATE sales
            SET subtotal_amount = total_amount
            WHERE subtotal_amount = 0 AND total_amount > 0;
            """
        )

        # Tezlik uchun indekslar
        await conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_user_sessions_active
                ON user_sessions (user_login) WHERE revoked_at IS NULL;
            CREATE INDEX IF NOT EXISTS idx_attendance_work_date
                ON attendance_logs (work_date);
            CREATE INDEX IF NOT EXISTS idx_stock_movements_item_type
                ON stock_movements (item_id, movement_type);
            CREATE INDEX IF NOT EXISTS idx_stock_movements_ref
                ON stock_movements (reference_type, reference_id);
            CREATE INDEX IF NOT EXISTS idx_sales_created_at
                ON sales (created_at);
            CREATE INDEX IF NOT EXISTS idx_sales_receipt_id
                ON sales (receipt_id);
            CREATE INDEX IF NOT EXISTS idx_sales_shift_id
                ON sales (shift_id);
            CREATE INDEX IF NOT EXISTS idx_receipts_created_at
                ON receipts (created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_receipts_shift_id
                ON receipts (shift_id);
            CREATE INDEX IF NOT EXISTS idx_cash_tx_created_at
                ON cash_transactions (created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_cash_tx_shift_id
                ON cash_transactions (shift_id);
            CREATE INDEX IF NOT EXISTS idx_cash_tx_receipt_id
                ON cash_transactions (receipt_id);
            CREATE INDEX IF NOT EXISTS idx_payroll_tx_period_emp
                ON payroll_transactions (period_month, employee_id);
            """
        )

        # Ombor balans triggerga sinxronizatsiya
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

        await conn.execute(
            """
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS check_in TIMESTAMP;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS check_out TIMESTAMP;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS worked_minutes INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS in_lat DOUBLE PRECISION;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS in_lon DOUBLE PRECISION;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS out_lat DOUBLE PRECISION;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS out_lon DOUBLE PRECISION;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS in_dist DOUBLE PRECISION;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS out_dist DOUBLE PRECISION;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS in_acc DOUBLE PRECISION;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS out_acc DOUBLE PRECISION;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS late_minutes INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS early_minutes INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE attendance_logs ADD COLUMN IF NOT EXISTS flags TEXT NOT NULL DEFAULT '';
            """
        )

        try:
            await conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_attendance_emp_date ON attendance_logs (employee_id, work_date)"
            )
        except Exception as e:
            logger.warning("attendance unique index yaratilmadi (takroriy yozuvlar bor?): %s", e)

        defaults = {
            "work_start": "",
            "work_end": "",
            "late_grace_min": "10",
            "max_accuracy_m": "150",
            "company_name": "Osytems",
            "company_tagline": "ERP Boshqaruv Tizimi",
            "admin_name": "Rahbar (Admin)",
            "admin_role": "Bosh direktor",
            "office_lat": "",
            "office_lon": "",
            "office_radius_m": "200",
            "daily_report_time": "20:00",
            "cert_version": "1",
            "tax_enabled": "false",
            "tax_label": "QQS",
            "tax_rate": "12",
            "tax_mode": "inclusive",
            "company_tin": "",
            "company_address": "",
            "company_phone": "",
            "receipt_footer": "Xaridingiz uchun rahmat!",
            "currency_label": "so'm",
            "default_theme": "glass",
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


async def get_settings_map(conn) -> dict[str, str]:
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


# --- SESSIYA BOSHQARUVI (DB ASOSIDA, REVOCATION QOLLAB-QUVVATLANADI) ---
async def create_db_session(conn, login: str, cert_version: str, request: web.Request) -> tuple[str, str, str]:
    raw_token = secrets.token_urlsafe(32)
    tok_hash = hash_token(raw_token)
    session_id = str(uuid.uuid4())
    ua = (request.headers.get("User-Agent") or "")[:300]
    device_name, browser, os_name = parse_device_info(ua)
    ip = get_client_ip(request)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=SESSION_TTL_SECONDS)

    await conn.execute(
        """
        INSERT INTO user_sessions (
            id, user_login, token_hash, device_name, browser, os_name,
            ip_address, user_agent, cert_version, expires_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        """,
        session_id,
        login,
        tok_hash,
        device_name,
        browser,
        os_name,
        ip,
        ua,
        str(cert_version),
        expires_at,
    )
    return session_id, raw_token, device_name


async def get_active_session(request: web.Request) -> dict | None:
    raw_token = extract_session_token(request)
    if not raw_token:
        return None
    tok_hash = hash_token(raw_token)
    async with pool.acquire() as conn:
        ver = await get_cert_version(conn)
        row = await conn.fetchrow(
            """
            SELECT id, user_login, device_name, ip_address, cert_version, expires_at, last_active_at
            FROM user_sessions
            WHERE token_hash = $1
              AND revoked_at IS NULL
              AND expires_at > NOW()
            """,
            tok_hash,
        )
        if not row:
            return None
        if not hmac.compare_digest(str(row["cert_version"]), str(ver)):
            return None
        if not hmac.compare_digest(str(row["user_login"]), ADMIN_LOGIN):
            return None

        # Har so'rovda emas, faqat 60 soniyadan oshsa last_active_at yangilanadi (tezlik uchun)
        await conn.execute(
            """
            UPDATE user_sessions
            SET last_active_at = NOW()
            WHERE id = $1 AND last_active_at < NOW() - INTERVAL '60 seconds'
            """,
            row["id"],
        )
        return dict(row)


# --- TEZKOR BATCH HISOB-KITOBLAR ---
async def compute_all_unit_costs(conn) -> dict[int, float]:
    """Barcha mahsulotlar tannarxini 3 ta so'rovda hisoblaydi (N+1 yo'q)."""
    item_rows = await conn.fetch("SELECT id, manual_cost, extra_cost FROM items")
    avg_rows = await conn.fetch(
        """
        SELECT item_id,
               COALESCE(
                   SUM(quantity * (unit_price + COALESCE(extra_cost, 0))) / NULLIF(SUM(quantity), 0),
                   0
               ) AS avg_cost
        FROM stock_movements
        WHERE movement_type = 'IN' AND unit_price > 0
        GROUP BY item_id
        """
    )
    bom_rows = await conn.fetch(
        "SELECT finished_item_id, material_item_id, quantity_required, waste_percent FROM bom_recipes"
    )

    manual_map = {r["id"]: float(r["manual_cost"] or 0) for r in item_rows}
    extra_map = {r["id"]: float(r["extra_cost"] or 0) for r in item_rows}
    avg_map = {r["item_id"]: float(r["avg_cost"] or 0) for r in avg_rows}
    bom_map: dict[int, list] = {}
    for b in bom_rows:
        bom_map.setdefault(b["finished_item_id"], []).append(b)

    memo: dict[int, float] = {}

    def resolve(item_id: int, visiting: set[int]) -> float:
        if item_id in memo:
            return memo[item_id]
        if item_id in visiting:
            return 0.0
        visiting.add(item_id)

        recipes = bom_map.get(item_id)
        if recipes:
            total = 0.0
            for r in recipes:
                eff_qty = float(r["quantity_required"]) * (1.0 + float(r["waste_percent"]) / 100.0)
                total += eff_qty * resolve(r["material_item_id"], visiting)
            total += extra_map.get(item_id, 0.0)
            result = round(total, 2)
        elif avg_map.get(item_id, 0.0) > 0:
            result = round(avg_map[item_id], 2)
        else:
            result = round(manual_map.get(item_id, 0.0) + extra_map.get(item_id, 0.0), 2)

        visiting.remove(item_id)
        memo[item_id] = result
        return result

    for r in item_rows:
        resolve(r["id"], set())
    return memo


async def compute_payroll(conn, period_month: str) -> list[dict]:
    """Oylik hisob-kitobni atigi 4 ta SQL so'rovda hisoblaydi."""
    y_str, m_str = period_month.split("-")
    year_i, month_i = int(y_str), int(m_str)
    start_d = date(year_i, month_i, 1)
    end_d = date(year_i + 1, 1, 1) if month_i == 12 else date(year_i, month_i + 1, 1)

    employees = await conn.fetch(
        "SELECT id, full_name, role, salary_type, base_rate FROM employees WHERE is_active = TRUE ORDER BY id ASC"
    )
    att_rows = await conn.fetch(
        """
        SELECT employee_id,
               COALESCE(SUM(worked_minutes), 0) AS mins,
               COUNT(*) FILTER (WHERE check_in IS NOT NULL) AS days
        FROM attendance_logs
        WHERE work_date >= $1 AND work_date < $2
        GROUP BY employee_id
        """,
        start_d,
        end_d,
    )
    prod_rows = await conn.fetch(
        """
        SELECT worker_id AS employee_id, COALESCE(SUM(produced_qty), 0) AS qty
        FROM production_orders
        WHERE worker_id IS NOT NULL
          AND (completed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date >= $1
          AND (completed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Tashkent')::date < $2
        GROUP BY worker_id
        """,
        start_d,
        end_d,
    )
    tx_rows = await conn.fetch(
        """
        SELECT employee_id, tx_type, COALESCE(SUM(amount), 0) AS total
        FROM payroll_transactions
        WHERE period_month = $1
        GROUP BY employee_id, tx_type
        """,
        period_month,
    )

    att_map = {r["employee_id"]: (float(r["mins"] or 0), int(r["days"] or 0)) for r in att_rows}
    prod_map = {r["employee_id"]: float(r["qty"] or 0) for r in prod_rows}
    tx_map: dict[int, dict[str, float]] = {}
    for r in tx_rows:
        tx_map.setdefault(r["employee_id"], {})[r["tx_type"]] = float(r["total"] or 0)

    result = []
    for e in employees:
        emp_id = e["id"]
        s_type = e["salary_type"]
        rate = float(e["base_rate"] or 0)
        mins, days_i = att_map.get(emp_id, (0.0, 0))

        if s_type == "hourly":
            hours = round(mins / 60.0, 2)
            base_earned = round(hours * rate, 2)
            work_summary = f"{hours:g} soat"
        elif s_type == "piecework":
            qty_f = prod_map.get(emp_id, 0.0)
            base_earned = round(qty_f * rate, 2)
            work_summary = f"{qty_f:g} birlik"
        else:
            base_earned = round((rate / 26.0) * min(days_i, 26), 2) if days_i > 0 else 0.0
            work_summary = f"{days_i} kun"

        emp_tx = tx_map.get(emp_id, {})
        bonus = emp_tx.get("bonus", 0.0)
        penalty = emp_tx.get("penalty", 0.0)
        advance = emp_tx.get("advance", 0.0)
        payout = emp_tx.get("payout", 0.0)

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


# --- KASSA SMENASI (X / Z-HISOBOT) ---
async def get_or_open_shift(conn, opened_by: str, opening_cash: Decimal = Decimal("0")) -> dict:
    row = await conn.fetchrow("SELECT * FROM cash_shifts WHERE status = 'open' ORDER BY id DESC LIMIT 1")
    if row:
        return dict(row)
    count_today = await conn.fetchval(
        "SELECT COUNT(*) FROM cash_shifts WHERE (opened_at AT TIME ZONE 'Asia/Tashkent')::date = $1",
        uz_now().date(),
    )
    shift_num = f"SM-{uz_now().strftime('%Y%m%d')}-{int(count_today) + 1:02d}"
    row = await conn.fetchrow(
        """
        INSERT INTO cash_shifts (shift_number, opened_by, opening_cash, expected_cash, status)
        VALUES ($1, $2, $3, $3, 'open')
        RETURNING *
        """,
        shift_num,
        opened_by,
        q_money(opening_cash),
    )
    return dict(row)


async def compute_shift_summary(conn, shift: dict) -> dict:
    sid = shift["id"]
    rec_agg = await conn.fetchrow(
        """
        SELECT COUNT(*) AS receipts_count,
               COALESCE(SUM(total_amount), 0) AS sales_total,
               COALESCE(SUM(tax_amount), 0) AS tax_total,
               COALESCE(SUM(paid_amount) FILTER (WHERE payment_type = 'naqd'), 0) AS cash_sales,
               COALESCE(SUM(paid_amount) FILTER (WHERE payment_type IN ('karta', 'click')), 0) AS card_sales,
               COALESCE(SUM(total_amount - paid_amount), 0) AS debt_sales
        FROM receipts
        WHERE shift_id = $1
        """,
        sid,
    )
    # Kassa harakatlaridan qarz undirish va naqd chiqimlar
    cash_agg = await conn.fetchrow(
        """
        SELECT COALESCE(SUM(amount) FILTER (WHERE tx_type = 'IN' AND category = 'Nasiya qarz tolovi' AND payment_method = 'naqd'), 0) AS debt_collected_cash,
               COALESCE(SUM(amount) FILTER (WHERE tx_type = 'OUT' AND payment_method = 'naqd'), 0) AS expenses_cash
        FROM cash_transactions
        WHERE shift_id = $1
        """,
        sid,
    )
    opening_cash = float(shift["opening_cash"] or 0)
    cash_sales = float(rec_agg["cash_sales"] or 0)
    card_sales = float(rec_agg["card_sales"] or 0)
    debt_sales = float(rec_agg["debt_sales"] or 0)
    debt_collected_cash = float(cash_agg["debt_collected_cash"] or 0)
    expenses_cash = float(cash_agg["expenses_cash"] or 0)
    expected_cash = round(opening_cash + cash_sales + debt_collected_cash - expenses_cash, 2)

    opened_uz = shift["opened_at"].astimezone(TZ_UZ).strftime("%d.%m.%Y %H:%M") if shift["opened_at"] else ""
    closed_uz = shift["closed_at"].astimezone(TZ_UZ).strftime("%d.%m.%Y %H:%M") if shift["closed_at"] else None

    return {
        "id": sid,
        "shift_number": shift["shift_number"],
        "status": shift["status"],
        "opened_by": shift["opened_by"],
        "opened_at": opened_uz,
        "closed_at": closed_uz,
        "opening_cash": opening_cash,
        "receipts_count": int(rec_agg["receipts_count"] or 0),
        "sales_total": round(float(rec_agg["sales_total"] or 0), 2),
        "cash_total": round(cash_sales, 2),
        "card_total": round(card_sales, 2),
        "debt_total": round(debt_sales, 2),
        "tax_total": round(float(rec_agg["tax_total"] or 0), 2),
        "debt_collected_cash": round(debt_collected_cash, 2),
        "expenses_cash": round(expenses_cash, 2),
        "expected_cash": expected_cash,
        "closing_cash": float(shift["closing_cash"]) if shift["closing_cash"] is not None else None,
        "diff_cash": float(shift["diff_cash"]) if shift["diff_cash"] is not None else None,
        "note": shift.get("note") or "",
    }


async def generate_next_receipt_no(conn) -> str:
    seq = await conn.fetchval("SELECT COALESCE(MAX(id), 0) + 1 FROM receipts")
    return f"CHK-{int(seq):06d}"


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
            logger.warning("Telegram xabar yuborilmadi (%s): %s", cid, e)


async def notify_admin_bg(text: str):
    if not ADMIN_ID:
        return
    try:
        await bot.send_message(ADMIN_ID, text, parse_mode="HTML")
    except Exception as e:
        logger.warning("Admin ogohlantirishi yuborilmadi: %s", e)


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
    alerts = [
        f"• <code>{r['sku']}</code> <b>{r['name']}</b>: <b>{float(r['qty']):g} {r['unit']}</b> (min: {float(r['min_stock_alert']):g})"
        for r in rows
        if float(r["qty"]) <= float(r["min_stock_alert"])
    ]
    if alerts:
        await notify_managers("🚨 <b>Omborda kam qoldiq:</b>\n\n" + "\n".join(alerts), conn=conn)


async def build_daily_report_text(conn, report_date: date) -> str:
    cfg = await get_settings_map(conn)
    comp = cfg.get("company_name", "Osytems")
    tax_on = is_true(cfg.get("tax_enabled"))

    total_emp = await conn.fetchval("SELECT COUNT(*) FROM employees WHERE is_active = TRUE")
    present_emp = await conn.fetchval(
        "SELECT COUNT(*) FROM attendance_logs WHERE work_date = $1 AND check_in IS NOT NULL",
        report_date,
    )
    sales_agg = await conn.fetchrow(
        """
        SELECT COALESCE(SUM(total_amount), 0) AS s_sum,
               COALESCE(SUM(profit_amount), 0) AS p_sum,
               COALESCE(SUM(tax_amount), 0) AS t_sum
        FROM sales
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
    cash_agg = await conn.fetchrow(
        """
        SELECT COALESCE(SUM(amount) FILTER (WHERE tx_type = 'IN'), 0) AS c_in,
               COALESCE(SUM(amount) FILTER (WHERE tx_type = 'OUT'), 0) AS c_out
        FROM cash_transactions
        """
    )
    debt_all = await conn.fetchval(
        "SELECT COALESCE(SUM(total_amount - paid_amount), 0) FROM sales WHERE total_amount > paid_amount"
    )
    tax_line = (
        f"\n🧾 Soliq ({cfg.get('tax_label', 'QQS')}): <b>{fmt_num(sales_agg['t_sum'])} so'm</b>"
        if tax_on
        else ""
    )
    return (
        f"📊 <b>{comp} — Kunlik hisobot ({report_date.strftime('%d.%m.%Y')})</b>\n\n"
        f"👥 Davomat: <b>{present_emp} / {total_emp}</b> xodim\n"
        f"🛒 Bugungi sotuv: <b>{fmt_num(sales_agg['s_sum'])} so'm</b>\n"
        f"📈 Yalpi foyda: <b>{fmt_num(sales_agg['p_sum'])} so'm</b>"
        f"{tax_line}\n"
        f"💸 Xarajatlar: <b>{fmt_num(exp_sum)} so'm</b>\n"
        f"💵 Kassadagi qoldiq: <b>{fmt_num(float(cash_agg['c_in']) - float(cash_agg['c_out']))} so'm</b>\n"
        f"⏳ Mijozlar qarzi: <b>{fmt_num(debt_all)} so'm</b>"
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
                target_time = (
                    await conn.fetchval("SELECT value FROM bot_settings WHERE key = 'daily_report_time'") or "20:00"
                )
                if now_uz.strftime("%H:%M") == target_time.strip():
                    report = await build_daily_report_text(conn, today_d)
                    await notify_managers(report, conn=conn)
                    last_sent_date = today_d
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Scheduler xatosi: %s", e)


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
        rows.append([KeyboardButton(text="🔐 Kirish sertifikati (.cert)"), KeyboardButton(text="📱 Faol qurilmalar")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    uid = message.from_user.id
    emp = await get_employee(uid)
    if not emp and uid != ADMIN_ID:
        await message.answer(
            "⛔ Siz tizimda xodim sifatida ro'yxatdan o'tmagansiz.\n"
            f"Telegram ID: <code>{uid}</code>\n"
            "Rahbarga ushbu ID raqamni yuboring.",
            parse_mode="HTML",
        )
        return

    async with pool.acquire() as conn:
        comp = await conn.fetchval("SELECT value FROM bot_settings WHERE key = 'company_name'") or "ERP"

    role = emp["role"] if emp else "admin"
    name = emp["full_name"] if emp else "Rahbar (Admin)"
    extra = (
        "\n\n🔐 Veb-panelga kirish sertifikati: <b>/sertifikat</b>\n"
        "📱 Veb-panelga kirgan qurilmalar: <b>/sessiyalar</b>"
        if uid == ADMIN_ID
        else ""
    )
    await message.answer(
        f"👋 Assalomu alaykum, <b>{name}</b>!\n<b>{comp}</b> tizimiga xush kelibsiz.{extra}",
        reply_markup=build_main_keyboard(uid, role),
        parse_mode="HTML",
    )


@dp.message(Command("sertifikat"))
@dp.message(F.text == "🔐 Kirish sertifikati (.cert)")
async def cmd_send_certificate(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    if not ADMIN_PASSWORD:
        await message.answer("⚠️ Render sozlamalarida <b>ADMIN_PASSWORD</b> o'rnatilmagan!", parse_mode="HTML")
        return

    async with pool.acquire() as conn:
        cfg = await get_settings_map(conn)
        ver = str(cfg.get("cert_version", "1"))
        comp = cfg.get("company_name", "Osytems")

    safe_name = "".join(ch.lower() for ch in comp if ch.isalnum()) or "erp"
    cert_bytes = generate_certificate_bytes(ADMIN_LOGIN, ver, system_name=f"{comp} ERP")
    doc = BufferedInputFile(cert_bytes, filename=f"{safe_name}_admin.cert")
    await message.answer_document(
        document=doc,
        caption=(
            f"🔐 <b>{comp} — Kirish sertifikati (v{ver})</b>\n\n"
            f"👤 Login: <code>{ADMIN_LOGIN}</code>\n"
            "🔑 Parol: <i>Render sozlamasidagi ADMIN_PASSWORD</i>\n\n"
            "Agar fayl begona qo'liga tushsa, <b>/yangi_sertifikat</b> yuboring — eski fayl va barcha sessiyalar darhol yopiladi."
        ),
        parse_mode="HTML",
    )


@dp.message(Command("yangi_sertifikat"))
async def cmd_rotate_certificate(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    async with pool.acquire() as conn:
        cfg = await get_settings_map(conn)
        new_ver = str(int(cfg.get("cert_version", "1")) + 1)
        comp = cfg.get("company_name", "Osytems")
        await set_setting(conn, "cert_version", new_ver)
        await conn.execute("UPDATE user_sessions SET revoked_at = NOW() WHERE revoked_at IS NULL")

    safe_name = "".join(ch.lower() for ch in comp if ch.isalnum()) or "erp"
    cert_bytes = generate_certificate_bytes(ADMIN_LOGIN, new_ver, system_name=f"{comp} ERP")
    doc = BufferedInputFile(cert_bytes, filename=f"{safe_name}_admin.cert")
    await message.answer_document(
        document=doc,
        caption=(
            f"♻️ <b>Yangi sertifikat yaratildi (v{new_ver})</b>\n\n"
            "🚫 Oldingi sertifikatlar va barcha faol veb-sessiyalar darhol bloklandi."
        ),
        parse_mode="HTML",
    )


@dp.message(Command("sessiyalar"))
@dp.message(F.text == "📱 Faol qurilmalar")
async def cmd_list_sessions(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT device_name, ip_address, last_active_at
            FROM user_sessions
            WHERE revoked_at IS NULL AND expires_at > NOW()
            ORDER BY last_active_at DESC
            """
        )
    if not rows:
        await message.answer("📱 Hozircha faol veb-sessiya yo'q.")
        return
    lines = ["📱 <b>Faol qurilmalar (veb-panel):</b>\n"]
    for i, r in enumerate(rows, 1):
        ts = r["last_active_at"].astimezone(TZ_UZ).strftime("%d.%m %H:%M")
        lines.append(f"{i}. <b>{r['device_name']}</b>\n   IP: <code>{r['ip_address'] or '—'}</code> · Oxirgi faollik: {ts}")
    lines.append("\nBiror qurilmani chiqarish uchun veb-panel → <b>Faol qurilmalar</b> bo'limiga kiring.")
    await message.answer("\n".join(lines), parse_mode="HTML")


# --- GPS DAVOMAT ---
def parse_coord(val, lo: float, hi: float):
    """'41,2995' yoki '41.2995' ni float qiladi. Bo'sh bo'lsa None, noto'g'ri bo'lsa ValueError."""
    txt = str(val or "").strip().replace(",", ".")
    if not txt:
        return None
    f = float(txt)
    if not (lo <= f <= hi):
        raise ValueError("range")
    return f


def parse_hhmm(val):
    """'09:00' -> daqiqa (540). Bo'sh yoki noto'g'ri bo'lsa None."""
    try:
        h, m = str(val or "").strip().split(":")
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return h * 60 + m
    except Exception:
        pass
    return None


def _num(val, default: float, lo: float, hi: float) -> float:
    try:
        f = float(str(val or "").strip().replace(",", "."))
    except ValueError:
        return default
    return min(max(f, lo), hi)


async def get_office_cfg(conn) -> dict:
    cfg = await get_settings_map(conn)
    try:
        lat = parse_coord(cfg.get("office_lat"), -90, 90)
        lon = parse_coord(cfg.get("office_lon"), -180, 180)
    except ValueError:
        lat = lon = None
    if lat is None or lon is None:
        lat = lon = None
    return {
        "lat": lat,
        "lon": lon,
        "radius": _num(cfg.get("office_radius_m"), 200.0, 20.0, 5000.0),
        "work_start": parse_hhmm(cfg.get("work_start")),
        "work_end": parse_hhmm(cfg.get("work_end")),
        "grace": int(_num(cfg.get("late_grace_min"), 10, 0, 180)),
        "max_acc": _num(cfg.get("max_accuracy_m"), 150.0, 20.0, 2000.0),
    }


def _add_flag(flags: str, flag: str) -> str:
    items = [f for f in (flags or "").split(",") if f]
    if flag not in items:
        items.append(flag)
    return ",".join(items)


@dp.message(F.text.in_({"📍 Ishga keldim", "🏁 Ishdan ketdim"}))
async def ask_attendance_location(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp:
        return
    _pending_att_action[message.from_user.id] = "in" if message.text == "📍 Ishga keldim" else "out"
    loc_kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📡 Joylashuvni (GPS) yuborish", request_location=True)],
            [KeyboardButton(text="🔙 Bekor qilish")],
        ],
        resize_keyboard=True,
    )
    await message.answer(
        "📍 Pastdagi tugma orqali <b>hozirgi joylashuvingizni</b> yuboring.\n"
        "<i>Telefoningizda GPS yoqilgan bo'lsin. Xaritadan qo'lda joy tanlash qabul qilinmaydi.</i>",
        reply_markup=loc_kb,
        parse_mode="HTML",
    )


@dp.message(Command("ofis_joyi"))
async def set_office_cmd(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    _pending_att_action[message.from_user.id] = "set_office"
    loc_kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📡 Ofis joylashuvini yuborish", request_location=True)],
            [KeyboardButton(text="🔙 Bekor qilish")],
        ],
        resize_keyboard=True,
    )
    await message.answer(
        "🏢 Ofis (ishxona) ichida turib pastdagi tugmani bosing. Shu nuqta davomat markazi bo'ladi.",
        reply_markup=loc_kb,
    )


@dp.message(F.text == "🔙 Bekor qilish")
async def cancel_location(message: types.Message):
    _pending_att_action.pop(message.from_user.id, None)
    emp = await get_employee(message.from_user.id)
    role = emp["role"] if emp else "worker"
    await message.answer("Bekor qilindi.", reply_markup=build_main_keyboard(message.from_user.id, role))


async def _process_attendance_location(message: types.Message):
    uid = message.from_user.id
    pending = _pending_att_action.pop(uid, None)
    loc = message.location
    lat, lon = loc.latitude, loc.longitude
    acc = getattr(loc, "horizontal_accuracy", None)

    # Admin: ofis nuqtasini belgilash
    if pending == "set_office" and uid == ADMIN_ID:
        async with pool.acquire() as conn:
            await set_setting(conn, "office_lat", f"{lat:.7f}")
            await set_setting(conn, "office_lon", f"{lon:.7f}")
        emp = await get_employee(uid)
        await message.answer(
            f"✅ Ofis joylashuvi saqlandi.\n<code>{lat:.6f}, {lon:.6f}</code>\n"
            "Radiusni veb-panel → Sozlamalar bo'limida o'zgartirishingiz mumkin.",
            parse_mode="HTML",
            reply_markup=build_main_keyboard(uid, emp["role"] if emp else "admin"),
        )
        return

    emp = await get_employee(uid)
    if not emp:
        return
    kb = build_main_keyboard(uid, emp["role"])

    # Eski yoki boshqadan uzatilgan joylashuvni qabul qilmaymiz
    if getattr(message, "forward_origin", None) or getattr(message, "forward_date", None):
        await message.answer("🚫 Uzatilgan (forward) joylashuv qabul qilinmaydi. GPS tugmasidan foydalaning.", reply_markup=kb)
        return
    msg_dt = message.date
    if msg_dt is not None:
        if msg_dt.tzinfo is None:
            msg_dt = msg_dt.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - msg_dt).total_seconds() > 180:
            await message.answer("⏱ Joylashuv eskirgan. Iltimos, qaytadan yuboring.", reply_markup=kb)
            return

    flags = ""
    if acc is None:
        flags = _add_flag(flags, "no_accuracy")  # qo'lda tanlangan nuqtalarda odatda aniqlik bo'lmaydi
    if getattr(loc, "live_period", None):
        flags = _add_flag(flags, "live")

    async with pool.acquire() as conn:
        office = await get_office_cfg(conn)
        if office["lat"] is None:
            await message.answer(
                "⚙️ Ofis joylashuvi hali sozlanmagan. Admin bilan bog'laning.",
                reply_markup=kb,
            )
            if ADMIN_ID:
                await notify_admin_bg("⚙️ Davomat ishlamayapti: ofis joylashuvi sozlanmagan. Botga /ofis_joyi buyrug'ini yuboring.")
            return

        if acc is not None and acc > office["max_acc"]:
            await message.answer(
                f"📡 GPS aniqligi past (±{acc:.0f} m). Ochiq joyga chiqib, GPS'ni yoqib qayta urining.",
                reply_markup=kb,
            )
            return

        dist = haversine_meters(lat, lon, office["lat"], office["lon"])
        tol = min(acc or 0.0, 50.0)
        if dist - tol > office["radius"]:
            await message.answer(
                f"🚫 <b>Ishxona hududidan tashqaridasiz!</b>\nMasofa: <b>{dist:.0f} m</b> (ruxsat: {office['radius']:.0f} m).",
                reply_markup=kb,
                parse_mode="HTML",
            )
            return

        now_local = uz_now()
        today_d = now_local.date()
        now_naive = now_local.replace(tzinfo=None)
        now_min = now_local.hour * 60 + now_local.minute

        open_row = await conn.fetchrow(
            """
            SELECT * FROM attendance_logs
            WHERE employee_id = $1 AND check_in IS NOT NULL AND check_out IS NULL AND check_in > $2
            ORDER BY check_in DESC LIMIT 1
            """,
            emp["id"],
            now_naive - timedelta(hours=20),
        )
        action = pending or ("out" if open_row else "in")

        if action == "in":
            if open_row:
                await message.answer(
                    f"ℹ️ Siz soat <b>{open_row['check_in'].strftime('%H:%M')}</b> dan beri ishdasiz. Ketayotganda «🏁 Ishdan ketdim» tugmasini bosing.",
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                return
            today_row = await conn.fetchrow(
                "SELECT * FROM attendance_logs WHERE employee_id = $1 AND work_date = $2", emp["id"], today_d
            )
            if today_row and today_row["check_in"]:
                await message.answer(
                    f"ℹ️ Bugun siz soat <b>{today_row['check_in'].strftime('%H:%M')}</b> da kelganingizni va "
                    f"<b>{today_row['check_out'].strftime('%H:%M') if today_row['check_out'] else '—'}</b> da ketganingizni belgilagansiz.",
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                return
            late = 0
            if office["work_start"] is not None and now_min - office["work_start"] > office["grace"]:
                late = now_min - office["work_start"]
            await conn.execute(
                """
                INSERT INTO attendance_logs (employee_id, work_date, check_in, in_lat, in_lon, in_dist, in_acc, late_minutes, flags)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                ON CONFLICT (employee_id, work_date)
                DO UPDATE SET check_in = EXCLUDED.check_in, in_lat = EXCLUDED.in_lat, in_lon = EXCLUDED.in_lon,
                              in_dist = EXCLUDED.in_dist, in_acc = EXCLUDED.in_acc,
                              late_minutes = EXCLUDED.late_minutes, flags = EXCLUDED.flags
                """,
                emp["id"], today_d, now_naive, lat, lon, dist, acc, late, flags,
            )
            late_txt = f"\n⏰ Kechikish: <b>{late} daqiqa</b>" if late else "\n👍 O'z vaqtida!"
            await message.answer(
                f"✅ <b>Ishga kelganingiz qayd etildi!</b>\n🕒 {now_local.strftime('%H:%M')} · 📏 ofisdan {dist:.0f} m{late_txt}",
                reply_markup=kb,
                parse_mode="HTML",
            )
            if flags:
                await notify_managers(
                    f"⚠️ <b>{emp['full_name']}</b> davomati shubhali belgilandi (aniqlik ma'lumoti yo'q — joy qo'lda tanlangan bo'lishi mumkin).",
                    conn,
                )
        else:
            if not open_row:
                today_row = await conn.fetchrow(
                    "SELECT * FROM attendance_logs WHERE employee_id = $1 AND work_date = $2", emp["id"], today_d
                )
                if today_row and today_row["check_out"]:
                    await message.answer(
                        f"ℹ️ Siz bugun soat <b>{today_row['check_out'].strftime('%H:%M')}</b> da ketganingizni belgilagansiz.",
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                else:
                    await message.answer("⚠️ Avval «📍 Ishga keldim» tugmasini bosing.", reply_markup=kb)
                return
            mins = max(1, int((now_naive - open_row["check_in"]).total_seconds() // 60))
            early = 0
            if (
                office["work_end"] is not None
                and open_row["work_date"] == today_d
                and now_min < office["work_end"]
            ):
                early = office["work_end"] - now_min
            await conn.execute(
                """
                UPDATE attendance_logs
                SET check_out = $1, worked_minutes = $2, out_lat = $3, out_lon = $4,
                    out_dist = $5, out_acc = $6, early_minutes = $7, flags = $8
                WHERE id = $9
                """,
                now_naive, mins, lat, lon, dist, acc, early,
                _add_flag(open_row["flags"] or "", flags) if flags else (open_row["flags"] or ""),
                open_row["id"],
            )
            hrs, rem_m = divmod(mins, 60)
            early_txt = f"\n⚠️ Ish vaqti tugashidan {early} daqiqa oldin ketdingiz." if early else ""
            await message.answer(
                f"🏁 <b>Ishdan ketganingiz qayd etildi!</b>\n🕒 {now_local.strftime('%H:%M')} · ⏱ {hrs} soat {rem_m} daq{early_txt}",
                reply_markup=kb,
                parse_mode="HTML",
            )


@dp.message(F.location)
async def handle_attendance_location(message: types.Message):
    try:
        await _process_attendance_location(message)
    except Exception as e:
        import traceback
        logger.exception("Davomat xatosi")
        tb_short = "".join(traceback.format_exception(type(e), e, e.__traceback__))[-900:]
        try:
            await message.answer("⚠️ Davomatni qayd etishda xatolik yuz berdi. Birozdan so'ng qayta urinib ko'ring.")
        except Exception:
            pass
        try:
            await bot.send_message(ADMIN_ID, f"🛠 Davomat xatosi:\n<pre>{tb_short.replace('<', '&lt;')}</pre>", parse_mode="HTML")
        except Exception:
            pass


@dp.message(Command("hisobot_vaqti"))
async def set_report_time_cmd(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        _, raw_time = message.text.split(" ", 1)
        h_int, m_int = [int(x) for x in raw_time.strip().split(":")]
        if not (0 <= h_int <= 23 and 0 <= m_int <= 59):
            raise ValueError()
        formatted = f"{h_int:02d}:{m_int:02d}"
        async with pool.acquire() as conn:
            await set_setting(conn, "daily_report_time", formatted)
        await message.answer(f"✅ Kunlik hisobot vaqti: <b>{formatted}</b>", parse_mode="HTML")
    except Exception:
        await message.answer("❌ Namuna: <code>/hisobot_vaqti 20:00</code>", parse_mode="HTML")


@dp.message(F.text == "💵 Oylik hisob-kitob (Rahbar)")
async def payroll_report_cmd(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return
    period_month = uz_now().strftime("%Y-%m")
    async with pool.acquire() as conn:
        rows = await compute_payroll(conn, period_month)
    lines = [f"💵 <b>Oylik hisob-kitob ({period_month})</b>\n"]
    for r in rows:
        lines.append(
            f"👤 <b>{r['full_name']}</b> ({r['work_summary']})\n"
            f"   Jami: <b>{fmt_num(r['net_salary'])}</b> | Avans: {fmt_num(r['advance'])} | Qoldiq: <b>{fmt_num(r['remaining_due'])} so'm</b>"
        )
    lines.append(f"\n📊 Jami hisoblangan: <b>{fmt_num(sum(r['net_salary'] for r in rows))} so'm</b>")
    lines.append(f"⏳ To'lanishi kerak: <b>{fmt_num(sum(r['remaining_due'] for r in rows))} so'm</b>")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(F.text == "💰 Kassa va Sotuv hisoboti")
async def finance_report_cmd(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return
    async with pool.acquire() as conn:
        cash_agg = await conn.fetchrow(
            """
            SELECT COALESCE(SUM(amount) FILTER (WHERE tx_type = 'IN'), 0) AS c_in,
                   COALESCE(SUM(amount) FILTER (WHERE tx_type = 'OUT'), 0) AS c_out
            FROM cash_transactions
            """
        )
        s_agg = await conn.fetchrow(
            """
            SELECT COALESCE(SUM(total_amount), 0) AS s_sum,
                   COALESCE(SUM(profit_amount), 0) AS p_sum,
                   COALESCE(SUM(total_amount - paid_amount) FILTER (WHERE total_amount > paid_amount), 0) AS debt
            FROM sales
            """
        )
    balance = float(cash_agg["c_in"]) - float(cash_agg["c_out"])
    net_profit = float(s_agg["p_sum"]) - float(cash_agg["c_out"])
    await message.answer(
        f"💰 <b>Moliya va kassa holati</b>\n\n"
        f"💵 Kassa qoldig'i: <b>{fmt_num(balance)} so'm</b>\n"
        f"🛒 Jami sotuvlar: <b>{fmt_num(s_agg['s_sum'])} so'm</b>\n"
        f"📈 Yalpi foyda: <b>{fmt_num(s_agg['p_sum'])} so'm</b>\n"
        f"📉 Xarajatlar: <b>{fmt_num(cash_agg['c_out'])} so'm</b>\n"
        f"💎 Sof foyda: <b>{fmt_num(net_profit)} so'm</b>\n"
        f"⏳ Mijozlar qarzi: <b>{fmt_num(s_agg['debt'])} so'm</b>",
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
            GROUP BY i.id
            ORDER BY i.item_type DESC, i.name ASC
            """
        )
    if not rows:
        await message.answer("📦 Ombor bo'sh. Veb-panel orqali mahsulot qo'shing.")
        return
    labels = {"raw_material": "Xomashyo", "semi_finished": "Yarim tayyor", "finished": "Tayyor"}
    lines = ["📦 <b>Ombor qoldig'i:</b>\n"]
    for r in rows:
        warn = " ⚠️" if r["min_stock_alert"] > 0 and r["total_qty"] <= r["min_stock_alert"] else ""
        lines.append(f"• <code>{r['sku']}</code> <b>{r['name']}</b> ({labels.get(r['item_type'], '')}): <b>{float(r['total_qty']):g} {r['unit']}</b>{warn}")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(F.text == "🏭 Ombor va Ishlab chiqarish")
async def warehouse_help(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager", "storekeeper"):
        return
    await message.answer(
        "🏭 <b>Tezkor buyruqlar</b>\n\n"
        "<code>/add_item ARTIKUL | Nomi | raw_material/finished | kg | 10</code>\n"
        "<code>/kirim ARTIKUL | miqdor | narx</code>\n"
        "<code>/bom TAYYOR | XOMASHYO | miqdor | foiz</code>\n"
        "<code>/ishlab_chiqar TAYYOR | miqdor | brakk</code>\n\n"
        "💡 Barcha kiritishlar veb-panelda ancha qulayroq.",
        parse_mode="HTML",
    )


@dp.message(Command("add_item"))
async def cmd_add_item(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager", "storekeeper"):
        return
    try:
        _, raw = message.text.split(" ", 1)
        sku, name, item_type, unit, min_alert = [x.strip() for x in raw.split("|")]
        if item_type not in ("raw_material", "semi_finished", "finished"):
            raise ValueError("Tur raw_material, semi_finished yoki finished bo'lishi kerak")
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO items (sku, name, item_type, unit, min_stock_alert) VALUES ($1, $2, $3, $4, $5)",
                sku.upper(),
                name,
                item_type,
                unit,
                float(min_alert),
            )
        await message.answer(f"✅ Qo'shildi: <code>{sku.upper()}</code> <b>{name}</b>", parse_mode="HTML")
    except Exception as e:
        msg, _ = friendly_error(e)
        await message.answer(f"❌ {msg}")


@dp.message(Command("kirim"))
async def cmd_stock_in(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager", "storekeeper"):
        return
    try:
        _, raw = message.text.split(" ", 1)
        sku, qty_str, price_str = [x.strip() for x in raw.split("|")]
        qty, price = float(qty_str), float(price_str)
        if qty <= 0 or price < 0:
            raise ValueError("Miqdor musbat bo'lishi kerak")
        async with pool.acquire() as conn:
            item = await conn.fetchrow("SELECT id, name, unit FROM items WHERE sku = $1", sku.upper())
            if not item:
                await message.answer(f"❌ <code>{sku.upper()}</code> topilmadi.", parse_mode="HTML")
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
            f"📥 <b>Kirim:</b> {item['name']} (+{qty:g} {item['unit']})\n📦 Qoldiq: <b>{float(new_bal):g} {item['unit']}</b>",
            parse_mode="HTML",
        )
    except Exception as e:
        msg, _ = friendly_error(e)
        await message.answer(f"❌ {msg}")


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
                await message.answer("❌ Mahsulot yoki xomashyo artikuli topilmadi.")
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
            f"🔗 <b>Retsept saqlandi:</b> 1 {fin['name']} → {req_qty} {mat['unit']} {mat['name']} (+{waste}%).",
            parse_mode="HTML",
        )
    except Exception as e:
        msg, _ = friendly_error(e)
        await message.answer(f"❌ {msg}")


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
        affected = []

        async with pool.acquire() as conn:
            async with conn.transaction():
                fin = await conn.fetchrow("SELECT id, name, unit FROM items WHERE sku = $1", fin_sku)
                if not fin:
                    await message.answer(f"❌ <code>{fin_sku}</code> topilmadi.", parse_mode="HTML")
                    return
                recipes = await conn.fetch(
                    """
                    SELECT b.material_item_id, b.quantity_required, b.waste_percent, i.name, i.unit
                    FROM bom_recipes b JOIN items i ON b.material_item_id = i.id
                    WHERE b.finished_item_id = $1
                    """,
                    fin["id"],
                )
                if not recipes:
                    await message.answer(f"⚠️ <b>{fin['name']}</b> uchun retsept (/bom) kiritilmagan.", parse_mode="HTML")
                    return
                order_num = f"PRD-{uz_now().strftime('%Y%m%d%H%M%S')}"
                order_id = await conn.fetchval(
                    """
                    INSERT INTO production_orders (order_number, finished_item_id, planned_qty, produced_qty, defect_qty, status, supervisor_id, worker_id)
                    VALUES ($1, $2, $3, $4, $5, 'completed', $6, $6) RETURNING id
                    """,
                    order_num,
                    fin["id"],
                    total_processed,
                    produced_qty,
                    defect_qty,
                    emp["id"],
                )
                lines = []
                for r in recipes:
                    needed = round(total_processed * float(r["quantity_required"]) * (1 + float(r["waste_percent"]) / 100.0), 4)
                    affected.append(r["material_item_id"])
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
                    lines.append(f"  ➖ {r['name']}: {needed:g} {r['unit']}")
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
            await check_low_stock_alerts(conn, affected)

        await message.answer(
            f"🏭 <b>Ishlab chiqarildi ({order_num})</b>\n"
            f"✅ {fin['name']}: <b>+{produced_qty:g} {fin['unit']}</b> (brakk: {defect_qty:g})\n\n"
            + "\n".join(lines),
            parse_mode="HTML",
        )
    except Exception as e:
        msg, _ = friendly_error(e)
        await message.answer(f"❌ {msg}")


@dp.message(Command("add_emp"))
async def add_employee_cmd(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        _, raw = message.text.split(" ", 1)
        full_name, phone, tg_id_s, role, s_type, rate = [x.strip() for x in raw.split("|")]
        tg_id = int(tg_id_s) if tg_id_s and tg_id_s != "0" else None
        async with pool.acquire() as conn:
            if tg_id is not None:
                old = await conn.fetchrow("SELECT id, is_active FROM employees WHERE telegram_id = $1", tg_id)
                if old and not old["is_active"]:
                    await conn.execute(
                        """
                        UPDATE employees SET full_name=$1, phone=$2, role=$3, salary_type=$4, base_rate=$5, is_active=TRUE
                        WHERE id=$6
                        """,
                        full_name,
                        phone,
                        role,
                        s_type,
                        float(rate),
                        old["id"],
                    )
                    await message.answer(f"✅ Xodim <b>{full_name}</b> qayta tiklandi va yangilandi!", parse_mode="HTML")
                    return
            await conn.execute(
                "INSERT INTO employees (full_name, phone, telegram_id, role, salary_type, base_rate) VALUES ($1,$2,$3,$4,$5,$6)",
                full_name,
                phone,
                tg_id,
                role,
                s_type,
                float(rate),
            )
        await message.answer(f"✅ Xodim <b>{full_name}</b> qo'shildi!", parse_mode="HTML")
    except Exception as e:
        msg, _ = friendly_error(e)
        await message.answer(f"❌ {msg}")


# --- SOTUV (POS CHECKOUT) YADRO MANTIQI ---
async def execute_checkout(
    conn,
    raw_items: list[dict],
    payment_type: str,
    customer_name: str,
    cash_received_raw,
    paid_amount_raw,
    created_by: str,
) -> tuple[dict, list[int]]:
    if not raw_items:
        raise ValueError("Savat bo'sh — kamida bitta mahsulot qo'shing.")
    if payment_type not in ("naqd", "karta", "click", "nasiya"):
        payment_type = "naqd"

    cfg = await get_settings_map(conn)
    tax_on = is_true(cfg.get("tax_enabled"))
    tax_label = cfg.get("tax_label", "QQS") if tax_on else ""
    tax_rate = q_money(cfg.get("tax_rate", "0")) if tax_on else Decimal("0.00")
    tax_mode = cfg.get("tax_mode", "inclusive") if cfg.get("tax_mode") in ("inclusive", "exclusive") else "inclusive"
    company_tin = cfg.get("company_tin", "") if tax_on else ""

    cost_map = await compute_all_unit_costs(conn)

    # Smena (ochiq bo'lmasa avtomatik ochiladi)
    shift = await get_or_open_shift(conn, created_by)
    shift_id = shift["id"]

    prepared = []
    affected_ids = []
    raw_line_total = Decimal("0.00")
    total_cost = Decimal("0.00")

    for entry in raw_items:
        item_id = int(entry["item_id"])
        qty = q_qty(entry.get("quantity", 0))
        if qty <= 0:
            raise ValueError("Miqdor 0 dan katta bo'lishi kerak.")

        item = await conn.fetchrow("SELECT * FROM items WHERE id = $1 FOR UPDATE", item_id)
        if not item:
            raise ValueError("Tanlangan mahsulot topilmadi.")

        avail = await conn.fetchval(
            "SELECT COALESCE(SUM(quantity), 0) FROM stock_balances WHERE item_id = $1",
            item_id,
        )
        if to_dec(avail) < qty:
            raise ValueError(
                f"Omborda yetarli qoldiq yo'q: {item['name']} (mavjud: {float(avail):g} {item['unit']})."
            )

        req_price = entry.get("unit_price")
        unit_price = q_money(req_price) if req_price is not None and str(req_price).strip() != "" else q_money(item["sale_price"])
        if unit_price < 0:
            raise ValueError("Sotuv narxi manfiy bo'lishi mumkin emas.")

        unit_cost = q_money(cost_map.get(item_id, 0.0))
        line_raw = q_money(qty * unit_price)
        line_cost = q_money(qty * unit_cost)
        raw_line_total += line_raw
        total_cost += line_cost
        affected_ids.append(item_id)

        prepared.append(
            {
                "item": item,
                "qty": qty,
                "unit_price": unit_price,
                "unit_cost": unit_cost,
                "line_raw": line_raw,
                "line_cost": line_cost,
            }
        )

    # Soliq hisoblash (inclusive = narx ichida, exclusive = narx ustiga)
    if tax_on and tax_rate > 0:
        if tax_mode == "inclusive":
            total_amount = q_money(raw_line_total)
            tax_amount = q_money(total_amount * tax_rate / (Decimal("100") + tax_rate))
            subtotal_amount = q_money(total_amount - tax_amount)
        else:
            subtotal_amount = q_money(raw_line_total)
            tax_amount = q_money(subtotal_amount * tax_rate / Decimal("100"))
            total_amount = q_money(subtotal_amount + tax_amount)
    else:
        subtotal_amount = q_money(raw_line_total)
        tax_amount = Decimal("0.00")
        total_amount = q_money(raw_line_total)

    profit_amount = q_money(subtotal_amount - total_cost)

    # To'lov va qaytim
    if payment_type == "nasiya":
        paid_amount = q_money(paid_amount_raw) if paid_amount_raw not in (None, "") else Decimal("0.00")
        if paid_amount < 0:
            paid_amount = Decimal("0.00")
        if paid_amount > total_amount:
            paid_amount = total_amount
        cash_received = paid_amount
        change_amount = Decimal("0.00")
    else:
        paid_amount = total_amount
        if payment_type == "naqd" and cash_received_raw not in (None, ""):
            cash_received = q_money(cash_received_raw)
            if cash_received < total_amount:
                raise ValueError("Mijoz bergan naqd summa chek jami summasidan kam.")
            change_amount = q_money(cash_received - total_amount)
        else:
            cash_received = total_amount
            change_amount = Decimal("0.00")

    receipt_no = await generate_next_receipt_no(conn)
    cust = (customer_name or "").strip() or "Naqd mijoz"
    fiscal_status = "ready_for_ofd" if tax_on else "none"

    rec_row = await conn.fetchrow(
        """
        INSERT INTO receipts (
            receipt_no, shift_id, customer_name, payment_type,
            subtotal_amount, tax_enabled, tax_label, tax_rate, tax_mode, tax_amount,
            total_amount, cost_amount, profit_amount, paid_amount, cash_received, change_amount,
            is_fiscal, fiscal_status, company_tin, created_by
        )
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20)
        RETURNING id, created_at
        """,
        receipt_no,
        shift_id,
        cust,
        payment_type,
        subtotal_amount,
        tax_on,
        tax_label,
        tax_rate,
        tax_mode,
        tax_amount,
        total_amount,
        total_cost,
        profit_amount,
        paid_amount,
        cash_received,
        change_amount,
        tax_on,
        fiscal_status,
        company_tin,
        created_by,
    )
    receipt_id = rec_row["id"]

    # Har bir qatorni sales + stock_movements ga yozish
    remaining_tax = tax_amount
    remaining_paid = paid_amount
    resp_items = []
    stamp = uz_now().strftime("%Y%m%d%H%M%S")

    for idx, p in enumerate(prepared):
        item = p["item"]
        is_last = idx == len(prepared) - 1

        if total_amount > 0 and raw_line_total > 0:
            ratio = p["line_raw"] / raw_line_total
        else:
            ratio = Decimal("0")

        if tax_on and tax_rate > 0:
            if tax_mode == "inclusive":
                line_total = p["line_raw"]
                line_tax = remaining_tax if is_last else q_money(tax_amount * ratio)
                line_sub = q_money(line_total - line_tax)
            else:
                line_sub = p["line_raw"]
                line_tax = remaining_tax if is_last else q_money(tax_amount * ratio)
                line_total = q_money(line_sub + line_tax)
            remaining_tax -= line_tax
        else:
            line_sub = p["line_raw"]
            line_tax = Decimal("0.00")
            line_total = p["line_raw"]

        line_profit = q_money(line_sub - p["line_cost"])
        if payment_type == "nasiya":
            line_paid = remaining_paid if is_last else q_money(paid_amount * ratio)
            if line_paid > line_total:
                line_paid = line_total
            remaining_paid -= line_paid
        else:
            line_paid = line_total

        sale_num = f"SAL-{stamp}-{receipt_id}-{idx + 1}"
        sale_id = await conn.fetchval(
            """
            INSERT INTO sales (
                sale_number, item_id, customer_name, quantity, unit_price,
                subtotal_amount, tax_rate, tax_amount, total_amount,
                cost_amount, profit_amount, payment_type, paid_amount,
                receipt_id, shift_id, is_fiscal, ikpu_code
            )
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)
            RETURNING id
            """,
            sale_num,
            item["id"],
            cust,
            p["qty"],
            p["unit_price"],
            line_sub,
            tax_rate,
            line_tax,
            line_total,
            p["line_cost"],
            line_profit,
            payment_type,
            line_paid,
            receipt_id,
            shift_id,
            tax_on,
            (item["ikpu_code"] or "") if tax_on else "",
        )

        await conn.execute(
            """
            INSERT INTO stock_movements (
                warehouse_id, item_id, movement_type, quantity, unit_price, reference_type, reference_id
            )
            VALUES (1, $1, 'SALE_OUT', $2, $3, 'sale', $4)
            """,
            item["id"],
            p["qty"],
            p["unit_price"],
            sale_id,
        )

        resp_items.append(
            {
                "name": item["name"],
                "sku": item["sku"],
                "unit": item["unit"],
                "quantity": float(p["qty"]),
                "unit_price": float(p["unit_price"]),
                "line_total": float(line_total),
                "ikpu_code": (item["ikpu_code"] or "") if tax_on else "",
            }
        )

    if paid_amount > 0:
        cash_method = "naqd" if payment_type == "nasiya" else payment_type
        summary_desc = (
            f"{receipt_no} — {cust} ({len(prepared)} xil mahsulot)"
            if len(prepared) > 1
            else f"{receipt_no}: {prepared[0]['item']['name']} ({float(prepared[0]['qty']):g} {prepared[0]['item']['unit']}) — {cust}"
        )
        await conn.execute(
            """
            INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description, shift_id, receipt_id)
            VALUES ('IN', 'Sotuv tushumi', $1, $2, $3, $4, $5)
            """,
            cash_method,
            paid_amount,
            summary_desc,
            shift_id,
            receipt_id,
        )

    receipt_payload = {
        "id": receipt_id,
        "receipt_no": receipt_no,
        "shift_id": shift_id,
        "company_name": cfg.get("company_name", "Osytems"),
        "company_address": cfg.get("company_address", ""),
        "company_phone": cfg.get("company_phone", ""),
        "company_tin": company_tin,
        "customer_name": cust,
        "payment_type": payment_type,
        "subtotal_amount": float(subtotal_amount),
        "is_fiscal": tax_on,
        "fiscal_status": fiscal_status,
        "fiscal_sign": None,
        "fiscal_qr": None,
        "tax_label": tax_label,
        "tax_rate": float(tax_rate),
        "tax_mode": tax_mode,
        "tax_amount": float(tax_amount),
        "total_amount": float(total_amount),
        "paid_amount": float(paid_amount),
        "debt_amount": float(q_money(total_amount - paid_amount)),
        "cash_received": float(cash_received),
        "change_amount": float(change_amount),
        "profit_amount": float(profit_amount),
        "footer": cfg.get("receipt_footer", "Xaridingiz uchun rahmat!"),
        "created_at": rec_row["created_at"].astimezone(TZ_UZ).strftime("%d.%m.%Y %H:%M"),
        "items": resp_items,
    }
    return receipt_payload, affected_ids


# --- WEB DASHBOARD, PWA VA REST API ---
async def api_health(request: web.Request):
    return json_ok({"ok": True, "ts": int(time.time())})


async def serve_dashboard(request: web.Request):
    html_path = os.path.join(os.path.dirname(__file__), "index.html")
    if os.path.exists(html_path):
        return web.FileResponse(html_path, headers={"Cache-Control": "no-cache"})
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
        f"<stop offset='0%' stop-color='#2563eb'/><stop offset='100%' stop-color='#0ea5e9'/>"
        f"</linearGradient></defs>"
        f"<rect width='512' height='512' rx='112' fill='url(#g)'/>"
        f"<text x='50%' y='54%' dominant-baseline='middle' text-anchor='middle' "
        f"fill='white' font-family='sans-serif' font-size='260' font-weight='bold'>{letter}</text>"
        f"</svg>"
    )
    icon_uri = "data:image/svg+xml;utf8," + svg_icon.replace("#", "%23")
    manifest = {
        "name": f"{comp_name} — Boshqaruv Paneli",
        "short_name": comp_name,
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0b1120",
        "theme_color": "#2563eb",
        "icons": [
            {"src": icon_uri, "sizes": "192x192", "type": "image/svg+xml"},
            {"src": icon_uri, "sizes": "512x512", "type": "image/svg+xml"},
        ],
    }
    return web.Response(
        text=json.dumps(manifest),
        content_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=300"},
    )


async def serve_sw(request: web.Request):
    sw_js = """
    self.addEventListener('install', (e) => { self.skipWaiting(); });
    self.addEventListener('activate', (e) => { e.waitUntil(self.clients.claim()); });
    self.addEventListener('fetch', (e) => {
      if (e.request.url.includes('/api/')) return;
      e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));
    });
    """
    return web.Response(text=sw_js, content_type="application/javascript")


async def api_public_branding(request: web.Request):
    async with pool.acquire() as conn:
        cfg = await get_settings_map(conn)
    return json_ok(
        {
            "company_name": cfg.get("company_name", "Osytems"),
            "company_tagline": cfg.get("company_tagline", "ERP Boshqaruv Tizimi"),
            "default_theme": cfg.get("default_theme", "glass"),
        }
    )


async def api_login(request: web.Request):
    if not ADMIN_PASSWORD:
        return json_err("Render sozlamalarida ADMIN_PASSWORD o'rnatilmagan.", 403)
    try:
        data = await request.json()
        login = str(data.get("login", "")).strip()
        password = str(data.get("password", "")).strip()
        cert_text = str(data.get("certificate", ""))

        if not hmac.compare_digest(login, ADMIN_LOGIN) or not hmac.compare_digest(password, ADMIN_PASSWORD):
            await asyncio.sleep(0.4)
            return json_err("Login yoki parol noto'g'ri.", 401)

        async with pool.acquire() as conn:
            ver = await get_cert_version(conn)
            ok, msg = verify_certificate_text(cert_text, ver)
            if not ok:
                await asyncio.sleep(0.4)
                return json_err(msg, 401)
            session_id, raw_token, device_name = await create_db_session(conn, login, ver, request)

        ip = get_client_ip(request)
        asyncio.create_task(
            notify_admin_bg(
                f"🔐 <b>Veb-panelga yangi kirish</b>\n"
                f"📱 Qurilma: <b>{device_name}</b>\n"
                f"🌐 IP: <code>{ip or '—'}</code>\n"
                f"🕒 Vaqt: <b>{uz_now().strftime('%d.%m.%Y %H:%M')}</b>\n\n"
                "Agar bu siz bo'lmasangiz, <b>Faol qurilmalar</b> bo'limidan darhol chiqarib yuboring."
            )
        )

        resp = json_ok({"ok": True, "token": raw_token, "session_id": session_id, "device_name": device_name})
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            raw_token,
            httponly=True,
            samesite="Lax",
            secure=is_https_request(request),
            max_age=SESSION_TTL_SECONDS,
            path="/",
        )
        return resp
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_logout(request: web.Request):
    sess = await get_active_session(request)
    if sess:
        async with pool.acquire() as conn:
            await conn.execute("UPDATE user_sessions SET revoked_at = NOW() WHERE id = $1", sess["id"])
    resp = json_ok({"ok": True})
    resp.del_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


async def api_sessions_list(request: web.Request):
    sess = await get_active_session(request)
    if not sess:
        return json_err("Sessiya tugagan yoki ruxsat yo'q.", 401)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, device_name, browser, os_name, ip_address, created_at, last_active_at
            FROM user_sessions
            WHERE user_login = $1 AND revoked_at IS NULL AND expires_at > NOW()
            ORDER BY (id = $2) DESC, last_active_at DESC
            """,
            sess["user_login"],
            sess["id"],
        )
    data = [
        {
            "id": r["id"],
            "device_name": r["device_name"],
            "browser": r["browser"],
            "os_name": r["os_name"],
            "ip_address": r["ip_address"],
            "is_current": r["id"] == sess["id"],
            "created_at": r["created_at"].astimezone(TZ_UZ).strftime("%d.%m.%Y %H:%M"),
            "last_active_at": r["last_active_at"].astimezone(TZ_UZ).strftime("%d.%m.%Y %H:%M"),
        }
        for r in rows
    ]
    return json_ok({"ok": True, "sessions": data})


async def api_session_revoke(request: web.Request):
    sess = await get_active_session(request)
    if not sess:
        return json_err("Ruxsat yo'q.", 401)
    target_id = request.match_info["id"]
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_sessions SET revoked_at = NOW() WHERE id = $1 AND user_login = $2 AND revoked_at IS NULL",
            target_id,
            sess["user_login"],
        )
    resp = json_ok({"ok": True, "self_revoked": target_id == sess["id"]})
    if target_id == sess["id"]:
        resp.del_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


async def api_sessions_revoke_others(request: web.Request):
    sess = await get_active_session(request)
    if not sess:
        return json_err("Ruxsat yo'q.", 401)
    async with pool.acquire() as conn:
        res = await conn.execute(
            """
            UPDATE user_sessions SET revoked_at = NOW()
            WHERE user_login = $1 AND id != $2 AND revoked_at IS NULL
            """,
            sess["user_login"],
            sess["id"],
        )
    revoked = int(res.split()[-1]) if res else 0
    return json_ok({"ok": True, "revoked_count": revoked})


async def api_update_settings(request: web.Request):
    sess = await get_active_session(request)
    if not sess:
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        async with pool.acquire() as conn:
            for k, v in data.items():
                if k not in ALLOWED_SETTINGS:
                    continue
                val = str(v if v is not None else "").strip()
                if k == "tax_enabled":
                    val = "true" if is_true(val) else "false"
                elif k == "tax_rate":
                    rate = to_dec(val, "0")
                    if rate < 0 or rate > 50:
                        return json_err("Soliq stavkasi 0% dan 50% gacha bo'lishi kerak.", 400)
                    val = str(q_money(rate))
                elif k == "tax_mode" and val not in ("inclusive", "exclusive"):
                    val = "inclusive"
                elif k == "default_theme" and val not in ("light", "dark", "glass"):
                    val = "glass"
                elif k in ("office_lat", "office_lon"):
                    if val:
                        try:
                            lim = 90 if k == "office_lat" else 180
                            val = f"{parse_coord(val, -lim, lim):.7f}"
                        except ValueError:
                            return json_err("Koordinata noto'g'ri. Masalan: 41.311081 (nuqta bilan, raqamlarda).", 400)
                elif k == "office_radius_m":
                    r = _num(val, 200.0, 20.0, 5000.0)
                    val = str(int(r))
                elif k in ("work_start", "work_end"):
                    if val and parse_hhmm(val) is None:
                        return json_err("Ish vaqti SS:DD ko'rinishida bo'lsin. Masalan: 09:00", 400)
                elif k == "late_grace_min":
                    val = str(int(_num(val, 10, 0, 180)))
                elif k == "max_accuracy_m":
                    val = str(int(_num(val, 150, 20, 2000)))
                await set_setting(conn, k, val)
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_overview(request: web.Request):
    sess = await get_active_session(request)
    if not sess:
        return json_err("Sessiya tugagan yoki ruxsat yo'q.", 401)

    now_local = uz_now()
    period_month = request.query.get("month") or now_local.strftime("%Y-%m")
    today_local = now_local.date()

    d_from_str = (request.query.get("date_from") or "").strip()
    d_to_str = (request.query.get("date_to") or "").strip()
    try:
        d_from = date.fromisoformat(d_from_str) if d_from_str else None
        d_to = date.fromisoformat(d_to_str) if d_to_str else None
    except ValueError:
        return json_err("Sana formati noto'g'ri (YYYY-MM-DD).", 400)

    async with pool.acquire() as conn:
        cfg = await get_settings_map(conn)
        cost_map = await compute_all_unit_costs(conn)

        employees = await conn.fetch(
            """
            SELECT e.id, e.full_name, e.phone, e.telegram_id, e.role, e.salary_type, e.base_rate,
                   a.check_in, a.check_out, a.worked_minutes, a.late_minutes, a.early_minutes, a.flags, a.in_dist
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
                   i.sale_price, i.manual_cost, i.extra_cost, i.ikpu_code, i.package_code, i.barcode,
                   COALESCE(SUM(sb.quantity), 0) AS quantity
            FROM items i
            LEFT JOIN stock_balances sb ON i.id = sb.item_id
            GROUP BY i.id
            ORDER BY i.item_type DESC, i.name ASC
            """
        )
        recipes = await conn.fetch(
            """
            SELECT b.id, b.finished_item_id, b.material_item_id,
                   f.sku AS fin_sku, f.name AS fin_name, f.unit AS fin_unit,
                   m.sku AS mat_sku, m.name AS mat_name, m.unit AS mat_unit,
                   b.quantity_required, b.waste_percent
            FROM bom_recipes b
            JOIN items f ON b.finished_item_id = f.id
            JOIN items m ON b.material_item_id = m.id
            ORDER BY f.name ASC
            """
        )
        movements = await conn.fetch(
            """
            SELECT sm.id, sm.movement_type, sm.quantity, sm.unit_price, sm.extra_cost,
                   sm.note, sm.reference_type, sm.created_at, i.name AS item_name, i.sku, i.unit
            FROM stock_movements sm
            JOIN items i ON sm.item_id = i.id
            ORDER BY sm.id DESC LIMIT 50
            """
        )
        orders = await conn.fetch(
            """
            SELECT p.id, p.order_number, i.name AS item_name, i.unit,
                   p.produced_qty, p.defect_qty, p.completed_at, e.full_name AS worker_name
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
        receipts = await conn.fetch(
            """
            SELECT r.id, r.receipt_no, r.customer_name, r.payment_type, r.subtotal_amount,
                   r.tax_amount, r.total_amount, r.paid_amount, r.is_fiscal, r.tax_label,
                   r.tax_rate, r.profit_amount, r.created_at,
                   COUNT(s.id) AS items_count
            FROM receipts r
            LEFT JOIN sales s ON s.receipt_id = r.id
            WHERE ($1::date IS NULL OR (r.created_at AT TIME ZONE 'Asia/Tashkent')::date >= $1::date)
              AND ($2::date IS NULL OR (r.created_at AT TIME ZONE 'Asia/Tashkent')::date <= $2::date)
            GROUP BY r.id
            ORDER BY r.id DESC LIMIT 80
            """,
            d_from,
            d_to,
        )
        sales_rows = await conn.fetch(
            """
            SELECT s.id, s.sale_number, s.receipt_id, i.name AS item_name, i.unit, s.customer_name,
                   s.quantity, s.unit_price, s.total_amount, s.subtotal_amount, s.tax_amount,
                   s.cost_amount, s.profit_amount, s.payment_type, s.paid_amount, s.is_fiscal, s.created_at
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

        # Kassa va moliya umumiy yig'indilari (bitta so'rovda)
        cash_all = await conn.fetchrow(
            """
            SELECT COALESCE(SUM(amount) FILTER (WHERE tx_type = 'IN'), 0) AS c_in,
                   COALESCE(SUM(amount) FILTER (WHERE tx_type = 'OUT'), 0) AS c_out
            FROM cash_transactions
            """
        )
        total_debt_all = await conn.fetchval(
            "SELECT COALESCE(SUM(total_amount - paid_amount), 0) FROM sales WHERE total_amount > paid_amount"
        )
        period_sales_agg = await conn.fetchrow(
            """
            SELECT COALESCE(SUM(total_amount), 0) AS s_sum,
                   COALESCE(SUM(profit_amount), 0) AS gp_sum,
                   COALESCE(SUM(tax_amount), 0) AS t_sum
            FROM sales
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

        # Oxirgi 14 kunlik grafik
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

        active_shift_row = await conn.fetchrow(
            "SELECT * FROM cash_shifts WHERE status = 'open' ORDER BY id DESC LIMIT 1"
        )
        active_shift = await compute_shift_summary(conn, dict(active_shift_row)) if active_shift_row else None

        sessions_count = await conn.fetchval(
            "SELECT COUNT(*) FROM user_sessions WHERE user_login = $1 AND revoked_at IS NULL AND expires_at > NOW()",
            sess["user_login"],
        )

    s_map = {r["d"]: (float(r["s_sum"]), float(r["gp_sum"])) for r in chart_sales_rows}
    e_map = {r["d"]: float(r["e_sum"]) for r in chart_exp_rows}
    daily_chart = []
    for i in range(14):
        cur_d = chart_start + timedelta(days=i)
        sv, gpv = s_map.get(cur_d, (0.0, 0.0))
        ev = e_map.get(cur_d, 0.0)
        daily_chart.append({"label": cur_d.strftime("%d.%m"), "sales": round(sv, 2), "expenses": round(ev, 2), "profit": round(gpv - ev, 2)})

    item_list = []
    warehouse_value = 0.0
    low_stock_count = 0
    for it in items:
        qty = float(it["quantity"] or 0)
        u_cost = float(cost_map.get(it["id"], 0.0))
        s_price = float(it["sale_price"] or 0)
        margin_amt = round(s_price - u_cost, 2) if s_price > 0 else 0.0
        margin_pct = round((margin_amt / u_cost) * 100.0, 1) if s_price > 0 and u_cost > 0 else 0.0
        stock_val = round(max(0.0, qty) * u_cost, 2)
        warehouse_value += stock_val
        if float(it["min_stock_alert"] or 0) > 0 and qty <= float(it["min_stock_alert"]):
            low_stock_count += 1
        item_list.append(
            {
                "id": it["id"],
                "sku": it["sku"],
                "name": it["name"],
                "item_type": it["item_type"],
                "unit": it["unit"],
                "min_stock_alert": float(it["min_stock_alert"] or 0),
                "quantity": qty,
                "sale_price": s_price,
                "manual_cost": float(it["manual_cost"] or 0),
                "extra_cost": float(it["extra_cost"] or 0),
                "unit_cost": u_cost,
                "margin_amount": margin_amt,
                "margin_percent": margin_pct,
                "stock_value": stock_val,
                "ikpu_code": it["ikpu_code"] or "",
                "package_code": it["package_code"] or "",
                "barcode": it["barcode"] or "",
            }
        )

    return json_ok(
        {
            "period_month": period_month,
            "current_session_id": sess["id"],
            "sessions_count": int(sessions_count or 0),
            "settings": {
                "company_name": cfg.get("company_name", "Osytems"),
                "company_tagline": cfg.get("company_tagline", "ERP Boshqaruv Tizimi"),
                "admin_name": cfg.get("admin_name", "Rahbar (Admin)"),
                "admin_role": cfg.get("admin_role", "Bosh direktor"),
                "office_lat": cfg.get("office_lat", ""),
                "office_lon": cfg.get("office_lon", ""),
                "office_radius_m": cfg.get("office_radius_m", "200"),
                "work_start": cfg.get("work_start", ""),
                "work_end": cfg.get("work_end", ""),
                "late_grace_min": cfg.get("late_grace_min", "10"),
                "max_accuracy_m": cfg.get("max_accuracy_m", "150"),
                "daily_report_time": cfg.get("daily_report_time", "20:00"),
                "tax_enabled": is_true(cfg.get("tax_enabled")),
                "tax_label": cfg.get("tax_label", "QQS"),
                "tax_rate": float(cfg.get("tax_rate", "12") or 12),
                "tax_mode": cfg.get("tax_mode", "inclusive"),
                "company_tin": cfg.get("company_tin", ""),
                "company_address": cfg.get("company_address", ""),
                "company_phone": cfg.get("company_phone", ""),
                "receipt_footer": cfg.get("receipt_footer", "Xaridingiz uchun rahmat!"),
                "currency_label": cfg.get("currency_label", "so'm"),
                "default_theme": cfg.get("default_theme", "glass"),
            },
            "active_shift": active_shift,
            "employees": [
                {
                    "id": e["id"],
                    "full_name": e["full_name"],
                    "phone": e["phone"] or "",
                    "telegram_id": e["telegram_id"],
                    "role": e["role"],
                    "role_label": ROLE_LABELS.get(e["role"], e["role"]),
                    "salary_type": e["salary_type"],
                    "base_rate": float(e["base_rate"] or 0),
                    "check_in": e["check_in"].strftime("%H:%M") if e["check_in"] else None,
                    "check_out": e["check_out"].strftime("%H:%M") if e["check_out"] else None,
                    "worked_minutes": e["worked_minutes"] or 0,
                    "late_minutes": e["late_minutes"] or 0,
                    "early_minutes": e["early_minutes"] or 0,
                    "att_flags": e["flags"] or "",
                    "in_dist": round(e["in_dist"]) if e["in_dist"] is not None else None,
                }
                for e in employees
            ],
            "items": item_list,
            "recipes": [
                {
                    "id": r["id"],
                    "finished_item_id": r["finished_item_id"],
                    "material_item_id": r["material_item_id"],
                    "fin_sku": r["fin_sku"],
                    "fin_name": r["fin_name"],
                    "fin_unit": r["fin_unit"],
                    "mat_sku": r["mat_sku"],
                    "mat_name": r["mat_name"],
                    "mat_unit": r["mat_unit"],
                    "quantity_required": float(r["quantity_required"]),
                    "waste_percent": float(r["waste_percent"]),
                }
                for r in recipes
            ],
            "stock_movements": [
                {
                    "id": m["id"],
                    "movement_type": m["movement_type"],
                    "item_name": m["item_name"],
                    "sku": m["sku"],
                    "unit": m["unit"],
                    "quantity": float(m["quantity"]),
                    "unit_price": float(m["unit_price"] or 0),
                    "extra_cost": float(m["extra_cost"] or 0),
                    "note": m["note"] or "",
                    "reference_type": m["reference_type"] or "",
                    "created_at": m["created_at"].strftime("%d.%m %H:%M") if m["created_at"] else "",
                }
                for m in movements
            ],
            "orders": [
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
            ],
            "receipts": [
                {
                    "id": r["id"],
                    "receipt_no": r["receipt_no"],
                    "customer_name": r["customer_name"],
                    "payment_type": r["payment_type"],
                    "subtotal_amount": float(r["subtotal_amount"]),
                    "tax_amount": float(r["tax_amount"]),
                    "total_amount": float(r["total_amount"]),
                    "paid_amount": float(r["paid_amount"]),
                    "debt_amount": max(0.0, float(r["total_amount"]) - float(r["paid_amount"])),
                    "is_fiscal": bool(r["is_fiscal"]),
                    "tax_label": r["tax_label"] or "",
                    "tax_rate": float(r["tax_rate"] or 0),
                    "profit_amount": float(r["profit_amount"] or 0),
                    "items_count": int(r["items_count"] or 0),
                    "created_at": r["created_at"].astimezone(TZ_UZ).strftime("%d.%m.%Y %H:%M"),
                }
                for r in receipts
            ],
            "sales": [
                {
                    "id": s["id"],
                    "sale_number": s["sale_number"],
                    "receipt_id": s["receipt_id"],
                    "item_name": s["item_name"],
                    "unit": s["unit"],
                    "customer_name": s["customer_name"],
                    "quantity": float(s["quantity"]),
                    "unit_price": float(s["unit_price"]),
                    "subtotal_amount": float(s["subtotal_amount"] or s["total_amount"]),
                    "tax_amount": float(s["tax_amount"] or 0),
                    "total_amount": float(s["total_amount"]),
                    "cost_amount": float(s["cost_amount"]),
                    "profit_amount": float(s["profit_amount"]),
                    "payment_type": s["payment_type"],
                    "paid_amount": float(s["paid_amount"]),
                    "debt_amount": max(0.0, float(s["total_amount"]) - float(s["paid_amount"])),
                    "is_fiscal": bool(s["is_fiscal"]),
                    "created_at": s["created_at"].strftime("%d.%m %H:%M") if s["created_at"] else "",
                }
                for s in sales_rows
            ],
            "debtors": [
                {
                    "customer_name": d["customer_name"],
                    "unpaid_count": int(d["unpaid_count"]),
                    "total_billed": float(d["total_billed"]),
                    "total_paid": float(d["total_paid"]),
                    "remaining_debt": float(d["remaining_debt"]),
                }
                for d in debtor_rows
            ],
            "cash_transactions": [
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
            ],
            "finance": {
                "cash_balance": round(float(cash_all["c_in"]) - float(cash_all["c_out"]), 2),
                "total_debt": round(float(total_debt_all), 2),
                "total_sales": round(float(period_sales_agg["s_sum"]), 2),
                "gross_profit": round(float(period_sales_agg["gp_sum"]), 2),
                "tax_total": round(float(period_sales_agg["t_sum"]), 2),
                "cash_out": round(float(period_out), 2),
                "net_profit": round(float(period_sales_agg["gp_sum"]) - float(period_out), 2),
                "warehouse_value": round(warehouse_value, 2),
                "low_stock_count": low_stock_count,
            },
            "daily_chart": daily_chart,
            "payroll": payroll_rows,
            "payroll_transactions": [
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
            ],
        }
    )


# --- XODIMLAR API ---
async def api_add_employee(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        full_name = str(data.get("full_name", "")).strip()
        if not full_name:
            return json_err("Xodim ism-familiyasini kiriting.", 400)
        phone = str(data.get("phone", "")).strip()
        tg_raw = str(data.get("telegram_id", "") or "").strip()
        tg_id = int(tg_raw) if tg_raw and tg_raw != "0" else None
        role = str(data.get("role", "worker")).strip()
        salary_type = str(data.get("salary_type", "hourly")).strip()
        base_rate = q_money(data.get("base_rate", 0))

        async with pool.acquire() as conn:
            if tg_id is not None:
                existing = await conn.fetchrow("SELECT id, is_active FROM employees WHERE telegram_id = $1", tg_id)
                if existing:
                    if existing["is_active"]:
                        return json_err("Bu Telegram ID allaqachon faol xodimda ro'yxatdan o'tgan.", 409)
                    await conn.execute(
                        """
                        UPDATE employees
                        SET full_name=$1, phone=$2, role=$3, salary_type=$4, base_rate=$5, is_active=TRUE
                        WHERE id=$6
                        """,
                        full_name,
                        phone,
                        role,
                        salary_type,
                        base_rate,
                        existing["id"],
                    )
                    return json_ok({"ok": True, "restored": True, "message": "Avval o'chirilgan xodim qayta tiklandi."})

            await conn.execute(
                """
                INSERT INTO employees (full_name, phone, telegram_id, role, salary_type, base_rate)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                full_name,
                phone,
                tg_id,
                role,
                salary_type,
                base_rate,
            )
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_delete_employee(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        emp_id = int(request.match_info["id"])
        async with pool.acquire() as conn:
            emp = await conn.fetchrow("SELECT telegram_id FROM employees WHERE id = $1", emp_id)
            if not emp:
                return json_err("Xodim topilmadi.", 404)
            if ADMIN_ID and int(emp["telegram_id"] or 0) == ADMIN_ID:
                return json_err("Asosiy rahbar (Admin) hisobini o'chirib bo'lmaydi.", 400)
            await conn.execute("UPDATE employees SET is_active = FALSE WHERE id = $1", emp_id)
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


# --- MAHSULOTLAR VA TANNARX API ---
async def api_add_item(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        name = str(data.get("name", "")).strip()
        if not name:
            return json_err("Mahsulot nomini kiriting.", 400)
        sku = str(data.get("sku", "")).strip().upper()
        if not sku:
            prefix = "TM" if data.get("item_type") == "finished" else "XM"
            sku = f"{prefix}-{secrets.token_hex(2).upper()}"
        item_type = data.get("item_type") or "finished"
        if item_type not in ("raw_material", "semi_finished", "finished"):
            item_type = "finished"
        unit = str(data.get("unit", "dona")).strip() or "dona"
        min_alert = q_qty(data.get("min_stock_alert", 0))
        sale_price = q_money(data.get("sale_price", 0))
        manual_cost = q_money(data.get("manual_cost", 0))
        extra_cost = q_money(data.get("extra_cost", 0))
        ikpu_code = str(data.get("ikpu_code", "")).strip()
        package_code = str(data.get("package_code", "")).strip()
        barcode = str(data.get("barcode", "")).strip()

        init_qty = q_qty(data.get("initial_qty", 0))

        async with pool.acquire() as conn:
            async with conn.transaction():
                item_id = await conn.fetchval(
                    """
                    INSERT INTO items (
                        sku, name, item_type, unit, min_stock_alert,
                        sale_price, manual_cost, extra_cost, ikpu_code, package_code, barcode
                    )
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                    RETURNING id
                    """,
                    sku,
                    name,
                    item_type,
                    unit,
                    min_alert,
                    sale_price,
                    manual_cost,
                    extra_cost,
                    ikpu_code,
                    package_code,
                    barcode,
                )
                if init_qty > 0:
                    await conn.execute(
                        """
                        INSERT INTO stock_movements (
                            warehouse_id, item_id, movement_type, quantity, unit_price, extra_cost, reference_type, note
                        )
                        VALUES (1, $1, 'IN', $2, $3, $4, 'initial_stock', 'Boshlangich qoldiq')
                        """,
                        item_id,
                        init_qty,
                        manual_cost,
                        extra_cost,
                    )
        return json_ok({"ok": True, "id": item_id, "sku": sku})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_update_item(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        item_id = int(request.match_info["id"])
        data = await request.json()
        async with pool.acquire() as conn:
            cur = await conn.fetchrow("SELECT * FROM items WHERE id = $1", item_id)
            if not cur:
                return json_err("Mahsulot topilmadi.", 404)
            sku = str(data.get("sku", cur["sku"])).strip().upper() or cur["sku"]
            name = str(data.get("name", cur["name"])).strip() or cur["name"]
            item_type = str(data.get("item_type", cur["item_type"])).strip()
            if item_type not in ("raw_material", "semi_finished", "finished"):
                item_type = cur["item_type"]
            unit = str(data.get("unit", cur["unit"])).strip() or cur["unit"]
            min_alert = q_qty(data.get("min_stock_alert", cur["min_stock_alert"]))
            sale_price = q_money(data.get("sale_price", cur["sale_price"]))
            manual_cost = q_money(data.get("manual_cost", cur["manual_cost"]))
            extra_cost = q_money(data.get("extra_cost", cur["extra_cost"]))
            ikpu_code = str(data.get("ikpu_code", cur["ikpu_code"] or "")).strip()
            package_code = str(data.get("package_code", cur["package_code"] or "")).strip()
            barcode = str(data.get("barcode", cur["barcode"] or "")).strip()

            await conn.execute(
                """
                UPDATE items
                SET sku=$1, name=$2, item_type=$3, unit=$4, min_stock_alert=$5,
                    sale_price=$6, manual_cost=$7, extra_cost=$8,
                    ikpu_code=$9, package_code=$10, barcode=$11
                WHERE id=$12
                """,
                sku,
                name,
                item_type,
                unit,
                min_alert,
                sale_price,
                manual_cost,
                extra_cost,
                ikpu_code,
                package_code,
                barcode,
                item_id,
            )
            cost_map = await compute_all_unit_costs(conn)
        return json_ok({"ok": True, "unit_cost": float(cost_map.get(item_id, 0.0))})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_delete_item(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        item_id = int(request.match_info["id"])
        async with pool.acquire() as conn:
            used_sales = await conn.fetchval("SELECT COUNT(*) FROM sales WHERE item_id = $1", item_id)
            used_prod = await conn.fetchval("SELECT COUNT(*) FROM production_orders WHERE finished_item_id = $1", item_id)
            used_bom = await conn.fetchval(
                "SELECT COUNT(*) FROM bom_recipes WHERE finished_item_id = $1 OR material_item_id = $1", item_id
            )
            if used_sales or used_prod or used_bom:
                return json_err("Bu mahsulotga sotuv, retsept yoki ishlab chiqarish bog'langan — avval o'shalarni o'chiring.", 400)
            async with conn.transaction():
                await conn.execute("DELETE FROM stock_balances WHERE item_id = $1", item_id)
                await conn.execute("DELETE FROM stock_movements WHERE item_id = $1", item_id)
                await conn.execute("DELETE FROM items WHERE id = $1", item_id)
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_stock_in(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        item_id = int(data["item_id"])
        qty = q_qty(data["quantity"])
        unit_price = q_money(data.get("unit_price", 0))
        extra_cost = q_money(data.get("extra_cost", 0))
        deduct_cash = bool(data.get("deduct_cash", False))
        payment_method = str(data.get("payment_method", "naqd")).strip() or "naqd"
        note = str(data.get("note", "")).strip()
        new_sale_price_raw = data.get("new_sale_price")

        if qty <= 0 or unit_price < 0 or extra_cost < 0:
            return json_err("Miqdor 0 dan katta, narxlar esa manfiy bo'lmasligi kerak.", 400)

        async with pool.acquire() as conn:
            async with conn.transaction():
                item = await conn.fetchrow("SELECT id, name, unit FROM items WHERE id = $1", item_id)
                if not item:
                    return json_err("Mahsulot topilmadi.", 404)

                await conn.execute(
                    """
                    INSERT INTO stock_movements (
                        warehouse_id, item_id, movement_type, quantity, unit_price, extra_cost, reference_type, note
                    )
                    VALUES (1, $1, 'IN', $2, $3, $4, 'purchase_web', $5)
                    """,
                    item_id,
                    qty,
                    unit_price,
                    extra_cost,
                    note,
                )

                if new_sale_price_raw not in (None, ""):
                    nsp = q_money(new_sale_price_raw)
                    if nsp >= 0:
                        await conn.execute("UPDATE items SET sale_price = $1 WHERE id = $2", nsp, item_id)

                total_cost = q_money(qty * (unit_price + extra_cost))
                if deduct_cash and total_cost > 0:
                    shift = await conn.fetchrow("SELECT id FROM cash_shifts WHERE status = 'open' ORDER BY id DESC LIMIT 1")
                    desc = f"Ombor kirimi: {item['name']} ({float(qty):g} {item['unit']})"
                    if note:
                        desc += f" — {note}"
                    await conn.execute(
                        """
                        INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description, shift_id)
                        VALUES ('OUT', 'Xomashyo xaridi', $1, $2, $3, $4)
                        """,
                        payment_method,
                        total_cost,
                        desc,
                        shift["id"] if shift else None,
                    )
            cost_map = await compute_all_unit_costs(conn)
            new_bal = await conn.fetchval(
                "SELECT COALESCE(SUM(quantity), 0) FROM stock_balances WHERE item_id = $1", item_id
            )
        return json_ok(
            {
                "ok": True,
                "new_qty": float(new_bal),
                "new_unit_cost": float(cost_map.get(item_id, 0.0)),
            }
        )
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


# --- BOM VA ISHLAB CHIQARISH API ---
async def api_add_bom(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        fin_id = int(data["finished_item_id"])
        mat_id = int(data["material_item_id"])
        if fin_id == mat_id:
            return json_err("Mahsulot o'ziga-o'zi xomashyo bo'la olmaydi.", 400)
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO bom_recipes (finished_item_id, material_item_id, quantity_required, waste_percent)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (finished_item_id, material_item_id)
                DO UPDATE SET quantity_required = $3, waste_percent = $4
                """,
                fin_id,
                mat_id,
                q_qty(data["quantity_required"]),
                q_money(data.get("waste_percent", 0)),
            )
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_delete_bom(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        bom_id = int(request.match_info["id"])
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM bom_recipes WHERE id = $1", bom_id)
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_produce(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        fin_id = int(data["finished_item_id"])
        produced_qty = q_qty(data["produced_qty"])
        defect_qty = q_qty(data.get("defect_qty", 0))
        if produced_qty <= 0 and defect_qty <= 0:
            return json_err("Ishlab chiqarish miqdorini kiriting.", 400)
        worker_raw = data.get("worker_id")
        worker_id = int(worker_raw) if worker_raw else None
        total_processed = produced_qty + defect_qty
        affected = []

        async with pool.acquire() as conn:
            async with conn.transaction():
                recipes = await conn.fetch(
                    "SELECT material_item_id, quantity_required, waste_percent FROM bom_recipes WHERE finished_item_id = $1",
                    fin_id,
                )
                if not recipes:
                    return json_err("Ushbu mahsulotga retseptura (BOM) biriktirilmagan.", 400)

                order_num = f"PRD-{uz_now().strftime('%Y%m%d%H%M%S')}"
                order_id = await conn.fetchval(
                    """
                    INSERT INTO production_orders (
                        order_number, finished_item_id, planned_qty, produced_qty, defect_qty, status, worker_id
                    )
                    VALUES ($1, $2, $3, $4, $5, 'completed', $6)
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
                    needed = q_qty(total_processed * to_dec(r["quantity_required"]) * (Decimal("1") + to_dec(r["waste_percent"]) / Decimal("100")))
                    affected.append(r["material_item_id"])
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
            await check_low_stock_alerts(conn, affected)
        return json_ok({"ok": True, "order_number": order_num})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_delete_production(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        order_id = int(request.match_info["id"])
        async with pool.acquire() as conn:
            async with conn.transaction():
                order = await conn.fetchrow("SELECT id FROM production_orders WHERE id = $1", order_id)
                if not order:
                    return json_err("Partiya topilmadi.", 404)
                movs = await conn.fetch(
                    "SELECT item_id, movement_type, quantity FROM stock_movements WHERE reference_type = 'production_order' AND reference_id = $1",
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
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


# --- POS SOTUV, CHEKLAR VA KASSA SMENASI API ---
async def api_pos_checkout(request: web.Request):
    sess = await get_active_session(request)
    if not sess:
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        async with pool.acquire() as conn:
            async with conn.transaction():
                receipt, affected = await execute_checkout(
                    conn=conn,
                    raw_items=data.get("items") or [],
                    payment_type=str(data.get("payment_type", "naqd")).strip().lower(),
                    customer_name=str(data.get("customer_name", "")),
                    cash_received_raw=data.get("cash_received"),
                    paid_amount_raw=data.get("paid_amount"),
                    created_by=sess["user_login"],
                )
            await check_low_stock_alerts(conn, affected)
        return json_ok({"ok": True, "receipt": receipt})
    except ValueError as e:
        return json_err(str(e), 400)
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_sell_compat(request: web.Request):
    """Eski bitta mahsulotli /api/sell bilan to'liq moslik."""
    sess = await get_active_session(request)
    if not sess:
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        async with pool.acquire() as conn:
            async with conn.transaction():
                receipt, affected = await execute_checkout(
                    conn=conn,
                    raw_items=[
                        {
                            "item_id": data["item_id"],
                            "quantity": data["quantity"],
                            "unit_price": data["unit_price"],
                        }
                    ],
                    payment_type=str(data.get("payment_type", "naqd")).strip().lower(),
                    customer_name=str(data.get("customer_name", "")),
                    cash_received_raw=data.get("cash_received"),
                    paid_amount_raw=data.get("paid_amount"),
                    created_by=sess["user_login"],
                )
            await check_low_stock_alerts(conn, affected)
        return json_ok(
            {
                "ok": True,
                "sale_number": receipt["receipt_no"],
                "profit_amount": receipt["profit_amount"],
                "receipt": receipt,
            }
        )
    except ValueError as e:
        return json_err(str(e), 400)
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_receipt_detail(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        rid = int(request.match_info["id"])
        async with pool.acquire() as conn:
            cfg = await get_settings_map(conn)
            r = await conn.fetchrow("SELECT * FROM receipts WHERE id = $1", rid)
            if not r:
                return json_err("Chek topilmadi.", 404)
            rows = await conn.fetch(
                """
                SELECT s.quantity, s.unit_price, s.total_amount, s.ikpu_code, i.name, i.sku, i.unit
                FROM sales s JOIN items i ON s.item_id = i.id
                WHERE s.receipt_id = $1
                ORDER BY s.id ASC
                """,
                rid,
            )
        return json_ok(
            {
                "ok": True,
                "receipt": {
                    "id": r["id"],
                    "receipt_no": r["receipt_no"],
                    "shift_id": r["shift_id"],
                    "company_name": cfg.get("company_name", "Osytems"),
                    "company_address": cfg.get("company_address", ""),
                    "company_phone": cfg.get("company_phone", ""),
                    "company_tin": r["company_tin"] or "",
                    "customer_name": r["customer_name"],
                    "payment_type": r["payment_type"],
                    "subtotal_amount": float(r["subtotal_amount"]),
                    "is_fiscal": bool(r["is_fiscal"]),
                    "fiscal_status": r["fiscal_status"],
                    "fiscal_sign": r["fiscal_sign"],
                    "fiscal_qr": r["fiscal_qr"],
                    "tax_label": r["tax_label"] or "",
                    "tax_rate": float(r["tax_rate"] or 0),
                    "tax_mode": r["tax_mode"] or "inclusive",
                    "tax_amount": float(r["tax_amount"] or 0),
                    "total_amount": float(r["total_amount"]),
                    "paid_amount": float(r["paid_amount"]),
                    "debt_amount": max(0.0, float(r["total_amount"]) - float(r["paid_amount"])),
                    "cash_received": float(r["cash_received"] or 0),
                    "change_amount": float(r["change_amount"] or 0),
                    "footer": cfg.get("receipt_footer", "Xaridingiz uchun rahmat!"),
                    "created_at": r["created_at"].astimezone(TZ_UZ).strftime("%d.%m.%Y %H:%M"),
                    "items": [
                        {
                            "name": it["name"],
                            "sku": it["sku"],
                            "unit": it["unit"],
                            "quantity": float(it["quantity"]),
                            "unit_price": float(it["unit_price"]),
                            "line_total": float(it["total_amount"]),
                            "ikpu_code": it["ikpu_code"] or "",
                        }
                        for it in rows
                    ],
                },
            }
        )
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_delete_receipt(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        rid = int(request.match_info["id"])
        async with pool.acquire() as conn:
            async with conn.transaction():
                r = await conn.fetchrow("SELECT id, receipt_no FROM receipts WHERE id = $1", rid)
                if not r:
                    return json_err("Chek topilmadi.", 404)
                s_rows = await conn.fetch("SELECT id, item_id, quantity, unit_price FROM sales WHERE receipt_id = $1", rid)
                for s in s_rows:
                    await conn.execute(
                        """
                        INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, unit_price, reference_type, reference_id, note)
                        VALUES (1, $1, 'IN', $2, $3, 'receipt_cancel', $4, $5)
                        """,
                        s["item_id"],
                        s["quantity"],
                        s["unit_price"],
                        rid,
                        f"Chek bekor qilindi: {r['receipt_no']}",
                    )
                await conn.execute("DELETE FROM cash_transactions WHERE receipt_id = $1 OR description LIKE $2", rid, f"{r['receipt_no']}%")
                await conn.execute("DELETE FROM sales WHERE receipt_id = $1", rid)
                await conn.execute("DELETE FROM receipts WHERE id = $1", rid)
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_delete_sale(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        sale_id = int(request.match_info["id"])
        async with pool.acquire() as conn:
            async with conn.transaction():
                sale = await conn.fetchrow(
                    "SELECT id, sale_number, receipt_id, item_id, quantity, unit_price FROM sales WHERE id = $1",
                    sale_id,
                )
                if not sale:
                    return json_err("Sotuv topilmadi.", 404)
                if sale["receipt_id"]:
                    # Chek orqali yaratilgan bo'lsa — butun chekni xavfsiz bekor qilish
                    r = await conn.fetchrow("SELECT id, receipt_no FROM receipts WHERE id = $1", sale["receipt_id"])
                    if r:
                        s_rows = await conn.fetch("SELECT id, item_id, quantity, unit_price FROM sales WHERE receipt_id = $1", r["id"])
                        for s in s_rows:
                            await conn.execute(
                                """
                                INSERT INTO stock_movements (warehouse_id, item_id, movement_type, quantity, unit_price, reference_type, reference_id)
                                VALUES (1, $1, 'IN', $2, $3, 'sale_cancel', $4)
                                """,
                                s["item_id"],
                                s["quantity"],
                                s["unit_price"],
                                s["id"],
                            )
                        await conn.execute("DELETE FROM cash_transactions WHERE receipt_id = $1 OR description LIKE $2", r["id"], f"{r['receipt_no']}%")
                        await conn.execute("DELETE FROM sales WHERE receipt_id = $1", r["id"])
                        await conn.execute("DELETE FROM receipts WHERE id = $1", r["id"])
                        return json_ok({"ok": True})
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
                await conn.execute("DELETE FROM cash_transactions WHERE description LIKE $1", f"{sale['sale_number']}%")
                await conn.execute("DELETE FROM sales WHERE id = $1", sale_id)
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_kassa_shift_current(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM cash_shifts WHERE status = 'open' ORDER BY id DESC LIMIT 1")
        active = await compute_shift_summary(conn, dict(row)) if row else None
        history = await conn.fetch("SELECT * FROM cash_shifts ORDER BY id DESC LIMIT 20")
    hist_list = []
    for h in history:
        hist_list.append(
            {
                "id": h["id"],
                "shift_number": h["shift_number"],
                "status": h["status"],
                "opened_by": h["opened_by"],
                "opened_at": h["opened_at"].astimezone(TZ_UZ).strftime("%d.%m.%Y %H:%M"),
                "closed_at": h["closed_at"].astimezone(TZ_UZ).strftime("%d.%m.%Y %H:%M") if h["closed_at"] else None,
                "opening_cash": float(h["opening_cash"] or 0),
                "sales_count": int(h["sales_count"] or 0),
                "sales_total": float(h["sales_total"] or 0),
                "cash_total": float(h["cash_total"] or 0),
                "card_total": float(h["card_total"] or 0),
                "debt_total": float(h["debt_total"] or 0),
                "tax_total": float(h["tax_total"] or 0),
                "expected_cash": float(h["expected_cash"] or 0),
                "closing_cash": float(h["closing_cash"]) if h["closing_cash"] is not None else None,
                "diff_cash": float(h["diff_cash"]) if h["diff_cash"] is not None else None,
                "note": h["note"] or "",
            }
        )
    return json_ok({"ok": True, "active_shift": active, "history": hist_list})


async def api_kassa_shift_open(request: web.Request):
    sess = await get_active_session(request)
    if not sess:
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        opening_cash = q_money(data.get("opening_cash", 0))
        if opening_cash < 0:
            return json_err("Boshlang'ich naqd pul manfiy bo'lmasligi kerak.", 400)
        async with pool.acquire() as conn:
            shift = await get_or_open_shift(conn, sess["user_login"], opening_cash)
            summary = await compute_shift_summary(conn, shift)
        return json_ok({"ok": True, "shift": summary})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_kassa_shift_close(request: web.Request):
    sess = await get_active_session(request)
    if not sess:
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        closing_cash = q_money(data.get("closing_cash", 0))
        note = str(data.get("note", "")).strip()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM cash_shifts WHERE status = 'open' ORDER BY id DESC LIMIT 1")
            if not row:
                return json_err("Ochiq smena topilmadi.", 400)
            summary = await compute_shift_summary(conn, dict(row))
            diff = q_money(closing_cash - q_money(summary["expected_cash"]))
            await conn.execute(
                """
                UPDATE cash_shifts
                SET status='closed', closed_at=NOW(), closing_cash=$1, diff_cash=$2,
                    expected_cash=$3, sales_count=$4, sales_total=$5, cash_total=$6,
                    card_total=$7, debt_total=$8, debt_collected_cash=$9, expenses_cash=$10,
                    tax_total=$11, note=$12
                WHERE id=$13
                """,
                closing_cash,
                diff,
                q_money(summary["expected_cash"]),
                summary["receipts_count"],
                q_money(summary["sales_total"]),
                q_money(summary["cash_total"]),
                q_money(summary["card_total"]),
                q_money(summary["debt_total"]),
                q_money(summary["debt_collected_cash"]),
                q_money(summary["expenses_cash"]),
                q_money(summary["tax_total"]),
                note,
                row["id"],
            )
            cfg = await get_settings_map(conn)
            updated = await conn.fetchrow("SELECT * FROM cash_shifts WHERE id = $1", row["id"])
            z_report = await compute_shift_summary(conn, dict(updated))
            z_report["closing_cash"] = float(closing_cash)
            z_report["diff_cash"] = float(diff)

        tax_line = f"\n🧾 Soliq ({cfg.get('tax_label', 'QQS')}): <b>{fmt_num(z_report['tax_total'])} so'm</b>" if is_true(cfg.get("tax_enabled")) else ""
        asyncio.create_task(
            notify_admin_bg(
                f"🧾 <b>Z-hisobot — Smena yopildi ({z_report['shift_number']})</b>\n\n"
                f"Cheklar soni: <b>{z_report['receipts_count']}</b>\n"
                f"Jami savdo: <b>{fmt_num(z_report['sales_total'])} so'm</b>\n"
                f"Naqd: {fmt_num(z_report['cash_total'])} | Karta/Click: {fmt_num(z_report['card_total'])} | Nasiya: {fmt_num(z_report['debt_total'])}"
                f"{tax_line}\n"
                f"Kutilgan naqd: <b>{fmt_num(z_report['expected_cash'])} so'm</b>\n"
                f"Sanalgan naqd: <b>{fmt_num(closing_cash)} so'm</b>\n"
                f"Farq: <b>{fmt_num(diff)} so'm</b>"
            )
        )
        return json_ok({"ok": True, "z_report": z_report})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


# --- KASSA, QARZ VA OYLIK API ---
async def api_expense(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        tx_type = "IN" if data.get("tx_type") == "IN" else "OUT"
        category = str(data.get("category") or "Boshqa xarajat").strip()
        payment_method = str(data.get("payment_method", "naqd")).strip()
        amount = q_money(data["amount"])
        description = str(data.get("description") or "").strip()
        if amount <= 0:
            return json_err("Summa 0 dan katta bo'lishi kerak.", 400)
        async with pool.acquire() as conn:
            shift = await conn.fetchrow("SELECT id FROM cash_shifts WHERE status = 'open' ORDER BY id DESC LIMIT 1")
            await conn.execute(
                """
                INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description, shift_id)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                tx_type,
                category,
                payment_method,
                amount,
                description,
                shift["id"] if shift else None,
            )
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_delete_cash(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        cash_id = int(request.match_info["id"])
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM cash_transactions WHERE id = $1", cash_id)
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_pay_debt(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        sale_id = int(data["sale_id"])
        method = str(data.get("payment_method", "naqd")).strip()
        raw_amount = data.get("amount")

        async with pool.acquire() as conn:
            async with conn.transaction():
                sale = await conn.fetchrow(
                    "SELECT sale_number, receipt_id, customer_name, total_amount, paid_amount FROM sales WHERE id = $1 FOR UPDATE",
                    sale_id,
                )
                if not sale:
                    return json_err("Sotuv topilmadi.", 404)
                debt = q_money(to_dec(sale["total_amount"]) - to_dec(sale["paid_amount"]))
                if debt <= 0:
                    return json_err("Bu sotuvda qarz qolmagan.", 400)

                if raw_amount not in (None, ""):
                    pay_amt = q_money(raw_amount)
                    if pay_amt <= 0:
                        return json_err("To'lov summasi musbat bo'lishi kerak.", 400)
                    if pay_amt > debt:
                        pay_amt = debt
                else:
                    pay_amt = debt

                new_paid = q_money(to_dec(sale["paid_amount"]) + pay_amt)
                rem_after = q_money(to_dec(sale["total_amount"]) - new_paid)

                await conn.execute("UPDATE sales SET paid_amount = $1 WHERE id = $2", new_paid, sale_id)
                if sale["receipt_id"]:
                    await conn.execute(
                        "UPDATE receipts SET paid_amount = LEAST(total_amount, paid_amount + $1) WHERE id = $2",
                        pay_amt,
                        sale["receipt_id"],
                    )

                shift = await conn.fetchrow("SELECT id FROM cash_shifts WHERE status = 'open' ORDER BY id DESC LIMIT 1")
                status_note = "to'liq yopildi" if rem_after <= 0 else f"qoldiq: {fmt_num(rem_after)} so'm"
                await conn.execute(
                    """
                    INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description, shift_id, receipt_id)
                    VALUES ('IN', 'Nasiya qarz tolovi', $1, $2, $3, $4, $5)
                    """,
                    method,
                    pay_amt,
                    f"{sale['sale_number']} ({sale['customer_name']}) — {status_note}",
                    shift["id"] if shift else None,
                    sale["receipt_id"],
                )
        return json_ok({"ok": True, "paid": float(pay_amt), "remaining": float(rem_after)})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_payroll_tx(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        employee_id = int(data["employee_id"])
        period_month = str(data.get("period_month") or uz_now().strftime("%Y-%m")).strip()
        tx_type = str(data["tx_type"]).strip()
        amount = q_money(data["amount"])
        payment_method = str(data.get("payment_method", "naqd")).strip()
        note = str(data.get("note") or "").strip()
        deduct_cash = bool(data.get("deduct_cash", True))

        if tx_type not in ("advance", "bonus", "penalty", "payout"):
            return json_err("Operatsiya turi noto'g'ri.", 400)
        if amount <= 0:
            return json_err("Summa 0 dan katta bo'lishi kerak.", 400)

        type_names = {"advance": "Avans", "bonus": "Mukofot", "penalty": "Jarima", "payout": "Oylik to'lovi"}
        async with pool.acquire() as conn:
            async with conn.transaction():
                emp_name = await conn.fetchval("SELECT full_name FROM employees WHERE id = $1", employee_id)
                if not emp_name:
                    return json_err("Xodim topilmadi.", 404)
                cash_tx_id = None
                if tx_type in ("advance", "payout") and deduct_cash:
                    shift = await conn.fetchrow("SELECT id FROM cash_shifts WHERE status = 'open' ORDER BY id DESC LIMIT 1")
                    desc = f"{emp_name} ({period_month}) — {type_names[tx_type]}"
                    if note:
                        desc += f" ({note})"
                    cash_tx_id = await conn.fetchval(
                        """
                        INSERT INTO cash_transactions (tx_type, category, payment_method, amount, description, shift_id)
                        VALUES ('OUT', 'Oylik va avans', $1, $2, $3, $4) RETURNING id
                        """,
                        payment_method,
                        amount,
                        desc,
                        shift["id"] if shift else None,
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
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_delete_payroll_tx(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        pt_id = int(request.match_info["id"])
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT pt.id, pt.period_month, pt.tx_type, pt.amount, pt.cash_tx_id, e.full_name
                    FROM payroll_transactions pt JOIN employees e ON pt.employee_id = e.id
                    WHERE pt.id = $1
                    """,
                    pt_id,
                )
                if not row:
                    return json_err("Yozuv topilmadi.", 404)
                if row["cash_tx_id"]:
                    await conn.execute("DELETE FROM cash_transactions WHERE id = $1", row["cash_tx_id"])
                elif row["tx_type"] in ("advance", "payout"):
                    await conn.execute(
                        """
                        DELETE FROM cash_transactions
                        WHERE id = (
                            SELECT id FROM cash_transactions
                            WHERE tx_type = 'OUT' AND category = 'Oylik va avans'
                              AND amount = $1 AND description LIKE $2
                            ORDER BY id DESC LIMIT 1
                        )
                        """,
                        row["amount"],
                        f"{row['full_name']} ({row['period_month']})%",
                    )
                await conn.execute("DELETE FROM payroll_transactions WHERE id = $1", pt_id)
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_send_daily_report(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        async with pool.acquire() as conn:
            report_text = await build_daily_report_text(conn, uz_now().date())
            await notify_managers(report_text, conn=conn)
        return json_ok({"ok": True})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


# --- SERVER ISHGA TUSHIRISH ---
async def api_attendance(request: web.Request):
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        month = request.query.get("month") or uz_now().strftime("%Y-%m")
        y_str, m_str = month.split("-")
        year_i, month_i = int(y_str), int(m_str)
        start_d = date(year_i, month_i, 1)
        end_d = date(year_i + 1, 1, 1) if month_i == 12 else date(year_i, month_i + 1, 1)
        today_d = uz_now().date()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT a.*, e.full_name FROM attendance_logs a
                JOIN employees e ON e.id = a.employee_id
                WHERE a.work_date >= $1 AND a.work_date < $2
                ORDER BY a.work_date DESC, a.check_in DESC NULLS LAST
                """,
                start_d,
                end_d,
            )
        out, summ = [], {}
        for r in rows:
            forgot = bool(r["check_in"] and not r["check_out"] and r["work_date"] < today_d)
            out.append(
                {
                    "id": r["id"],
                    "employee_id": r["employee_id"],
                    "full_name": r["full_name"],
                    "work_date": r["work_date"].isoformat(),
                    "check_in": r["check_in"].strftime("%H:%M") if r["check_in"] else None,
                    "check_out": r["check_out"].strftime("%H:%M") if r["check_out"] else None,
                    "worked_minutes": r["worked_minutes"] or 0,
                    "late_minutes": r["late_minutes"] or 0,
                    "early_minutes": r["early_minutes"] or 0,
                    "in_dist": round(r["in_dist"]) if r["in_dist"] is not None else None,
                    "flags": r["flags"] or "",
                    "forgot": forgot,
                }
            )
            sm = summ.setdefault(
                r["employee_id"],
                {"employee_id": r["employee_id"], "full_name": r["full_name"], "days": 0, "minutes": 0, "late_days": 0, "late_minutes": 0, "forgot": 0},
            )
            if r["check_in"]:
                sm["days"] += 1
            sm["minutes"] += r["worked_minutes"] or 0
            if (r["late_minutes"] or 0) > 0:
                sm["late_days"] += 1
                sm["late_minutes"] += r["late_minutes"]
            if forgot:
                sm["forgot"] += 1
        return json_ok({"ok": True, "month": month, "rows": out, "summary": list(summ.values())})
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


async def api_attendance_fix(request: web.Request):
    """Admin davomatni qo'lda tuzatadi (unutilgan 'ketdim', xato vaqt va h.k.)."""
    if not await get_active_session(request):
        return json_err("Ruxsat yo'q.", 401)
    try:
        data = await request.json()
        emp_id = int(data.get("employee_id"))
        work_d = date.fromisoformat(str(data.get("work_date", "")).strip())
        in_min = parse_hhmm(data.get("check_in"))
        out_min = parse_hhmm(data.get("check_out"))
        async with pool.acquire() as conn:
            if in_min is None:
                await conn.execute("DELETE FROM attendance_logs WHERE employee_id = $1 AND work_date = $2", emp_id, work_d)
                return json_ok({"ok": True, "message": "Davomat yozuvi o'chirildi."})
            ci = datetime.combine(work_d, datetime.min.time()) + timedelta(minutes=in_min)
            co, mins = None, 0
            if out_min is not None:
                co = datetime.combine(work_d, datetime.min.time()) + timedelta(minutes=out_min)
                if co <= ci:
                    co += timedelta(days=1)  # tungi smena
                mins = max(1, int((co - ci).total_seconds() // 60))
            cfg_off = await get_office_cfg(conn)
            late = 0
            if cfg_off["work_start"] is not None and in_min - cfg_off["work_start"] > cfg_off["grace"]:
                late = in_min - cfg_off["work_start"]
            old = await conn.fetchval(
                "SELECT flags FROM attendance_logs WHERE employee_id = $1 AND work_date = $2", emp_id, work_d
            )
            await conn.execute(
                """
                INSERT INTO attendance_logs (employee_id, work_date, check_in, check_out, worked_minutes, late_minutes, flags)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (employee_id, work_date)
                DO UPDATE SET check_in = EXCLUDED.check_in, check_out = EXCLUDED.check_out,
                              worked_minutes = EXCLUDED.worked_minutes, late_minutes = EXCLUDED.late_minutes,
                              flags = EXCLUDED.flags
                """,
                emp_id, work_d, ci, co, mins, late, _add_flag(old or "", "manual"),
            )
        return json_ok({"ok": True, "message": "Davomat saqlandi."})
    except (ValueError, TypeError):
        return json_err("Ma'lumotlar noto'g'ri (xodim, sana yoki vaqt).", 400)
    except Exception as e:
        msg, code = friendly_error(e)
        return json_err(msg, code)


def build_web_app() -> web.Application:
    app = web.Application(client_max_size=2 * 1024 * 1024)
    app.router.add_get("/health", api_health)
    app.router.add_get("/", serve_dashboard)
    app.router.add_get("/manifest.json", serve_manifest)
    app.router.add_get("/sw.js", serve_sw)

    app.router.add_get("/api/public-branding", api_public_branding)
    app.router.add_post("/api/login", api_login)
    app.router.add_post("/api/logout", api_logout)
    app.router.add_get("/api/sessions", api_sessions_list)
    app.router.add_delete("/api/sessions/{id}", api_session_revoke)
    app.router.add_post("/api/sessions/revoke-others", api_sessions_revoke_others)

    app.router.add_post("/api/settings", api_update_settings)
    app.router.add_get("/api/overview", api_overview)

    app.router.add_post("/api/employees", api_add_employee)
    app.router.add_delete("/api/employees/{id}", api_delete_employee)

    app.router.add_post("/api/items", api_add_item)
    app.router.add_put("/api/items/{id}", api_update_item)
    app.router.add_delete("/api/items/{id}", api_delete_item)
    app.router.add_post("/api/stock-in", api_stock_in)

    app.router.add_post("/api/bom", api_add_bom)
    app.router.add_delete("/api/bom/{id}", api_delete_bom)
    app.router.add_post("/api/produce", api_produce)
    app.router.add_delete("/api/production/{id}", api_delete_production)

    app.router.add_post("/api/pos/checkout", api_pos_checkout)
    app.router.add_post("/api/sell", api_sell_compat)
    app.router.add_get("/api/receipts/{id}", api_receipt_detail)
    app.router.add_delete("/api/receipts/{id}", api_delete_receipt)
    app.router.add_delete("/api/sales/{id}", api_delete_sale)

    app.router.add_get("/api/kassa/shift", api_kassa_shift_current)
    app.router.add_post("/api/kassa/shift/open", api_kassa_shift_open)
    app.router.add_post("/api/kassa/shift/close", api_kassa_shift_close)

    app.router.add_post("/api/expense", api_expense)
    app.router.add_delete("/api/cash/{id}", api_delete_cash)
    app.router.add_post("/api/pay-debt", api_pay_debt)

    app.router.add_get("/api/attendance", api_attendance)
    app.router.add_post("/api/attendance/fix", api_attendance_fix)
    app.router.add_post("/api/payroll/tx", api_payroll_tx)
    app.router.add_delete("/api/payroll/tx/{id}", api_delete_payroll_tx)
    app.router.add_post("/api/send-daily-report", api_send_daily_report)
    return app


async def start_web_server():
    app = build_web_app()
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Veb-server %s portda ishga tushdi.", port)
    return runner


async def main():
    if not DATABASE_URL or not BOT_TOKEN:
        logger.warning("BOT_TOKEN yoki DATABASE_URL muhit o'zgaruvchisi bo'sh!")
    await init_db()
    runner = await start_web_server()
    sched_task = asyncio.create_task(daily_report_scheduler())
    try:
        await dp.start_polling(bot)
    finally:
        sched_task.cancel()
        await runner.cleanup()
        if pool is not None:
            await pool.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
