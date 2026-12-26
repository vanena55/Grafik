# -*- coding: utf-8 -*-
# ============================================================
#  ГРАФИК ОАиР КМХЦ — бот дежурств и отпусков (сборка для группы)
#  • личка: кнопка «Открыть график» открывает мини-апп напрямую
#  • группа: та же команда присылает ссылку t.me/...?startapp=... —
#    мини-апп открывается от имени нажавшего (Telegram подписывает initData)
#  • сотрудники: тапают СВОЮ строку в мини-аппе («не могу»), пишут в чат
#  • админы: тапают любые строки, команды /дежурство, /привязать и т.д.
#  • база хранится в постоянной папке data/ и переживает деплои
# ============================================================
import os, re, json, sqlite3, hmac, hashlib, logging, threading, shutil, time, uuid
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote_plus

import telebot
from telebot import types

# ---------------- настройки ----------------
BOT_TOKEN  = os.environ.get("BOT_TOKEN", "")
ADMIN_IDS  = [5090193802]
ADMIN_CODE = "kmxc2027"
PORT       = int(os.environ.get("PORT", "3000"))
WEBAPP_URL = os.environ.get("WEBAPP_URL", "")

# --- отправка графика на почту (команды /почта и /отправить) ---
# SMTP_USER — это сам почтовый адрес, SMTP_PASS — «пароль приложения»
# (для Яндекса: id.yandex.ru → Безопасность → Пароли приложений)
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.yandex.ru")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
MAIL_FROM = os.environ.get("MAIL_FROM", "") or SMTP_USER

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

BOT_USERNAME = ""  # заполнится при старте через get_me()

# батчи кнопки «✗ Отменить»: bid -> {"kind", "staff_id", "days", "ts"} —
# отменяются только дни конкретного сообщения, живёт 24 часа в памяти
_BATCHES = {}


def _fmt_days(days):
    # «01.04, 02.04 …» → подряд идущие дни склеиваются в периоды: «01.04–20.04»
    ds = sorted(days)
    parts, i = [], 0
    while i < len(ds):
        j = i
        while j + 1 < len(ds) and (ds[j + 1] - ds[i]).days == j - i + 1:
            j += 1
        if j == i:
            parts.append(ds[i].strftime("%d.%m"))
        else:
            b = ds[j].strftime("%d.%m")
            if ds[j].year != ds[i].year:
                b += ds[j].strftime(".%Y")
            parts.append("%s–%s" % (ds[i].strftime("%d.%m"), b))
        i = j + 1
    return ", ".join(parts)

# ---------------- постоянное хранилище базы ----------------
def _pick_db_path():
    env = os.environ.get("DB_PATH", "")
    if env:
        return env
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = ["/app/data", os.path.join(script_dir, "data")]
    for d in candidates:
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".write_test")
            with open(probe, "w") as f: f.write("ok")
            os.remove(probe)
            return os.path.join(d, "schedule.db")
        except Exception:
            continue
    return os.path.join(script_dir, "schedule.db")

DB_NAME = _pick_db_path()

def _migrate_old_db():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    old = os.environ.get("DB_PATH", "") or os.path.join(script_dir, "schedule.db")
    if os.path.abspath(old) != os.path.abspath(DB_NAME) and os.path.exists(old) and not os.path.exists(DB_NAME):
        try:
            shutil.copy2(old, DB_NAME)
            log.info("db: старая база перенесена в %s", DB_NAME)
        except Exception as e:
            log.warning("db: не удалось перенести старую базу: %s", e)

# ---------------- база ----------------
def q(sql, args=(), one=False):
    con = sqlite3.connect(DB_NAME); con.row_factory = sqlite3.Row
    cur = con.execute(sql, args); rows = cur.fetchall(); con.close()
    return (rows[0] if rows else None) if one else rows

def execq(sql, args=()):
    con = sqlite3.connect(DB_NAME)
    cur = con.execute(sql, args); con.commit(); con.close()
    try:
        if not sql.strip().upper().startswith(("SELECT", "PRAGMA", "CREATE", "ALTER")):
            backup_soon()
    except Exception:
        pass
    return cur.rowcount

# ---------------- автокопии базы ----------------
# После каждого изменения (с паузой 30 с, чтобы не копировать на каждый тап)
# база сохраняется в data/backups:
#   schedule_latest.db      — последняя версия (перезаписывается)
#   schedule_ГГГГ-ММ-ДД.db  — срез на день (перезаписывается в течение дня)
# Хранятся последние 14 дней. Отправить копию в чат — /бэкап или /бэкап 2026-12-20.

def backup_dir():
    base = os.path.dirname(os.path.abspath(DB_NAME))
    d = os.path.join(base, "backups")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = os.path.join(os.getcwd(), "backups")
        os.makedirs(d, exist_ok=True)
    return d

def backup_now():
    try:
        d = backup_dir()
        src = DB_NAME if os.path.isabs(DB_NAME) else os.path.abspath(DB_NAME)
        tmp = os.path.join(d, ".tmp_backup.db")
        shutil.copyfile(src, tmp)
        shutil.copyfile(tmp, os.path.join(d, "schedule_latest.db"))
        shutil.copyfile(tmp, os.path.join(d, "schedule_%s.db" % today_iso()))
        try: os.remove(tmp)
        except Exception: pass
        keep = {(date.today() - timedelta(days=i)).isoformat() for i in range(14)}
        for fn in os.listdir(d):
            mm = re.match(r"schedule_(\d{4}-\d{2}-\d{2})\.db$", fn)
            if mm and mm.group(1) not in keep:
                try: os.remove(os.path.join(d, fn))
                except Exception: pass
        log.info("backup: копия сохранена в %s", d)
    except Exception as e:
        log.warning("backup: не удалось сохранить копию: %s", e)

_BACKUP_TIMER = None
def backup_soon(delay=30):
    global _BACKUP_TIMER
    if _BACKUP_TIMER:
        try: _BACKUP_TIMER.cancel()
        except Exception: pass
    _BACKUP_TIMER = threading.Timer(delay, backup_now)
    _BACKUP_TIMER.daemon = True
    try:
        _BACKUP_TIMER.start()
    except Exception:
        pass

def backup_loop():
    # раз в час проверяем, есть ли срез за сегодня; если нет — делаем
    while True:
        try:
            if not os.path.exists(os.path.join(backup_dir(), "schedule_%s.db" % today_iso())):
                backup_now()
        except Exception:
            pass
        time.sleep(3600)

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
    execq("""CREATE TABLE IF NOT EXISTS settings(key TEXT UNIQUE, value TEXT)""")
    # миграции для «замены» (дежурство за другого сотрудника)
    try: execq("ALTER TABLE staff ADD COLUMN cover INTEGER DEFAULT 0")
    except Exception: pass
    try: execq("ALTER TABLE duties ADD COLUMN cover_id INTEGER")
    except Exception: pass
    execq("""CREATE TABLE IF NOT EXISTS audit(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, actor TEXT, action TEXT, target TEXT, details TEXT)""")

def get_setting(key):
    r = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return r["value"] if r else None

