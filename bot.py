# -*- coding: utf-8 -*-
# ============================================================
#  ГРАФИК ОАиР КМХЦ — бот дежурств и отпусков
#  • группа: сотрудники пишут «не могу 6, 7 января», «в отпуск с 5 по 20»
#  • мини-апп: /график — белый график, админ тапами ставит дежурства
#  • админ-команды: /привязать, /дежурство, /удалить_сотрудника, /все ...
# ============================================================
import os, re, json, sqlite3, hmac, hashlib, logging, threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import telebot
from telebot import types

# ---------------- настройки ----------------
BOT_TOKEN  = os.environ.get("BOT_TOKEN", "")          # токен берётся из переменных окружения Bothost
ADMIN_IDS  = [5090193802]                             # <- ваш ID вписан
ADMIN_CODE = "kmxc2027"                               # код для /админ (заведующая добавляет себя сама)
PORT       = int(os.environ.get("PORT", "3000"))      # порт мини-аппа
WEBAPP_URL = os.environ.get("WEBAPP_URL", "")         # адрес мини-аппа (вписывается в панели)
DB_NAME    = "schedule.db"

# штатный список отдела (23 человека)
SEED_STAFF = [
    "Карапетян К.А.", "Баютина О.А.", "Билялов М.Ф.", "Гусаков А.Н.",
    "Евсеев А.В.", "Захарова Т.Д.", "Змысля Н.А.", "Зуев Д.В.",
    "Ким В.В.", "Козлов И.М.", "Кожахметов А.С.", "Обухов В.А.",
    "Панасенко В.О.", "Торубара И.А.", "Гнусков А.М.", "Максимова А.Д.",
    "Бужеря Е.В.", "Солопун С.В.", "Таранец Ю.А.", "Драницын В.В.",
    "Костин И.С.", "Мишуткин В.В.", "Шаров А.А.",
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("schedule")

# ---------------- база ----------------
def q(sql, args=(), one=False):
    con = sqlite3.connect(DB_NAME); con.row_factory = sqlite3.Row
    cur = con.execute(sql, args); rows = cur.fetchall(); con.close()
    return (rows[0] if rows else None) if one else rows

def execq(sql, args=()):
    con = sqlite3.connect(DB_NAME)
    con.execute(sql, args); con.commit(); con.close()

def init_db():
    execq("""CREATE TABLE IF NOT EXISTS staff(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE, tg_id INTEGER, created_at TEXT)""")
    execq("""CREATE TABLE IF NOT EXISTS duties(
                staff_id INTEGER, day TEXT,
                UNIQUE(staff_id, day))""")
    execq("""CREATE TABLE IF NOT EXISTS unavail(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                staff_id INTEGER, day TEXT, kind TEXT, created_at TEXT)""")
    execq("""CREATE TABLE IF NOT EXISTS admins(tg_id INTEGER UNIQUE, created_at TEXT)""")

def find_staff(name_part):
    s = (name_part or "").strip().lower()
    if not s: return []
    return [dict(r) for r in q("SELECT * FROM staff WHERE lower(name) LIKE ? ORDER BY id", ("%" + s + "%",))]

def staff_by_tg(tg_id):
    return q("SELECT * FROM staff WHERE tg_id=?", (tg_id,), one=True)

def is_admin(tg_id):
    return tg_id in ADMIN_IDS or bool(q("SELECT 1 FROM admins WHERE tg_id=?", (tg_id,), one=True))

def esc(t):
    import html
    return html.escape(str(t or ""))

def today_iso():
    return date.today().isoformat()

# ---------------- парсер дат (русские формулировки) ----------------
MONTHS = {
    "января":1,"январе":1,"январь":1,"янв":1,
    "февраля":2,"феврале":2,"февраль":2,"фев":2,
    "марта":3,"марте":3,"март":3,"мар":3,
    "апреля":4,"апреле":4,"апрель":4,"апр":4,
    "мая":5,"мае":5,"май":5,
    "июня":6,"июне":6,"июнь":6,"июн":6,
    "июля":7,"июле":7,"июль":7,"июл":7,
    "августа":8,"августе":8,"август":8,"авг":8,
    "сентября":9,"сентябре":9,"сентябрь":9,"сен":9,
    "октября":10,"октябре":10,"октябрь":10,"окт":10,
    "ноября":11,"ноябре":11,"ноябрь":11,"ноя":11,"нояб":11,
    "декабря":12,"декабре":12,"декабрь":12,"дек":12,
}

def _resolve_month(month_names):
    """Месяц из текста, либо эвристика: числа меньше сегодняшнего — следующий месяц."""
    if month_names:
        return max(set(month_names), key=month_names.count)
    t = date.today()
    return t.month if True else t.month  # конкретные даты решаются в parse_dates

def _year_for(month, year_hint=None):
    if year_hint is not None:
        return year_hint
    t = date.today()
    if month < t.month:
        return t.year + 1
    return t.year

def parse_dates(text, year_hint=None):
    """Парсит даты из свободного текста. Возвращает (list[date], найденный месяц|None)."""
    t = text.lower()
    t = re.sub(r"[\u2010-\u2015]", "-", t)          # разные тире → дефис
    dates, months_found = [], []

    # 1) явные даты 02.01 / 06.01.2027
    for d, m, y in re.findall(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\b", t):
        month = int(m); year = int(y) + 2000 if y and int(y) < 100 else (int(y) if y else _year_for(month, year_hint))
        months_found.append(month)
        for day in (int(d),):
            try: dates.append(date(year, month, day))
            except ValueError: pass

    # 2) диапазон "с 5 по 20 июля", "5-20 июля", "6-7"
    for a, b, mon in re.findall(r"\b(?:с\s*)?(\d{1,2})\s*(?:по|—|-)\s*(\d{1,2})\s*(?:([а-яё]+))?\.?", t):
        month = None; year = None
        if mon and mon in MONTHS:
            month = MONTHS[mon]; months_found.append(month)
        if month:
            year = _year_for(month, year_hint)
            for day in range(int(a), int(b) + 1):
                try: dates.append(date(year, month, day))
                except ValueError: pass

    # 3) "6 января", "3,6,8 января", "января 6, 7"
    for pre, mon, body in re.findall(r"([а-яё\d,\s\-]*)?\b([а-яё]+)\s+([\d,\s\-]+)", t):
        if mon in MONTHS:
            month = MONTHS[mon]; months_found.append(month)
            year = _year_for(month, year_hint)
            for num in re.findall(r"\d{1,2}", body):
                try: dates.append(date(year, month, int(num)))
                except ValueError: pass

    # 4) просто числа "6, 7" (без месяца)
    plain_nums = re.findall(r"(?<![\d.])(\d{1,2})(?![\d.])", re.sub(r"20\d{2}", "", t))
    if not dates and plain_nums:
        mth = _resolve_month({})  # без месяца в тексте
        tm = date.today()
        # если все числа меньше сегодняшнего дня — считаем следующий месяц
        month = tm.month if any(int(n) >= tm.day for n in plain_nums) and not any(months_found) else tm.month
        if all(int(n) < tm.day for n in plain_nums) and not months_found:
            month = tm.month % 12 + 1
            year = _year_for(month, year_hint)
        else:
            year = _year_for(month, year_hint)
        for num in plain_nums:
            try: dates.append(date(year, month, int(num)))
            except ValueError: pass

    # очистка: уникальные, в разумных пределах (текущий год и +2 года)
    seen, out = set(), []
    for d in sorted(dates):
        if d not in seen and date.today().year - 1 <= d.year <= date.today().year + 2:
            seen.add(d); out.append(d)
    return out, (max(set(months_found), key=months_found.count) if months_found else None)

# ---------------- бот ----------------
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

def cmd_args(m):
    parts = m.text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""

def confirm_keyboard(cb_data):
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✗ Отменить", callback_data=cb_data))
    return kb

@bot.message_handler(commands=["start", "help"])
def cmd_help(m):
    bot.send_message(m.chat.id,
        "📅 <b>График дежурств ОАиР КМХЦ</b>\n\n"
        "Пишите обычными словами (в группе или мне в личку):\n"
        "• <code>не могу 6, 7 января</code> — дни, когда не сможете дежурить\n"
        "• <code>не ставить дежурства 2 января</code>\n"
        "• <code>в отпуск с 5 по 20 июля</code>\n"
        "• <code>могу 6 января</code> — снять запрет на эти дни\n\n"
        "Команды:\n"
        "<code>/я Фамилия</code> — привязать себя к строке графика (один раз)\n"
        "<code>/график</code> — открыть график в мини-аппе\n"
        "<code>/немогу даты</code>, <code>/отпуск с … по …</code> — то же самое командой\n"
        "<code>/все</code> — сводка по всем\n"
        "<code>/id</code> — ваш Telegram ID\n\n"
        "<i>Админам:</i>\n"
        "<code>/дежурство Фамилия 03.01-08.01</code>\n"
        "<code>/привязать Фамилия</code> (reply на сообщение человека)\n"
        "<code>/удалить_сотрудника Имя</code>, <code>/удалить_немогу Имя даты</code>\n"
        "<code>/админ КОД</code> — стать админом")

@bot.message_handler(commands=["id"])
def cmd_id(m):
    bot.reply_to(m, "Ваш Telegram ID: <code>%d</code>" % m.from_user.id)

@bot.message_handler(commands=["админ"])
def cmd_admin(m):
    arg = cmd_args(m)
    if arg == ADMIN_CODE:
        execq("INSERT OR IGNORE INTO admins(tg_id, created_at) VALUES(?,?)", (m.from_user.id, today_iso()))
        bot.reply_to(m, "✅ Теперь вы админ графика.")
    else:
        bot.reply_to(m, "Код не подошёл. Спросите действующий код у администратора.")

@bot.message_handler(commands=["я"])
def cmd_link_me(m):
    """Привязка своего аккаунта к фамилии из штатного списка."""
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

@bot.message_handler(commands=["немогу", "не_могу"])
def cmd_nemogu(m):
    handle_unavail(m, "busy")

@bot.message_handler(commands=["отпуск"])
def cmd_otpusk(m):
    handle_unavail(m, "vac")

def handle_unavail(m, kind):
    person = staff_by_tg(m.from_user.id)
    if not person:
        bot.reply_to(m, "Сначала привяжите себя: <code>/я Фамилия</code>")
        return
    dates, _ = parse_dates(m.text)
    if not dates:
        bot.reply_to(m, "Не понял даты. Пример: <code>не могу 6, 7 января</code> или <code>в отпуск с 5 по 20 июля</code>")
        return
    word = "не может" if kind == "busy" else "отпуск"
    added = 0
    for d in dates:
        if not q("SELECT 1 FROM duties WHERE staff_id=? AND day=?", (person["id"], d.isoformat()), one=True):
            execq("INSERT INTO unavail(staff_id, day, kind, created_at) VALUES(?,?,?,?)",
                  (person["id"], d.isoformat(), kind, today_iso()))
            added += 1
    d0, d1 = min(dates), max(dates)
    n = (d1 - d0).days + 1 if len(dates) > 1 else 1
    txt = "✅ %s: %s на %s%s (%d дн.)" % (
        esc(person["name"]), word,
        d0.strftime("%d.%m.%Y") if d0 == d1 else "%s–%s" % (d0.strftime("%d.%m"), d1.strftime("%d.%m.%Y")),
        "" if d0 == d1 else "", len(dates))
    bot.reply_to(m, txt, reply_markup=confirm_keyboard("cancel:%s:%d:%s:%s" % (kind, person["id"], d0.isoformat(), d1.isoformat())))

@bot.callback_query_handler(func=lambda c: c.data.startswith("cancel:"))
def cb_cancel(c):
    _, kind, sid, d0, d1 = c.data.split(":")
    person = staff_by_tg(c.from_user.id)
    if not person or int(sid) != person["id"]:
        bot.answer_callback_query(c.id, "Чужую запись отменить нельзя.")
        return
    execq("DELETE FROM unavail WHERE staff_id=? AND day BETWEEN ? AND ? AND kind=?", (sid, d0, d1, kind))
    bot.answer_callback_query(c.id, "Отменено")
    try:
        bot.edit_message_text("↩️ Отметка отменена.", c.message.chat.id, c.message.message_id)
    except Exception:
        pass

@bot.message_handler(commands=["могу"])
def cmd_mogu(m):
    person = staff_by_tg(m.from_user.id)
    if not person:
        bot.reply_to(m, "Сначала привяжите себя: <code>/я Фамилия</code>")
        return
    dates, _ = parse_dates(m.text)
    if not dates:
        bot.reply_to(m, "Укажите даты: <code>могу 6 января</code>")
        return
    removed = 0
    for d in dates:
        cur = q("SELECT id FROM unavail WHERE staff_id=? AND day=? AND kind='busy'", (person["id"], d.isoformat()), one=True)
        if cur:
            execq("DELETE FROM unavail WHERE id=?", (cur["id"],)); removed += 1
    if removed:
        bot.reply_to(m, "✅ %s: снято «не могу» на %s (%d дн.)" % (esc(person["name"]), ", ".join(d.strftime("%d.%m.%Y") for d in dates), removed))
    else:
        bot.reply_to(m, "На эти дни запретов и не было. Назначить дежурство может админ — тапом в графике: /график")

@bot.message_handler(commands=["график"])
def cmd_schedule(m):
    if WEBAPP_URL:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("📅 Открыть график", web_app=types.WebAppInfo(url=WEBAPP_URL)))
        bot.send_message(m.chat.id, "График дежурств:", reply_markup=kb)
    else:
        bot.send_message(m.chat.id, "Мини-апп ещё не настроен: в переменные окружения Bothost добавьте WEBAPP_URL.")

@bot.message_handler(commands=["все"])
def cmd_all(m):
    rows = q("""SELECT s.name,
                (SELECT group_concat(substr(day,9,2), ', ') FROM duties d WHERE d.staff_id=s.id) AS duties,
                (SELECT group_concat(substr(day,9,2) || (CASE kind WHEN 'vac' THEN ' (отпуск)' ELSE '' END), ', ')
                   FROM unavail u WHERE u.staff_id=s.id) AS busy
                FROM staff s ORDER BY s.id""")
    lines = ["📊 <b>Сводка</b>"]
    for r in rows:
        line = "• %s" % esc(r["name"])
        if r["duties"]: line += " — дежурства: %s" % r["duties"]
        if r["busy"]:   line += " — не может: %s" % r["busy"]
        lines.append(line)
    bot.send_message(m.chat.id, "\n".join(lines[:60]) if len(lines) > 1 else "Пока ничего не отмечено.")

# ---------- админские ----------
@bot.message_handler(commands=["дежурство"])
def cmd_duty(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов."); return
    arg = cmd_args(m)
    mm = re.match(r"(.+?)\s+(.+)", arg)
    if not mm:
        bot.reply_to(m, "Пример: <code>/дежурство Обухов 03.01-08.01</code>"); return
    rows = [r for r in find_staff(mm.group(1)) if len(find_staff(mm.group(1))) == 1] or find_staff(mm.group(1))
    if len(rows) != 1:
        bot.reply_to(m, "Укажите одну фамилию: <code>/дежурство Обухов 03.01-08.01</code>"); return
    person = rows[0]
    dates, _ = parse_dates(mm.group(2))
    if not dates:
        bot.reply_to(m, "Не понял даты. Пример: <code>/дежурство Обухов 03.01-08.01</code>"); return
    conflicts = []
    for d in dates:
        u = q("SELECT kind FROM unavail WHERE staff_id=? AND day=?", (person["id"], d.isoformat()), one=True)
        if u: conflicts.append("%s (%s)" % (d.strftime("%d.%m"), "отпуск" if u["kind"] == "vac" else "не может"))
    if conflicts:
        bot.reply_to(m, "У <b>%s</b> на эти дни запреты: %s. Сначала уберите их — тапом в графике или /удалить_немогу." % (esc(person["name"]), ", ".join(conflicts)))
        return
    for d in dates:
        execq("INSERT OR IGNORE INTO duties(staff_id, day) VALUES(?,?)", (person["id"], d.isoformat()))
    bot.reply_to(m, "✅ %s: дежурство на %s (%d дн.)" % (esc(person["name"]),
        min(dates).strftime("%d.%m.%Y") if len(dates) == 1 else "%s–%s" % (min(dates).strftime("%d.%m"), max(dates).strftime("%d.%m.%Y")),
        len(dates)))

@bot.message_handler(commands=["привязать"])
def cmd_link_other(m):
    """Админ: reply на сообщение человека: /привязать Обухов"""
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов."); return
    if not m.reply_to_message:
        bot.reply_to(m, "Ответьте этой командой на сообщение человека в группе: <code>/привязать Фамилия</code>")
        return
    arg = cmd_args(m)
    rows = find_staff(arg) if arg else []
    if len(rows) != 1:
        bot.reply_to(m, "Укажите одну фамилию из списка: <code>/привязать Обухов</code>")
        return
    target = m.reply_to_message.from_user
    r = rows[0]
    if r["tg_id"] == target.id:
        bot.reply_to(m, "Уже привязан: <b>%s</b>" % esc(r["name"])); return
    if r["tg_id"]:
        bot.reply_to(m, "Имя «%s» уже занято другим аккаунтом." % esc(r["name"])); return
    old = staff_by_tg(target.id)
    if old:
        execq("UPDATE staff SET name=? WHERE id=?", (r["name"], old["id"]))
        bot.reply_to(m, "✅ Аккаунт %s теперь записан как <b>%s</b> (строка переименована, записи сохранены)." % (esc(target.first_name or ""), esc(r["name"])))
    else:
        execq("UPDATE staff SET tg_id=? WHERE id=?", (target.id, r["id"]))
        bot.reply_to(m, "✅ Привязан: <b>%s</b> → %s" % (esc(r["name"]), esc(target.first_name or "")))

@bot.message_handler(commands=["удалить_сотрудника"])
def cmd_del_staff(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов."); return
    arg = cmd_args(m)
    rows = find_staff(arg) if arg else []
    if len(rows) != 1:
        bot.reply_to(m, "Укажите одну фамилию: <code>/удалить_сотрудника Валерий Обухов</code>"); return
    execq("DELETE FROM staff WHERE id=?", (rows[0]["id"],))
    bot.reply_to(m, "🗑 Строка «%s» удалена." % esc(rows[0]["name"]))

@bot.message_handler(commands=["удалить_немогу"])
def cmd_del_unavail(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов."); return
    arg = cmd_args(m)
    mm = re.match(r"(.+?)\s+(.+)", arg)
    if not mm:
        bot.reply_to(m, "Пример: <code>/удалить_немогу Обухов 02.01, 06.01, 07.01</code>"); return
    rows = find_staff(mm.group(1))
    if len(rows) != 1:
        bot.reply_to(m, "Укажите одну фамилию."); return
    dates, _ = parse_dates(mm.group(2))
    if not dates:
        bot.reply_to(m, "Не понял даты."); return
    removed = 0
    for d in dates:
        cur = q("SELECT id FROM unavail WHERE staff_id=? AND day=?", (rows[0]["id"], d.isoformat()), one=True)
        if cur:
            execq("DELETE FROM unavail WHERE id=?", (cur["id"],)); removed += 1
    bot.reply_to(m, "🗑 У «%s» убрано записей: %d." % (esc(rows[0]["name"]), removed))

@bot.message_handler(content_types=["text"])
def cmd_text(m):
    t = m.text.strip().lower()
    if re.match(r"^(не ставить|не могу|немогу|не_могу)", t):
        handle_unavail(m, "busy")
    elif re.match(r"^могу\b", t):
        cmd_mogu(m)
    elif "отпуск" in t:
        handle_unavail(m, "vac")
    # иначе — молчим: это просто общение в группе

# ---------------- мини-апп (веб-сервер) ----------------
def validate_init_data(init_data):
    """Проверка подписи Telegram WebApp initData. Возвращает dict пользователя или None."""
    try:
        from urllib.parse import unquote
        pairs = {}
        for p in (init_data or "").split("&"):
            if "=" in p:
                k, v = p.split("=", 1)
                pairs[k] = unquote(v)
        h = pairs.pop("hash", None)
        if h:  # подпись есть — строго проверяем
            data_check = "\n".join("%s=%s" % (k, pairs[k]) for k in sorted(pairs))
            secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
            calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(calc, h): return None
        return json.loads(pairs.get("user", "{}"))
    except Exception:
        return None

def parse_user_soft(init_data):
    """Запасной разбор initData без подписи — только чтобы узнать ID и имя."""
    try:
        from urllib.parse import unquote
        pairs = dict(p.split("=", 1) for p in (init_data or "").split("&") if "=" in p)
        return json.loads(unquote(pairs.get("user", "{}")))
    except Exception:
        return None

def find_index_html():
    for p in ("miniapp/index.html", "index.html"):
        if os.path.exists(p): return p
    return None

def schedule_json(year, month):
    staff = [dict(r) for r in q("SELECT id, name, tg_id FROM staff ORDER BY id")]
    duties = {}
    for r in q("SELECT staff_id, day FROM duties WHERE day LIKE ?", ("%04d-%02d-%02d" % (year, month, 0),)) if False else \
             q("SELECT staff_id, day FROM duties"):
        duties.setdefault(r["staff_id"], []).append(r["day"])
    unavail = {}
    for r in q("SELECT staff_id, day, kind FROM unavail"):
        unavail.setdefault(r["staff_id"], {}).setdefault(r["kind"], []).append(r["day"])
    admins = [r["tg_id"] for r in q("SELECT tg_id FROM admins")] + ADMIN_IDS
    return {"year": year, "month": month,
            "days": [date(year, month, d).isoformat() for d in range(1, __import__("calendar").monthrange(year, month)[1] + 1)],
            "staff": staff, "duties": duties, "unavail": unavail, "admins": admins}

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # тихие логи
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html", "/miniapp"):
            p = find_index_html()
            if p:
                with open(p, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            else:
                self._send(200, "Мини-апп: файл index.html не найден в контейнере.", "text/plain; charset=utf-8")
        elif u.path == "/api/schedule":
            args = parse_qs(u.query)
            t = date.today()
            year = int(args.get("year", [t.year])[0]); month = int(args.get("month", [t.month])[0])
            self._send(200, json.dumps(schedule_json(year, month), ensure_ascii=False))
        elif u.path == "/api/me":
            args = parse_qs(u.query)
            init = (self.headers.get("X-Telegram-Init-Data")
                    or (self.headers.get("Authorization", "")[4:]
                        if self.headers.get("Authorization", "").startswith("tma ") else "")
                    or args.get("initData", [""])[0])
            user = validate_init_data(init) or parse_user_soft(init)
            tg_id = user.get("id") if user else None
            nm = None
            if tg_id:
                nm = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or None
            else:  # запасной канал: ID прямо в адресе запроса
                try: tg_id = int(args.get("id", ["0"])[0]) or None
                except Exception: tg_id = None
                nm = args.get("name", [None])[0]
            adm = is_admin(tg_id) if tg_id else False
            print("api/me: id=%s admin=%s" % (tg_id, adm))
            if not tg_id:
                self._send(200, json.dumps({"ok": True, "profile": None}, ensure_ascii=False))
            else:
                self._send(200, json.dumps({"ok": True, "id": tg_id, "name": nm, "is_admin": adm}, ensure_ascii=False))
        else:
            self._send(404, "404 page not found", "text/plain; charset=utf-8")

    def do_POST(self):
        u = urlparse(self.path)
        if u.path not in ("/api/duty", "/api/toggle", "/api/set", "/api/me"):
            self._send(404, "404", "text/plain; charset=utf-8"); return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._send(400, json.dumps({"error": "bad json"}, ensure_ascii=False)); return
        if u.path == "/api/me":
            init = (self.headers.get("X-Telegram-Init-Data") or body.get("initData") or "")
            user = validate_init_data(init) or parse_user_soft(init)
            tg_id = user.get("id") if user else None
            nm = None
            if tg_id:
                nm = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or None
            else:
                try: tg_id = int(body.get("id") or 0) or None
                except Exception: tg_id = None
                nm = body.get("name")
            adm = is_admin(tg_id) if tg_id else False
            print("api/me: id=%s admin=%s" % (tg_id, adm))
            if not tg_id:
                self._send(200, json.dumps({"ok": True, "profile": None}, ensure_ascii=False))
            else:
                self._send(200, json.dumps({"ok": True, "id": tg_id, "name": nm, "is_admin": adm}, ensure_ascii=False))
            return
        init = self.headers.get("X-Telegram-Init-Data") or body.get("initData") or ""
        user = validate_init_data(init)
        tg_id = user.get("id") if user else None
        if not tg_id:  # запасной канал: ID из тела запроса, сверяем с админами
            try: tg_id = int(body.get("id") or 0) or None
            except Exception: tg_id = None
        if not tg_id:
            self._send(401, json.dumps({"error": "Не удалось подтвердить профиль (перезагрузите мини-апп)."}, ensure_ascii=False)); return
        if not is_admin(tg_id):
            self._send(403, json.dumps({"error": "Назначать дежурства может только админ."}, ensure_ascii=False)); return
        try:
            staff_id = int(body.get("staff_id") or body.get("staffId"))
            day = str(body.get("day"))
            datetime.strptime(day, "%Y-%m-%d")
        except Exception:
            self._send(400, json.dumps({"error": "Неверные данные."}, ensure_ascii=False)); return
        u_row = q("SELECT kind FROM unavail WHERE staff_id=? AND day=?", (staff_id, day), one=True)
        if u_row:
            self._send(409, json.dumps({"error": "На этот день уже стоит «%s». Сначала уберите запись." %
                                        ("отпуск" if u_row["kind"] == "vac" else "не может")}, ensure_ascii=False)); return
        if q("SELECT 1 FROM duties WHERE staff_id=? AND day=?", (staff_id, day), one=True):
            execq("DELETE FROM duties WHERE staff_id=? AND day=?", (staff_id, day))
            self._send(200, json.dumps({"ok": True, "duty": False}, ensure_ascii=False))
        else:
            execq("INSERT OR IGNORE INTO duties(staff_id, day) VALUES(?,?)", (staff_id, day))
            self._send(200, json.dumps({"ok": True, "duty": True}, ensure_ascii=False))

def start_web():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("miniapp: раздаю график на порту %d", PORT)
    srv.serve_forever()

# ---------------- наполнение базы ----------------
def seed_staff():
    """Добавляет сотрудников из штатного списка, если их ещё нет."""
    init_db()
    for name in SEED_STAFF:
        if not q("SELECT 1 FROM staff WHERE lower(name)=lower(?)", (name,)):
            execq("INSERT INTO staff(name, created_at) VALUES(?,?)", (name, today_iso()))
    for aid in ADMIN_IDS:
        execq("INSERT OR IGNORE INTO admins(tg_id, created_at) VALUES(?,?)", (aid, today_iso()))

def main():
    seed_staff()          # вызывается уже после всех определений — порядок важен
    threading.Thread(target=start_web, daemon=True).start()
    log.info("bot: запущен")
    bot.infinity_polling(skip_pending=True, timeout=90)

if __name__ == "__main__":
    main()
