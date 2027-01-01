import os, sqlite3, datetime, io, re, tempfile, logging, threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)

TOKEN = os.environ.get("BALE_TOKEN", "")
AVALAI_KEY = os.environ.get("AVALAI_API_KEY", "")
AVALAI_URL = "https://api.avalai.ir/v1/chat/completions"
AVALAI_MODEL = os.environ.get("AVALAI_MODEL", "gpt-4o-mini")
ADMIN_ID = os.environ.get("ADMIN_ID", "")


# ---------------- storage ----------------
def _pick_data_dir():
    cands = []
    env = (os.environ.get("DATA_DIR") or "").strip()
    if env:
        cands.append(env)
    cands += ["/data/data", "/data", "data", os.path.join(tempfile.gettempdir(), "building")]
    for d in cands:
        try:
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, ".w")
            open(p, "w").write("ok")
            os.remove(p)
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
    c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("""CREATE TABLE IF NOT EXISTS units (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        unit_no TEXT, floor TEXT, area REAL, parking TEXT,
        owner_name TEXT, owner_phone TEXT,
        tenant_name TEXT, tenant_phone TEXT,
        rent_start TEXT, rent_end TEXT, postal_code TEXT, note TEXT,
        residents INTEGER DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS expenses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        month TEXT, kind TEXT, title TEXT, amount INTEGER, note TEXT, created_at TEXT)""")
    # migration: add residents column to old databases
    try:
        c.execute("ALTER TABLE units ADD COLUMN residents INTEGER DEFAULT 0")
    except Exception:
        pass
    try:
        c.execute("ALTER TABLE expenses ADD COLUMN payer TEXT DEFAULT 'all'")
    except Exception:
        pass
    try:
        c.execute("ALTER TABLE charges ADD COLUMN owner_amount INTEGER DEFAULT 0")
    except Exception:
        pass
    try:
        c.execute("ALTER TABLE charges ADD COLUMN tenant_amount INTEGER DEFAULT 0")
    except Exception:
        pass
    c.execute("""CREATE TABLE IF NOT EXISTS charges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        month TEXT, unit_id INTEGER, amount INTEGER, paid INTEGER DEFAULT 0,
        note TEXT, created_at TEXT)""")
    try:
        c.execute("ALTER TABLE charges ADD COLUMN paid_at TEXT DEFAULT ''")
    except Exception:
        pass
    try:
        c.execute("ALTER TABLE charges ADD COLUMN pay_info TEXT DEFAULT ''")
    except Exception:
        pass
    c.execute("""CREATE TABLE IF NOT EXISTS payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        charge_id INTEGER, unit_id INTEGER, chat_id TEXT, method TEXT,
        file_id TEXT, amount INTEGER, pay_date TEXT, pay_time TEXT,
        status TEXT DEFAULT 'pending', created_at TEXT)""")
    c.execute("CREATE TABLE IF NOT EXISTS users (chat_id TEXT PRIMARY KEY, unit_id INTEGER, name TEXT, role TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS memory (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT, content TEXT, created_at TEXT)")
    conn.commit()
    conn.close()


def get_set(k, d=""):
    conn = db()
    r = conn.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
    conn.close()
    return r["value"] if r else d


def set_set(k, v):
    conn = db()
    conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))
    conn.commit()
    conn.close()


def is_admin(update):
    uid = str(update.effective_user.id)
    if ADMIN_ID:
        return uid == str(ADMIN_ID)
    saved = get_set("admin_id", "")
    if saved:
        return uid == saved
    set_set("admin_id", uid)
    return True


def money(n):
    try:
        return f"{int(round(n)):,}"
    except Exception:
        return str(n)


def admin_chat_id():
    return str(ADMIN_ID) if ADMIN_ID else get_set("admin_id", "")


def user_unit(chat_id):
    conn = db()
    r = conn.execute("SELECT * FROM users WHERE chat_id=?", (str(chat_id),)).fetchone()
    conn.close()
    if r and r["unit_id"]:
        return unit_by_id(r["unit_id"])
    return None


def lim_get(k):
    try:
        return int(get_set(k, "0"))
    except Exception:
        return 0


def lim_inc(k):
    v = lim_get(k) + 1
    set_set(k, v)
    return v


