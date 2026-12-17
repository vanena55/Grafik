# -*- coding: utf-8 -*-
# График дежурств ОАиР: бот + мини-апп (белая тема, тап-назначение для админов)
import os, re, json, hmac, hashlib, html, sqlite3, threading, urllib.parse
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import telebot
from telebot import types

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_IDS = []
for x in re.split(r"[,;\s]+", os.environ.get("ADMIN_IDS", "")):
    if x.strip().isdigit():
        ADMIN_IDS.append(int(x))
ADMIN_CODE = os.environ.get("ADMIN_CODE", "")
MINIAPP_URL = os.environ.get("MINIAPP_URL", "")
PORT = int(os.environ.get("MINIAPP_PORT", "3000"))
DB_PATH = os.environ.get("DB_PATH", "schedule.db")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# ---------- база ----------
def q(sql, args=()):
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()

def execq(sql, args=()):
    con = sqlite3.connect(DB_PATH)
    try:
        con.execute(sql, args)
        con.commit()
    finally:
        con.close()

def init_db():
    execq("CREATE TABLE IF NOT EXISTS staff(id INTEGER PRIMARY KEY AUTOINCREMENT, "
          "name TEXT UNIQUE NOT NULL, tg_id INTEGER, created_at TEXT)")
    execq("CREATE TABLE IF NOT EXISTS blocks(id INTEGER PRIMARY KEY AUTOINCREMENT, "
          "staff_id INTEGER NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'off', "
          "UNIQUE(staff_id, day))")
    execq("CREATE TABLE IF NOT EXISTS duties(id INTEGER PRIMARY KEY AUTOINCREMENT, "
          "staff_id INTEGER NOT NULL, day TEXT NOT NULL, UNIQUE(staff_id, day))")
    execq("CREATE UNIQUE INDEX IF NOT EXISTS ux_duties ON duties(staff_id, day)")
    execq("CREATE TABLE IF NOT EXISTS admins(tg_id INTEGER PRIMARY KEY)")

SEED_STAFF = [
    "Карапетян К.А.", "Баютина О.А.", "Билялов М.Ф.", "Гусаков А.Н.",
    "Евсеев А.В.", "Захарова Т.Д.", "Змысля Н.А.", "Зуев Д.В.",
    "Ким В.В.", "Козлов И.М.", "Кожахметов А.С.", "Обухов В.А.",
    "Панасенко В.О.", "Торубара И.А.", "Гнусков А.М.", "Максимова А.Д.",
    "Бужеря Е.В.", "Солопун С.В.", "Таранец Ю.А.", "Драницын В.В.",
    "Костин И.С.", "Мишуткин В.В.", "Шаров А.А.",
]

def today_iso():
    return date.today().isoformat()

def seed_staff():
    init_db()
    n = 0
    for name in SEED_STAFF:
        if not q("SELECT 1 FROM staff WHERE lower(name)=lower(?)", (name,)):
            execq("INSERT INTO staff(name, created_at) VALUES(?,?)", (name, today_iso()))
            n += 1
    if n:
        print("seed_staff: добавлено %d" % n, flush=True)

# ---------- утилиты ----------
def esc(s):
    return html.escape(str(s or ""))

def is_admin(tg_id):
    if tg_id in ADMIN_IDS:
        return True
    return bool(q("SELECT 1 FROM admins WHERE tg_id=?", (tg_id,)))

def staff_by_tg(tg_id):
    rows = q("SELECT * FROM staff WHERE tg_id=?", (tg_id,))
    return rows[0] if rows else None

def find_staff(arg):
    arg = (arg or "").strip().lower()
    if not arg:
        return []
    return q("SELECT * FROM staff WHERE lower(name) LIKE ? ORDER BY id", ("%" + arg + "%",))

def cmd_args(m):
    text = m.text or ""
    return text.split(" ", 1)[1].strip() if " " in text else ""

def day_key(d):
    return d.isoformat()

