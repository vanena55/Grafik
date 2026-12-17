#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
График дежурств ОАиР: Telegram-бот + мини-приложение.
Переменные окружения: BOT_TOKEN, MINIAPP_URL, MINIAPP_PORT (по умолчанию 3000),
ADMIN_IDS (через запятую), ADMIN_CODE (код для /админ <код>).
"""
import os
import re
import json
import logging
import threading
import datetime
import sqlite3
from html import escape as esc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import telebot

# ---------------- конфигурация ----------------

TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
PORT = int((os.environ.get("MINIAPP_PORT") or "3000").strip() or 3000)
MINIAPP_URL = (os.environ.get("MINIAPP_URL") or "").strip()
ADMIN_CODE = (os.environ.get("ADMIN_CODE") or "").strip()

ADMINS = set()
for _part in (os.environ.get("ADMIN_IDS") or "").replace(";", ",").split(","):
    _part = _part.strip()
    if _part.isdigit():
        ADMINS.add(int(_part))

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("grafik")

bot = telebot.TeleBot(TOKEN or "0:DUMMY_TOKEN", parse_mode="HTML")

# ---------------- база данных ----------------

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schedule.db")
_lock = threading.Lock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row


def q(sql, params=()):
    with _lock:
        cur = _conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def execq(sql, params=()):
    with _lock:
        _conn.execute(sql, params)
        _conn.commit()


def init_db():
    execq("""CREATE TABLE IF NOT EXISTS staff(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        tg_id INTEGER UNIQUE,
        created_at TEXT)""")
    execq("CREATE UNIQUE INDEX IF NOT EXISTS ux_staff_name ON staff(lower(name))")
    execq("""CREATE TABLE IF NOT EXISTS cannot(
        staff_id INTEGER, day TEXT, PRIMARY KEY(staff_id, day))""")
    execq("""CREATE TABLE IF NOT EXISTS duties(
        staff_id INTEGER, day TEXT, PRIMARY KEY(staff_id, day))""")
    execq("""CREATE TABLE IF NOT EXISTS vacations(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        staff_id INTEGER, date_from TEXT, date_to TEXT)""")


SEED_STAFF = [
    "Карапетян К.А.", "Баютина О.А.", "Билялов М.Ф.", "Гусаков А.Н.",
    "Евсеев А.В.", "Захарова Т.Д.", "Змысля Н.А.", "Зуев Д.В.",
    "Ким В.В.", "Козлов И.М.", "Кожахметов А.С.", "Обухов В.А.",
    "Панасенко В.О.", "Торубара И.А.", "Гнусков А.М.", "Максимова А.Д.",
    "Бужеря Е.В.", "Солопун С.В.", "Таранец Ю.А.", "Драницын В.В.",
    "Костин И.С.", "Мишуткин В.В.", "Шаров А.А.",
]


def today_iso():
    return datetime.date.today().isoformat()


def seed_staff():
    """Добавляет сотрудников из штатного списка, если их ещё нет (без дубликатов)."""
    init_db()
    added = 0
    for name in SEED_STAFF:
        if not q("SELECT 1 FROM staff WHERE lower(name)=lower(?)", (name,)):
            execq("INSERT INTO staff(name, created_at) VALUES(?,?)",
                  (name, today_iso()))
            added += 1
    if added:
        log.info("seed_staff: добавлено сотрудников: %d", added)


def find_staff(query):
    s = (query or "").strip().lower().rstrip(",.")
    if not s:
        return []
    rows = q("SELECT * FROM staff ORDER BY id")
    exact = [r for r in rows if r["name"].lower() == s]
    if exact:
        return exact
    return [r for r in rows if s in r["name"].lower()]


def staff_by_tg(tg_id):
    rows = q("SELECT * FROM staff WHERE tg_id=?", (tg_id,))
    return rows[0] if rows else None


def is_admin(tg_id):
    return tg_id in ADMINS


def build_display_name(m):
    n = " ".join(x for x in [m.from_user.first_name, m.from_user.last_name] if x).strip()
    return n or ("@" + (m.from_user.username or "без_имени"))


def staff_for_message(m):
    r = staff_by_tg(m.from_user.id)
    if r:
        return r
    execq("INSERT INTO staff(name, tg_id, created_at) VALUES(?,?,?)",
          (build_display_name(m), m.from_user.id, today_iso()))
    rows = q("SELECT * FROM staff WHERE tg_id=?", (m.from_user.id,))
    log.info("новый сотрудник по сообщению: %s", rows[0]["name"])
    return rows[0]


def cmd_args(m):
    parts = (m.text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


# ---------------- разбор дат ----------------

MONTH_WORDS = {
    "январ": 1, "янв": 1, "феврал": 2, "фев": 2, "март": 3, "мар": 3,
    "апрел": 4, "апр": 4, "мая": 5, "май": 5, "июн": 6, "июл": 7,
    "август": 8, "авг": 8, "сентябр": 9, "сент": 9, "октябр": 10, "окт": 10,
    "ноябр": 11, "ноя": 11, "декабр": 12, "дек": 12,
}


def _try_date(y, m, d, bucket):
    try:
        bucket.add(datetime.date(y, m, d))
    except ValueError:
        pass


def parse_dates(text, base=None):
    """Возвращает (sorted list of date, ) по свободному тексту или аргументу команды."""
    if base is None:
        base = datetime.date.today()
    t = (text or "").lower()
    t = t.replace("–", "-").replace("—", "-").replace("−", "-")
    t = re.sub(r"\s+", " ", t)

    # контекст месяца из слов
    month = None
    for w, mm in MONTH_WORDS.items():
        if w in t:
            month = mm
            break

    # явные даты dd.mm(.yyyy), включая диапазоны dd.mm-dd.mm
    dotted = []
    dotted_month = None
    dates = set()

    def _add_dotted(d_, m_, y_):
        if not (1 <= d_ <= 31 and 1 <= m_ <= 12):
            return False
        if y_:
            y_ = int(y_)
            if y_ < 100:
                y_ += 2000
        else:
            y_ = base.year if m_ >= base.month else base.year + 1
        _try_date(y_, m_, d_, dates)
        return True

    def mask(src, spans):
        out = list(src)
        for a, b in spans:
            for i in range(a, b):
                out[i] = " "
        return "".join(out)

    consumed = []
    rng = re.compile(
        r"(\d{1,2})\s*[.]\s*(\d{1,2})(?:\s*[.]\s*(\d{2,4}))?"
        r"\s*-\s*"
        r"(\d{1,2})\s*[.]\s*(\d{1,2})(?:\s*[.]\s*(\d{2,4}))?")
    for mt in rng.finditer(t):
        d1, m1, y1, d2, m2, y2 = mt.groups()
        if _add_dotted(int(d1), int(m1), y1) and _add_dotted(int(d2), int(m2), y2):
            dotted.append(mt.span())
            consumed.append(mt.span())
            if dotted_month is None:
                dotted_month = int(m1)

    rest = mask(t, consumed)
    for mt in re.finditer(r"(\d{1,2})\s*[./]\s*(\d{1,2})(?:\s*[./]\s*(\d{2,4}))?", rest):
        d_, m_, y_ = int(mt.group(1)), int(mt.group(2)), mt.group(3)
        if _add_dotted(d_, m_, y_):
            dotted.append(mt.span())
            if dotted_month is None:
                dotted_month = m_
    if month is None:
        month = dotted_month

    rest = mask(t, dotted)

    # диапазоны: "с 5 по 20", "12-15"
    range_days = []
    consumed = []
    for mt in re.finditer(r"(?:с\s+)?(\d{1,2})\s*(?:по|-)\s*(\d{1,2})", rest):
        a_, b_ = int(mt.group(1)), int(mt.group(2))
        if 1 <= a_ <= 31 and 1 <= b_ <= 31 and a_ < b_:
            range_days.extend(range(a_, b_ + 1))
            consumed.append(mt.span())
    rest = mask(rest, consumed)

    # "до N числа"
    up_to = None
    mt = re.search(r"до\s+(\d{1,2})", rest)
    if mt:
        up_to = int(mt.group(1))
        if not (1 <= up_to <= 31):
            up_to = None
        else:
            consumed.append(mt.span())
    rest = mask(rest, consumed)

    singles = [int(x) for x in re.findall(r"\b(\d{1,2})\b", rest) if 1 <= int(x) <= 31]
    plain_days = sorted(set(range_days + singles))

    if month is None:
        all_days = list(plain_days) + ([up_to] if up_to else [])
        if all_days and max(all_days) < base.day:
            # даты без месяца в прошлом этого месяца — значит про следующий
            if base.month == 12:
                month, year = 1, base.year + 1
            else:
                month, year = base.month + 1, base.year
        else:
            month, year = base.month, base.year
    else:
        year = base.year if month >= base.month else base.year + 1

    if up_to is not None:
        if plain_days:
            start = min(plain_days)
        elif month == base.month and year == base.year:
            start = base.day + 1
        else:
            start = 1
        if start <= up_to:
            for d_ in range(start, up_to + 1):
                _try_date(year, month, d_, dates)
    for d_ in plain_days:
        _try_date(year, month, d_, dates)

    return sorted(dates)


def fmt_dates(dates):
    if not dates:
        return ""
    if len(dates) == 1:
        return dates[0].strftime("%d.%m.%Y")
    contiguous = all((dates[i + 1] - dates[i]).days == 1 for i in range(len(dates) - 1))
    if contiguous:
        return "%s\u2013%s (%d \u0434\u043d.)" % (
            dates[0].strftime("%d.%m"), dates[-1].strftime("%d.%m.%Y"), len(dates))
    if all(d.year == dates[-1].year for d in dates):
        return ", ".join(d.strftime("%d.%m") for d in dates) + "." + str(dates[-1].year) + " (%d \u0434\u043d.)" % len(dates)
    return ", ".join(d.strftime("%d.%m.%Y") for d in dates)


# ---------------- intents ----------------

RE_VAC = re.compile(r"отпуск|отпуске|отпуска", re.I)
RE_NO = re.compile(
    r"не\s*мог|не\s*смог|не\s*смож|не\s*став|не\s*назнач|не\s*план|"
    r"меня\s+не\s+будет|не\s*хочу\s*дежур|уберите\s*меня|\bболею\b|"
    r"на\s*больнич|в\s*отъезд|не\s*выйду", re.I)
RE_CAN = re.compile(r"\bмогу\b|\bможем\b|подежур|подмен(ить|ю)?", re.I)


def detect_intent(text):
    t = text or ""
    if RE_VAC.search(t):
        return "vac"
    if RE_NO.search(t):
        return "no"
    if RE_CAN.search(t):
        return "can"
    return None


# ---------------- подтверждения ----------------

PENDING = {}
PENDING_N = [0]


def add_pending(payload):
    PENDING_N[0] += 1
    n = PENDING_N[0]
    PENDING[n] = payload
    if len(PENDING) > 500:
        for k in list(PENDING)[:200]:
            PENDING.pop(k, None)
    return n


# ---------------- обработчики бота ----------------

HELP = (
    "<b>График дежурств — команды</b>\n\n"
    "<b>Для сотрудников</b>\n"
    "• <code>/я Фамилия</code> — привязать свой аккаунт к строке графика\n"
    "• <code>/немогу 12.01-15.01</code> — отметить «не могу»\n"
    "• <code>/могу 06.01</code> — снять свою отметку «не могу»\n"
    "• <code>/отпуск 01.07-20.07</code> — записать отпуск\n"
    "• <code>/отменить_отпуск</code> — отменить свой отпуск\n"
    "• <code>/мои</code> — мои записи\n"
    "• <code>/график</code> — открыть мини-приложение\n"
    "Можно и просто текстом в чате: «не могу 12–15 января», «в отпуск с 5 по 20 июля».\n\n"
    "<b>Для админов</b>\n"
    "• <code>/дежурство Фамилия 20.01-25.01</code> — назначить дежурство\n"
    "• <code>/снять_дежурство Фамилия 20.01-25.01</code>\n"
    "• <code>/удалить_немогу Фамилия 06.01, 07.01</code>\n"
    "• <code>/удалить_отпуск Фамилия [дата или номер]</code>\n"
    "• <code>/имя Валерий Обухов = Обухов В.А.</code> — переименовать строку\n"
    "• <code>/привязать Фамилия</code> — ответить (Reply) на сообщение человека\n"
    "• <code>/удалить_сотрудника Фамилия</code>\n"
    "• <code>/все</code> — сводка по всем, <code>/сотрудники</code> — список\n"
    "• <code>/админ КОД</code> — стать админом (если задан ADMIN_CODE)\n"
    "• <code>/id</code> — мой Telegram ID"
)


@bot.message_handler(commands=["start", "help"])
def cmd_help(m):
    bot.reply_to(m, HELP)


@bot.message_handler(commands=["id"])
def cmd_id(m):
    bot.reply_to(m, "Ваш Telegram ID: <code>%d</code>" % m.from_user.id)


@bot.message_handler(commands=["график"])
def cmd_schedule(m):
    if not MINIAPP_URL:
        bot.reply_to(m, "Не задан MINIAPP_URL в переменных окружения панели.")
        return
    kb = telebot.types.InlineKeyboardMarkup()
    kb.add(telebot.types.InlineKeyboardButton(
        "📊 Открыть график", web_app=telebot.types.WebAppInfo(url=MINIAPP_URL)))
    bot.reply_to(m, "Откройте график:", reply_markup=kb)


@bot.message_handler(commands=["я"])
def cmd_link_me(m):
    """Привязка своего аккаунта к фамилии из штатного списка: /я Карапетян"""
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
        execq("UPDATE staff SET name=? WHERE id=?", (r["name"], old["id"]))
        bot.reply_to(m, "✅ Ваша строка переименована: <b>%s</b> (записи сохранены)." % esc(r["name"]))
        return
    execq("UPDATE staff SET tg_id=? WHERE id=?", (m.from_user.id, r["id"]))
    bot.reply_to(m, "✅ Теперь вы в графике как <b>%s</b>." % esc(r["name"]))


@bot.message_handler(commands=["привязать"])
def cmd_link_other(m):
    """Админ: ответить (Reply) на сообщение человека: /привязать Обухов"""
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов.")
        return
    if not m.reply_to_message:
        bot.reply_to(m, "Ответьте этой командой на сообщение человека: <code>/привязать Обухов</code>")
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
        bot.reply_to(m, "✅ Аккаунт %s теперь записан как <b>%s</b> (строка переименована, записи сохранены)."
                        % (esc(target.first_name or ""), esc(r["name"])))
        return
    execq("UPDATE staff SET tg_id=? WHERE id=?", (target.id, r["id"]))
    bot.reply_to(m, "✅ Привязан: <b>%s</b> → %s" % (esc(r["name"]), esc(target.first_name or "")))


@bot.message_handler(commands=["немогу"])
def cmd_cannot(m):
    dates = parse_dates(cmd_args(m))
    if not dates:
        bot.reply_to(m, "Укажите даты: <code>/немогу 12.01-15.01</code>")
        return
    s = staff_for_message(m)
    for d in dates:
        execq("INSERT OR IGNORE INTO cannot(staff_id, day) VALUES(?,?)", (s["id"], d.isoformat()))
    bot.reply_to(m, "✅ <b>%s</b>: не может дежурить %s" % (esc(s["name"]), fmt_dates(dates)))


@bot.message_handler(commands=["могу"])
def cmd_can(m):
    dates = parse_dates(cmd_args(m))
    if not dates:
        bot.reply_to(m, "Укажите даты: <code>/могу 06.01</code>")
        return
    s = staff_for_message(m)
    removed = 0
    for d in dates:
        cur = q("SELECT 1 FROM cannot WHERE staff_id=? AND day=?", (s["id"], d.isoformat()))
        if cur:
            execq("DELETE FROM cannot WHERE staff_id=? AND day=?", (s["id"], d.isoformat()))
            removed += 1
    bot.reply_to(m, "✅ <b>%s</b>: снято «не могу» %s (%d дн.)"
                    % (esc(s["name"]), fmt_dates(dates), removed))


@bot.message_handler(commands=["отпуск"])
def cmd_vac(m):
    dates = parse_dates(cmd_args(m))
    if not dates:
        bot.reply_to(m, "Укажите период: <code>/отпуск 01.07-20.07</code>")
        return
    s = staff_for_message(m)
    execq("INSERT INTO vacations(staff_id, date_from, date_to) VALUES(?,?,?)",
          (s["id"], dates[0].isoformat(), dates[-1].isoformat()))
    bot.reply_to(m, "✅ <b>%s</b>: отпуск %s" % (esc(s["name"]), fmt_dates(dates)))


@bot.message_handler(commands=["отменить_отпуск"])
def cmd_vac_cancel(m):
    s = staff_for_message(m)
    dates = parse_dates(cmd_args(m))
    if dates:
        rows = [v for v in q("SELECT * FROM vacations WHERE staff_id=?", (s["id"],))
                if datetime.date.fromisoformat(v["date_from"]) <= dates[-1]
                and datetime.date.fromisoformat(v["date_to"]) >= dates[0]]
    else:
        rows = q("SELECT * FROM vacations WHERE staff_id=?", (s["id"],))
    for v in rows:
        execq("DELETE FROM vacations WHERE id=?", (v["id"],))
    bot.reply_to(m, "✅ <b>%s</b>: отменено отпусков: %d" % (esc(s["name"]), len(rows)))


@bot.message_handler(commands=["мои"])
def cmd_mine(m):
    s = staff_for_message(m)
    lim = (datetime.date.today() + datetime.timedelta(days=90)).isoformat()
    c = q("SELECT day FROM cannot WHERE staff_id=? AND day>=? ORDER BY day", (s["id"], today_iso()))
    d_ = q("SELECT day FROM duties WHERE staff_id=? AND day>=? ORDER BY day", (s["id"], today_iso()))
    v = q("SELECT date_from, date_to FROM vacations WHERE staff_id=? AND date_to>=? ORDER BY date_from",
          (s["id"], today_iso()))
    parts = ["<b>%s</b>" % esc(s["name"])]
    parts.append("Дежурства: " + (", ".join(r["day"] for r in d_) or "нет"))
    parts.append("Не может: " + (", ".join(r["day"] for r in c) or "нет"))
    parts.append("Отпуска: " + (", ".join("%s–%s" % (r["date_from"], r["date_to"]) for r in v) or "нет"))
    bot.reply_to(m, "\n".join(parts))


# ---------------- админские команды ----------------

def split_name_dates(args):
    """'Иванов 20.01-25.01' -> (staff_row, dates) либо (None, None) с подсказкой."""
    dates = parse_dates(args)
    words = args.split()
    for i in range(len(words), 0, -1):
        name = " ".join(words[:i])
        rows = find_staff(name)
        rest = " ".join(words[i:])
        if len(rows) == 1:
            ds = parse_dates(rest)
            if ds:
                return rows[0], ds
    return None, None


@bot.message_handler(commands=["дежурство"])
def cmd_duty(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов.")
        return
    s, dates = split_name_dates(cmd_args(m))
    if not s or not dates:
        bot.reply_to(m, "Формат: <code>/дежурство Обухов 20.01-25.01</code>")
        return
    for d in dates:
        execq("INSERT OR IGNORE INTO duties(staff_id, day) VALUES(?,?)", (s["id"], d.isoformat()))
    bot.reply_to(m, "✅ Дежурство: <b>%s</b> — %s" % (esc(s["name"]), fmt_dates(dates)))


@bot.message_handler(commands=["снять_дежурство"])
def cmd_duty_off(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов.")
        return
    s, dates = split_name_dates(cmd_args(m))
    if not s or not dates:
        bot.reply_to(m, "Формат: <code>/снять_дежурство Обухов 20.01-25.01</code>")
        return
    n = 0
    for d in dates:
        if q("SELECT 1 FROM duties WHERE staff_id=? AND day=?", (s["id"], d.isoformat())):
            execq("DELETE FROM duties WHERE staff_id=? AND day=?", (s["id"], d.isoformat()))
            n += 1
    bot.reply_to(m, "✅ Снято дежурств: %d у <b>%s</b>" % (n, esc(s["name"])))


@bot.message_handler(commands=["удалить_немогу"])
def cmd_cannot_off(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов.")
        return
    s, dates = split_name_dates(cmd_args(m))
    if not s or not dates:
        bot.reply_to(m, "Формат: <code>/удалить_немогу Обухов 06.01, 07.01</code>")
        return
    n = 0
    for d in dates:
        if q("SELECT 1 FROM cannot WHERE staff_id=? AND day=?", (s["id"], d.isoformat())):
            execq("DELETE FROM cannot WHERE staff_id=? AND day=?", (s["id"], d.isoformat()))
            n += 1
    bot.reply_to(m, "✅ Снято «не могу»: %d у <b>%s</b>" % (n, esc(s["name"])))


@bot.message_handler(commands=["удалить_отпуск"])
def cmd_vac_off(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов.")
        return
    arg = cmd_args(m)
    words = arg.split()
    rows = []
    s = None
    if not words:
        bot.reply_to(m, "Формат: <code>/удалить_отпуск Обухов 06.01</code> или <code>/удалить_отпуск Обухов</code>")
        return
    cands = find_staff(words[0])
    if len(cands) == 1:
        s = cands[0]
        extra = " ".join(words[1:])
        dates = parse_dates(extra) if extra and not extra.isdigit() else []
        all_v = q("SELECT * FROM vacations WHERE staff_id=? ORDER BY date_from", (s["id"],))
        if dates:
            rows = [v for v in all_v
                    if datetime.date.fromisoformat(v["date_from"]) <= dates[-1]
                    and datetime.date.fromisoformat(v["date_to"]) >= dates[0]]
        elif extra.isdigit():
            k = int(extra) - 1
            if 0 <= k < len(all_v):
                rows = [all_v[k]]
        else:
            rows = all_v
    if not rows:
        bot.reply_to(m, "Отпусков не найдено. Уточните фамилию и дату.")
        return
    for v in rows:
        execq("DELETE FROM vacations WHERE id=?", (v["id"],))
    bot.reply_to(m, "✅ Удалено отпусков: %d у <b>%s</b>" % (len(rows), esc(s["name"] if s else "")))


@bot.message_handler(commands=["имя"])
def cmd_rename(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов.")
        return
    arg = cmd_args(m)
    if "=" not in arg:
        bot.reply_to(m, "Формат: <code>/имя Валерий Обухов = Обухов В.А.</code>")
        return
    old, new = [x.strip() for x in arg.split("=", 1)]
    rows = find_staff(old)
    if len(rows) != 1 or not new:
        bot.reply_to(m, "Не нашёл сотрудника. Формат: <code>/имя Старое = Новое</code>")
        return
    dup = q("SELECT 1 FROM staff WHERE lower(name)=lower(?) AND id<>?", (new, rows[0]["id"]))
    if dup:
        bot.reply_to(m, "Имя «%s» уже есть в списке." % esc(new))
        return
    execq("UPDATE staff SET name=? WHERE id=?", (new, rows[0]["id"]))
    bot.reply_to(m, "✅ Переименовал: <b>%s</b> → <b>%s</b>" % (esc(rows[0]["name"]), esc(new)))


@bot.message_handler(commands=["удалить_сотрудника"])
def cmd_del_staff(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "Только для админов.")
        return
    rows = find_staff(cmd_args(m))
    if len(rows) != 1:
        bot.reply_to(m, "Укажите одну фамилию: <code>/удалить_сотрудника Фамилия</code>")
        return
    sid = rows[0]["id"]
    execq("DELETE FROM staff WHERE id=?", (sid,))
    execq("DELETE FROM cannot WHERE staff_id=?", (sid,))
    execq("DELETE FROM duties WHERE staff_id=?", (sid,))
    execq("DELETE FROM vacations WHERE staff_id=?", (sid,))
    bot.reply_to(m, "✅ Удалил <b>%s</b> и все его записи." % esc(rows[0]["name"]))


@bot.message_handler(commands=["все"])
def cmd_all(m):
    lines = []
    for s in q("SELECT * FROM staff ORDER BY id"):
        lim = (datetime.date.today() + datetime.timedelta(days=60)).isoformat()
        c = q("SELECT day FROM cannot WHERE staff_id=? AND day>=? ORDER BY day", (s["id"], lim if False else today_iso()))
        v = q("SELECT date_from, date_to FROM vacations WHERE staff_id=? AND date_to>=? ORDER BY date_from",
              (s["id"], today_iso()))
        parts = []
        if c:
            parts.append("не может: " + ", ".join(r["day"] for r in c))
        if v:
            parts.append("отпуск: " + ", ".join("%s–%s" % (r["date_from"], r["date_to"]) for r in v))
        lines.append("<b>%s</b>%s" % (esc(s["name"]), (" — " + "; ".join(parts)) if parts else ""))
    bot.reply_to(m, "\n".join(lines) or "Список пуст.")


@bot.message_handler(commands=["сотрудники"])
def cmd_staff(m):
    lines = []
    for s in q("SELECT * FROM staff ORDER BY id"):
        lines.append("• <b>%s</b>%s" % (esc(s["name"]), "" if s["tg_id"] else " (не привязан)"))
    bot.reply_to(m, "\n".join(lines) or "Список пуст.")


@bot.message_handler(commands=["админ"])
def cmd_admin(m):
    arg = cmd_args(m)
    if ADMIN_CODE and arg == ADMIN_CODE:
        ADMINS.add(m.from_user.id)
        bot.reply_to(m, "✅ Вы теперь админ.")
    else:
        bot.reply_to(m, "Неверный код или код не задан в переменных окружения.")


# ---------------- свободный текст ----------------

@bot.message_handler(func=lambda m: m.text and not m.text.startswith("/") and not m.from_user.is_bot,
                     content_types=["text"])
def on_text(m):
    intent = detect_intent(m.text)
    if not intent:
        return
    dates = parse_dates(m.text)
    if not dates:
        return
    s = staff_for_message(m)
    kb = telebot.types.InlineKeyboardMarkup()

    if intent == "vac":
        n = add_pending({"type": "vac", "staff_id": s["id"], "staff_name": s["name"],
                         "dates": dates, "author_id": m.from_user.id})
        kb.add(telebot.types.InlineKeyboardButton("✅ Запомнить", callback_data="yes:%d" % n),
               telebot.types.InlineKeyboardButton("✗ Нет", callback_data="no:%d" % n))
        bot.reply_to(m, "📝 <b>%s</b>: отпуск %s. Записать в график?" % (esc(s["name"]), fmt_dates(dates)),
                     reply_markup=kb)
        return

    if intent == "no":
        n = add_pending({"type": "no", "staff_id": s["id"], "staff_name": s["name"],
                         "dates": dates, "author_id": m.from_user.id})
        kb.add(telebot.types.InlineKeyboardButton("✅ Запомнить", callback_data="yes:%d" % n),
               telebot.types.InlineKeyboardButton("✗ Нет", callback_data="no:%d" % n))
        bot.reply_to(m, "📝 <b>%s</b>: не может дежурить %s. Записать в график?"
                        % (esc(s["name"]), fmt_dates(dates)), reply_markup=kb)
        return

    # intent == "can"
    have = [d for d in dates if q("SELECT 1 FROM cannot WHERE staff_id=? AND day=?", (s["id"], d.isoformat()))]
    if have:
        n = add_pending({"type": "unno", "staff_id": s["id"], "staff_name": s["name"],
                         "dates": have, "author_id": m.from_user.id})
        kb.add(telebot.types.InlineKeyboardButton("✅ Снять «не могу»", callback_data="yes:%d" % n),
               telebot.types.InlineKeyboardButton("✗ Нет", callback_data="no:%d" % n))
        bot.reply_to(m, "📝 <b>%s</b>: снять «не могу» на %s?" % (esc(s["name"]), fmt_dates(have)),
                     reply_markup=kb)
    else:
        bot.reply_to(m, "Принял к сведению 👍 Дежурства назначает админ командой "
                        "<code>/дежурство Фамилия даты</code>.")


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith(("yes:", "no:")))
def on_confirm(c):
    try:
        _, num = c.data.split(":")
        n = int(num)
    except Exception:
        return
    p = PENDING.pop(n, None)
    chat_id = c.message.chat.id
    msg_id = c.message.message_id
    if not p:
        bot.answer_callback_query(c.id, "Запрос устарел")
        try:
            bot.edit_message_text("Запрос устарел.", chat_id, msg_id)
        except Exception:
            pass
        return
    if c.from_user.id != p.get("author_id") and not is_admin(c.from_user.id):
        bot.answer_callback_query(c.id, "Подтвердить может автор или админ")
        return
    if c.data.startswith("no:"):
        bot.answer_callback_query(c.id, "Отменено")
        try:
            bot.edit_message_text("✗ Запись не сохранена.", chat_id, msg_id)
        except Exception:
            pass
        return
    bot.answer_callback_query(c.id, "Готово")
    kind = p["type"]
    name = p["staff_name"]
    dates = p["dates"]
    if kind == "no":
        for d in dates:
            execq("INSERT OR IGNORE INTO cannot(staff_id, day) VALUES(?,?)", (p["staff_id"], d.isoformat()))
        text = "✅ <b>%s</b>: не может дежурить %s" % (esc(name), fmt_dates(dates))
    elif kind == "vac":
        execq("INSERT INTO vacations(staff_id, date_from, date_to) VALUES(?,?,?)",
              (p["staff_id"], dates[0].isoformat(), dates[-1].isoformat()))
        text = "✅ <b>%s</b>: отпуск %s" % (esc(name), fmt_dates(dates))
    else:  # unno
        removed = 0
        for d in dates:
            if q("SELECT 1 FROM cannot WHERE staff_id=? AND day=?", (p["staff_id"], d.isoformat())):
                execq("DELETE FROM cannot WHERE staff_id=? AND day=?", (p["staff_id"], d.isoformat()))
                removed += 1
        text = "✅ <b>%s</b>: снято «не могу» %s (%d дн.)" % (esc(name), fmt_dates(dates), removed)
    try:
        bot.edit_message_text(text, chat_id, msg_id)
    except Exception:
        bot.send_message(chat_id, text)


# ---------------- мини-приложение (HTTP) ----------------

INDEX_CANDIDATES = ("index.html", "miniapp/index.html")


def load_index():
    for cand in INDEX_CANDIDATES:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), cand)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
    return None


def build_dataset():
    base = datetime.date.today()
    months = []
    y, mo = base.year, base.month
    for _ in range(6):
        months.append("%04d-%02d" % (y, mo))
        mo += 1
        if mo > 12:
            mo, y = 1, y + 1
    staff = q("SELECT id, name FROM staff ORDER BY id")
    unavail = {}
    duties = {}
    for r in q("SELECT staff_id, day FROM cannot"):
        unavail.setdefault(str(r["staff_id"]), []).append(r["day"])
    for r in q("SELECT staff_id, day FROM duties"):
        duties.setdefault(str(r["staff_id"]), []).append(r["day"])
    vacations = []
    for v in q("""SELECT v.staff_id AS sid, s.name AS sname, v.date_from AS df, v.date_to AS dt
                  FROM vacations v JOIN staff s ON s.id = v.staff_id ORDER BY v.date_from"""):
        vacations.append({"id": v["sid"], "name": v["sname"], "from": v["df"], "to": v["dt"]})
    return {"months": months,
            "staff": [{"id": s["id"], "name": s["name"]} for s in staff],
            "unavail": unavail, "duties": duties,
            "vacations": vacations, "today": base.isoformat()}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.info("http: " + fmt, *args)

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = (self.path or "/").split("?")[0]
        if path == "/api/schedule":
            body = json.dumps(build_dataset(), ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
            return
        html = load_index()
        if html is None:
            self._send(404, "index.html не найден: нет файла ни в корне, ни в папке miniapp/")
            return
        data = json.dumps(build_dataset(), ensure_ascii=False)
        if "/*__DATA__*/null" in html:
            html = html.replace("/*__DATA__*/null", data)
        else:
            html = re.sub(r"/\*__DATA__\*/\s*null", data, html)
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")


def run_web():
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
        srv.serve_forever()
    except Exception as e:
        log.error("веб-сервер упал: %s", e)


# ---------------- запуск ----------------

def main():
    if not TOKEN:
        log.error("Не задан BOT_TOKEN — бот не запустится.")
        raise SystemExit(1)
    init_db()
    seed_staff()
    threading.Thread(target=run_web, daemon=True).start()
    log.info("miniapp: раздаю график на порту %d", PORT)
    log.info("bot: запущен")
    bot.infinity_polling(skip_pending=True, timeout=60)


if __name__ == "__main__":
    main()
