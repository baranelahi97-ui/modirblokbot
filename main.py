import os, sqlite3, datetime, io, re

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

TOKEN = os.environ.get("BALE_TOKEN", "")
AVALAI_KEY = os.environ.get("AVALAI_API_KEY", "")
AVALAI_URL = "https://api.avalai.ir/v1/chat/completions"
AVALAI_MODEL = os.environ.get("AVALAI_MODEL", "gpt-4o-mini")
ADMIN_ID = os.environ.get("ADMIN_ID", "")
def _pick_data_dir():
    import tempfile
    candidates = []
    env = (os.environ.get("DATA_DIR") or "").strip()
    if env:
        candidates.append(env)
    candidates += ["/data/data", "/data", "data", os.path.join(tempfile.gettempdir(), "building")]
    for d in candidates:
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".write_test")
            with open(probe, "w") as f:
                f.write("ok")
            os.remove(probe)
            print("Using data dir:", d, flush=True)
            return d
        except Exception as e:
            print("Data dir not writable:", d, e, flush=True)
    return tempfile.gettempdir()


DATA_DIR = _pick_data_dir()
DB_PATH = os.path.join(DATA_DIR, "building.db")


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS units (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        unit_no TEXT, floor TEXT, area REAL, parking TEXT,
        owner_name TEXT, owner_phone TEXT,
        tenant_name TEXT, tenant_phone TEXT,
        rent_start TEXT, rent_end TEXT, postal_code TEXT, note TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS expenses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        month TEXT, kind TEXT, title TEXT, amount INTEGER, note TEXT,
        created_at TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS charges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        month TEXT, unit_id INTEGER, amount INTEGER, paid INTEGER DEFAULT 0,
        note TEXT, created_at TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        chat_id TEXT PRIMARY KEY, unit_id INTEGER, name TEXT, role TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS memory (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT, content TEXT, created_at TEXT
    )""")
    conn.commit()
    conn.close()


def get_set(key, default=""):
    conn = db()
    r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return r["value"] if r else default


def set_set(key, value):
    conn = db()
    conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    conn.commit()
    conn.close()


def is_admin(update):
    uid = str(update.effective_user.id)
    if ADMIN_ID:
        return uid == str(ADMIN_ID)
    saved = get_set("admin_id", "")
    if saved:
        return uid == saved
    # first admin claim
    set_set("admin_id", uid)
    return True


def money(n):
    try:
        return f"{int(round(n)):,}"
    except Exception:
        return str(n)


def today():
    return datetime.date.today().isoformat()


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def current_month():
    return datetime.date.today().strftime("%Y-%m")


# ---------------- AI ----------------

async def ask_ai(system, user_text):
    if not AVALAI_KEY:
        return "کلید هوش مصنوعی تنظیم نشده است."
    payload = {
        "model": AVALAI_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_text},
        ],
        "temperature": 0.2,
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(AVALAI_URL, json=payload, headers={"Authorization": f"Bearer {AVALAI_KEY}"})
            data = r.json()
            return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        return f"خطا در ارتباط با هوش مصنوعی: {e}"


# ---------------- Commands ----------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "سلام 👋\nبه ربات مدیریت ساختمان خوش آمدید.\n\n"
        "دستورهای مدیر:\n"
        "/panel — پنل مدیریت\n"
        "/addunit — افزودن واحد (فرم)\n"
        "/units — لیست واحدها\n"
        "/expense — ثبت هزینه\n"
        "/calculate — محاسبه شارژ ماه\n"
        "/pdf — دریافت PDF شارژ ماه\n"
        "/set — تنظیمات ساختمان (شماره کارت، نام...)\n"
        "/link — اتصال شما به یک واحد\n"
        "/ask — پرسش با هوش مصنوعی\n\n"
        "ساکنین می‌توانند بپرسند: «شارژ من چقدره؟» یا «هزینه‌های این ماه چیه؟»"
    )
    await update.message.reply_text(text)


async def cmd_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("این بخش فقط برای مدیر ساختمان است.")
        return
    kb = [
        [InlineKeyboardButton("افزودن واحد", callback_data="panel_addunit")],
        [InlineKeyboardButton("لیست واحدها", callback_data="panel_units")],
        [InlineKeyboardButton("ثبت هزینه", callback_data="panel_expense")],
        [InlineKeyboardButton("محاسبه شارژ", callback_data="panel_calc")],
        [InlineKeyboardButton("PDF شارژ", callback_data="panel_pdf")],
        [InlineKeyboardButton("تنظیمات", callback_data="panel_settings")],
    ]
    await update.message.reply_text("پنل مدیریت:", reply_markup=InlineKeyboardMarkup(kb))


async def cmd_set(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("فقط مدیر.")
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text(
            "استفاده: /set کلید مقدار\n"
            "کلیدها: building_name, card_number, sheba, bank_name, manager_phone, fixed_fee\n"
            "مثال: /set card_number 6037-xxxx-xxxx-xxxx"
        )
        return
    key = args[0]
    val = " ".join(args[1:])
    set_set(key, val)
    await update.message.reply_text(f"ذخیره شد: {key} = {val}")


async def cmd_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = " ".join(context.args) if context.args else ""
    if not q:
        await update.message.reply_text("سؤال‌تان را بعد از /ask بنویسید. مثال: /ask هزینه‌های این ماه چیه؟")
        return
    await answer_question(update, q)


async def cmd_units(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("فقط مدیر.")
        return
    conn = db()
    rows = conn.execute("SELECT * FROM units ORDER BY CAST(unit_no AS INTEGER), unit_no").fetchall()
    conn.close()
    if not rows:
        await update.message.reply_text("هیچ واحدی ثبت نشده. با /addunit اضافه کنید.")
        return
    lines = []
    for r in rows:
        lines.append(f"واحد {r['unit_no']} | طبقه {r['floor'] or '-'} | {r['area'] or '-'} متر | پارکینگ: {r['parking'] or '-'} | مالک: {r['owner_name'] or '-'} | مستأجر: {r['tenant_name'] or '-'}")
    await update.message.reply_text("\n".join(lines))


async def cmd_addunit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("فقط مدیر.")
        return
    context.user_data["addunit"] = {}
    await update.message.reply_text("شماره واحد را بفرستید (مثلاً 1 یا 12):")


async def cmd_expense(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("فقط مدیر.")
        return
    context.user_data["expense"] = {"month": current_month()}
    await update.message.reply_text(
        "هزینه را در یک خط بفرستید:\n"
        "نوع|عنوان|مبلغ\n"
        "نوع: fixed (ثابت) یا variable (متغیر)\n"
        "مثال: fixed|حقوق سرایدار|15000000\n"
        "مثال: variable|گاز مشاعات|2300000"
    )


def parse_expense_line(text):
    parts = [p.strip() for p in re.split(r"[|،,]", text)]
    if len(parts) < 3:
        return None
    kind = parts[0]
    if kind in ("ثابت", "fixed"):
        kind = "fixed"
    elif kind in ("متغیر", "variable"):
        kind = "variable"
    else:
        return None
    title = parts[1]
    try:
        amount = int(re.sub(r"[^\d]", "", parts[2]))
    except Exception:
        return None
    return kind, title, amount


def add_expense(month, kind, title, amount, note=""):
    conn = db()
    conn.execute("INSERT INTO expenses(month,kind,title,amount,note,created_at) VALUES(?,?,?,?,?,?)",
                 (month, kind, title, amount, note, now()))
    conn.commit()
    conn.close()


def month_expenses(month):
    conn = db()
    rows = conn.execute("SELECT * FROM expenses WHERE month=? ORDER BY id", (month,)).fetchall()
    conn.close()
    return rows


def units():
    conn = db()
    rows = conn.execute("SELECT * FROM units ORDER BY CAST(unit_no AS INTEGER), unit_no").fetchall()
    conn.close()
    return rows


def unit_by_no(no):
    conn = db()
    r = conn.execute("SELECT * FROM units WHERE unit_no=?", (str(no),)).fetchone()
    conn.close()
    return r


def calc_month(month):
    """Returns list of dicts per unit: fixed share, variable share, prev debt, total."""
    us = units()
    exps = month_expenses(month)
    fixed = sum(e["amount"] for e in exps if e["kind"] == "fixed")
    variable = sum(e["amount"] for e in exps if e["kind"] == "variable")
    total_area = sum((u["area"] or 0) for u in us)
    n = len(us)
    result = []
    for u in us:
        area = u["area"] or 0
        # fixed: split equally per unit; variable: by area
        fixed_share = fixed / n if n else 0
        var_share = (variable * area / total_area) if total_area else 0
        # previous unpaid debts
        conn = db()
        debt_row = conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM charges WHERE unit_id=? AND month<? AND paid=0",
            (u["id"], month),
        ).fetchone()
        conn.close()
        debt = debt_row["s"] if debt_row else 0
        total = fixed_share + var_share + debt
        result.append({
            "unit": u, "fixed": fixed_share, "variable": var_share,
            "debt": debt, "total": total,
        })
    return result, fixed, variable


def save_charges(month, results):
    conn = db()
    for r in results:
        existing = conn.execute("SELECT id FROM charges WHERE month=? AND unit_id=?", (month, r["unit"]["id"])).fetchone()
        if existing:
            conn.execute("UPDATE charges SET amount=? WHERE id=?", (int(round(r["total"])), existing["id"]))
        else:
            conn.execute("INSERT INTO charges(month,unit_id,amount,paid,note,created_at) VALUES(?,?,?,0,?,?)",
                         (month, r["unit"]["id"], int(round(r["total"])), "", now()))
    conn.commit()
    conn.close()


async def cmd_calculate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("فقط مدیر.")
        return
    month = context.args[0] if context.args else current_month()
    results, fixed, variable = calc_month(month)
    if not results:
        await update.message.reply_text("واحدی ثبت نشده است.")
        return
    save_charges(month, results)
    lines = [f"شارژ ماه {month}", f"ثابت کل: {money(fixed)} تومان | متغیر کل: {money(variable)} تومان", ""]
    for r in results:
        lines.append(f"واحد {r['unit']['unit_no']}: {money(r['total'])} تومان (ثابت {money(r['fixed'])} + متغیر {money(r['variable'])} + بدهی {money(r['debt'])})")
    await update.message.reply_text("\n".join(lines))


async def cmd_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("فقط مدیر.")
        return
    month = context.args[0] if context.args else current_month()
    results, fixed, variable = calc_month(month)
    if not results:
        await update.message.reply_text("واحدی ثبت نشده است.")
        return
    pdf_bytes = build_pdf(month, results, fixed, variable)
    await update.message.reply_document(document=io.BytesIO(pdf_bytes), filename=f"charge-{month}.pdf")


def build_pdf(month, results, fixed, variable):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    import arabic_reshaper
    from bidi.algorithm import get_display

    def fa(t):
        try:
            return get_display(arabic_reshaper.reshape(str(t)))
        except Exception:
            return str(t)

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    # Try to find a Persian font; fallback to Helvetica (may not render Persian)
    font_name = "Helvetica"
    for path in [os.path.join(os.path.dirname(os.path.abspath(__file__)), "Vazirmatn-Regular.ttf"),
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]:
        if os.path.exists(path):
            try:
                pdfmetrics.registerFont(TTFont("Vazir", path))
                font_name = "Vazir"
                break
            except Exception:
                pass
    c.setFont(font_name, 14)
    c.drawString(40, height - 50, fa(f"گزارش شارژ ماه {month}"))
    c.setFont(font_name, 10)
    y = height - 90
    c.drawString(40, y, fa(f"جمع ثابت: {money(fixed)} تومان | جمع متغیر: {money(variable)} تومان"))
    y -= 25
    headers = ["واحد", "ثابت", "متغیر", "بدهی قبلی", "جمع"]
    xs = [40, 120, 200, 290, 380]
    for x, h in zip(xs, headers):
        c.drawString(x, y, fa(h))
    y -= 18
    for r in results:
        if y < 60:
            c.showPage()
            c.setFont(font_name, 10)
            y = height - 60
        vals = [str(r["unit"]["unit_no"]), money(r["fixed"]), money(r["variable"]), money(r["debt"]), money(r["total"])]
        for x, v in zip(xs, vals):
            c.drawString(x, y, v)
        y -= 16
    c.save()
    return buf.getvalue()


async def answer_question(update: Update, text):
    conn = db()
    chat_id = str(update.effective_chat.id)
    user = conn.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    conn.close()

    # Save memory of conversation
    conn = db()
    conn.execute("INSERT INTO memory(chat_id,content,created_at) VALUES(?,?,?)", (chat_id, text, now()))
    conn.commit()
    conn.close()

    month = current_month()
    results, fixed, variable = calc_month(month)
    exps = month_expenses(month)

    if user and user["unit_id"]:
        u = [r for r in results if r["unit"]["id"] == user["unit_id"]]
        if u:
            r = u[0]
            info = (
                f"واحد {r['unit']['unit_no']} — شارژ ماه {month}: {money(r['total'])} تومان\n"
                f"(ثابت {money(r['fixed'])} + متغیر {money(r['variable'])} + بدهی قبلی {money(r['debt'])})\n"
                f"شماره کارت: {get_set('card_number', 'ثبت نشده')}\n"
                f"شبا: {get_set('sheba', 'ثبت نشده')}\n"
                f"کد پستی: {r['unit']['postal_code'] or 'ثبت نشده'}"
            )
            await update.message.reply_text(info)
            return

    # If not linked, try AI answer with context
    context_text = f"Building: {get_set('building_name','')}\nMonth: {month}\nFixed total: {fixed}\nVariable total: {variable}\n"
    context_text += "Expenses:\n" + "\n".join(f"- {e['kind']} | {e['title']} | {e['amount']}" for e in exps)
    context_text += f"\nCard: {get_set('card_number','')}\nSheba: {get_set('sheba','')}"
    ans = await ask_ai("تو دستیار مدیریت ساختمان هستی. فقط بر اساس اطلاعات زیر پاسخ بده و به فارسی جواب بده.\n" + context_text, text)
    await update.message.reply_text(ans)


# ---------------- Message router ----------------

async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if not text:
        return

    # addunit flow
    if "addunit" in context.user_data:
        d = context.user_data["addunit"]
        fields = ["unit_no", "floor", "area", "parking", "owner_name", "owner_phone",
                  "tenant_name", "tenant_phone", "rent_start", "rent_end", "postal_code", "note"]
        labels = ["شماره واحد", "طبقه", "متراژ (متر مربع)", "پارکینگ (دارد/ندارد/شماره)", "نام کامل مالک",
                  "تلفن مالک", "نام کامل مستأجر", "تلفن مستأجر", "تاریخ شروع سکونت",
                  "تاریخ پایان قرارداد/تخلیه", "کد پستی", "توضیحات"]
        idx = len(d)
        if idx == 0:
            # check duplicate
            if unit_by_no(text):
                await update.message.reply_text("این شماره واحد قبلاً ثبت شده. شماره دیگری بفرستید:")
                return
        d[fields[idx]] = text
        idx += 1
        if idx < len(fields):
            await update.message.reply_text(f"{labels[idx]}:")
            return
        conn = db()
        conn.execute(
            """INSERT INTO units(unit_no,floor,area,parking,owner_name,owner_phone,tenant_name,tenant_phone,rent_start,rent_end,postal_code,note)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (d["unit_no"], d["floor"], d["area"], d["parking"], d["owner_name"], d["owner_phone"],
             d["tenant_name"], d["tenant_phone"], d["rent_start"], d["rent_end"], d["postal_code"], d["note"]),
        )
        conn.commit()
        conn.close()
        context.user_data.pop("addunit", None)
        await update.message.reply_text(f"واحد {d['unit_no']} ثبت شد ✅")
        return

    # expense flow
    if "expense" in context.user_data:
        parsed = parse_expense_line(text)
        if not parsed:
            await update.message.reply_text("فرمت درست نیست. مثال: fixed|حقوق سرایدار|15000000")
            return
        kind, title, amount = parsed
        month = context.user_data["expense"].get("month", current_month())
        add_expense(month, kind, title, amount)
        context.user_data.pop("expense", None)
        await update.message.reply_text(f"هزینه ثبت شد ✅\n{title} — {money(amount)} تومان ({'ثابت' if kind=='fixed' else 'متغیر'})")
        return

    # link flow
    if "link" in context.user_data:
        u = unit_by_no(text)
        if not u:
            await update.message.reply_text("واحدی با این شماره پیدا نشد. دوباره بفرستید:")
            return
        conn = db()
        conn.execute(
            "INSERT INTO users(chat_id,unit_id,name,role) VALUES(?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET unit_id=excluded.unit_id",
            (str(update.effective_chat.id), u["id"], update.effective_user.first_name or "", "resident"),
        )
        conn.commit()
        conn.close()
        context.user_data.pop("link", None)
        await update.message.reply_text(f"شما به واحد {u['unit_no']} متصل شدید ✅")
        return

    # natural question
    await answer_question(update, text)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not is_admin(update):
        await q.message.reply_text("فقط مدیر.")
        return
    data = q.data
    if data == "panel_addunit":
        context.user_data["addunit"] = {}
        await q.message.reply_text("شماره واحد را بفرستید:")
    elif data == "panel_units":
        await cmd_units(update, context)
    elif data == "panel_expense":
        context.user_data["expense"] = {"month": current_month()}
        await q.message.reply_text("هزینه را بفرستید: نوع|عنوان|مبلغ")
    elif data == "panel_calc":
        await cmd_calculate(update, context)
    elif data == "panel_pdf":
        await cmd_pdf(update, context)
    elif data == "panel_settings":
        await q.message.reply_text(
            f"تنظیمات فعلی:\nنام ساختمان: {get_set('building_name','-')}\nکارت: {get_set('card_number','-')}\nشبا: {get_set('sheba','-')}\n"
            "برای تغییر: /set کلید مقدار"
        )


