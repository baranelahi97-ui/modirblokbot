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
        rent_start TEXT, rent_end TEXT, postal_code TEXT, note TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS expenses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        month TEXT, kind TEXT, title TEXT, amount INTEGER, note TEXT, created_at TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS charges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        month TEXT, unit_id INTEGER, amount INTEGER, paid INTEGER DEFAULT 0,
        note TEXT, created_at TEXT)""")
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


def num(text):
    t = str(text).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    t = re.sub(r"[^\d]", "", t)
    return int(t) if t else 0


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def current_month():
    return datetime.date.today().strftime("%Y-%m")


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


def add_expense(month, kind, title, amount):
    conn = db()
    conn.execute("INSERT INTO expenses(month,kind,title,amount,note,created_at) VALUES(?,?,?,?,?,?)",
                 (month, kind, title, amount, "", now()))
    conn.commit()
    conn.close()


def calc_month(month):
    us = units()
    exps = month_expenses(month)
    fixed = sum(e["amount"] for e in exps if e["kind"] == "fixed")
    variable = sum(e["amount"] for e in exps if e["kind"] == "variable")
    total_area = sum((u["area"] or 0) for u in us)
    n = len(us)
    out = []
    for u in us:
        area = u["area"] or 0
        f = fixed / n if n else 0
        v = (variable * area / total_area) if total_area else 0
        conn = db()
        row = conn.execute("SELECT COALESCE(SUM(amount),0) s FROM charges WHERE unit_id=? AND month<? AND paid=0",
                           (u["id"], month)).fetchone()
        conn.close()
        debt = row["s"] if row else 0
        out.append({"unit": u, "fixed": f, "variable": v, "debt": debt, "total": f + v + debt})
    return out, fixed, variable


def save_charges(month, results):
    conn = db()
    for r in results:
        ex = conn.execute("SELECT id FROM charges WHERE month=? AND unit_id=?", (month, r["unit"]["id"])).fetchone()
        if ex:
            conn.execute("UPDATE charges SET amount=? WHERE id=?", (int(round(r["total"])), ex["id"]))
        else:
            conn.execute("INSERT INTO charges(month,unit_id,amount,paid,note,created_at) VALUES(?,?,?,0,'',?)",
                         (month, r["unit"]["id"], int(round(r["total"])), now()))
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
        [("✅ ثبت پرداخت", "m:pay")],
        [("❓ راهنما", "m:help")],
    ])


def back_menu():
    return kb([[("🔙 منوی اصلی", "m:menu")]])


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
        lines.append(f"واحد {r['unit_no']} | طبقه {r['floor'] or '—'} | {r['area'] or '—'} متر | پارکینگ: {r['parking'] or '—'}")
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
        await q.message.reply_text(f"شما به واحد {u['unit_no']} متصل شدید ✅\nحالا می‌توانید بپرسید: شارژ من چقدره؟")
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
        context.user_data["wiz"] = {"action": "expense", "month": month, "step": "kind"}
        await q.message.reply_text("نوع هزینه؟",
                                   reply_markup=kb([[("📌 ثابت", f"exp:kind:{month}:fixed")],
                                                    [("📈 متغیر", f"exp:kind:{month}:variable")],
                                                    [("🔙 انصراف", "m:exp")]]))
        return

    if data.startswith("exp:kind:"):
        _, _, month, kind = data.split(":")
        context.user_data["wiz"] = {"action": "expense", "month": month, "kind": kind, "step": "title"}
        await q.message.reply_text("عنوان هزینه را بفرستید (مثال: حقوق سرایدار، گاز مشاعات، شارژ شهرداری):",
                                   reply_markup=kb([[("🔙 انصراف", "m:exp")]]))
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
    elif f == "rent_end":
        hint = " (مثال: 1406/03/31)"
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
    conn.execute("""INSERT INTO units(unit_no,floor,area,parking,owner_name,owner_phone,tenant_name,
                    tenant_phone,rent_start,rent_end,postal_code,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (d.get("unit_no", ""), d.get("floor", ""), d.get("area", 0) or 0, d.get("parking", ""),
                  d.get("owner_name", ""), d.get("owner_phone", ""), d.get("tenant_name", ""),
                  d.get("tenant_phone", ""), d.get("rent_start", ""), d.get("rent_end", ""),
                  d.get("postal_code", ""), d.get("note", "")))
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
        lines.append(f"• {label}: {v if v not in (None, '') else '—'}")
    await context.bot.send_message(chat_id, "\n".join(lines),
                                   reply_markup=kb([[("✏️ ویرایش", f"u:edit:{uid}")],
                                                    [("🔙 لیست واحدها", "m:units")]]))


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
        lines.append(f"• [{kind}] {e['title']}: {money(e['amount'])} تومان")
        rows.append([(f"🗑 حذف {e['title']}", f"exp:del:{e['id']}")])
    lines.append("")
    lines.append(f"جمع ثابت: {money(fixed)} تومان")
    lines.append(f"جمع متغیر: {money(variable)} تومان")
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
        txt.append(f"• {month_label(r['month'])}: {money(r['amount'])} تومان")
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
             f"جمع ثابت: {money(fixed)} تومان (بین واحدها مساوی)",
             f"جمع متغیر: {money(variable)} تومان (به نسبت متراژ)", ""]
    for r in results:
        lines.append(f"واحد {r['unit']['unit_no']}: {money(r['total'])} تومان")
        lines.append(f"   ثابت {money(r['fixed'])} + متغیر {money(r['variable'])} + بدهی {money(r['debt'])}")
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
    c.drawString(40, H - 100, fa(f"جمع هزینه ثابت: {money(fixed)} تومان"))
    c.drawString(40, H - 116, fa(f"جمع هزینه متغیر: {money(variable)} تومان"))

    xs = [40, 110, 195, 250, 330, 410, 480]
    heads = ["واحد", "نام", "متراژ", "ثابت", "متغیر", "بدهی", "جمع"]
    y = H - 145
    c.setFont(font, 10)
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
        name = u["owner_name"] or u["tenant_name"] or ""
        vals = [str(u["unit_no"]), name, str(int(u["area"] or 0)), money(r["fixed"]),
                money(r["variable"]), money(r["debt"]), money(r["total"])]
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
        if f == "area":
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
        if w["field"] == "area":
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
        if w["step"] == "title":
            w["title"] = text
            w["step"] = "amount"
            await update.message.reply_text("مبلغ به تومان را بفرستید (فقط عدد، مثال: 15000000):")
            return
        if w["step"] == "amount":
            amount = num(text)
            if amount <= 0:
                await update.message.reply_text("مبلغ درست نیست. فقط عدد بفرستید:")
                return
            add_expense(month, w["kind"], w["title"], amount)
            context.user_data.pop("wiz", None)
            kind = "ثابت" if w["kind"] == "fixed" else "متغیر"
            await update.message.reply_text(
                f"✅ هزینه ثبت شد:\n[{kind}] {w['title']} — {money(amount)} تومان",
                reply_markup=kb([[("➕ ثبت هزینه دیگر", f"exp:add:{month}")],
                                 [("📋 لیست هزینه‌های ماه", f"exp:month:{month}")],
                                 [("🔙 منوی اصلی", "m:menu")]]))
            return

    await answer_question(update, text)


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
                f"واحد {r['unit']['unit_no']} — شارژ {month_label(month)}: {money(r['total'])} تومان\n"
                f"(ثابت {money(r['fixed'])} + متغیر {money(r['variable'])} + بدهی قبلی {money(r['debt'])})\n"
                f"شماره کارت: {get_set('card_number', 'ثبت نشده')}\n"
                f"شبا: {get_set('sheba', 'ثبت نشده')}\n"
                f"کد پستی: {r['unit']['postal_code'] or 'ثبت نشده'}")
            return

    ctx = (f"Building: {get_set('building_name','')}\nMonth: {month_label(month)}\n"
           f"Fixed total: {fixed}\nVariable total: {variable}\nExpenses:\n" +
           "\n".join(f"- {e['kind']} | {e['title']} | {e['amount']}" for e in exps) +
           f"\nCard: {get_set('card_number','')}\nSheba: {get_set('sheba','')}")
    ans = await ask_ai("تو دستیار مدیریت ساختمان هستی. فقط بر اساس اطلاعات زیر پاسخ بده و فارسی جواب بده.\n" + ctx, text)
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
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    print("bot handlers registered, starting polling...", flush=True)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
