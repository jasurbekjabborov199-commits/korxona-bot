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
WEB_PIN = os.getenv("WEB_PIN", str(ADMIN_ID) if ADMIN_ID else "1234")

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
    if role in ("admin", "manager", "storekeeper"):
        buttons.append([
            KeyboardButton(text="📦 Ombor qoldig'i"),
            KeyboardButton(text="🏭 Ombor va Ishlab chiqarish"),
        ])
    if role in ("admin", "manager"):
        buttons.append([KeyboardButton(text="📋 Bugungi davomat (Rahbar)")])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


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
    now = datetime.now()
    today = date.today()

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


@dp.message(F.text == "📊 Mening davomatim va oyligim")
async def my_stats(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp:
        return

    async with pool.acquire() as conn:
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


@dp.message(F.text == "📋 Bugungi davomat (Rahbar)")
async def today_report(message: types.Message):
    emp = await get_employee(message.from_user.id)
    if not emp or emp["role"] not in ("admin", "manager"):
        return

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT e.full_name, a.check_in, a.check_out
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

                order_num = f"PRD-{datetime.now().strftime('%Y%m%d%H%M%S')}"
                order_id = await conn.fetchval(
                    """
                    INSERT INTO production_orders (order_number, finished_item_id, planned_qty, produced_qty, defect_qty, status, supervisor_id, started_at, completed_at)
                    VALUES ($1, $2, $3, $4, $5, 'completed', $6, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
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

    async with pool.acquire() as conn:
        employees = await conn.fetch(
            """
            SELECT e.id, e.full_name, e.phone, e.telegram_id, e.role, e.salary_type, e.base_rate,
                   a.check_in, a.check_out, a.worked_minutes
            FROM employees e
            LEFT JOIN attendance_logs a ON e.id = a.employee_id AND a.work_date = CURRENT_DATE
            WHERE e.is_active = TRUE
            ORDER BY e.id ASC
            """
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
            SELECT p.order_number, i.name AS item_name, i.unit, p.produced_qty, p.defect_qty, p.completed_at
            FROM production_orders p
            JOIN items i ON p.finished_item_id = i.id
            ORDER BY p.id DESC LIMIT 15
            """
        )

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
            "completed_at": o["completed_at"].strftime("%d.%m %H:%M") if o["completed_at"] else "",
        })

    return web.json_response({
        "employees": emp_list,
        "items": item_list,
        "recipes": rec_list,
        "orders": ord_list,
    })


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
        total_processed = produced_qty + defect_qty

        async with pool.acquire() as conn:
            async with conn.transaction():
                recipes = await conn.fetch(
                    "SELECT material_item_id, quantity_required, waste_percent FROM bom_recipes WHERE finished_item_id = $1",
                    fin_id,
                )
                if not recipes:
                    return web.json_response({"error": "Ushbu mahsulotga retseptura (BOM) biriktirilmagan!"}, status=400)

                order_num = f"PRD-{datetime.now().strftime('%Y%m%d%H%M%S')}"
                order_id = await conn.fetchval(
                    """
                    INSERT INTO production_orders (order_number, finished_item_id, planned_qty, produced_qty, defect_qty, status, started_at, completed_at)
                    VALUES ($1, $2, $3, $4, $5, 'completed', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    RETURNING id
                    """,
                    order_num,
                    fin_id,
                    total_processed,
                    produced_qty,
                    defect_qty,
                )

                for r in recipes:
                    needed = round(total_processed * float(r["quantity_required"]) * (1 + float(r["waste_percent"]) / 100.0), 4)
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

        return web.json_response({"ok": True, "order_number": order_num})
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