async def cmd_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["link"] = True
    await update.message.reply_text("شماره واحد خود را بفرستید تا به آن متصل شوید:")


def start_health_server():
    # Liara expects the app to listen on a specific port, otherwise it restarts the app.
    # To be safe we listen on all likely ports at once: PORT (if set), 3000 and 8080.
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    ports = []
    env_port = (os.environ.get("PORT") or "").strip()
    if env_port.isdigit():
        ports.append(int(env_port))
    for p in (3000, 8080):
        if p not in ports:
            ports.append(p)

    for port in ports:
        try:
            srv = HTTPServer(("0.0.0.0", port), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            print("health server listening on", port, flush=True)
        except OSError as e:
            print("health server could not bind", port, e, flush=True)


def main():
    import logging
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.info("Starting bot... token_len=%s admin=%s data=%s", len(TOKEN), ADMIN_ID, DATA_DIR)
    init_db()
    start_health_server()
    app = (
        Application.builder()
        .token(TOKEN)
        .base_url("https://tapi.bale.ai/bot")
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("panel", cmd_panel))
    app.add_handler(CommandHandler("set", cmd_set))
    app.add_handler(CommandHandler("ask", cmd_ask))
    app.add_handler(CommandHandler("units", cmd_units))
    app.add_handler(CommandHandler("addunit", cmd_addunit))
    app.add_handler(CommandHandler("expense", cmd_expense))
    app.add_handler(CommandHandler("calculate", cmd_calculate))
    app.add_handler(CommandHandler("pdf", cmd_pdf))
    app.add_handler(CommandHandler("link", cmd_link))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    print("bot handlers registered, starting polling...", flush=True)
    try:
        app.run_polling(drop_pending_updates=True)
    except Exception:
        import traceback
        traceback.print_exc()
        raise


if __name__ == "__main__":
    main()