# ---------- парсер дат ----------
MON = {"январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
       "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12}
MON_RE = r"(январ[ау]|феврал[ау]|март[ае]|апрел[ау]|ма[йя]|июн[ау]|июл[ау]|август[аеу]?|сентябр[ау]|октябр[ау]|ноябр[ау]|декабр[ау])"

def month_of(stem):
    for k, v in MON.items():
        if stem.startswith(k):
            return v
    return None

def _mk(y, mo, d):
    try:
        return date(y, mo, d)
    except ValueError:
        return None

def _fill(res, a, b):
    if a and b and b >= a:
        d = a
        while d <= b:
            res.add(d)
            d += timedelta(days=1)

def _collect_days(t):
    res = set()
    today = date.today()
    # 1) явные даты и диапазоны dd.mm(.yyyy)
    for m in re.finditer(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s*(?:-|–|—|по|до)\s*(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", t):
        y1 = m.group(3) or m.group(6)
        y = int(y1) if y1 else year_for(int(m.group(2)))
        if y1 and int(y1) < 100:
            y += 2000
        a = _mk(y, int(m.group(2)), int(m.group(1)))
        b = _mk(int(m.group(6)) if m.group(6) else y, int(m.group(5)), int(m.group(4)))
        if m.group(6) and not m.group(3):
            b = _mk(y, int(m.group(5)), int(m.group(4)))
        _fill(res, a, b)
    for m in re.finditer(r"(?<![\d.])(\d{1,2})\.(\d{1,2})(?:\.(\d{4}|\d{2}))?(?![\d.])", t):
        y = int(m.group(3)) if m.group(3) else year_for(int(m.group(2)))
        if m.group(3) and len(m.group(3)) == 2:
            y += 2000
        d = _mk(y, int(m.group(2)), int(m.group(1)))
        if d:
            res.add(d)
    # 2) "с X по Y <месяц>"
    for m in re.finditer(r"с\s+(\d{1,2})\s+по\s+(\d{1,2})\s+" + MON_RE, t):
        mo = month_of(m.group(3))
        if mo:
            _fill(res, _mk(year_for(mo), mo, int(m.group(1))), _mk(year_for(mo), mo, int(m.group(2))))
    # 3) "<число>[-<число>] <месяц>"
    for m in re.finditer(r"(\d{1,2})(?:\s*(?:-|–|—|по)\s*(\d{1,2}))?\s+" + MON_RE, t):
        mo = month_of(m.group(3))
        if mo:
            y = year_for(mo)
            a = _mk(y, mo, int(m.group(1)))
            b = _mk(y, mo, int(m.group(2))) if m.group(2) else a
            _fill(res, a, b)
    # 4) "болею до X (числа)"
    for m in re.finditer(r"до\s+(\d{1,2})\s*(?:числа|число)?", t):
        n = int(m.group(1))
        if 1 <= n <= 31:
            a = today
            b = _mk(today.year, today.month, n)
            if not b or b < today:
                nm = today.month % 12 + 1
                b = _mk(today.year + (1 if nm == 1 else 0), nm, n)
            _fill(res, a, b)
    # 5) голые числа (без месяца и без точек) — ближайший будущий месяц
    if not res and re.search(r"(?<![\d.])(\d{1,2})(?![\d.])", t):
        for m in re.finditer(r"(?<![\d.])(\d{1,2})(?![\d.])", t):
            n = int(m.group(1))
            if 1 <= n <= 31:
                d = _mk(today.year, today.month, n)
                if not d or d < today:
                    nm = today.month % 12 + 1
                    d = _mk(today.year + (1 if nm == 1 else 0), nm, n)
                if d:
                    res.add(d)
    return sorted(res)

def fmt_days(days):
    if not days:
        return ""
    groups = []
    for d in days:
        if groups and (d - groups[-1][-1]).days == 1:
            groups[-1].append(d)
        else:
            groups.append([d])
    parts = []
    for g in groups:
        if len(g) == 1:
            parts.append(g[0].strftime("%d.%m.%Y"))
        else:
            parts.append("%s–%s" % (g[0].strftime("%d.%m"), g[-1].strftime("%d.%m.%Y")))
    return ", ".join(parts) + " (%d дн.)" % len(days)

WISH_RE = re.compile(r"не могу|не смогу|не став|не назнач|не план|меня не будет|"
                     r"не хочу дежур|не будет\w* дежур|уберите|болею|отпуск|в отпуске")
VAC_RE = re.compile(r"отпуск|в отпуске")

def parse_wishes(text):
    t = (text or "").lower().replace("ё", "е")
    if not WISH_RE.search(t):
        return None
    kind = "vacation" if VAC_RE.search(t) else "off"
    days = _collect_days(t)
    if not days:
        return None
    return kind, days, fmt_days(days)

# ---------- пользователи ----------
def staff_for(m):
    st = staff_by_tg(m.from_user.id)
    if st:
        return st
    name = " ".join(x for x in [m.from_user.first_name, m.from_user.last_name] if x).strip()
    if not name:
        name = "@" + (m.from_user.username or str(m.from_user.id))
    execq("INSERT INTO staff(name, created_at) VALUES(?,?)", (name, today_iso()))
    return q("SELECT * FROM staff WHERE name=?", (name,))[0]

PENDING = {}

HELP_TEXT = ("📅 <b>График дежурств ОАиР</b>\n\n"
             "Просто напишите текстом: «не могу 12–15 января», «в отпуск с 5 по 20 июля», "
             "«болею до 20 числа» — бот предложит записать это в график.\n\n"
             "Команды:\n"
             "/я Фамилия — привязать аккаунт к строке графика\n"
             "/немогу даты — отметить «не могу»\n"
             "/могу даты — снять своё «не могу»\n"
             "/отпуск даты — записать отпуск\n"
             "/отменить_отпуск — отменить свой отпуск\n"
             "/мои — мои записи\n"
             "/график — открыть мини-апп\n"
             "/все — сводка по всем (админ)\n"
             "Ещё: /сотрудники, /id, /help")

@bot.message_handler(commands=["start", "help"])
def cmd_help(m):
    bot.reply_to(m, HELP_TEXT)

@bot.message_handler(commands=["id"])
def cmd_id(m):
    bot.reply_to(m, "Ваш Telegram ID: <code>%d</code>" % m.from_user.id)

@bot.message_handler(commands=["я"])
def cmd_link_me(m):
    arg = cmd_args(m)
    rows = find_staff(arg) if arg else []
    if len(rows) != 1:
        bot.reply_to(m, "Укажите свою фамилию из списка: <code>/я Карапетян</code>")
        return
    r = rows[0]
    if r["tg_id"] == m.from_user.id:
        bot.reply_to(m, "Вы уже привязаны: <b>%s</b>" % esc(r["name"]))
        return
    if r["tg_id"]:
        bot.reply_to(m, "Имя «%s» уже занято другим аккаунтом." % esc(r["name"]))
        return
    old = staff_by_tg(m.from_user.id)
    if old:
        bot.reply_to(m, "Вы уже записаны как <b>%s</b>." % esc(old["name"]))
        return
    execq("UPDATE staff SET tg_id=? WHERE id=?", (m.from_user.id, r["id"]))
    bot.reply_to(m, "✅ Теперь вы в графике как <b>%s</b>." % esc(r["name"]))

@bot.message_handler(commands=["немогу"])
def cmd_nemogu(m):
    st = staff_for(m)
    days = _collect_days((cmd_args(m) or "").lower())
    if not days:
        bot.reply_to(m, "Не понял даты. Пример: <code>/немогу 12.01-15.01</code>")
        return
    for d in days:
        execq("INSERT OR IGNORE INTO blocks(staff_id, day, kind) VALUES(?,?,'off')", (st["id"], day_key(d)))
    bot.reply_to(m, "✅ <b>%s</b>: не может дежурить %s" % (esc(st["name"]), esc(fmt_days(days))))

@bot.message_handler(commands=["могу"])
def cmd_mogu(m):
    st = staff_for(m)
    days = _collect_days((cmd_args(m) or "").lower())
    if not days:
        bot.reply_to(m, "Укажите даты: <code>/могу 6 января</code>")
        return
    n = 0
    for d in days:
        if q("SELECT 1 FROM blocks WHERE staff_id=? AND day=? AND kind='off'", (st["id"], day_key(d))):
            execq("DELETE FROM blocks WHERE staff_id=? AND day=? AND kind='off'", (st["id"], day_key(d)))
            n += 1
    bot.reply_to(m, "✅ <b>%s</b>: снято «не могу» на %s (%d дн.)" % (esc(st["name"]), esc(fmt_days(days)), n))

@bot.message_handler(commands=["отпуск"])
def cmd_otpusk(m):
    st = staff_for(m)
    days = _collect_days((cmd_args(m) or "").lower())
    if not days:
        bot.reply_to(m, "Укажите даты: <code>/отпуск 01.07-20.07</code>")
        return
    for d in days:
        execq("INSERT OR IGNORE INTO blocks(staff_id, day, kind) VALUES(?,?,'vac')", (st["id"], day_key(d)))
    bot.reply_to(m, "✅ <b>%s</b>: отпуск %s" % (esc(st["name"]), esc(fmt_days(days))))

@bot.message_handler(commands=["отменить_отпуск"])
def cmd_cancel_vac(m):
    st = staff_for(m)
    days = _collect_days((cmd_args(m) or "").lower())
    if days:
        n = 0
        for d in days:
            if q("SELECT 1 FROM blocks WHERE staff_id=? AND day=? AND kind='vac'", (st["id"], day_key(d))):
                execq("DELETE FROM blocks WHERE staff_id=? AND day=? AND kind='vac'", (st["id"], day_key(d)))
                n += 1
        bot.reply_to(m, "✅ <b>%s</b>: отпуск снят (%d дн.)" % (esc(st["name"]), n))
    else:
        n = q("SELECT COUNT(*) c FROM blocks WHERE staff_id=? AND kind='vac' AND day>=?", (st["id"], today_iso()))[0]["c"]
        execq("DELETE FROM blocks WHERE staff_id=? AND kind='vac' AND day>=?", (st["id"], today_iso()))
        bot.reply_to(m, "✅ <b>%s</b>: будущий отпуск отменён (%d дн.)" % (esc(st["name"]), n))

@bot.message_handler(commands=["мои"])
def cmd_moi(m):
    st = staff_for(m)
    off = q("SELECT day FROM blocks WHERE staff_id=? AND kind='off' ORDER BY day", (st["id"],))
    vac = q("SELECT day FROM blocks WHERE staff_id=? AND kind='vac' ORDER BY day", (st["id"],))
    dut = q("SELECT day FROM duties WHERE staff_id=? AND day>=? ORDER BY day", (st["id"], today_iso()))
    lines = ["<b>%s</b>" % esc(st["name"])]
    lines.append("Не может: %s" % (esc(", ".join(r["day"]) if off else "нет")))
    lines.append("Отпуск: %s" % (esc(", ".join(r["day"]) if vac else "нет")))
    lines.append("Дежурства: %s" % (esc(", ".join(r["day"]) if dut else "нет")))
    bot.reply_to(m, "\n".join(lines))

@bot.message_handler(commands=["график"])
def cmd_graph(m):
    if not MINIAPP_URL:
        bot.reply_to(m, "Не задан адрес мини-аппа (переменная MINIAPP_URL).")
        return
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("📅 Открыть график", web_app=types.WebAppInfo(url=MINIAPP_URL)))
    bot.reply_to(m, "График дежурств и отпусков:", reply_markup=kb)

# ---------- свободный текст: распознавание пожеланий ----------
@bot.message_handler(func=lambda m: True, content_types=["text"])
def on_text(m):
    if m.from_user and m.from_user.is_bot:
        return
    text = m.text or ""
    if text.startswith("/"):
        return
    w = parse_wishes(text)
    if not w:
        return
    kind, days, desc = w
    st = staff_for(m)
    PENDING[(m.chat.id, m.from_user.id)] = (kind, days, st["id"], m.from_user.id)
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("✅ Запомнить", callback_data="cfm_y"),
           types.InlineKeyboardButton("✗ Нет", callback_data="cfm_n"))
    what = "в отпуске" if kind == "vacation" else "не может дежурить"
    bot.reply_to(m, "📝 <b>%s</b>: %s %s.\nЗаписать в график?" % (esc(st["name"]), what, esc(desc)), reply_markup=kb)

@bot.callback_query_handler(func=lambda c: c.data in ("cfm_y", "cfm_n"))
def on_confirm(c):
    key = (c.message.chat.id, c.from_user.id)
    p = PENDING.get(key) or next((v for k, v in PENDING.items() if k[0] == c.message.chat.id and v[3] == c.from_user.id), None)
    if not p:
        bot.answer_callback_query(c.id, "Запись устарела")
        return
    if c.from_user.id != p[3] and not is_admin(c.from_user.id):
        bot.answer_callback_query(c.id, "Подтвердить может автор или админ")
        return
    PENDING.pop(key, None)
    if c.data == "cfm_n":
        bot.answer_callback_query(c.id, "Не записал")
        return
    kind, days, sid, _ = p
    ksave = "off" if kind == "off" else "vac"
    for d in days:
        execq("INSERT OR IGNORE INTO blocks(staff_id, day, kind) VALUES(?,?,?)", (sid, day_key(d), ksave))
    name = q("SELECT name FROM staff WHERE id=?", (sid,))[0]["name"]
    what = "отпуск" if kind == "vacation" else "не может дежурить"
    try:
        bot.edit_message_text("✅ <b>%s</b>: %s %s — записано." % (esc(name), what, esc(fmt_days(days))),
                              c.message.chat.id, c.message.message_id)
    except Exception:
        pass
    bot.answer_callback_query(c.id, "Готово")

# ---------- админ ----------
def need_admin(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов.")
        return False
    return True

@bot.message_handler(commands=["сотрудники"])
def cmd_staff(m):
    rows = q("SELECT name, tg_id FROM staff ORDER BY id")
    lines = ["<b>Сотрудники (%d)</b>" % len(rows)]
    for r in rows:
        lines.append("• %s%s" % (esc(r["name"]), " ✓" if r["tg_id"] else ""))
    bot.reply_to(m, "\n".join(lines))

@bot.message_handler(commands=["все"])
def cmd_all(m):
    if not need_admin(m):
        return
    rows = q("SELECT id, name FROM staff ORDER BY id")
    lines = ["<b>Сводка по всем</b>"]
    for r in rows:
        off = [x["day"] for x in q("SELECT day FROM blocks WHERE staff_id=? AND kind='off' ORDER BY day", (r["id"],))]
        vac = [x["day"] for x in q("SELECT day FROM blocks WHERE staff_id=? AND kind='vac' ORDER BY day", (r["id"],))]
        dut = [x["day"] for x in q("SELECT day FROM duties WHERE staff_id=? ORDER BY day", (r["id"],))]
        lines.append("• <b>%s</b>: не может %d, отпуск %d, дежурств %d" % (esc(r["name"]), len(off), len(vac), len(dut)))
    bot.reply_to(m, "\n".join(lines))

@bot.message_handler(commands=["дежурство"])
def cmd_duty(m):
    if not need_admin(m):
        return
    arg = cmd_args(m)
    mm = re.match(r"^(.*?)\s*(\d.*)$", arg, re.S)
    name_part, dates_part = (mm.group(1), mm.group(2)) if mm else (arg, "")
    rows = find_staff(name_part)
    if len(rows) != 1:
        bot.reply_to(m, "Уточните фамилию: <code>/дежурство Обухов 20.01-25.01</code>")
        return
    days = _collect_days(dates_part.lower())
    if not days:
        bot.reply_to(m, "Укажите даты: <code>/дежурство Обухов 20.01-25.01</code>")
        return
    for d in days:
        execq("INSERT OR IGNORE INTO duties(staff_id, day) VALUES(?,?)", (rows[0]["id"], day_key(d)))
    bot.reply_to(m, "✅ <b>%s</b>: дежурство %s" % (esc(rows[0]["name"]), esc(fmt_days(days))))

@bot.message_handler(commands=["снять_дежурство"])
def cmd_unduty(m):
    if not need_admin(m):
        return
    arg = cmd_args(m)
    mm = re.match(r"^(.*?)\s*(\d.*)$", arg, re.S)
    name_part, dates_part = (mm.group(1), mm.group(2)) if mm else (arg, "")
    rows = find_staff(name_part)
    if len(rows) != 1:
        bot.reply_to(m, "Уточните фамилию: <code>/снять_дежурство Обухов 20.01</code>")
        return
    days = _collect_days(dates_part.lower()) if dates_part else []
    if days:
        n = 0
        for d in days:
            if q("SELECT 1 FROM duties WHERE staff_id=? AND day=?", (rows[0]["id"], day_key(d))):
                execq("DELETE FROM duties WHERE staff_id=? AND day=?", (rows[0]["id"], day_key(d)))
                n += 1
        bot.reply_to(m, "✅ <b>%s</b>: снято дежурств — %d" % (esc(rows[0]["name"]), n))
    else:
        n = q("SELECT COUNT(*) c FROM duties WHERE staff_id=? AND day>=?", (rows[0]["id"], today_iso()))[0]["c"]
        execq("DELETE FROM duties WHERE staff_id=? AND day>=?", (rows[0]["id"], today_iso()))
        bot.reply_to(m, "✅ <b>%s</b>: сняты все будущие дежурства (%d)" % (esc(rows[0]["name"]), n))

@bot.message_handler(commands=["удалить_немогу"])
def cmd_del_off(m):
    if not need_admin(m):
        return
    arg = cmd_args(m)
    mm = re.match(r"^(.*?)\s*(\d.*)$", arg, re.S)
    name_part, dates_part = (mm.group(1), mm.group(2)) if mm else (arg, "")
    rows = find_staff(name_part)
    if len(rows) != 1:
        bot.reply_to(m, "Уточните фамилию: <code>/удалить_немогу Валерий 02.01, 06.01</code>")
        return
    if dates_part:
        days = _collect_days(dates_part.lower())
        n = 0
        for d in days:
            if q("SELECT 1 FROM blocks WHERE staff_id=? AND day=? AND kind='off'", (rows[0]["id"], day_key(d))):
                execq("DELETE FROM blocks WHERE staff_id=? AND day=? AND kind='off'", (rows[0]["id"], day_key(d)))
                n += 1
        bot.reply_to(m, "✅ Удалено «не могу» у <b>%s</b>: %d" % (esc(rows[0]["name"]), n))
    else:
        n = q("SELECT COUNT(*) c FROM blocks WHERE staff_id=? AND kind='off'", (rows[0]["id"],))[0]["c"]
        execq("DELETE FROM blocks WHERE staff_id=? AND kind='off'", (rows[0]["id"],))
        bot.reply_to(m, "✅ Удалены все «не могу» у <b>%s</b> (%d)" % (esc(rows[0]["name"]), n))

@bot.message_handler(commands=["удалить_отпуск"])
def cmd_del_vac(m):
    if not need_admin(m):
        return
    arg = cmd_args(m)
    mm = re.match(r"^(.*?)\s*(\d.*)$", arg, re.S)
    name_part, dates_part = (mm.group(1), mm.group(2)) if mm else (arg, "")
    rows = find_staff(name_part)
    if len(rows) != 1:
        bot.reply_to(m, "Уточните фамилию: <code>/удалить_отпуск Иванов</code>")
        return
    if dates_part:
        days = _collect_days(dates_part.lower())
        n = 0
        for d in days:
            if q("SELECT 1 FROM blocks WHERE staff_id=? AND day=? AND kind='vac'", (rows[0]["id"], day_key(d))):
                execq("DELETE FROM blocks WHERE staff_id=? AND day=? AND kind='vac'", (rows[0]["id"], day_key(d)))
                n += 1
        bot.reply_to(m, "✅ Удалено дней отпуска у <b>%s</b>: %d" % (esc(rows[0]["name"]), n))
    else:
        n = q("SELECT COUNT(*) c FROM blocks WHERE staff_id=? AND kind='vac'", (rows[0]["id"],))[0]["c"]
        execq("DELETE FROM blocks WHERE staff_id=? AND kind='vac'", (rows[0]["id"],))
        bot.reply_to(m, "✅ Удалён отпуск <b>%s</b> (%d дн.)" % (esc(rows[0]["name"]), n))

@bot.message_handler(commands=["имя"])
def cmd_rename(m):
    if not need_admin(m):
        return
    parts = cmd_args(m).split("=", 1)
    if len(parts) != 2:
        bot.reply_to(m, "Формат: <code>/имя Валя = Валентина Петрова</code>")
        return
    rows = find_staff(parts[0])
    if len(rows) != 1:
        bot.reply_to(m, "Уточните, кого переименовать.")
        return
    new = parts[1].strip()
    if not new:
        bot.reply_to(m, "Пустое имя нельзя.")
        return
    execq("UPDATE staff SET name=? WHERE id=?", (new, rows[0]["id"]))
    bot.reply_to(m, "✅ Теперь это <b>%s</b>." % esc(new))

@bot.message_handler(commands=["удалить_сотрудника"])
def cmd_del_staff(m):
    if not need_admin(m):
        return
    rows = find_staff(cmd_args(m))
    if len(rows) != 1:
        bot.reply_to(m, "Уточните фамилию: <code>/удалить_сотрудника Валерий Обухов</code>")
        return
    r = rows[0]
    execq("DELETE FROM blocks WHERE staff_id=?", (r["id"],))
    execq("DELETE FROM duties WHERE staff_id=?", (r["id"],))
    execq("DELETE FROM staff WHERE id=?", (r["id"],))
    bot.reply_to(m, "✅ Удалён: <b>%s</b> (вместе с его записями)." % esc(r["name"]))

@bot.message_handler(commands=["админ"])
def cmd_admin(m):
    code = cmd_args(m).strip()
    if ADMIN_CODE and code == ADMIN_CODE:
        execq("INSERT OR IGNORE INTO admins(tg_id) VALUES(?)", (m.from_user.id,))
        bot.reply_to(m, "✅ Вы теперь админ.")
    else:
        bot.reply_to(m, "Неверный код.")

@bot.message_handler(commands=["привязать"])
def cmd_link_other(m):
    if not need_admin(m):
        return
    if not m.reply_to_message:
        bot.reply_to(m, "Ответьте этой командой на сообщение человека в группе: /привязать Фамилия")
        return
    arg = cmd_args(m)
    rows = find_staff(arg) if arg else []
    if len(rows) != 1:
        bot.reply_to(m, "Укажите одну фамилию из списка: <code>/привязать Обухов</code>")
        return
    target = m.reply_to_message.from_user
    r = rows[0]
    if r["tg_id"] == target.id:
        bot.reply_to(m, "Уже привязан: <b>%s</b>" % esc(r["name"]))
        return
    if r["tg_id"]:
        bot.reply_to(m, "Имя «%s» уже занято другим аккаунтом." % esc(r["name"]))
        return
    old = staff_by_tg(target.id)
    if old:
        execq("UPDATE staff SET name=? WHERE id=?", (r["name"], old["id"]))
        bot.reply_to(m, "✅ Аккаунт %s теперь записан как <b>%s</b> (строка переименована)."
                        % (esc(target.first_name or ""), esc(r["name"])))
    else:
        execq("UPDATE staff SET tg_id=? WHERE id=?", (target.id, r["id"]))
        bot.reply_to(m, "✅ Привязан: <b>%s</b> → %s" % (esc(r["name"]), esc(target.first_name or "")))

# ---------- веб: мини-апп ----------
def validate_init_data(init_data):
    if not init_data or not BOT_TOKEN:
        return None
    fields = dict(p.split("=", 1) for p in init_data.split("&") if "=" in p)
    dcs = "\n".join(sorted(p for p in init_data.split("&") if not p.startswith("hash=")))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, fields.get("hash", "")):
        return None
    try:
        return json.loads(urllib.parse.unquote(fields.get("user", "{}")))
    except Exception:
        return None

def month_data(y, m):
    days = []
    d = date(y, m, 1)
    while d.month == m:
        days.append({"d": d.day, "w": d.weekday()})
        d += timedelta(days=1)
    pref = "%04d-%02d" % (y, m)
    staff = []
    for r in q("SELECT id, name FROM staff ORDER BY id"):
        duty = [x["day"] for x in q("SELECT day FROM duties WHERE staff_id=? AND day LIKE ?", (r["id"], pref + "%"))]
        off = [x["day"] for x in q("SELECT day FROM blocks WHERE staff_id=? AND kind='off' AND day LIKE ?", (r["id"], pref + "%"))]
        vac = [x["day"] for x in q("SELECT day FROM blocks WHERE staff_id=? AND kind='vac' AND day LIKE ?", (r["id"], pref + "%"))]
        staff.append({"id": r["id"], "name": r["name"], "duty": duty, "off": off, "vac": vac})
    return {"year": y, "month": m, "days": days, "staff": staff}

def load_index_html(data):
    for p in ("index.html", "miniapp/index.html"):
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                s = f.read()
            return s.replace("/*__DATA__*/null", json.dumps(data, ensure_ascii=False))
    return None

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._send(200, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def do_GET(self):
        if self.path.startswith("/api/schedule"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            t = date.today()
            y = int(qs.get("y", [t.year])[0])
            m = int(qs.get("m", [t.month])[0])
            try:
                date(y, m, 1)
            except ValueError:
                return self._json({"error": "bad month"})
            self._json(month_data(y, m))
            return
        data = month_data(date.today().year, date.today().month)
        page = load_index_html(data)
        if page:
            self._send(200, page)
        else:
            self._send(404, "index.html не найден")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        if self.path == "/api/me":
            user = validate_init_data(body.get("initData", ""))
            if not user:
                return self._json({"ok": False, "admin": False})
            st = staff_by_tg(user.get("id", 0))
            return self._json({"ok": True, "admin": is_admin(user.get("id", 0)),
                               "name": st["name"] if st else user.get("first_name", "")})
        if self.path == "/api/set_duty":
            user = validate_init_data(body.get("initData", ""))
            if not user:
                return self._json({"ok": False, "error": "Откройте график из Telegram"})
            if not is_admin(user.get("id", 0)):
                return self._json({"ok": False, "error": "Назначать дежурства может только админ"})
            sid = int(body.get("staff_id", 0) or 0)
            day = str(body.get("day", ""))
            on = bool(body.get("on"))
            rows = q("SELECT * FROM staff WHERE id=?", (sid,))
            if not rows or not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
                return self._json({"ok": False, "error": "Неверные данные"})
            if on:
                b = q("SELECT kind FROM blocks WHERE staff_id=? AND day=?", (sid, day))
                if b:
                    k = "отпуск" if b[0]["kind"] == "vac" else "«не могу»"
                    return self._json({"ok": False,
                                       "error": "У %s на %s отмечено %s — сначала уберите запись (/удалить_немогу)"
                                                % (rows[0]["name"], day, k)})
                execq("INSERT OR IGNORE INTO duties(staff_id, day) VALUES(?,?)", (sid, day))
                return self._json({"ok": True, "on": True})
            execq("DELETE FROM duties WHERE staff_id=? AND day=?", (sid, day))
            return self._json({"ok": True, "on": False})
        self._send(404, '{"ok":false}', "application/json")

def run_web():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("miniapp: раздаю график на порту %d" % PORT, flush=True)
    srv.serve_forever()

def main():
    init_db()
    seed_staff()
    threading.Thread(target=run_web, daemon=True).start()
    print("bot: запущен", flush=True)
    bot.infinity_polling(skip_pending=True, timeout=30)

if __name__ == "__main__":
    main()