def set_setting(key, value):
    execq("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, value))

def is_frozen():
    return get_setting("frozen") == "1"

def set_frozen(on):
    set_setting("frozen", "1" if on else "0")

FROZEN_MSG = "🔒 График заморожен администратором — изменения пока недоступны. Попробуйте позже."

def find_staff(name_part):
    # поиск фамилии без учёта регистра — корректно для кириллицы
    s = (name_part or "").strip().casefold()
    if not s: return []
    rows = [dict(r) for r in q("SELECT * FROM staff ORDER BY id")]
    hits = [r for r in rows if s in r["name"].casefold()]
    if not hits:
        tokens = [t for t in re.split(r"[\s.,]+", s) if t]
        hits = [r for r in rows if all(t in r["name"].casefold() for t in tokens)]
    return hits

def staff_by_tg(tg_id):
    return q("SELECT * FROM staff WHERE tg_id=?", (tg_id,), one=True)

def is_admin(tg_id):
    return tg_id in ADMIN_IDS or bool(q("SELECT 1 FROM admins WHERE tg_id=?", (tg_id,), one=True))

def esc(t):
    import html
    return html.escape(str(t or ""))

def today_iso():
    return date.today().isoformat()

# ---------------- журнал изменений ----------------
AUDIT_LABELS = {
    "duty_set": "➕ дежурство",
    "duty_del": "➖ дежурство снято",
    "busy_add": "➕ не может",
    "busy_del": "➖ «не может» снято",
    "vac_add": "➕ отпуск",
    "vac_del": "➖ отпуск снят",
    "vac2_add": "➕ доп. отпуск",
    "vac2_del": "➖ доп. отпуск снят",
    "unavail_del": "🗑 убраны записи",
    "staff_del": "🗑 сотрудник удалён",
    "clear": "🧹 очистка графика",
    "freeze": "🔒 заморозка графика",
    "unfreeze": "🔓 разморозка графика",
    "cover_set": "👥 дежурство за другого",
    "cover_flag": "🏷 строка «дежурит другой»",
}

def log_audit(actor_tg_id, action, target, details=""):
    # пишем тихо: журнал не должен ломать основной поток
    try:
        srow = staff_by_tg(actor_tg_id) if actor_tg_id else None
        actor = srow["name"] if srow else "ID %s" % (actor_tg_id or "?")
        ts = "%s %s" % (today_iso(), time.strftime("%H:%M"))
        execq("INSERT INTO audit(ts, actor, action, target, details) VALUES(?,?,?,?,?)",
              (ts, actor, action, target or "", details or ""))
    except Exception:
        pass

# ---------------- парсер дат ----------------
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
    if month_names:
        return max(set(month_names), key=month_names.count)
    return date.today().month

def _year_for(month, year_hint=None):
    if year_hint is not None:
        return year_hint
    t = date.today()
    if month < t.month:
        return t.year + 1
    return t.year

def parse_dates(text, year_hint=None):
    t = text.lower()
    t = re.sub(r"[\u2010-\u2015]", "-", t)
    dates, months_found = [], []

    for d, m, y in re.findall(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\b", t):
        month = int(m); year = int(y) + 2000 if y and int(y) < 100 else (int(y) if y else _year_for(month, year_hint))
        months_found.append(month)
        try: dates.append(date(year, month, int(d)))
        except ValueError: pass

    # диапазон между полными датами одного месяца: «03.01-08.01» -> 3..8 января
    for m in re.finditer(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s*-\s*(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", t):
        d1, m1, y1, d2, m2, y2 = m.groups()
        if m1 != m2:
            continue
        if y1 and y2:
            yy1 = int(y1) + (2000 if int(y1) < 100 else 0)
            yy2 = int(y2) + (2000 if int(y2) < 100 else 0)
            if yy1 != yy2:
                continue
        month = int(m1)
        year = int(y1) + 2000 if y1 and int(y1) < 100 else (int(y1) if y1 else _year_for(month, year_hint))
        for dd in range(int(d1), int(d2) + 1):
            try:
                dates.append(date(year, month, dd))
            except ValueError:
                pass

    # период «с ДД.ММ(.ГГГГ) по ДД.ММ(.ГГГГ)»: «с 1.04 по 20.04.2027»
    for m in re.finditer(r"\bс\s*(\d{1,2})(?:\.(\d{1,2})(?:\.(\d{2,4}))?)?\s+по\s+(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\b", t):
        d1, m1, y1, d2, m2, y2 = m.groups()
        try:
            def _yr(yg, mn):
                if yg:
                    yv = int(yg)
                    return yv + 2000 if yv < 100 else yv
                return _year_for(mn, year_hint)
            ms = int(m1) if m1 else int(m2)
            start = date(_yr(y1, ms), ms, int(d1))
            end = date(_yr(y2, int(m2)), int(m2), int(d2))
            if end < start:
                if not y2:
                    end = date(end.year + 1, int(m2), int(d2))
                else:
                    continue
            if (end - start).days > 62:
                continue
            months_found.append(ms)
            for i in range((end - start).days + 1):
                dates.append(start + timedelta(days=i))
        except ValueError:
            pass

    for a, b, mon in re.findall(r"\b(?:с\s*)?(\d{1,2})\s*(?:по|—|-)\s*(\d{1,2})\s*(?:([а-яё]+))?\.?", t):
        month = None
        if mon and mon in MONTHS:
            month = MONTHS[mon]; months_found.append(month)
        if month:
            year = _year_for(month, year_hint)
            for dd in range(int(a), int(b) + 1):
                try: dates.append(date(year, month, dd))
                except ValueError: pass

    for pre, mon, body in re.findall(r"([а-яё\d,\s\-]*)?\b([а-яё]+)\s+([\d,\s\-]+)", t):
        if mon in MONTHS:
            month = MONTHS[mon]; months_found.append(month)
            year = _year_for(month, year_hint)
            for num in re.findall(r"\d{1,2}", body):
                try: dates.append(date(year, month, int(num)))
                except ValueError: pass

    # числа ПЕРЕД месяцем: «20, 21 января», «12 числа декабря»
    for nums, mon in re.findall(r"(\d{1,2}(?:\s*[,и\-]\s*\d{1,2})*)\s+(?:числ[аоу]*\s+)?([а-яё]+)", t):
        if mon in MONTHS:
            month = MONTHS[mon]; months_found.append(month)
            year = _year_for(month, year_hint)
            for num in re.findall(r"\d{1,2}", nums):
                try:
                    dates.append(date(year, month, int(num)))
                except ValueError:
                    pass

    plain_nums = re.findall(r"(?<![\d.:])(\d{1,2})(?![\d.:])", re.sub(r"20\d{2}", "", t))
    if not dates and plain_nums:
        tm = date.today()
        if all(int(n) < tm.day for n in plain_nums) and not months_found:
            month = tm.month % 12 + 1
        else:
            month = _resolve_month([])
        year = _year_for(month, year_hint)
        for num in plain_nums:
            try: dates.append(date(year, month, int(num)))
            except ValueError: pass

    seen, out = set(), []
    for d in sorted(dates):
        if d not in seen and date.today().year - 1 <= d.year <= date.today().year + 2:
            seen.add(d); out.append(d)
    return out, (max(set(months_found), key=months_found.count) if months_found else None)

# ---------------- бот ----------------
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# кнопки под полем ввода (Reply-клавиатура: шлёт команды, работает в любом чате)
BTN_SCHEDULE = "📅 Открыть график"
BTN_ALL      = "📊 Сводка"
BTN_HELP     = "ℹ️ Помощь"

def main_keyboard():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(types.KeyboardButton(BTN_SCHEDULE), types.KeyboardButton(BTN_ALL))
    kb.row(types.KeyboardButton(BTN_HELP))
    return kb

def cmd_args(m):
    parts = m.text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""

def confirm_keyboard(cb_data):
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✗ Отменить", callback_data=cb_data))
    return kb

def apply_bot_commands():
    # меню команд — только латиница (ограничение Telegram), бот перезаписывает список сам
    try:
        bot.set_my_commands([
            types.BotCommand("start",     "помощь и список команд"),
            types.BotCommand("schedule",  "открыть график (мини-апп)"),
            types.BotCommand("unavail",   "не могу дежурить: даты"),
            types.BotCommand("available", "снять запрет: даты"),
            types.BotCommand("vacation",  "отпуск с … по …"),
            types.BotCommand("vacation2","доп. отпуск с … по …"),
            types.BotCommand("all",       "сводка по всем"),
            types.BotCommand("id",        "ваш Telegram ID"),
            types.BotCommand("backup",    "резервная копия базы"),
            types.BotCommand("cover",     "строки «дежурит другой» (админ)"),
            types.BotCommand("mail",      "адрес для графика на почту (админ)"),
            types.BotCommand("send",      "отправить график Excel на почту (админ)"),
        ])
        log.info("commands: меню обновлено")
    except Exception as e:
        log.warning("commands: не удалось обновить меню: %s", e)

@bot.message_handler(commands=["start", "help"])
def cmd_help(m):
    bot.send_message(m.chat.id,
        "📅 <b>График дежурств ОАиР КМХЦ</b>\n\n"
        "Пишите обычными словами (в группе или мне в личку):\n"
        "• <code>не могу 6, 7 января</code> — дни, когда не сможете дежурить\n"
        "• <code>в отпуск с 5 по 20 июля</code> или <code>с 1.04 по 20.04.2027</code>\n"
        "• <code>доп отпуск с 1 по 10 августа</code> — дополнительный отпуск\n"
        "• <code>могу 6 января</code> — снять запрет на эти дни\n\n"
        "Команды:\n"
        "<code>/я Фамилия</code> — привязать себя к строке графика (один раз)\n"
        "<code>/график</code> или кнопка «📅 Открыть график» — мини-апп\n"
        "<code>/немогу даты</code>, <code>/отпуск с … по …</code> — то же командой\n"
        "<code>/все</code> — сводка по всем\n"
        "<code>/id</code> — ваш Telegram ID\n\n"
        "<i>Админам:</i>\n"
        "<code>/дежурство Фамилия 03.01-08.01</code>\n"
        "<code>/привязать Фамилия</code> (reply на сообщение человека)\n"
        "<code>/удалить_сотрудника Имя</code>, <code>/удалить_немогу Имя даты</code>\n"
        "<code>/админ КОД</code> — стать админом\n"
        "<code>/бэкап</code> — скачать резервную копию базы (можно /бэкап 2026-12-20)\n"
        "<code>/замена</code> — строки, где под фамилией дежурит другой (админ)\n"
        "<code>/журнал [N]</code> — кто и когда менял график\n"
        "<code>/очистить [месяц год]</code> — очистить дежурства месяца (с подтверждением)\n"
        "<code>/заморозка</code> — запретить/разрешить изменения графика не-админам\n"
        "<code>/почта адрес</code> — куда присылать график\n"
        "<code>/отправить [месяц год]</code> — таблица графика на почту\n"
        "",
        reply_markup=main_keyboard())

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

@bot.message_handler(commands=["немогу", "не_могу", "unavail"])
def cmd_nemogu(m):
    handle_unavail(m, "busy")

def _kind_lbl(k):
    return {"busy": "не может", "vac": "отпуск", "vac2": "доп. отпуск"}.get(k, k)

def _dop_extra(text):
    # «доп», «доп.» или «дополнительно…» — значит дополнительный отпуск
    return bool(re.search(r"(?:^|[^а-яё])доп(?:[^а-яё]|$)|дополнит", text or ""))

@bot.message_handler(commands=["отпуск", "vacation", "vacation2", "допотпуск"])
def cmd_otpusk(m):
    cmdname = (m.text or "").strip().split()[0].split("@")[0].lower()
    if cmdname in ("/vacation2", "/допотпуск") or _dop_extra((cmd_args(m) or "").lower()):
        handle_unavail(m, "vac2")
    else:
        handle_unavail(m, "vac")

def handle_unavail(m, kind):
    if not is_admin(m.from_user.id) and is_frozen():
        bot.reply_to(m, FROZEN_MSG); return
    person = staff_by_tg(m.from_user.id)
    if not person:
        bot.reply_to(m, "Сначала привяжите себя: <code>/я Фамилия</code>")
        return
    dates, _ = parse_dates(m.text)
    if not dates:
        bot.reply_to(m, "Не понял даты. Пример: <code>не могу 6, 7 января</code>, <code>в отпуск с 5 по 20 июля</code> или <code>доп отпуск с 1 по 10 августа</code>")
        return
    word = {"busy": "не может", "vac": "отпуск", "vac2": "дополнительный отпуск"}[kind]
    inserted, existed, conflicts = [], [], []
    for d in sorted(dates):
        ds = d.isoformat()
        if q("SELECT 1 FROM duties WHERE staff_id=? AND day=?", (person["id"], ds), one=True):
            conflicts.append((d, "дежурство")); continue
        cur = q("SELECT kind FROM unavail WHERE staff_id=? AND day=? LIMIT 1", (person["id"], ds), one=True)
        if cur:
            if cur["kind"] == kind:
                existed.append(d)
            else:
                conflicts.append((d, _kind_lbl(cur["kind"])))
            continue
        execq("INSERT INTO unavail(staff_id, day, kind, created_at) VALUES(?,?,?,?)",
              (person["id"], ds, kind, today_iso()))
        inserted.append(d)
    if not inserted:
        bits = []
        if existed:
            bits.append("Эти дни уже отмечены: %s." % _fmt_days(existed))
        if conflicts:
            bits.append("Занято: %s." % ", ".join("%s — %s" % (d.strftime("%d.%m"), lbl) for d, lbl in conflicts))
        bot.reply_to(m, " ".join(bits) if bits else "Нечего записывать.")
        return
    parts = ["✅ <b>%s</b>: %s на %s (%d дн.)" % (esc(person["name"]), word, _fmt_days(inserted), len(inserted))]
    if existed:
        parts.append("Уже были отмечены: %s." % _fmt_days(existed))
    if conflicts:
        parts.append("Не трогаю (занято): %s." % ", ".join("%s — %s" % (d.strftime("%d.%m"), lbl) for d, lbl in conflicts))
    bid = uuid.uuid4().hex[:12]
    _BATCHES[bid] = {"kind": kind, "staff_id": person["id"], "days": [d.isoformat() for d in inserted], "ts": time.time()}
    log_audit(m.from_user.id, kind + "_add", person["name"], ", ".join(d.isoformat() for d in inserted))
    bot.reply_to(m, " ".join(parts), reply_markup=confirm_keyboard("cancel:%s:%d:%s" % (kind, person["id"], bid)))

@bot.callback_query_handler(func=lambda c: c.data.startswith("cancel:"))
def cb_cancel(c):
    parts = c.data.split(":")
    if len(parts) != 4:
        bot.answer_callback_query(c.id, "Запись устарела."); return
    _, kind, sid, bid = parts
    now = time.time()
    for k in [k for k, v in _BATCHES.items() if now - v["ts"] > 86400]:
        _BATCHES.pop(k, None)
    if not is_admin(c.from_user.id) and is_frozen():
        bot.answer_callback_query(c.id, FROZEN_MSG); return
    batch = _BATCHES.get(bid)
    person = staff_by_tg(c.from_user.id)
    if not person or not batch or batch["kind"] != kind or int(sid) != person["id"] or batch["staff_id"] != person["id"]:
        bot.answer_callback_query(c.id, "Чужую запись отменить нельзя.")
        return
    _BATCHES.pop(bid, None)
    n = 0
    for ds in batch["days"]:
        n += max(execq("DELETE FROM unavail WHERE staff_id=? AND day=? AND kind=?", (person["id"], ds, kind)), 0)
    log_audit(c.from_user.id, kind + "_del", person["name"], "отмена по кнопке: " + ", ".join(batch["days"]))
    bot.answer_callback_query(c.id, "Отменено: %d дн." % n)
    try:
        bot.edit_message_text("↩️ Отменено: %d дн. (только из этого сообщения)." % n, c.message.chat.id, c.message.message_id)
    except Exception:
        pass

@bot.message_handler(commands=["могу", "available"])
def cmd_mogu(m):
    if not is_admin(m.from_user.id) and is_frozen():
        bot.reply_to(m, FROZEN_MSG); return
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
        log_audit(m.from_user.id, "busy_del", person["name"], ", ".join(d.isoformat() for d in dates))
        bot.reply_to(m, "✅ %s: снято «не могу» на %s (%d дн.)" % (esc(person["name"]), ", ".join(d.strftime("%d.%m.%Y") for d in dates), removed))
    else:
        bot.reply_to(m, "На эти дни запретов и не было. Назначить дежурство может админ — тапом в графике: /график")

@bot.message_handler(commands=["график", "schedule"])
def cmd_schedule(m):
    if not WEBAPP_URL:
        bot.send_message(m.chat.id, "Мини-апп ещё не настроен: в переменные окружения Bothost добавьте WEBAPP_URL.")
        return
    kb = types.InlineKeyboardMarkup()
    if m.chat.type == "private":
        # в личке работает нативная web_app-кнопка с личным uid
        sep = "&" if "?" in WEBAPP_URL else "?"
        url = "%s%suid=%d" % (WEBAPP_URL, sep, m.from_user.id)
        kb.add(types.InlineKeyboardButton("📅 Открыть график", web_app=types.WebAppInfo(url=url)))
        bot.send_message(m.chat.id, "График дежурств:", reply_markup=kb)
    else:
        # в группах web_app-кнопки Telegram не поддерживает — шлём ссылку,
        # мини-апп откроется от имени того, кто нажал (по подписи initData)
        if BOT_USERNAME:
            url = "https://t.me/%s?startapp=schedule" % BOT_USERNAME
            kb.add(types.InlineKeyboardButton("📅 Открыть график", url=url))
            bot.send_message(m.chat.id, "График дежурств — кнопка откроет мини-апп от вашего имени:", reply_markup=kb)
        else:
            bot.send_message(m.chat.id, "Ссылка на мини-апп ещё не готова — подождите пару минут и повторите /график.")

@bot.message_handler(commands=["бэкап", "backup"])
def cmd_backup(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов."); return
    arg = cmd_args(m).strip()
    if arg and re.match(r"^\d{4}-\d{2}-\d{2}$", arg):
        p = os.path.join(backup_dir(), "schedule_%s.db" % arg)
        if not os.path.exists(p):
            bot.reply_to(m, "Копии за %s нет. Дневные копии хранятся 14 дней." % arg); return
        try:
            with open(p, "rb") as f:
                bot.send_document(m.chat.id, f, caption="Резервная копия базы за %s" % arg)
        except Exception as e:
            bot.reply_to(m, "Не удалось отправить копию: %s" % e)
        return
    backup_now()
    try:
        with open(DB_NAME, "rb") as f:
            bot.send_document(m.chat.id, f, caption="Резервная копия базы %s" % today_iso())
    except Exception as e:
        bot.reply_to(m, "Не удалось отправить копию: %s" % e)

@bot.message_handler(commands=["замена", "cover"])
def cmd_cover(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов."); return
    arg = cmd_args(m).strip()
    if not arg:
        rows = [dict(r) for r in q("SELECT id, name FROM staff WHERE cover=1 ORDER BY id")]
        if not rows:
            bot.reply_to(m, "Пока ни одна строка не помечена как «дежурит другой».\n\n/замена Фамилия вкл — пометить строку\n/замена Фамилия выкл — снять пометку")
            return
        bot.reply_to(m, "Строки «дежурит другой»:\n" + "\n".join("• " + r["name"] for r in rows) +
                     "\n\nТап по дежурству в такой строке: «ОК» — указать, кто дежурит; «Отмена» — снять дежурство.")
        return
    parts = arg.split()
    if len(parts) < 2 or parts[-1].lower() not in ("вкл", "выкл"):
        bot.reply_to(m, "Как пользоваться: /замена Фамилия вкл  или  /замена Фамилия выкл"); return
    on = parts[-1].lower() == "вкл"
    hits = find_staff(" ".join(parts[:-1]))
    if not hits:
        bot.reply_to(m, "Не нашёл сотрудника «%s» в списке." % arg); return
    if len(hits) > 1:
        bot.reply_to(m, "Уточните фамилию: " + ", ".join(h["name"] for h in hits)); return
    execq("UPDATE staff SET cover=? WHERE id=?", (1 if on else 0, hits[0]["id"]))
    log_audit(m.from_user.id, "cover_flag", hits[0]["name"], "вкл" if on else "выкл")
    if on:
        bot.reply_to(m, "🏷 Строка «%s» помечена: под этой фамилией дежурит кто-то другой.\nПри постановке дежурства бот спросит, кто именно — фамилию можно пропустить и указать позже." % hits[0]["name"])
    else:
        bot.reply_to(m, "Пометка со строки «%s» снята. Уже поставленные дежурства сохранены." % hits[0]["name"])

@bot.message_handler(commands=["журнал", "log"])
def cmd_journal(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Журнал изменений — только для админов."); return
    try:
        n = int(cmd_args(m) or 20)
    except Exception:
        n = 20
    n = max(1, min(n, 100))
    rows = q("SELECT ts, actor, action, target, details FROM audit ORDER BY id DESC LIMIT ?", (n,))
    if not rows:
        bot.reply_to(m, "Журнал пуст — изменений пока не было."); return
    lines = []
    for r in rows:
        lines.append("%s — %s: %s → %s%s" % (r["ts"], r["actor"],
                                              AUDIT_LABELS.get(r["action"], r["action"]),
                                              r["target"], (": " + r["details"]) if r["details"] else ""))
    bot.reply_to(m, "🕘 Журнал изменений (последние %d):\n\n%s" % (len(rows), "\n".join(lines)))

@bot.message_handler(commands=["очистить", "clear"])
def cmd_clear(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Очистка графика — только для админов."); return
    arg = cmd_args(m)
    month_ = date.today().month
    year_ = date.today().year
    if arg:
        mm = re.search(r"\b(20\d{2})\b", arg)
        if mm:
            year_ = int(mm.group(1))
            arg = arg.replace(mm.group(1), "")
        month_names = [MONTHS[w] for w in re.findall(r"[а-яё]+", arg.lower()) if w in MONTHS]
        if month_names:
            month_ = _resolve_month(month_names)
    n = q("SELECT COUNT(*) AS c FROM duties WHERE day LIKE ?",
          ("%04d-%02d-%%" % (year_, month_),), one=True)["c"]
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🗑 Да, очистить", callback_data="clear:%04d%02d" % (year_, month_)),
           types.InlineKeyboardButton("✕ Нет", callback_data="clearno:%04d%02d" % (year_, month_)))
    bot.reply_to(m, "⚠ Удалить ВСЕ дежурства за %s %d?\n«Не могу» и отпуска не тронутся.\nСейчас в этом месяце дежурств: %d." % (MONTH_NOM[month_ - 1], year_, n), reply_markup=kb)

@bot.callback_query_handler(func=lambda c: c.data.startswith("clearno:"))
def cb_clear_no(c):
    bot.answer_callback_query(c.id, "Отменено.")
    try:
        bot.edit_message_text("Очистка отменена — график не тронут.", c.message.chat.id, c.message.message_id)
    except Exception:
        pass

@bot.callback_query_handler(func=lambda c: c.data.startswith("clear:"))
def cb_clear(c):
    if not is_admin(c.from_user.id):
        bot.answer_callback_query(c.id, "Только для админов."); return
    parts = c.data.split(":")
    if len(parts) != 2 or not re.match(r"^\d{6}$", parts[1]):
        bot.answer_callback_query(c.id, "Запись устарела."); return
    year_, month_ = int(parts[1][:4]), int(parts[1][4:6])
    n = execq("DELETE FROM duties WHERE day LIKE ?", ("%04d-%02d-%%" % (year_, month_),))
    log_audit(c.from_user.id, "clear", "%04d-%02d" % (year_, month_), "удалено дежурств: %d" % n)
    bot.answer_callback_query(c.id, "Очищено: %d дежурств." % n)
    try:
        bot.edit_message_text("🧹 Очищено дежурств за %s %d: %d.\n(запись в /журнал)" % (MONTH_NOM[month_ - 1], year_, n), c.message.chat.id, c.message.message_id)
    except Exception:
        pass

@bot.message_handler(commands=["заморозка", "freeze"])
def cmd_freeze(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Заморозка графика — только для админов."); return
    kb = types.InlineKeyboardMarkup()
    if is_frozen():
        kb.add(types.InlineKeyboardButton("🔓 Разморозить", callback_data="freeze:0"))
        bot.reply_to(m, "🔒 График заморожен: сотрудники не могут вносить изменения.\nРазморозить?", reply_markup=kb)
    else:
        kb.add(types.InlineKeyboardButton("🔒 Заморозить", callback_data="freeze:1"))
        bot.reply_to(m, "График открыт. Заморозить?\nДо разморозки менять график смогут только админы.", reply_markup=kb)

@bot.callback_query_handler(func=lambda c: c.data.startswith("freeze:"))
def cb_freeze(c):
    if not is_admin(c.from_user.id):
        bot.answer_callback_query(c.id, "Только для админов."); return
    val = c.data.split(":")[1] == "1"
    set_frozen(val)
    log_audit(c.from_user.id, "freeze" if val else "unfreeze", "график", "")
    bot.answer_callback_query(c.id, "Заморожено." if val else "Разморожено.")
    try:
        bot.edit_message_text("🔒 График заморожен: меняют только админы.\nВключить/выключить — кнопка в мини-аппе или /заморозка." if val
                              else "🔓 График открыт — все снова могут вносить изменения.",
                              c.message.chat.id, c.message.message_id)
    except Exception:
        pass

# ---------- отправка графика на почту ----------
MAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MONTH_NOM = ["январь", "февраль", "март", "апрель", "май", "июнь",
             "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]

def _load_calendar():
    # производственный календарь читаем из мини-аппа (index.html) — единый источник
    try:
        p = find_index_html()
        if not p:
            return {}, set()
        src = open(p, encoding="utf-8").read()
        hol = {}
        mm = re.search(r"const HOLIDAYS = \{(.*?)\};", src, re.S)
        if mm:
            for yy, body in re.findall(r"(\d{4}): \[([^\]]*)\]", mm.group(1)):
                hol[int(yy)] = set(re.findall(r"\d{4}-\d{2}-\d{2}", body))
        mm = re.search(r"const WORK_SAT = \{(.*?)\};", src, re.S)
        work_sat = set(re.findall(r"\d{4}-\d{2}-\d{2}", mm.group(1))) if mm else set()
        return hol, work_sat
    except Exception:
        return {}, set()

_TABLE_CSS = [
    "<!doctype html><html><head><meta charset='utf-8'>",
    "<meta name='viewport' content='width=device-width, initial-scale=1'>",
    "<style>",
    "body{font-family:Arial,Helvetica,sans-serif;margin:10px}",
    ".sc{overflow-x:auto;border:1px solid #333}",
    "table{border-collapse:collapse;font-size:11px}",
    "th,td{border:1px solid #666;min-width:26px;height:20px;text-align:center;padding:1px 2px}",
    "th{font-weight:bold;background:#fff}",
    "th .dd{font-size:11px}",
    "th .mm{font-size:9px;color:#555}",
    "th.off,.off{background:#d9d9d9}",
    "th.off .dd{color:#777}",
    ".vrng{min-width:220px;text-align:left;padding:3px 6px;white-space:nowrap}",
    ".name{min-width:120px;text-align:left;white-space:nowrap;font-weight:bold;background:#f5f5f5}",
    ".duty{background:#b7e1a1;font-weight:bold}",
    ".vac{background:#ffe9a8;font-weight:bold}",
    ".sum{font-weight:bold;background:#f5f5f5;min-width:34px}",
    ".cnt{background:#eef3fb;color:#345;font-size:10px}",
    "h1{font-size:16px;margin:6px 0}",
    ".legend{font-size:12px;color:#444;margin:4px 0 10px}",
    "h2{font-size:14px}",
    "button.noprint{margin:2px 0 8px;padding:6px 14px;font-size:13px;border:1px solid #666;border-radius:8px;background:#fff;cursor:pointer}",
    "@media print{",
    "@page{size:A4 landscape;margin:8mm}",
    "body{margin:0}",
    ".noprint{display:none}",
    ".sc{overflow:visible;border:1px solid #666}",
    "table{font-size:8pt}",
    "th,td{min-width:20px;height:16px;padding:0 1px}",
    "}",
]

def _sched_common(year, month):
    # общая база для обеих таблиц; календарь — единый источник из index.html
    import calendar as _cal
    hol, work_sat = _load_calendar()
    ndays = _cal.monthrange(year, month)[1]
    def off(ds):
        d = date.fromisoformat(ds)
        if ds in work_sat:
            return False
        return d.weekday() >= 5 or ds in hol.get(d.year, set())
    workdays = sum(0 if off("%04d-%02d-%02d" % (year, month, d)) else 1 for d in range(1, ndays + 1))
    norm = ("%.1f" % round(workdays * 7.8, 1)).replace(".", ",")
    staff = [dict(r) for r in q("SELECT id, name FROM staff ORDER BY id")]
    duty, unav = {}, {}
    for r in q("SELECT staff_id, day FROM duties"):
        duty.setdefault(r["staff_id"], set()).add(r["day"])
    for r in q("SELECT staff_id, day, kind FROM unavail"):
        unav.setdefault(r["staff_id"], {}).setdefault(r["kind"], set()).add(r["day"])
    return ndays, off, norm, staff, duty, unav

def _vac_ranges(staff, unav, year, month):
    out = []
    for s in staff:
        days = sorted(int(x[8:10]) for x in unav.get(s["id"], {}).get("vac", ())
                      if x[:7] == "%04d-%02d" % (year, month))
        i = 0
        while i < len(days):
            j = i
            while j + 1 < len(days) and days[j + 1] == days[j] + 1:
                j += 1
            if j == i:
                out.append("<li>%s — %s</li>" % (esc(s["name"]), "%02d.%02d" % (days[i], month)))
            else:
                out.append("<li>%s — с %s по %s (%d дн.)</li>"
                           % (esc(s["name"]), "%02d.%02d" % (days[i], month), "%02d.%02d" % (days[j], month), j - i + 1))
            i = j + 1
    return out

def _day_header(year, ndays, month, off):
    head = []
    for d in range(1, ndays + 1):
        ds = "%04d-%02d-%02d" % (year, month, d)
        head.append('<th class="%s"><div class="dd">%d</div><div class="mm">%d</div></th>'
                    % ("off" if off(ds) else "", d, month))
    return head

def duty_hours(ds):
    # часы дежурства: 16 — будний день, 17 — пятница, 24 — выходной/праздник
    # (производственный календарь — единый источник из miniapp/index.html)
    hol, work_sat = _load_calendar()
    d = date.fromisoformat(ds)
    is_off = (d.weekday() >= 5 and ds not in work_sat) or ds in hol.get(d.year, set())
    if is_off:
        return 24
    return 17 if d.weekday() == 4 else 16

def schedule_duties_html(year, month):
    # график дежурств: как бумажная таблица; отметки «не могу» НЕ наносятся
    ndays, off, norm, staff, duty, unav = _sched_common(year, month)
    flagged = {r["id"]: bool(r["cover"]) for r in q("SELECT id, cover FROM staff")}
    covers = {}
    for r in q("SELECT staff_id, day, cover_id FROM duties WHERE cover_id NOT NULL"):
        cn = q("SELECT name FROM staff WHERE id=?", (r["cover_id"],), one=True)
        covers[(r["staff_id"], r["day"])] = cn["name"] if cn else "?"
    def cell(sid, ds):
        if ds in duty.get(sid, ()):
            mark = "*" if flagged.get(sid) else ""
            return '<td class="duty">%s</td>' % (("%.1f" % duty_hours(ds)).replace(".", ",") + mark)
        if ds in unav.get(sid, {}).get("vac", ()):
            return '<td class="vac">о</td>'
        return '<td class="off"></td>' if off(ds) else "<td></td>"
    head = _day_header(year, ndays, month, off)
    rows, total_cnt = [], {}
    for s in staff:
        hours = 0
        cells = []
        for d in range(1, ndays + 1):
            ds = "%04d-%02d-%02d" % (year, month, d)
            cells.append(cell(s["id"], ds))
            if ds in duty.get(s["id"], ()):
                hours += duty_hours(ds)
                total_cnt[d] = total_cnt.get(d, 0) + 1
        rows.append('<tr><td class="name">%s</td>%s<td class="sum">%d</td></tr>'
                    % (esc(s["name"]), "".join(cells), hours))
    summary = "".join('<td class="cnt">%d</td>' % total_cnt.get(d, 0) for d in range(1, ndays + 1))
    vac_rows = _vac_ranges(staff, unav, year, month)
    title = "Дежурства медперсонала ОАиР КМХЦ на %s %d (норма %s ч)" % (MONTH_NOM[month - 1].upper(), year, norm)
    html = list(_TABLE_CSS)
    html += [
        "<title>%s</title>" % esc(title),
        "</style></head><body>",
        "<h1>%s</h1>" % esc(title),
        "<div class='legend'>Обозначения: 24,0/17,0/16,0 — дежурство (часы: выходной/праздник, пятница, будний); * — дежурство за другого сотрудника; о — отпуск; серым выделены выходные и праздники. Отметки «не могу» на этот график не наносятся — их видно в мини-аппе. Нижняя строка — сколько человек дежурят в этот день. Таблицу можно листать вбок.</div>",
        "<button class='noprint' onclick='window.print()'>🖨 Печать</button>",
        "<div class='sc'><table><tr><th class='name'>ФИО</th>%s<th>Часы</th></tr>" % "".join(head),
        "".join(rows),
        '<tr><td class="name cnt" style="font-weight:normal">Дежурят, чел.</td>%s<td class="sum cnt"> </td></tr>' % summary,
        "</table></div>",
    ]
    if vac_rows:
        html += ["<h2>Отпуска в этом месяце</h2><ul>%s</ul>" % "".join(vac_rows)]
    note_rows = []
    for s in staff:
        if not flagged.get(s["id"]):
            continue
        dlist = sorted(x for x in duty.get(s["id"], ()) if x[:7] == "%04d-%02d" % (year, month))
        if not dlist:
            continue
        items = []
        for ds in dlist:
            who = covers.get((s["id"], ds))
            items.append("%s.%s — %s" % (ds[8:10], ds[5:7], who if who else "кто — уточняется"))
        note_rows.append("<li><b>%s</b>: %s</li>" % (esc(s["name"]), "; ".join(items)))
    if note_rows:
        html += ["<h2>Дежурства за других сотрудников</h2><ul>%s</ul>" % "".join(note_rows)]
    html += ["</body></html>"]
    return "\n".join(html), None

def schedule_vacations_html(year, month):
    # график отпусков: ФИО | основной отпуск | дополнительный отпуск
    ndays, off, norm, staff, duty, unav = _sched_common(year, month)
    def ranges(sid, kind):
        days = sorted(int(x[8:10]) for x in unav.get(sid, {}).get(kind, ())
                      if x[:7] == "%04d-%02d" % (year, month))
        out = []
        i = 0
        while i < len(days):
            j = i
            while j + 1 < len(days) and days[j + 1] == days[j] + 1:
                j += 1
            if j == i:
                out.append("%02d.%02d" % (days[i], month))
            else:
                out.append("с %s по %s (%d дн.)" % ("%02d.%02d" % (days[i], month),
                                                    "%02d.%02d" % (days[j], month), j - i + 1))
            i = j + 1
        return "; ".join(out)
    rows, tot_main, tot_extra = [], 0, 0
    for s in staff:
        main, extra = ranges(s["id"], "vac"), ranges(s["id"], "vac2")
        dm = sum(1 for x in unav.get(s["id"], {}).get("vac", ()) if x[:7] == "%04d-%02d" % (year, month))
        de = sum(1 for x in unav.get(s["id"], {}).get("vac2", ()) if x[:7] == "%04d-%02d" % (year, month))
        tot_main += dm; tot_extra += de
        rows.append('<tr><td class="name">%s</td><td class="vrng">%s</td><td class="vrng">%s</td></tr>'
                    % (esc(s["name"]), esc(main) if main else "—", esc(extra) if extra else "—"))
    title = "График отпусков ОАиР КМХЦ на %s %d" % (MONTH_NOM[month - 1].upper(), year)
    html = list(_TABLE_CSS)
    html += [
        "<title>%s</title>" % esc(title),
        "</style></head><body>",
        "<h1>%s</h1>" % esc(title),
        "<div class='legend'>Основной и дополнительный отпуск в этом месяце; «—» — отпуска нет. Даты задаются в чате: «в отпуск с 5 по 20 июля» — основной, «доп отпуск с 1 по 10 августа» — дополнительный.</div>",
        "<button class='noprint' onclick='window.print()'>🖨 Печать</button>",
        "<div class='sc'><table><tr><th class='name'>ФИО</th><th class='vrng'>Основной отпуск</th><th class='vrng'>Дополнительный отпуск</th></tr>",
        "".join(rows),
        "</table></div>",
        "<div class='legend'>Всего в этом месяце: основной — %d дн., дополнительный — %d дн.</div>" % (tot_main, tot_extra),
    ]
    html += ["</body></html>"]
    return "\n".join(html), None

def send_mail(to, subject, text, attachments):
    # attachments: список кортежей (имя файла, байты, maintype, subtype)
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["From"] = MAIL_FROM
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    for fname, data, maintype, subtype in attachments:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=fname)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.login(SMTP_USER, SMTP_PASS)
        s.send_message(msg)

@bot.message_handler(commands=["почта", "mail"])
def cmd_mail(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов."); return
    arg = cmd_args(m).strip()
    if not arg:
        cur = get_setting("mail_to")
        bot.reply_to(m, ("График присылаю на: %s\nЗаменить: <code>/почта новый@адрес</code>" % cur) if cur
                     else "Адрес ещё не задан. Пример: <code>/почта ivanov@mail.ru</code>")
        return
    if not MAIL_RE.match(arg):
        bot.reply_to(m, "Не похоже на адрес. Пример: <code>/почта ivanov@mail.ru</code>")
        return
    set_setting("mail_to", arg)
    bot.reply_to(m, "✅ Сохранено. График будет приходить на: %s" % arg)

@bot.message_handler(commands=["отправить", "send"])
def cmd_send(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов."); return
    to = get_setting("mail_to")
    if not to:
        bot.reply_to(m, "Сначала задайте адрес: <code>/почта имя@домен.ru</code>")
        return
    if not (SMTP_USER and SMTP_PASS):
        bot.reply_to(m, "Почта не подключена. Добавьте в переменные окружения Bothost:\n"
                        "<code>SMTP_USER</code> — почтовый ящик (например, <code>grafik@yandex.ru</code>)\n"
                        "<code>SMTP_PASS</code> — пароль приложения (не обычный пароль!)")
        return
    arg = cmd_args(m).lower().strip()
    year_, month_ = date.today().year, date.today().month
    if arg:
        mm = re.search(r"\b(20\d{2})\b", arg)
        if mm:
            year_ = int(mm.group(1))
        month_word = None
        for w in re.split(r"[\s,.]+", arg):
            if w in MONTHS:
                month_word = MONTHS[w]; break
        if month_word:
            month_ = month_word
        else:
            for w in re.split(r"[\s,.]+", arg):
                if w.isdigit() and 1 <= int(w) <= 12:
                    month_ = int(w); break
    try:
        d_html, err1 = schedule_duties_html(year_, month_)
        v_html, err2 = schedule_vacations_html(year_, month_)
    except Exception as e:
        d_html = v_html = None
        err1 = "Не удалось сформировать таблицы: %s" % e
        err2 = None
    err = err1 or err2
    if err:
        bot.reply_to(m, err); return
    mn = MONTH_NOM[month_ - 1]
    try:
        send_mail(to, "График дежурств и отпусков ОАиР КМХЦ — %s %d" % (mn, year_),
                  "В письме два вложения:\n"
                  "1. График дежурств за %s %d — сетка по дням и часы каждого.\n"
                  "2. График отпусков за %s %d.\n\n"
                  "Файлы открываются в браузере, таблицы можно листать вбок.\n\n"
                  "Это письмо бота «График ОАиР КМХЦ»." % (mn, year_, mn, year_),
                  [("График дежурств_%04d-%02d.html" % (year_, month_), d_html.encode("utf-8"), "text", "html"),
                   ("График отпусков_%04d-%02d.html" % (year_, month_), v_html.encode("utf-8"), "text", "html")])
    except Exception as e:
        bot.reply_to(m, "Не удалось отправить письмо: %s" % e)
        return
    bot.reply_to(m, "✅ Отправил на %s два файла: график дежурств и график отпусков за %s %d." % (to, mn, year_))

@bot.message_handler(commands=["все", "all"])
def cmd_all(m):
    rows = q("""SELECT s.name,
                (SELECT group_concat(substr(day,9,2), ', ') FROM duties d WHERE d.staff_id=s.id) AS duties,
                (SELECT group_concat(substr(day,9,2) || (CASE kind WHEN 'vac' THEN ' (отпуск)' WHEN 'vac2' THEN ' (доп. отпуск)' ELSE '' END), ', ')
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
    rows = find_staff(mm.group(1))
    if len(rows) != 1:
        bot.reply_to(m, "Укажите одну фамилию: <code>/дежурство Обухов 03.01-08.01</code>"); return
    person = rows[0]
    dates, _ = parse_dates(mm.group(2))
    if not dates:
        bot.reply_to(m, "Не понял даты. Пример: <code>/дежурство Обухов 03.01-08.01</code>"); return
    conflicts = []
    for d in dates:
        u = q("SELECT kind FROM unavail WHERE staff_id=? AND day=?", (person["id"], d.isoformat()), one=True)
        if u: conflicts.append("%s (%s)" % (d.strftime("%d.%m"), _kind_lbl(u["kind"])))
    if conflicts:
        bot.reply_to(m, "У <b>%s</b> на эти дни запреты: %s. Сначала уберите их — тапом в графике или /удалить_немогу." % (esc(person["name"]), ", ".join(conflicts)))
        return
    added = []
    for d in dates:
        ds = d.isoformat()
        if q("SELECT 1 FROM duties WHERE staff_id=? AND day=?", (person["id"], ds), one=True):
            continue
        execq("INSERT INTO duties(staff_id, day) VALUES(?,?)", (person["id"], ds))
        added.append(d)
    if not added:
        bot.reply_to(m, "Эти дежурства уже назначены: <b>%s</b>." % esc(person["name"]))
        return
    day_str = _fmt_days(added) if len(added) <= 5 else "%s–%s" % (min(added).strftime("%d.%m"), max(added).strftime("%d.%m.%Y"))
    log_audit(m.from_user.id, "duty_set", person["name"], ", ".join(d.isoformat() for d in added))
    bot.reply_to(m, "✅ <b>%s</b>: дежурство на %s (%d дн.)" % (esc(person["name"]), day_str, len(added)))

@bot.message_handler(commands=["привязать"])
def cmd_link_other(m):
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
    log_audit(m.from_user.id, "staff_del", rows[0]["name"], "")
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
    if removed:
        log_audit(m.from_user.id, "unavail_del", rows[0]["name"], "убрано записей: %d" % removed)
    bot.reply_to(m, "🗑 У «%s» убрано записей: %d." % (esc(rows[0]["name"]), removed))

@bot.message_handler(content_types=["text"])
def cmd_text(m):
    t = m.text.strip().lower()
    if t == BTN_SCHEDULE.lower():
        cmd_schedule(m); return
    if t == BTN_ALL.lower():
        cmd_all(m); return
    if t in (BTN_HELP.lower(), "помощь"):
        cmd_help(m); return
    if re.match(r"^(не ставить|не могу|немогу|не_могу)", t):
        handle_unavail(m, "busy")
    elif re.match(r"^могу\b", t):
        cmd_mogu(m)
    elif "отпуск" in t:
        handle_unavail(m, "vac2" if _dop_extra(t) else "vac")
    # иначе — молчим: это просто общение в группе

# ---------------- мини-апп (веб-сервер) ----------------
def validate_init_data(init_data):
    # проверка подписи Telegram WebApp initData; возвращает dict пользователя или None
    try:
        pairs = dict(p.split("=", 1) for p in init_data.split("&"))
        h = pairs.pop("hash", None)
        if not h: return None
        pairs = {k: unquote_plus(v) for k, v in pairs.items()}
        data_check = "\n".join("%s=%s" % (k, pairs[k]) for k in sorted(pairs))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, h): return None
        return json.loads(pairs.get("user", "{}"))
    except Exception:
        return None

def find_index_html():
    for p in ("miniapp/index.html", "index.html", "data/index.html"):
        if os.path.exists(p): return p
    return None

def schedule_json(year, month):
    staff = [dict(r) for r in q("SELECT id, name, tg_id, cover FROM staff ORDER BY id")]
    duties = {}
    for r in q("SELECT staff_id, day FROM duties"):
        duties.setdefault(r["staff_id"], []).append(r["day"])
    cover = {}
    for r in q("SELECT staff_id, day, cover_id FROM duties WHERE cover_id NOT NULL"):
        cn = q("SELECT name FROM staff WHERE id=?", (r["cover_id"],), one=True)
        cover.setdefault(r["staff_id"], {})[r["day"]] = cn["name"] if cn else "?"
    unavail = {}
    for r in q("SELECT staff_id, day, kind FROM unavail"):
        unavail.setdefault(r["staff_id"], {}).setdefault(r["kind"], []).append(r["day"])
    admins = [r["tg_id"] for r in q("SELECT tg_id FROM admins")] + ADMIN_IDS
    import calendar
    return {"year": year, "month": month,
            "days": [date(year, month, d).isoformat() for d in range(1, calendar.monthrange(year, month)[1] + 1)],
            "staff": staff, "duties": duties, "unavail": unavail, "cover": cover, "admins": admins}

def extract_uid(body, query_string=""):
    # достаёт uid из тела запроса или адресной строки — запасной канал, если подписи нет
    uid = None
    try:
        if isinstance(body, dict):
            uid = body.get("uid") or body.get("userId") or None
    except Exception:
        pass
    if not uid and query_string:
        try:
            qs = parse_qs(query_string)
            if qs.get("uid"): uid = qs["uid"][0]
        except Exception:
            pass
    try:
        return int(uid) if uid else None
    except Exception:
        return None

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra_headers=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def profile_payload(self, tg_id):
        srow = staff_by_tg(tg_id)
        return {"ok": True, "profile": {
            "id": tg_id,
            "name": (srow["name"] if srow else ""),
            "admin": is_admin(tg_id) if tg_id else False,
            "frozen": is_frozen(),
        }}

    def resolve_identity(self, body, query_string=""):
        # сначала подписанный initData, затем запасной uid
        init = self.headers.get("X-Telegram-Init-Data") or (body.get("initData") if isinstance(body, dict) else "") or ""
        user = validate_init_data(init)
        if user and user.get("id"):
            return user["id"]
        return extract_uid(body, query_string)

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
            qs = parse_qs(u.query)
            init = self.headers.get("X-Telegram-Init-Data") or ""
            user = validate_init_data(init)
            uid = user.get("id") if user else None
            if not uid and qs.get("uid"):
                try: uid = int(qs["uid"][0])
                except Exception: uid = None
            log.info("api/me: id=%s admin=%s", uid, bool(uid) and is_admin(uid))
            self._send(200, json.dumps(self.profile_payload(uid), ensure_ascii=False))
        else:
            self._send(404, "404 page not found", "text/plain; charset=utf-8")

    def do_POST(self):
        u = urlparse(self.path)
        if u.path not in ("/api/duty", "/api/toggle", "/api/me", "/api/send", "/api/clear", "/api/freeze", "/api/cover"):
            self._send(404, "404", "text/plain; charset=utf-8"); return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._send(400, json.dumps({"error": "bad json"}, ensure_ascii=False)); return

        if u.path == "/api/me":
            uid = self.resolve_identity(body, u.query)
            log.info("api/me: id=%s admin=%s", uid, bool(uid) and is_admin(uid))
            self._send(200, json.dumps(self.profile_payload(uid), ensure_ascii=False))
            return

        if u.path == "/api/send":
            # отправка графика на почту прямо из мини-аппа (только админ)
            tg_id = self.resolve_identity(body, u.query)
            if not tg_id:
                self._send(401, json.dumps({"error": "Не удалось определить, кто вы. Откройте график кнопкой в боте."}, ensure_ascii=False)); return
            if not is_admin(tg_id):
                self._send(403, json.dumps({"error": "Отправка графика на почту — только для админов."}, ensure_ascii=False)); return
            to = get_setting("mail_to")
            if not to:
                self._send(409, json.dumps({"error": "Почта не настроена. Задайте адрес командой /почта адрес в чате с ботом."}, ensure_ascii=False)); return
            if not (SMTP_USER and SMTP_PASS):
                self._send(409, json.dumps({"error": "Почта не подключена на сервере: задайте SMTP_USER и SMTP_PASS в переменных окружения Bothost."}, ensure_ascii=False)); return
            kind = str(body.get("kind") or "").strip()
            t = date.today()
            try:
                year_ = int(body.get("year") or t.year)
                month_ = int(body.get("month") or t.month)
                assert 1 <= month_ <= 12 and 2000 <= year_ <= 2100
            except Exception:
                self._send(400, json.dumps({"error": "Неверный месяц."}, ensure_ascii=False)); return
            try:
                if kind == "duties":
                    html_text, err = schedule_duties_html(year_, month_)
                    fname = "График дежурств_%04d-%02d.html" % (year_, month_)
                    what = "график дежурств"
                elif kind == "vac":
                    html_text, err = schedule_vacations_html(year_, month_)
                    fname = "График отпусков_%04d-%02d.html" % (year_, month_)
                    what = "график отпусков"
                else:
                    html_text = None; err = "Не понял, что отправлять: дежурства или отпуска."
            except Exception as e:
                html_text = None; err = "Не удалось сформировать таблицу: %s" % e
            if err or not html_text:
                self._send(400, json.dumps({"error": err or "Не удалось сформировать таблицу."}, ensure_ascii=False)); return
            try:
                send_mail(to, "%s ОАиР КМХЦ — %s %d" % (what.capitalize(), MONTH_NOM[month_ - 1], year_),
                          "Во вложении %s за %s %d. Файл открывается в браузере.\n\nЭто письмо бота «График ОАиР КМХЦ»." % (what, MONTH_NOM[month_ - 1], year_),
                          [(fname, html_text.encode("utf-8"), "text", "html")])
            except Exception as e:
                self._send(500, json.dumps({"error": "Не удалось отправить письмо: %s" % e}, ensure_ascii=False)); return
            log.info("api/send: kind=%s за %02d-%02d на %s (админ %s)", kind, year_, month_, to, tg_id)
            self._send(200, json.dumps({"ok": True, "to": to}, ensure_ascii=False)); return

        if u.path == "/api/clear":
            # очистка дежурств за месяц — только админ (подтверждение в мини-аппе)
            tg_id = self.resolve_identity(body, u.query)
            if not tg_id:
                self._send(401, json.dumps({"error": "Не удалось определить, кто вы. Откройте график кнопкой в боте."}, ensure_ascii=False)); return
            if not is_admin(tg_id):
                self._send(403, json.dumps({"error": "Очистка графика — только для админов."}, ensure_ascii=False)); return
            t = date.today()
            try:
                year_ = int(body.get("year") or t.year)
                month_ = int(body.get("month") or t.month)
                assert 1 <= month_ <= 12 and 2000 <= year_ <= 2100
            except Exception:
                self._send(400, json.dumps({"error": "Неверный месяц."}, ensure_ascii=False)); return
            n = execq("DELETE FROM duties WHERE day LIKE ?", ("%04d-%02d-%%" % (year_, month_),))
            log_audit(tg_id, "clear", "%04d-%02d" % (year_, month_), "удалено дежурств: %d" % n)
            self._send(200, json.dumps({"ok": True, "deleted": n}, ensure_ascii=False)); return

        if u.path == "/api/freeze":
            # заморозка графика: пока включена — меняют только админы
            tg_id = self.resolve_identity(body, u.query)
            if not tg_id:
                self._send(401, json.dumps({"error": "Не удалось определить, кто вы. Откройте график кнопкой в боте."}, ensure_ascii=False)); return
            if not is_admin(tg_id):
                self._send(403, json.dumps({"error": "Заморозка графика — только для админов."}, ensure_ascii=False)); return
            frozen = str(body.get("frozen", "")).lower() in ("1", "true", "yes")
            set_frozen(frozen)
            log_audit(tg_id, "freeze" if frozen else "unfreeze", "график", "")
            self._send(200, json.dumps({"ok": True, "frozen": frozen}, ensure_ascii=False)); return

        if u.path == "/api/cover":
            # кто именно дежурит за сотрудника со «строкой-заменой» — только админ
            tg_id = self.resolve_identity(body, u.query)
            if not tg_id:
                self._send(401, json.dumps({"error": "Не удалось определить, кто вы. Откройте график кнопкой в боте."}, ensure_ascii=False)); return
            if not is_admin(tg_id):
                self._send(403, json.dumps({"error": "Назначение дежурств — за админом."}, ensure_ascii=False)); return
            try:
                staff_id = int(body.get("staff_id") or body.get("staffId"))
                day = str(body.get("day"))
                datetime.strptime(day, "%Y-%m-%d")
            except Exception:
                self._send(400, json.dumps({"error": "Неверные данные."}, ensure_ascii=False)); return
            srow = q("SELECT name, cover FROM staff WHERE id=?", (staff_id,), one=True)
            if not srow:
                self._send(404, json.dumps({"error": "Сотрудник не найден."}, ensure_ascii=False)); return
            if not srow["cover"]:
                self._send(400, json.dumps({"error": "Эта строка не помечена как «дежурит другой» (команда /замена)."}, ensure_ascii=False)); return
            if not q("SELECT 1 FROM duties WHERE staff_id=? AND day=?", (staff_id, day), one=True):
                self._send(409, json.dumps({"error": "Сначала поставьте дежурство тапом по клетке."}, ensure_ascii=False)); return
            name = str(body.get("name") or "").strip()
            if not name:
                execq("UPDATE duties SET cover_id=NULL WHERE staff_id=? AND day=?", (staff_id, day))
                log_audit(tg_id, "cover_set", srow["name"], day + " — фамилия не указана")
                self._send(200, json.dumps({"ok": True, "cover": ""}, ensure_ascii=False)); return
            hits = find_staff(name)
            if not hits:
                self._send(400, json.dumps({"error": "Фамилия не найдена в списке сотрудников."}, ensure_ascii=False)); return
            if len(hits) > 1:
                self._send(400, json.dumps({"error": "Уточните фамилию: " + ", ".join(h["name"] for h in hits)}, ensure_ascii=False)); return
            if hits[0]["id"] == staff_id:
                self._send(400, json.dumps({"error": "Укажите того, кто дежурит вместо %s." % srow["name"]}, ensure_ascii=False)); return
            execq("UPDATE duties SET cover_id=? WHERE staff_id=? AND day=?", (hits[0]["id"], staff_id, day))
            log_audit(tg_id, "cover_set", srow["name"], "%s — за него: %s" % (day, hits[0]["name"]))
            self._send(200, json.dumps({"ok": True, "cover": hits[0]["name"]}, ensure_ascii=False)); return

        tg_id = self.resolve_identity(body, u.query)
        if not tg_id:
            self._send(401, json.dumps({"error": "Не удалось определить, кто вы. Откройте график кнопкой в боте."}, ensure_ascii=False)); return
        admin = is_admin(tg_id)
        if not admin and is_frozen():
            self._send(409, json.dumps({"error": FROZEN_MSG}, ensure_ascii=False)); return
        try:
            staff_id = int(body.get("staff_id") or body.get("staffId"))
            day = str(body.get("day"))
            datetime.strptime(day, "%Y-%m-%d")
        except Exception:
            self._send(400, json.dumps({"error": "Неверные данные."}, ensure_ascii=False)); return

        target_row = q("SELECT name, cover FROM staff WHERE id=?", (staff_id,), one=True)
        target_name = target_row["name"] if target_row else "ID %d" % staff_id

        me = staff_by_tg(tg_id)
        own = bool(me) and me["id"] == staff_id
        if not admin and not own:
            self._send(403, json.dumps({"error": "Тапать можно только свою строку. Назначение дежурств — за админом."}, ensure_ascii=False)); return
        mode = str(body.get("mode") or "").strip()
        # двойной тап админа: отметить/снять «не могу» на любой строке
        if admin and mode == "busy":
            if q("SELECT 1 FROM duties WHERE staff_id=? AND day=?", (staff_id, day), one=True):
                self._send(409, json.dumps({"error": "Здесь дежурство — сначала снимите его одинарным тапом."}, ensure_ascii=False)); return
            u_row = q("SELECT kind FROM unavail WHERE staff_id=? AND day=?", (staff_id, day), one=True)
            if u_row:
                if u_row["kind"] in ("vac", "vac2"):
                    self._send(409, json.dumps({"error": "Это отпуск — снимите его одинарным тапом."}, ensure_ascii=False)); return
                execq("DELETE FROM unavail WHERE staff_id=? AND day=? AND kind='busy'", (staff_id, day))
                log_audit(tg_id, "busy_del", target_name, day)
                self._send(200, json.dumps({"ok": True, "duty": False, "unavail": False}, ensure_ascii=False)); return
            execq("INSERT INTO unavail(staff_id, day, kind, created_at) VALUES(?,?,?,?)", (staff_id, day, "busy", today_iso()))
            log_audit(tg_id, "busy_add", target_name, day)
            self._send(200, json.dumps({"ok": True, "duty": False, "unavail": True}, ensure_ascii=False)); return

        if q("SELECT 1 FROM duties WHERE staff_id=? AND day=?", (staff_id, day), one=True):
            if not admin:
                self._send(403, json.dumps({"error": "Здесь дежурство — его назначил админ."}, ensure_ascii=False)); return
            execq("DELETE FROM duties WHERE staff_id=? AND day=?", (staff_id, day))
            log_audit(tg_id, "duty_del", target_name, day)
            self._send(200, json.dumps({"ok": True, "duty": False, "unavail": False}, ensure_ascii=False)); return

        u_row = q("SELECT kind FROM unavail WHERE staff_id=? AND day=?", (staff_id, day), one=True)
        if u_row:
            if u_row["kind"] in ("vac", "vac2") and not admin:
                self._send(409, json.dumps({"error": "Это отпуск — запись убирает админ (напишите админу в чат)."}, ensure_ascii=False)); return
            execq("DELETE FROM unavail WHERE staff_id=? AND day=? AND kind=?", (staff_id, day, u_row["kind"]))
            log_audit(tg_id, "vac_del" if u_row["kind"] == "vac" else ("vac2_del" if u_row["kind"] == "vac2" else "busy_del"), target_name, day)
            self._send(200, json.dumps({"ok": True, "duty": False, "unavail": False}, ensure_ascii=False)); return

        if admin:
            execq("INSERT OR IGNORE INTO duties(staff_id, day) VALUES(?,?)", (staff_id, day))
            log_audit(tg_id, "duty_set", target_name, day)
            self._send(200, json.dumps({"ok": True, "duty": True, "unavail": False,
                                        "cover": bool(target_row and target_row["cover"])}, ensure_ascii=False))
        else:
            execq("INSERT INTO unavail(staff_id, day, kind, created_at) VALUES(?,?,?,?)",
                  (staff_id, day, "busy", today_iso()))
            log_audit(tg_id, "busy_add", target_name, day)
            self._send(200, json.dumps({"ok": True, "duty": False, "unavail": True}, ensure_ascii=False))

def start_web():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("miniapp: раздаю график на порту %d", PORT)
    srv.serve_forever()

# ---------------- наполнение базы ----------------
def seed_staff():
    _migrate_old_db()
    init_db()
    for name in SEED_STAFF:
        if not q("SELECT 1 FROM staff WHERE lower(name)=lower(?)", (name,)):
            execq("INSERT INTO staff(name, created_at) VALUES(?,?)", (name, today_iso()))
    for aid in ADMIN_IDS:
        execq("INSERT OR IGNORE INTO admins(tg_id, created_at) VALUES(?,?)", (aid, today_iso()))
    # «мертвая душа»: строка, под которой дежурит кто-то другой (однократно)
    if not get_setting("seed_cover_done"):
        row = q("SELECT id FROM staff WHERE name LIKE 'Евсеев%'", one=True)
        if row:
            execq("UPDATE staff SET cover=1 WHERE id=?", (row["id"],))
            log.info("db: строка-замена отмечена для Евсеева")
        set_setting("seed_cover_done", "1")
    log.info("db: база живёт в %s", DB_NAME)

def main():
    global BOT_USERNAME
    seed_staff()
    threading.Thread(target=start_web, daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    try:
        BOT_USERNAME = bot.get_me().username or ""
        log.info("bot: username @%s", BOT_USERNAME)
    except Exception as e:
        log.warning("bot: не удалось получить username: %s", e)
    apply_bot_commands()
    log.info("bot: запущен")
    bot.infinity_polling(skip_pending=True, timeout=90)

if __name__ == "__main__":
    main()