def num(text):
    t = str(text).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    t = re.sub(r"[^\d]", "", t)
    return int(t) if t else 0


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def gregorian_to_jalali(gy, gm, gd):
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = 355666 + (365 * gy) + ((gy2 + 3) // 4) - ((gy2 + 99) // 100) + ((gy2 + 399) // 400) + gd + g_d_m[gm - 1]
    jy = -1595 + (33 * (days // 12053))
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def jalali_today():
    t = datetime.date.today()
    return gregorian_to_jalali(t.year, t.month, t.day)


def current_month():
    jy, jm, _ = jalali_today()
    return f"{jy:04d}-{jm:02d}"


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


def unit_by_id(uid):
    conn = db()
    r = conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
    conn.close()
    return r


def month_expenses(month):
    conn = db()
    rows = conn.execute("SELECT * FROM expenses WHERE month=? ORDER BY id", (month,)).fetchall()
    conn.close()
    return rows


def add_expense(month, kind, title, amount, note="", payer="all"):
    conn = db()
    conn.execute("INSERT INTO expenses(month,kind,title,amount,note,payer,created_at) VALUES(?,?,?,?,?,?,?)",
                 (month, kind, title, amount, note, payer, now()))
    conn.commit()
    conn.close()


# (key, title, kind, payer_default, default_method)
EXPENSE_CATS = [
    ("municipality", "شارژ شهرداری شهرک", "fixed", "all", "units"),
    ("guard", "حقوق نگهبانی", "fixed", "all", "units"),
    ("manager", "حقوق مدیریت", "fixed", "all", "units"),
    ("elevator", "سرویس ماهانه آسانسور و موتورخانه", "fixed", "all", "units"),
    ("fund", "پس‌انداز ماهانه صندوق ساختمان", "fixed", "all", "units"),
    ("water", "هزینه آب مشاعات", "variable", "all", "residents"),
    ("gas", "هزینه گاز مشاعات", "variable", "all", "gas"),
    ("elec", "هزینه برق مشاعات", "variable", "all", "units"),
    ("parking", "هزینه پارکینگ", "variable", "all", "parking"),
    ("current", "هزینه‌های جاری ساختمان", "variable", "ask", "units"),
    ("other", "سایر هزینه‌ها", "variable", "ask", "units"),
]

METHODS = [
    ("units", "تقسیم مساوی بین همه واحدها"),
    ("residents", "به نسبت تعداد نفرات ساکن"),
    ("area", "به نسبت متراژ واحد"),
    ("parking", "تقسیم بین واحدهای دارای پارکینگ"),
    ("gas", "فرمول گاز (متراژ + نفرات)"),
]

PAYER_LABELS = {"all": "همه ساکنین (مالک و مستاجر)", "owner": "مالک", "tenant": "مستاجر"}


def cat_by_key(key):
    return next((c for c in EXPENSE_CATS if c[0] == key), None)


def cat_key_for_title(title):
    for c in EXPENSE_CATS:
        if c[1] == title:
            return c[0]
    return "other"


def method_for(key):
    cat = cat_by_key(key)
    default = cat[4] if cat else "units"
    return get_set(f"formula:{key}", default)


def has_parking(u):
    v = str(u["parking"] or "").strip().lower()
    return bool(v) and v not in ("ندارد", "ندارد.", "خیر", "no", "0", "-")


def gas_params():
    def gi(k, d):
        try:
            return float(get_set(k, str(d)))
        except Exception:
            return float(d)
    return {"area_part": gi("gas_part_area", 1), "res_part": gi("gas_part_res", 2),
            "parts": gi("gas_parts", 3) or 3, "divisor": gi("gas_divisor", 4482) or 4482}


def unit_share(amount, method, u, us, total_area, total_res, parking_count):
    n = len(us)
    if method == "units":
        return amount / n if n else 0
    if method == "residents":
        return amount / total_res * (u["residents"] or 0) if total_res else 0
    if method == "area":
        return amount / total_area * (u["area"] or 0) if total_area else 0
    if method == "parking":
        return amount / parking_count if (parking_count and has_parking(u)) else 0
    if method == "gas":
        g = gas_params()
        area = u["area"] or 0
        res = u["residents"] or 0
        a = amount * g["area_part"] / g["parts"] / g["divisor"] * area
        b = amount * g["res_part"] / g["parts"] / total_res * res if total_res else 0
        return a + b
    return amount / n if n else 0


def calc_month(month):
    us = units()
    exps = month_expenses(month)
    total_area = sum((u["area"] or 0) for u in us)
    total_res = sum((u["residents"] or 0) for u in us)
    parking_count = sum(1 for u in us if has_parking(u))
    n = len(us)
    fixed = sum(e["amount"] for e in exps if e["kind"] == "fixed")
    variable = sum(e["amount"] for e in exps if e["kind"] == "variable")
    out = []
    for u in us:
        owner = 0.0
        tenant = 0.0
        for e in exps:
            key = cat_key_for_title(e["title"])
            m = method_for(key)
            share = unit_share(e["amount"], m, u, us, total_area, total_res, parking_count)
            payer = e["payer"] if "payer" in e.keys() and e["payer"] else "all"
            if payer == "owner":
                owner += share
            elif payer == "tenant":
                tenant += share
            else:
                tenant += share
        if not (u["tenant_name"] or "").strip():
            owner += tenant
            tenant = 0.0
        conn = db()
        row = conn.execute("SELECT COALESCE(SUM(amount),0) s FROM charges WHERE unit_id=? AND month<? AND paid=0",
                           (u["id"], month)).fetchone()
        conn.close()
        debt = row["s"] if row else 0
        out.append({"unit": u, "owner": owner, "tenant": tenant,
                    "fixed": owner + tenant, "variable": 0,
                    "debt": debt, "total": owner + tenant + debt})
    return out, fixed, variable


def save_charges(month, results):
    conn = db()
    for r in results:
        ex = conn.execute("SELECT id FROM charges WHERE month=? AND unit_id=?", (month, r["unit"]["id"])).fetchone()
        if ex:
            conn.execute("UPDATE charges SET amount=?, owner_amount=?, tenant_amount=? WHERE id=?",
                         (int(round(r["total"])), int(round(r["owner"])), int(round(r["tenant"])), ex["id"]))
        else:
            conn.execute("INSERT INTO charges(month,unit_id,amount,paid,note,owner_amount,tenant_amount,created_at) "
                         "VALUES(?,?,?,0,'',?,?,?)",
                         (month, r["unit"]["id"], int(round(r["total"])),
                          int(round(r["owner"])), int(round(r["tenant"])), now()))
    conn.commit()
    conn.close()


# ---------------- keyboards ----------------
def kb(rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


def main_menu():
    return kb([
        [("🏢 اطلاعات ساختمان", "m:info")],
        [("🏠 واحدها", "m:units")],
        [("💸 هزینه‌ها", "m:exp")],
        [("🧮 محاسبه شارژ", "m:calc")],
        [("📄 PDF شارژ", "m:pdf")],
        [("📋 PDF گزارش واحد", "m:updf")],
        [("✅ ثبت پرداخت", "m:pay")],
        [("⚙️ فرمول‌های محاسبه", "f:menu")],
        [("❓ راهنما", "m:help")],
    ])


def back_menu():
    return kb([[("🔙 منوی اصلی", "m:menu")]])


def resident_menu():
    return kb([
        [("💰 شارژ من", "r:charge")],
        [("✅ پرداخت کردم", "r:pay")],
        [("📄 گزارش واحد (PDF)", "r:pdf")],
    ])


INFO_FIELDS = [
    ("building_name", "نام ساختمان"),
    ("address", "آدرس"),
    ("card_number", "شماره کارت"),
    ("sheba", "شماره شبا"),
    ("bank_name", "نام بانک"),
    ("manager_name", "نام مدیر"),
    ("manager_phone", "تلفن مدیر"),
    ("fixed_fee", "شارژ ثابت ماهانه (اختیاری)"),
]


def info_menu_text():
    lines = ["🏢 اطلاعات ساختمان:"]
    for k, label in INFO_FIELDS:
        lines.append(f"• {label}: {get_set(k, '—')}")
    lines.append("\nبرای تغییر، دکمه‌اش را بزنید:")
    return "\n".join(lines)


def info_menu_kb():
    rows = []
    for i, (k, label) in enumerate(INFO_FIELDS):
        rows.append([(f"✏️ {label}", f"set:{k}")])
    rows.append([("🔙 منوی اصلی", "m:menu")])
    return kb(rows)


UNIT_FIELDS = [
    ("unit_no", "شماره واحد", False),
    ("floor", "طبقه", True),
    ("area", "متراژ (متر مربع)", True),
    ("residents", "تعداد نفرات ساکن در واحد", True),
    ("parking", "پارکینگ (دارد/ندارد/شماره)", True),
    ("owner_name", "نام کامل مالک", True),
    ("owner_phone", "تلفن مالک", True),
    ("tenant_name", "نام کامل مستأجر", True),
    ("tenant_phone", "تلفن مستأجر", True),
    ("rent_start", "تاریخ شروع سکونت", True),
    ("rent_end", "تاریخ پایان قرارداد / تخلیه", True),
    ("postal_code", "کد پستی", True),
    ("note", "توضیحات", True),
]

MONTH_NAMES = {1: "فروردین", 2: "اردیبهشت", 3: "خرداد", 4: "تیر", 5: "مرداد", 6: "شهریور",
               7: "مهر", 8: "آبان", 9: "آذر", 10: "دی", 11: "بهمن", 12: "اسفند"}


def month_label(m):
    try:
        y, mo = m.split("-")
        return f"{MONTH_NAMES.get(int(mo), mo)} {y}"
    except Exception:
        return m


# ---------------- commands ----------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("wiz", None)
    name = get_set("building_name", "")
    txt = "سلام 👋 به ربات مدیریت ساختمان خوش آمدید."
    if name:
        txt += f"\nساختمان: {name}"
    if is_admin(update):
        txt += "\n\nبرای شروع دکمهٔ «پنل مدیریت» را بزنید یا /panel را بفرستید."
        await update.message.reply_text(txt, reply_markup=kb([[("🎛 پنل مدیریت", "m:menu")]]))
    else:
        txt += "\n\nبرای دیدن شارژ خود، /link را بفرستید."
        await update.message.reply_text(txt)


async def cmd_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("این بخش فقط برای مدیر ساختمان است.")
        return
    context.user_data.pop("wiz", None)
    await update.message.reply_text("🎛 پنل مدیریت — یک گزینه را انتخاب کنید:", reply_markup=main_menu())


async def cmd_units(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("فقط مدیر.")
        return
    await show_units(update.effective_chat.id, context)


async def show_units(chat_id, context):
    rows = units()
    if not rows:
        await context.bot.send_message(chat_id, "هیچ واحدی ثبت نشده است.",
                                       reply_markup=kb([[("➕ افزودن واحد", "u:add")], [("🔙 منوی اصلی", "m:menu")]]))
        return
    lines = [f"🏠 لیست واحدها ({len(rows)} واحد):", ""]
    for r in rows:
        lines.append(f"واحد {r['unit_no']} | طبقه {r['floor'] or '—'} | {r['area'] or '—'} متر | نفرات: {r['residents'] or '—'} | پارکینگ: {r['parking'] or '—'}")
        lines.append(f"   مالک: {r['owner_name'] or '—'} | مستأجر: {r['tenant_name'] or '—'}")
    btns = []
    for r in rows:
        btns.append([(f"✏️ واحد {r['unit_no']}", f"u:view:{r['id']}")])
    btns.append([("➕ افزودن واحد", "u:add")])
    btns.append([("🔙 منوی اصلی", "m:menu")])
    await context.bot.send_message(chat_id, "\n".join(lines), reply_markup=kb(btns))


async def cmd_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = units()
    if not rows:
        await update.message.reply_text("هنوز واحدی ثبت نشده است.")
        return
    btns = [[(f"واحد {r['unit_no']}", f"link:{r['id']}")] for r in rows]
    await update.message.reply_text("واحد خود را انتخاب کنید:", reply_markup=kb(btns))


async def cmd_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = " ".join(context.args) if context.args else ""
    if not q:
        await update.message.reply_text("سؤال‌تان را بعد از /ask بنویسید. مثال: /ask هزینه‌های این ماه چیه؟")
        return
    await answer_question(update, q)


# ---------------- callbacks ----------------
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    chat_id = update.effective_chat.id

    if data.startswith("link:"):
        uid = int(data.split(":")[1])
        u = unit_by_id(uid)
        if not u:
            await q.message.reply_text("واحد پیدا نشد.")
            return
        conn = db()
        conn.execute("INSERT INTO users(chat_id,unit_id,name,role) VALUES(?,?,?,?) "
                     "ON CONFLICT(chat_id) DO UPDATE SET unit_id=excluded.unit_id",
                     (str(chat_id), uid, update.effective_user.first_name or "", "resident"))
        conn.commit()
        conn.close()
        await q.message.reply_text(f"شما به واحد {u['unit_no']} متصل شدید ✅\nحالا می‌توانید بپرسید: شارژ من چقدره؟",
                                   reply_markup=resident_menu())
        return

    if data.startswith("r:"):
        await handle_resident_cb(update, context, data)
        return

    if not is_admin(update):
        await q.message.reply_text("فقط مدیر.")
        return

    if data == "m:menu":
        context.user_data.pop("wiz", None)
        await q.message.reply_text("🎛 پنل مدیریت:", reply_markup=main_menu())
        return

    if data == "m:info":
        await q.message.reply_text(info_menu_text(), reply_markup=info_menu_kb())
        return

    if data == "m:units":
        await show_units(chat_id, context)
        return

    if data == "m:exp":
        await show_expenses_menu(chat_id, context)
        return

    if data == "m:calc":
        await q.message.reply_text("محاسبه شارژ برای کدام ماه؟",
                                   reply_markup=month_kb("calc", current_month()))
        return

    if data == "m:pdf":
        await q.message.reply_text("PDF شارژ برای کدام ماه؟",
                                   reply_markup=month_kb("pdf", current_month()))
        return

    if data == "m:updf":
        us = units()
        rows = [[(f"واحد {u['unit_no']}", f"updf:{u['id']}")] for u in us]
        rows.append([("🔙 منوی اصلی", "m:menu")])
        await q.message.reply_text("گزارش PDF کدام واحد؟", reply_markup=kb(rows))
        return

    if data.startswith("updf:"):
        uid = int(data.split(":")[2])
        await send_unit_pdf(chat_id, context, uid, current_month())
        return

    if data == "m:pay":
        await show_pay_menu(chat_id, context)
        return

    if data == "m:help":
        await q.message.reply_text(
            "❓ راهنما:\n"
            "۱) «اطلاعات ساختمان» را پر کنید (نام، کارت، شبا...).\n"
            "۲) در «واحدها» هر واحد را اضافه کنید (شماره، متراژ، مالک/مستأجر، کد پستی).\n"
            "۳) در «هزینه‌ها» هزینه‌های ثابت و متغیر ماه را ثبت کنید.\n"
            "۴) «محاسبه شارژ» را بزنید تا شارژ هر واحد + بدهی قبلی حساب شود.\n"
            "۵) «PDF شارژ» را بزنید تا فایل قابل چاپ بگیری.\n"
            "۶) ساکنین با /link به واحدشان وصل می‌شوند و می‌توانند شارژ و کارت را بپرسند.",
            reply_markup=back_menu())
        return

    if data.startswith("set:"):
        field = data.split(":", 1)[1]
        label = dict(INFO_FIELDS).get(field, field)
        context.user_data["wiz"] = {"action": "setfield", "field": field, "label": label}
        await q.message.reply_text(f"مقدار جدید «{label}» را بفرستید:\n(فعلی: {get_set(field, '—')})",
                                   reply_markup=kb([[("🔙 انصراف", "m:info")]]))
        return

    if data == "u:add":
        context.user_data["wiz"] = {"action": "addunit", "step": 0, "data": {}}
        await ask_unit_step(chat_id, context)
        return

    if data.startswith("u:view:"):
        uid = int(data.split(":")[2])
        await show_unit_detail(chat_id, context, uid)
        return

    if data.startswith("u:edit:"):
        uid = int(data.split(":")[2])
        rows = [[(label, f"u:field:{uid}:{f}")] for f, label, _ in UNIT_FIELDS]
        rows.append([("🗑 حذف این واحد", f"u:del:{uid}")])
        rows.append([("🔙 بازگشت", "m:units")])
        await q.message.reply_text("کدام مورد را ویرایش کنیم؟", reply_markup=kb(rows))
        return

    if data.startswith("u:field:"):
        _, _, uid, field = data.split(":")
        uid = int(uid)
        label = {f: l for f, l, _ in UNIT_FIELDS}.get(field, field)
        context.user_data["wiz"] = {"action": "editfield", "uid": uid, "field": field, "label": label}
        await q.message.reply_text(f"مقدار جدید «{label}» را بفرستید:", reply_markup=kb([[("🔙 انصراف", f"u:view:{uid}")]]))
        return

    if data.startswith("u:del:"):
        uid = int(data.split(":")[2])
        context.user_data["wiz"] = {"action": "delunit", "uid": uid}
        await q.message.reply_text("مطمئنی می‌خواهی این واحد حذف شود؟",
                                   reply_markup=kb([[("✅ بله، حذف کن", f"u:delok:{uid}")], [("🔙 نه", f"u:view:{uid}")]]))
        return

    if data.startswith("u:delok:"):
        uid = int(data.split(":")[2])
        conn = db()
        conn.execute("DELETE FROM units WHERE id=?", (uid,))
        conn.execute("DELETE FROM charges WHERE unit_id=?", (uid,))
        conn.execute("DELETE FROM users WHERE unit_id=?", (uid,))
        conn.commit()
        conn.close()
        context.user_data.pop("wiz", None)
        await q.message.reply_text("واحد حذف شد ✅", reply_markup=back_menu())
        return

    if data.startswith("wiz:skip"):
        w = context.user_data.get("wiz")
        if w and w.get("action") == "expense" and w.get("step") == "note":
            await finish_expense(chat_id, context, "")
            return
        if w and w.get("action") == "addunit":
            f, label, optional = UNIT_FIELDS[w["step"]]
            w["data"][f] = ""
            w["step"] += 1
            if w["step"] >= len(UNIT_FIELDS):
                await finish_add_unit(chat_id, context)
            else:
                await ask_unit_step(chat_id, context)
        return

    if data.startswith("exp:add:"):
        month = data.split(":")[2]
        rows = [[(label, f"exp:cat:{month}:{key}")] for key, label, _, _, _ in EXPENSE_CATS]
        rows.append([("🔙 انصراف", "m:exp")])
        await q.message.reply_text(f"💸 هزینه ماه {month_label(month)} — کدام مورد را ثبت کنیم؟",
                                   reply_markup=kb(rows))
        return

    if data.startswith("exp:cat:"):
        _, _, month, key = data.split(":")
        cat = cat_by_key(key)
        if not cat:
            await q.message.reply_text("دسته پیدا نشد.")
            return
        context.user_data["wiz"] = {"action": "expense", "month": month, "cat": key,
                                    "kind": cat[2], "title": cat[1], "payer": cat[3], "step": "amount"}
        await q.message.reply_text(f"مبلغ «{cat[1]}» را به ریال بفرستید (فقط عدد، مثال: 1500000):",
                                   reply_markup=kb([[("🔙 انصراف", "m:exp")]]))
        return

    if data.startswith("exp:payer:"):
        payer = data.split(":")[2]
        w = context.user_data.get("wiz")
        if not w or w.get("action") != "expense":
            await q.message.reply_text("دوباره از منوی هزینه‌ها شروع کنید.")
            return
        w["payer"] = payer
        w["step"] = "note"
        await q.message.reply_text(
            "توضیحات این هزینه را بنویسید (این هزینه برای چیست؟ تا اگر ساکنین پرسیدند ربات بتواند جواب دهد).\n"
            "اگر توضیحی ندارید دکمه «رد کردن» را بزنید:",
            reply_markup=kb([[("⏭ رد کردن", "wiz:skip")], [("🔙 انصراف", "m:exp")]]))
        return

    if data == "f:menu":
        lines = ["⚙️ نحوه محاسبه هر هزینه (قابل تغییر):", ""]
        rows = []
        for key, title, _, _, _ in EXPENSE_CATS:
            m = method_for(key)
            mlabel = dict(METHODS).get(m, m)
            lines.append(f"• {title}: {mlabel}")
            rows.append([(f"✏️ {title}", f"f:cat:{key}")])
        g = gas_params()
        lines.append(f"\nضرایب فرمول گاز: سهم متراژ {g['area_part']:g}/{g['parts']:g}، "
                     f"سهم نفرات {g['res_part']:g}/{g['parts']:g}، مقسوم‌علیه متراژ {g['divisor']:g}")
        rows.append([("🔧 ضرایب فرمول گاز", "f:gas")])
        rows.append([("🔙 منوی اصلی", "m:menu")])
        await q.message.reply_text("\n".join(lines), reply_markup=kb(rows))
        return

    if data.startswith("f:cat:"):
        key = data.split(":")[2]
        cat = cat_by_key(key)
        if not cat:
            return
        cur = method_for(key)
        rows = [[(("✅ " if m == cur else "") + label, f"f:set:{key}:{m}")] for m, label in METHODS]
        rows.append([("🔙 بازگشت", "f:menu")])
        await q.message.reply_text(f"نحوه محاسبه «{cat[1]}» را انتخاب کنید:", reply_markup=kb(rows))
        return

    if data.startswith("f:set:"):
        _, _, key, m = data.split(":")
        set_set(f"formula:{key}", m)
        cat = cat_by_key(key)
        await q.message.reply_text(f"✅ نحوه محاسبه «{cat[1] if cat else key}» ذخیره شد.",
                                   reply_markup=kb([[("🔙 فرمول‌ها", "f:menu")], [("🔙 منوی اصلی", "m:menu")]]))
        return

    if data == "f:gas":
        g = gas_params()
        await q.message.reply_text(
            f"🔧 ضرایب فرمول گاز:\n"
            f"فرمول: (مبلغ × {g['area_part']:g}/{g['parts']:g} ÷ {g['divisor']:g} × متراژ) + "
            f"(مبلغ × {g['res_part']:g}/{g['parts']:g} ÷ تعداد کل نفرات × نفرات واحد)\n\n"
            "کدام مقدار را تغییر دهیم؟",
            reply_markup=kb([
                [("سهم متراژ (صورت کسر)", "f:gasset:gas_part_area")],
                [("سهم نفرات (صورت کسر)", "f:gasset:gas_part_res")],
                [("مخرج کسر (۳)", "f:gasset:gas_parts")],
                [("مقسوم‌علیه متراژ (۴۴۸۲)", "f:gasset:gas_divisor")],
                [("🔙 بازگشت", "f:menu")],
            ]))
        return

    if data.startswith("f:gasset:"):
        field = data.split(":")[2]
        labels = {"gas_part_area": "سهم متراژ (صورت کسر)", "gas_part_res": "سهم نفرات (صورت کسر)",
                  "gas_parts": "مخرج کسر", "gas_divisor": "مقسوم‌علیه متراژ"}
        context.user_data["wiz"] = {"action": "gasset", "field": field, "label": labels.get(field, field)}
        await q.message.reply_text(f"مقدار جدید «{labels.get(field, field)}» را بفرستید (فقط عدد):",
                                   reply_markup=kb([[("🔙 انصراف", "f:gas")]]))
        return

    if data.startswith("pa:ok:") or data.startswith("pa:no:"):
        ok = data.startswith("pa:ok:")
        pid = int(data.split(":")[2])
        conn = db()
        pay = conn.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
        if not pay or pay["status"] != "pending":
            conn.close()
            await q.message.reply_text("این درخواست قبلاً بررسی شده است.")
            return
        if ok:
            info = ""
            if pay["method"] == "photo":
                info = f"فیش ارسال شده در {pay['created_at']}"
            else:
                info = f"مبلغ {money(pay['amount'])} ریال — تاریخ {pay['pay_date']} ساعت {pay['pay_time']}"
            conn.execute("UPDATE payments SET status='approved' WHERE id=?", (pid,))
            conn.execute("UPDATE charges SET paid=1, paid_at=?, pay_info=? WHERE id=?",
                         (now(), info, pay["charge_id"]))
        else:
            conn.execute("UPDATE payments SET status='rejected' WHERE id=?", (pid,))
        conn.commit()
        conn.close()
        await q.message.reply_text("✅ پرداخت تایید و ثبت نهایی شد." if ok else "❌ پرداخت رد شد.")
        try:
            if ok:
                await context.bot.send_message(int(pay["chat_id"]),
                    "✅ پرداخت شما توسط مدیر تایید و ثبت نهایی شد. با تشکر 🌹")
            else:
                await context.bot.send_message(int(pay["chat_id"]),
                    "❌ پرداخت اعلامی شما توسط مدیر تایید نشد. لطفاً با مدیر ساختمان تماس بگیرید.")
        except Exception:
            pass
        return

    if data.startswith("exp:del:"):
        eid = int(data.split(":")[2])
        conn = db()
        conn.execute("DELETE FROM expenses WHERE id=?", (eid,))
        conn.commit()
        conn.close()
        await q.message.reply_text("هزینه حذف شد ✅")
        await show_expenses_menu(chat_id, context)
        return

    if data.startswith("exp:month:"):
        month = data.split(":")[2]
        await show_month_expenses(chat_id, context, month)
        return

    if data.startswith("calc:"):
        month = data.split(":", 1)[1]
        await do_calc(chat_id, context, month)
        return

    if data.startswith("pdf:"):
        month = data.split(":", 1)[1]
        await do_pdf(chat_id, context, month)
        return

    if data.startswith("pay:unit:"):
        uid = int(data.split(":")[2])
        await show_unit_charges(chat_id, context, uid)
        return

    if data.startswith("pay:mark:"):
        cid = int(data.split(":")[2])
        conn = db()
        conn.execute("UPDATE charges SET paid=1 WHERE id=?", (cid,))
        conn.commit()
        conn.close()
        await q.message.reply_text("پرداخت ثبت شد ✅", reply_markup=back_menu())
        return


def month_kb(prefix, cur):
    return kb([
        [(f"همین ماه ({month_label(cur)})", f"{prefix}:{cur}")],
        [("🔙 منوی اصلی", "m:menu")],
    ])


async def ask_unit_step(chat_id, context):
    w = context.user_data["wiz"]
    f, label, optional = UNIT_FIELDS[w["step"]]
    hint = ""
    if f == "area":
        hint = " (فقط عدد، مثال: 85)"
    elif f == "residents":
        hint = " (فقط عدد، مثال: 3)"
    elif f in ("rent_start", "rent_end"):
        hint = " (تاریخ شمسی، مثال: 1405/10/01)"
    elif f == "postal_code":
        hint = " (۱۰ رقم)"
    rows = []
    if optional:
        rows.append([("⏭ رد کردن", "wiz:skip")])
    rows.append([("🔙 انصراف", "m:units")])
    await context.bot.send_message(chat_id, f"({w['step'] + 1}/{len(UNIT_FIELDS)}) {label}{hint}:", reply_markup=kb(rows))


async def finish_add_unit(chat_id, context):
    d = context.user_data["wiz"]["data"]
    conn = db()
    conn.execute("""INSERT INTO units(unit_no,floor,area,residents,parking,owner_name,owner_phone,tenant_name,
                    tenant_phone,rent_start,rent_end,postal_code,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (d.get("unit_no", ""), d.get("floor", ""), d.get("area", 0) or 0, d.get("residents", 0) or 0,
                  d.get("parking", ""), d.get("owner_name", ""), d.get("owner_phone", ""),
                  d.get("tenant_name", ""), d.get("tenant_phone", ""), d.get("rent_start", ""),
                  d.get("rent_end", ""), d.get("postal_code", ""), d.get("note", "")))
    conn.commit()
    conn.close()
    context.user_data.pop("wiz", None)
    await context.bot.send_message(chat_id, f"واحد {d.get('unit_no')} ثبت شد ✅",
                                   reply_markup=kb([[("➕ افزودن واحد دیگر", "u:add")],
                                                    [("🏠 لیست واحدها", "m:units")],
                                                    [("🔙 منوی اصلی", "m:menu")]]))


async def show_unit_detail(chat_id, context, uid):
    u = unit_by_id(uid)
    if not u:
        await context.bot.send_message(chat_id, "واحد پیدا نشد.")
        return
    lines = [f"🏠 واحد {u['unit_no']}"]
    for f, label, _ in UNIT_FIELDS:
        if f == "unit_no":
            continue
        v = u[f]
        if f == "area":
            v = f"{v} متر" if v else "—"
        elif f == "residents":
            v = f"{v} نفر" if v else "—"
        lines.append(f"• {label}: {v if v not in (None, '') else '—'}")
    await context.bot.send_message(chat_id, "\n".join(lines),
                                   reply_markup=kb([[("✏️ ویرایش", f"u:edit:{uid}")],
                                                    [("🔙 لیست واحدها", "m:units")]]))


async def finish_expense(chat_id, context, note):
    w = context.user_data["wiz"]
    month = w["month"]
    payer = w.get("payer", "all")
    add_expense(month, w["kind"], w["title"], w["amount"], note, payer)
    context.user_data.pop("wiz", None)
    kind = "ثابت" if w["kind"] == "fixed" else "متغیر"
    txt = f"✅ هزینه ثبت شد:\n[{kind}] {w['title']} — {money(w['amount'])} ریال\nمربوط به: {PAYER_LABELS.get(payer, payer)}"
    if note:
        txt += f"\nتوضیح: {note}"
    await context.bot.send_message(
        chat_id, txt,
        reply_markup=kb([[("➕ ثبت هزینه دیگر", f"exp:add:{month}")],
                         [("📋 لیست هزینه‌های ماه", f"exp:month:{month}")],
                         [("🔙 منوی اصلی", "m:menu")]]))


async def show_expenses_menu(chat_id, context):
    month = current_month()
    await context.bot.send_message(
        chat_id, f"💸 هزینه‌های ماه {month_label(month)}:",
        reply_markup=kb([[("➕ ثبت هزینه جدید", f"exp:add:{month}")],
                         [("📋 لیست هزینه‌های این ماه", f"exp:month:{month}")],
                         [("🔙 منوی اصلی", "m:menu")]]))


async def show_month_expenses(chat_id, context, month):
    exps = month_expenses(month)
    if not exps:
        await context.bot.send_message(chat_id, "هزینه‌ای برای این ماه ثبت نشده.",
                                       reply_markup=kb([[("➕ ثبت هزینه", f"exp:add:{month}")], [("🔙 منوی اصلی", "m:menu")]]))
        return
    lines = [f"📋 هزینه‌های {month_label(month)}:", ""]
    fixed = variable = 0
    rows = []
    for e in exps:
        kind = "ثابت" if e["kind"] == "fixed" else "متغیر"
        if e["kind"] == "fixed":
            fixed += e["amount"]
        else:
            variable += e["amount"]
        payer = e["payer"] if "payer" in e.keys() and e["payer"] else "all"
        lines.append(f"• [{kind}] {e['title']}: {money(e['amount'])} ریال — {PAYER_LABELS.get(payer, payer)}")
        if e["note"]:
            lines.append(f"   توضیح: {e['note']}")
        rows.append([(f"🗑 حذف {e['title']}", f"exp:del:{e['id']}")])
    lines.append("")
    lines.append(f"جمع ثابت: {money(fixed)} ریال")
    lines.append(f"جمع متغیر: {money(variable)} ریال")
    rows.append([("➕ ثبت هزینه", f"exp:add:{month}")])
    rows.append([("🔙 منوی اصلی", "m:menu")])
    await context.bot.send_message(chat_id, "\n".join(lines), reply_markup=kb(rows))


async def show_pay_menu(chat_id, context):
    us = units()
    if not us:
        await context.bot.send_message(chat_id, "واحدی ثبت نشده.", reply_markup=back_menu())
        return
    rows = [[(f"واحد {u['unit_no']}", f"pay:unit:{u['id']}")] for u in us]
    rows.append([("🔙 منوی اصلی", "m:menu")])
    await context.bot.send_message(chat_id, "پرداخت کدام واحد را ثبت کنیم؟", reply_markup=kb(rows))


async def show_unit_charges(chat_id, context, uid):
    u = unit_by_id(uid)
    conn = db()
    rows = conn.execute("SELECT * FROM charges WHERE unit_id=? AND paid=0 ORDER BY month", (uid,)).fetchall()
    conn.close()
    if not rows:
        await context.bot.send_message(chat_id, f"واحد {u['unit_no']}: بدهی پرداخت‌نشده‌ای ندارد ✅", reply_markup=back_menu())
        return
    txt = [f"واحد {u['unit_no']} — بدهی‌های پرداخت‌نشده:"]
    btns = []
    for r in rows:
        txt.append(f"• {month_label(r['month'])}: {money(r['amount'])} ریال")
        btns.append([(f"✅ پرداخت شد — {month_label(r['month'])}", f"pay:mark:{r['id']}")])
    btns.append([("🔙 منوی اصلی", "m:menu")])
    await context.bot.send_message(chat_id, "\n".join(txt), reply_markup=kb(btns))


async def do_calc(chat_id, context, month):
    results, fixed, variable = calc_month(month)
    if not results:
        await context.bot.send_message(chat_id, "واحدی ثبت نشده است.", reply_markup=back_menu())
        return
    save_charges(month, results)
    lines = [f"🧮 شارژ {month_label(month)}", "",
             f"جمع هزینه ثابت: {money(fixed)} ریال",
             f"جمع هزینه متغیر: {money(variable)} ریال", ""]
    for r in results:
        lines.append(f"واحد {r['unit']['unit_no']}: {money(r['total'])} ریال")
        lines.append(f"   شارژ مالک {money(r['owner'])} + شارژ مستاجر {money(r['tenant'])} + بدهی قبلی {money(r['debt'])}")
    await context.bot.send_message(chat_id, "\n".join(lines),
                                   reply_markup=kb([[("📄 دریافت PDF", f"pdf:{month}")], [("🔙 منوی اصلی", "m:menu")]]))


async def do_pdf(chat_id, context, month):
    results, fixed, variable = calc_month(month)
    if not results:
        await context.bot.send_message(chat_id, "واحدی ثبت نشده است.", reply_markup=back_menu())
        return
    pdf_bytes = build_pdf(month, results, fixed, variable)
    await context.bot.send_document(chat_id, document=io.BytesIO(pdf_bytes), filename=f"charge-{month}.pdf")


# ---------------- PDF ----------------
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
    W, H = A4
    font = "Helvetica"
    here = os.path.dirname(os.path.abspath(__file__))
    for path in [os.path.join(here, "Vazirmatn-Regular.ttf"),
                 os.path.join(here, "Vazirmatn.ttf"),
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]:
        if os.path.exists(path):
            try:
                pdfmetrics.registerFont(TTFont("Vazir", path))
                font = "Vazir"
                break
            except Exception:
                pass

    bname = get_set("building_name", "")
    c.setFont(font, 15)
    c.drawCentredString(W / 2, H - 50, fa(bname or "گزارش شارژ ساختمان"))
    c.setFont(font, 11)
    c.drawCentredString(W / 2, H - 72, fa(f"صورت شارژ ماه {month_label(month)}"))
    c.drawString(40, H - 100, fa(f"جمع هزینه ثابت: {money(fixed)} ریال"))
    c.drawString(40, H - 116, fa(f"جمع هزینه متغیر: {money(variable)} ریال"))

    # expense detail table
    exps = month_expenses(month)
    y = H - 145
    c.setFont(font, 9)
    c.drawString(40, y, fa("شرح هزینه‌ها:"))
    y -= 15
    for e in exps:
        if y < 130:
            c.showPage()
            c.setFont(font, 9)
            y = H - 60
        payer = e["payer"] if "payer" in e.keys() and e["payer"] else "all"
        line = f"{e['title']} — {money(e['amount'])} ریال — {PAYER_LABELS.get(payer, payer)}"
        if e["note"]:
            line += f" ({e['note']})"
        c.drawString(50, y, fa(line))
        y -= 13

    y -= 8
    c.setFont(font, 10)
    xs = [40, 105, 170, 215, 265, 320, 380, 440, 500]
    heads = ["واحد", "نام", "متراژ", "نفرات", "مالک", "مستاجر", "بدهی", "جمع", "پرداخت"]
    if y < 150:
        c.showPage()
        c.setFont(font, 10)
        y = H - 60
    for x, h in zip(xs, heads):
        c.drawString(x, y, fa(h))
    c.line(35, y - 5, W - 35, y - 5)
    y -= 20
    for r in results:
        if y < 110:
            c.showPage()
            c.setFont(font, 10)
            y = H - 60
        u = r["unit"]
        name = u["tenant_name"] or u["owner_name"] or ""
        vals = [str(u["unit_no"]), name, str(int(u["area"] or 0)), str(int(u["residents"] or 0)),
                money(r["owner"]), money(r["tenant"]), money(r["debt"]), money(r["total"]), "☐"]
        for x, v in zip(xs, vals):
            c.drawString(x, y, fa(v))
        y -= 16

    y -= 10
    c.line(35, y, W - 35, y)
    y -= 18
    c.setFont(font, 10)
    c.drawString(40, y, fa(f"شماره کارت: {get_set('card_number', '—')}"))
    y -= 15
    c.drawString(40, y, fa(f"شبا: {get_set('sheba', '—')}"))
    y -= 15
    c.drawString(40, y, fa(f"به نام: {get_set('manager_name', get_set('building_name', '—'))}"))
    c.showPage()
    c.save()
    return buf.getvalue()


# ---------------- messages ----------------
async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if not text:
        return
    chat_id = update.effective_chat.id
    w = context.user_data.get("wiz")

    if w and w["action"] == "setfield":
        val = text
        if w["field"] == "fixed_fee":
            val = str(num(text))
        set_set(w["field"], val)
        context.user_data.pop("wiz", None)
        await update.message.reply_text(f"✅ «{w['label']}» ذخیره شد.", reply_markup=back_menu())
        return

    if w and w["action"] == "addunit":
        f, label, optional = UNIT_FIELDS[w["step"]]
        if f == "unit_no":
            if unit_by_no(text):
                await update.message.reply_text("این شماره واحد قبلاً ثبت شده. شماره دیگری بفرستید:")
                return
        if f in ("area", "residents"):
            w["data"][f] = num(text)
        else:
            w["data"][f] = text
        w["step"] += 1
        if w["step"] >= len(UNIT_FIELDS):
            await finish_add_unit(chat_id, context)
        else:
            await ask_unit_step(chat_id, context)
        return

    if w and w["action"] == "editfield":
        val = text
        if w["field"] in ("area", "residents"):
            val = num(text)
        conn = db()
        conn.execute(f"UPDATE units SET {w['field']}=? WHERE id=?", (val, w["uid"]))
        conn.commit()
        conn.close()
        context.user_data.pop("wiz", None)
        await update.message.reply_text("✅ ذخیره شد.")
        await show_unit_detail(chat_id, context, w["uid"])
        return

    if w and w["action"] == "expense":
        month = w["month"]
        if w["step"] == "amount":
            amount = num(text)
            if amount <= 0:
                await update.message.reply_text("مبلغ درست نیست. فقط عدد بفرستید:")
                return
            w["amount"] = amount
            if w.get("payer") == "ask":
                w["step"] = "payer"
                await update.message.reply_text(
                    "این هزینه مربوط به کدام گروه است؟",
                    reply_markup=kb([
                        [("🏠 مالک", f"exp:payer:owner")],
                        [("🧳 مستاجر", f"exp:payer:tenant")],
                        [("👥 همه ساکنین (مالک و مستاجر)", f"exp:payer:all")],
                        [("🔙 انصراف", "m:exp")],
                    ]))
                return
            w["step"] = "note"
            await update.message.reply_text(
                "توضیحات این هزینه را بنویسید (این هزینه برای چیست؟ تا اگر ساکنین پرسیدند ربات بتواند جواب دهد).\n"
                "اگر توضیحی ندارید دکمه «رد کردن» را بزنید:",
                reply_markup=kb([[("⏭ رد کردن", "wiz:skip")], [("🔙 انصراف", "m:exp")]]))
            return
        if w["step"] == "note":
            await finish_expense(chat_id, context, text)
            return

    if w and w["action"] == "gasset":
        val = num(text)
        if val <= 0:
            await update.message.reply_text("فقط عدد مثبت بفرستید:")
            return
        set_set(w["field"], str(val))
        context.user_data.pop("wiz", None)
        await update.message.reply_text(f"✅ «{w['label']}» ذخیره شد.",
                                        reply_markup=kb([[("🔙 ضرایب گاز", "f:gas")], [("🔙 منوی اصلی", "m:menu")]]))
        return

    if w and w["action"] == "paym":
        step = w.get("step")
        if step == "amount":
            amt = num(text)
            if amt <= 0:
                await update.message.reply_text("مبلغ را فقط به عدد (ریال) بفرستید:")
                return
            w["amount"] = amt
            w["step"] = "date"
            await update.message.reply_text("تاریخ پرداخت را به شمسی بفرستید (مثال: 1405/10/11):")
            return
        if step == "date":
            if not re.match(r"^1[34]\d\d[/-]\d{1,2}[/-]\d{1,2}$", text.replace(" ", "")):
                await update.message.reply_text("تاریخ درست نیست. مثال: 1405/10/11")
                return
            w["pay_date"] = text.replace("-", "/")
            w["step"] = "time"
            await update.message.reply_text("ساعت پرداخت را بفرستید (مثال: 14:30):")
            return
        if step == "time":
            if not re.match(r"^\d{1,2}:\d{2}$", text.replace(" ", "")):
                await update.message.reply_text("ساعت درست نیست. مثال: 14:30")
                return
            w["pay_time"] = text.replace(" ", "")
            await submit_payment_text(update, context)
            return

    if w and w["action"] == "payf":
        await update.message.reply_text("لطفاً عکس فیش واریزی را بفرستید (نه متن).")
        return

    await answer_question(update, text)


# ---------------- resident features ----------------
async def handle_resident_cb(update, context, data):
    q = update.callback_query
    chat_id = update.effective_chat.id
    u = user_unit(chat_id)
    if not u:
        await q.message.reply_text("ابتدا با /link واحد خود را انتخاب کنید.")
        return
    month = current_month()
    if data == "r:charge":
        results, _, _ = calc_month(month)
        mine = [r for r in results if r["unit"]["id"] == u["id"]]
        if not mine:
            await q.message.reply_text("شارژی برای این ماه محاسبه نشده است.")
            return
        r = mine[0]
        await q.message.reply_text(
            f"سلام و وقت بخیر 🌹\nواحد {u['unit_no']} — شارژ {month_label(month)}: {money(r['total'])} ریال\n"
            f"(شارژ مالک {money(r['owner'])} + شارژ مستاجر {money(r['tenant'])} + بدهی قبلی {money(r['debt'])})\n"
            f"شماره کارت: {get_set('card_number', 'ثبت نشده')}\n"
            f"شبا: {get_set('sheba', 'ثبت نشده')}\n"
            f"کد پستی: {u['postal_code'] or 'ثبت نشده'}",
            reply_markup=kb([[("📨 درخواست پول", f"r:req:{month}")],
                             [("✅ پرداخت کردم", "r:pay")],
                             [("🔙 منو", "r:menu")]]))
        return
    if data == "r:menu":
        await q.message.reply_text("منوی ساکن:", reply_markup=resident_menu())
        return
    if data.startswith("r:req:"):
        m = data.split(":")[2]
        key = f"req:{chat_id}:{m}"
        if lim_get(key) >= 3:
            return
        results, _, _ = calc_month(m)
        mine = [r for r in results if r["unit"]["id"] == u["id"]]
        if not mine:
            return
        r = mine[0]
        lim_inc(key)
        who = "مستاجر" if (u["tenant_name"] or "").strip() else "مالک"
        aid = admin_chat_id()
        if aid:
            try:
                await context.bot.send_message(int(aid),
                    f"📨 درخواست پول از واحد {u['unit_no']} ({who}):\n"
                    f"مبلغ شارژ {month_label(m)}: {money(r['total'])} ریال\n"
                    f"(مالک {money(r['owner'])} + مستاجر {money(r['tenant'])} + بدهی قبلی {money(r['debt'])})\n"
                    f"نام: {u['tenant_name'] or u['owner_name'] or '—'}")
            except Exception:
                pass
        await q.message.reply_text("✅ درخواست پول شما برای مدیر ارسال شد.")
        return
    if data == "r:pdf":
        key = f"pdf:{chat_id}:{month}"
        if lim_get(key) >= 1:
            await q.message.reply_text("شما در این ماه یک بار گزارش PDF را دریافت کرده‌اید. فقط مدیر می‌تواند دوباره بگیرد.")
            return
        lim_inc(key)
        await send_unit_pdf(chat_id, context, u["id"], month)
        return
    if data == "r:pay":
        conn = db()
        rows = conn.execute("SELECT * FROM charges WHERE unit_id=? AND paid=0 ORDER BY month", (u["id"],)).fetchall()
        conn.close()
        if not rows:
            await q.message.reply_text("شارژ پرداخت‌نشده‌ای ندارید ✅", reply_markup=resident_menu())
            return
        btns = [[(f"شارژ {month_label(r['month'])} — {money(r['amount'])} ریال", f"r:pay:{r['id']}")] for r in rows]
        btns.append([("🔙 منو", "r:menu")])
        await q.message.reply_text("کدام شارژ را پرداخت کرده‌اید؟", reply_markup=kb(btns))
        return
    if data.startswith("r:pay:"):
        cid = int(data.split(":")[2])
        await q.message.reply_text(
            "چطور پرداخت را ثبت کنیم؟\n"
            "یا عکس فیش واریزی را می‌فرستید، یا تاریخ و ساعت و مبلغ پرداختی را وارد می‌کنید.",
            reply_markup=kb([
                [("📷 ارسال عکس فیش", f"r:payf:{cid}")],
                [("✍️ ثبت تاریخ/ساعت/مبلغ", f"r:paym:{cid}")],
                [("🔙 منو", "r:menu")],
            ]))
        return
    if data.startswith("r:payf:"):
        cid = int(data.split(":")[2])
        context.user_data["wiz"] = {"action": "payf", "charge_id": cid}
        await q.message.reply_text("لطفاً عکس فیش واریزی را بفرستید:")
        return
    if data.startswith("r:paym:"):
        cid = int(data.split(":")[2])
        context.user_data["wiz"] = {"action": "paym", "charge_id": cid, "step": "amount"}
        await q.message.reply_text("مبلغ پرداختی را به ریال بفرستید (فقط عدد):")
        return


async def notify_admin_payment(context, pay_id):
    conn = db()
    pay = conn.execute("SELECT * FROM payments WHERE id=?", (pay_id,)).fetchone()
    conn.close()
    aid = admin_chat_id()
    if not aid:
        return
    u = unit_by_id(pay["unit_id"])
    uname = u["unit_no"] if u else "?"
    kb_ = kb([[("✅ تایید", f"pa:ok:{pay_id}"), ("❌ رد", f"pa:no:{pay_id}")]])
    if pay["method"] == "photo":
        txt = (f"💳 اعلام پرداخت جدید — واحد {uname}\n"
               f"به گفته پرداخت‌کننده، فیش واریزی ارسال شد.\n"
               f"آیا تایید می‌کنید؟")
        try:
            await context.bot.send_photo(int(aid), photo=pay["file_id"], caption=txt, reply_markup=kb_)
            return
        except Exception:
            pass
    txt = (f"💳 اعلام پرداخت جدید — واحد {uname}\n"
           f"مبلغ: {money(pay['amount'])} ریال\n"
           f"تاریخ: {pay['pay_date']} — ساعت: {pay['pay_time']}\n"
           f"آیا تایید می‌کنید؟")
    await context.bot.send_message(int(aid), txt, reply_markup=kb_)


async def submit_payment_text(update, context):
    w = context.user_data["wiz"]
    chat_id = str(update.effective_chat.id)
    conn = db()
    ch = conn.execute("SELECT * FROM charges WHERE id=?", (w["charge_id"],)).fetchone()
    if not ch:
        conn.close()
        context.user_data.pop("wiz", None)
        await update.message.reply_text("شارژ پیدا نشد.")
        return
    cur = conn.execute(
        "INSERT INTO payments(charge_id,unit_id,chat_id,method,file_id,amount,pay_date,pay_time,status,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (ch["id"], ch["unit_id"], chat_id, "manual", "", w["amount"], w["pay_date"], w["pay_time"], "pending", now()))
    pid = cur.lastrowid
    conn.commit()
    conn.close()
    context.user_data.pop("wiz", None)
    await update.message.reply_text("✅ اطلاعات پرداخت ثبت شد و برای تایید به مدیر ارسال شد.")
    await notify_admin_payment(context, pid)


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    w = context.user_data.get("wiz")
    if not w or w.get("action") != "payf":
        return
    chat_id = str(update.effective_chat.id)
    photos = update.message.photo
    file_id = photos[-1].file_id if photos else ""
    conn = db()
    ch = conn.execute("SELECT * FROM charges WHERE id=?", (w["charge_id"],)).fetchone()
    if not ch:
        conn.close()
        context.user_data.pop("wiz", None)
        await update.message.reply_text("شارژ پیدا نشد.")
        return
    cur = conn.execute(
        "INSERT INTO payments(charge_id,unit_id,chat_id,method,file_id,amount,pay_date,pay_time,status,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (ch["id"], ch["unit_id"], chat_id, "photo", file_id, 0, "", "", "pending", now()))
    pid = cur.lastrowid
    conn.commit()
    conn.close()
    context.user_data.pop("wiz", None)
    await update.message.reply_text("✅ عکس فیش ثبت شد و برای تایید به مدیر ارسال شد.")
    await notify_admin_payment(context, pid)


async def send_unit_pdf(chat_id, context, uid, month):
    u = unit_by_id(uid)
    if not u:
        await context.bot.send_message(chat_id, "واحد پیدا نشد.")
        return
    results, fixed, variable = calc_month(month)
    mine = [r for r in results if r["unit"]["id"] == uid]
    r = mine[0] if mine else None
    pdf_bytes = build_unit_pdf(u, month, r)
    await context.bot.send_document(chat_id, document=io.BytesIO(pdf_bytes),
                                    filename=f"unit-{u['unit_no']}-{month}.pdf")


def build_unit_pdf(u, month, r):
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
    W, H = A4
    font = "Helvetica"
    here = os.path.dirname(os.path.abspath(__file__))
    for path in [os.path.join(here, "Vazirmatn-Regular.ttf"),
                 os.path.join(here, "Vazirmatn.ttf"),
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]:
        if os.path.exists(path):
            try:
                pdfmetrics.registerFont(TTFont("Vazir", path))
                font = "Vazir"
                break
            except Exception:
                pass

    def line(y, txt, size=10):
        c.setFont(font, size)
        c.drawString(45, y, fa(txt))

    c.setFont(font, 15)
    c.drawCentredString(W / 2, H - 50, fa(get_set("building_name", "") or "گزارش واحد"))
    c.setFont(font, 11)
    c.drawCentredString(W / 2, H - 72, fa(f"برگه اطلاعات واحد {u['unit_no']} — {month_label(month)}"))
    y = H - 105
    line(y, "مشخصات واحد:", 12)
    y -= 18
    for f, label, _ in UNIT_FIELDS:
        v = u[f]
        if f == "area":
            v = f"{v} متر مربع" if v else "—"
        elif f == "residents":
            v = f"{v} نفر" if v else "—"
        line(y, f"{label}: {v if v not in (None, '') else '—'}")
        y -= 15
        if y < 60:
            c.showPage()
            y = H - 60
    y -= 8
    line(y, f"شارژ ماه {month_label(month)}:", 12)
    y -= 18
    if r:
        line(y, f"شارژ مالک: {money(r['owner'])} ریال"); y -= 15
        line(y, f"شارژ مستاجر: {money(r['tenant'])} ریال"); y -= 15
        line(y, f"بدهی قبلی: {money(r['debt'])} ریال"); y -= 15
        line(y, f"جمع قابل پرداخت: {money(r['total'])} ریال"); y -= 15
    else:
        line(y, "برای این ماه شارژی محاسبه نشده است."); y -= 15
    y -= 8
    line(y, "سوابق شارژ و پرداخت واحد:", 12)
    y -= 18
    conn = db()
    chs = conn.execute("SELECT * FROM charges WHERE unit_id=? ORDER BY month DESC", (u["id"],)).fetchall()
    conn.close()
    for ch in chs:
        if y < 80:
            c.showPage()
            y = H - 60
        st = "پرداخت‌شده ✅" if ch["paid"] else "پرداخت‌نشده ❌"
        line(y, f"{month_label(ch['month'])} — {money(ch['amount'])} ریال — {st}")
        y -= 14
        if ch["paid"] and ("pay_info" in ch.keys() and ch["pay_info"]):
            line(y, f"   {ch['pay_info']}", 9)
            y -= 13
    y -= 10
    if y < 90:
        c.showPage()
        y = H - 60
    line(y, f"شماره کارت: {get_set('card_number', '—')}"); y -= 15
    line(y, f"شبا: {get_set('sheba', '—')}"); y -= 15
    line(y, f"کد پستی: {u['postal_code'] or '—'}"); y -= 15
    line(y, f"به نام: {get_set('manager_name', get_set('building_name', '—'))}")
    c.showPage()
    c.save()
    return buf.getvalue()


# ---------------- AI / resident Q&A ----------------
async def ask_ai(system, user_text):
    if not AVALAI_KEY:
        return "کلید هوش مصنوعی تنظیم نشده است."
    payload = {"model": AVALAI_MODEL, "messages": [
        {"role": "system", "content": system}, {"role": "user", "content": user_text}], "temperature": 0.2}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(AVALAI_URL, json=payload, headers={"Authorization": f"Bearer {AVALAI_KEY}"})
            return r.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        return f"خطا در ارتباط با هوش مصنوعی: {e}"


async def answer_question(update: Update, text):
    chat_id = str(update.effective_chat.id)
    conn = db()
    conn.execute("INSERT INTO memory(chat_id,content,created_at) VALUES(?,?,?)", (chat_id, text, now()))
    user = conn.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    conn.commit()
    conn.close()

    month = current_month()
    results, fixed, variable = calc_month(month)
    exps = month_expenses(month)

    if user and user["unit_id"]:
        mine = [r for r in results if r["unit"]["id"] == user["unit_id"]]
        if mine:
            r = mine[0]
            await update.message.reply_text(
                f"سلام و وقت بخیر 🌹\nواحد {r['unit']['unit_no']} — شارژ {month_label(month)}: {money(r['total'])} ریال\n"
                f"(شارژ مالک {money(r['owner'])} + شارژ مستاجر {money(r['tenant'])} + بدهی قبلی {money(r['debt'])})\n"
                f"شماره کارت: {get_set('card_number', 'ثبت نشده')}\n"
                f"شبا: {get_set('sheba', 'ثبت نشده')}\n"
                f"کد پستی: {r['unit']['postal_code'] or 'ثبت نشده'}")
            return

    ctx = (f"Building: {get_set('building_name','')}\nMonth: {month_label(month)}\n"
           f"Fixed total: {fixed}\nVariable total: {variable}\nExpenses:\n" +
           "\n".join(f"- {e['kind']} | {e['title']} | {e['amount']} | مربوط به: {PAYER_LABELS.get(e['payer'] or 'all','all')} | توضیح: {e['note'] or '—'}" for e in exps) +
           f"\nCard: {get_set('card_number','')}\nSheba: {get_set('sheba','')}")
    ans = await ask_ai("تو دستیار مدیریت ساختمان هستی. با ساکنین رسمی و در عین حال دوستانه و محترمانه صحبت کن. "
                       "فقط بر اساس اطلاعات زیر پاسخ بده و فارسی جواب بده. اگر توضیح هزینه‌ها را پرسیدند از توضیحات ثبت‌شده استفاده کن.\n" + ctx, text)
    await update.message.reply_text(ans)


# ---------------- server / main ----------------
def start_health_server():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    ports = []
    ep = (os.environ.get("PORT") or "").strip()
    if ep.isdigit():
        ports.append(int(ep))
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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.info("Starting bot... token_len=%s admin=%s data=%s", len(TOKEN), ADMIN_ID, DATA_DIR)
    init_db()
    start_health_server()
    app = Application.builder().token(TOKEN).base_url("https://tapi.bale.ai/bot").build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("panel", cmd_panel))
    app.add_handler(CommandHandler("units", cmd_units))
    app.add_handler(CommandHandler("link", cmd_link))
    app.add_handler(CommandHandler("ask", cmd_ask))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    print("bot handlers registered, starting polling...", flush=True)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
