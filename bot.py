
# -*- coding: utf-8 -*-
"""
Бот «График дежурств»: собирает пожелания по дежурствам и отпуска из рабочей
группы в Telegram и показывает график в Mini App (две таблицы: дежурства и отпуска).

Зависимости: pip install pyTelegramBotAPI

Переменные окружения:
  BOT_TOKEN    — токен бота от BotFather (обязательно)
  MINIAPP_URL  — публичный адрес мини-аппа, напр. https://ваш-адрес-bothost/ (для кнопки «График»)
  MINIAPP_PORT — порт раздачи статики (по умолчанию 3000)
  ADMIN_IDS    — Telegram ID админов через запятую (необязательно)
  ADMIN_CODE   — код для команды «/админ <код>» (необязательно)
  DATA_DIR     — каталог базы (по умолчанию /app/data на Bothost, иначе ./data)

ВАЖНО: чтобы бот видел обычные сообщения в группе, в BotFather нужно
/setprivacy -> Disable, либо назначить бота админом группы.
"""

import calendar
import html
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import telebot
    from telebot import types
except ImportError:  # позволяет импортировать модуль для тестов парсера
    telebot = None
    types = None

# ---------------- конфигурация ----------------

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x) for x in re.findall(r"\d+", os.environ.get("ADMIN_IDS", ""))}
ADMIN_CODE = os.environ.get("ADMIN_CODE", "").strip()
DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
if os.path.isdir("/app/data"):
    DATA_DIR = Path("/app/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "duty_bot.db"
BASE_DIR = Path(__file__).resolve().parent
MINIAPP_PORT = int(os.environ.get("MINIAPP_PORT", "3000"))
MINIAPP_URL = os.environ.get("MINIAPP_URL", "").strip().rstrip("/")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML") if (telebot and BOT_TOKEN) else None

MAX_TEXT_LEN = 2000
MAX_RANGE_DAYS = 400

HELP_TEXT = (
    "<b>График дежурств</b> — я собираю пожелания и отпуска, а график показываю в мини-аппе.\n\n"
    "Просто пишите в группе как обычно:\n"
    "• «не могу 12–15 января» — отмечу, что вы не можете дежурить;\n"
    "• «в отпуск с 5 по 20 июля» — запишу отпуск.\n"
    "После сообщения бот покажет кнопки ✅/✗ для подтверждения.\n\n"
    "<b>Команды</b>\n"
    "/график — открыть мини-апп с графиком\n"
    "/немогу 12.01–15.01 — отметить дни «не могу»\n"
    "/могу 12.01 — снять отметку «не могу»\n"
    "/отпуск 01.07-20.07 — записать отпуск\n"
    "/отменить_отпуск 05.07 — удалить отпуск, задевающий эти даты\n"
    "/мои — мои отметки и отпуска\n"
    "/кто_я — как я записан в графике\n"
    "/я Фамилия — привязать мой Telegram к фамилии из штатного списка\n"
    "/help — эта справка\n\n"
    "<b>Для админов</b>\n"
    "/сотрудники — список сотрудников\n"
    "/дежурство &lt;имя&gt; &lt;даты&gt; — назначить дежурство (зелёные точки)\n"
    "/снять_дежурство &lt;имя&gt; &lt;даты&gt;\n"
    "/удалить_немогу &lt;имя&gt; &lt;даты&gt;\n"
    "/удалить_отпуск &lt;имя&gt; &lt;даты&gt;\n"
    "/имя &lt;запрос&gt; = &lt;Новое имя&gt; — переименовать\n"
    "/удалить_сотрудника &lt;имя&gt;\n"
    "/все — сводка по всем\n"
    "/админ &lt;код&gt; — стать админом (если задан ADMIN_CODE)"
)

# ---------------- база данных ----------------

_conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
_conn.row_factory = sqlite3.Row
try:
    _conn.execute("PRAGMA journal_mode=WAL")
except sqlite3.DatabaseError:
    pass
DB_LOCK = threading.Lock()


def q(sql, args=(), commit=False):
    with DB_LOCK:
        cur = _conn.execute(sql, args)
        rows = cur.fetchall()
        if commit:
            _conn.commit()
        return rows


def execq(sql, args=()):
    with DB_LOCK:
        cur = _conn.execute(sql, args)
        _conn.commit()
        return cur.rowcount


def init_db():
    q("CREATE TABLE IF NOT EXISTS admins(tg_id INTEGER PRIMARY KEY)")
    q("""CREATE TABLE IF NOT EXISTS staff(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_id INTEGER UNIQUE,
            name TEXT NOT NULL,
            created_at TEXT)""")
    q("""CREATE TABLE IF NOT EXISTS unavail(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id INTEGER NOT NULL,
            day TEXT NOT NULL)""")
    q("CREATE UNIQUE INDEX IF NOT EXISTS ux_unavail ON unavail(staff_id, day)")
    q("""CREATE TABLE IF NOT EXISTS vacations(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id INTEGER NOT NULL,
            d_from TEXT NOT NULL,
            d_to TEXT NOT NULL,
            note TEXT)""")
    q("""CREATE TABLE IF NOT EXISTS duties(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            note TEXT)""")
    q("CREATE UNIQUE INDEX IF NOT EXISTS ux_duties ON duties(staff_id, day)")


def is_admin(tg_id):
    if tg_id in ADMIN_IDS:
        return True
    return bool(q("SELECT 1 FROM admins WHERE tg_id=?", (tg_id,)))


def add_admin(tg_id):
    execq("INSERT OR IGNORE INTO admins(tg_id) VALUES(?)", (tg_id,))


def today_iso():
    return date.today().isoformat()


def staff_by_tg(tg_id):
    r = q("SELECT * FROM staff WHERE tg_id=?", (tg_id,))
    return r[0] if r else None


def ensure_staff(user):
    r = staff_by_tg(user.id)
    name = " ".join(x for x in [user.first_name, user.last_name] if x).strip() or str(user.id)
    if r is None:
        execq("INSERT INTO staff(tg_id, name, created_at) VALUES(?,?,?)",
              (user.id, name, today_iso()))
        r = staff_by_tg(user.id)
    return r


def find_staff(query):
    s = query.strip().lower()
    if not s:
        return []
    if s.isdigit():
        return q("SELECT * FROM staff WHERE id=? OR tg_id=?", (int(s), int(s)))
    return q("SELECT * FROM staff WHERE lower(name) LIKE ?", ("%" + s + "%",))


# ---------------- штатный список сотрудников ----------------

SEED_STAFF = [
    "Карапетян К.А.", "Баютина О.А.", "Билялов М.Ф.", "Гусаков А.Н.",
    "Евсеев А.В.", "Захарова Т.Д.", "Змысля Н.А.", "Зуев Д.В.",
    "Ким В.В.", "Козлов И.М.", "Кожахметов А.С.", "Обухов В.А.",
    "Панасенко В.О.", "Торубара И.А.", "Гнусков А.М.", "Максимова А.Д.",
    "Бужеря Е.В.", "Солопун С.В.", "Таранец Ю.А.", "Драницын В.В.",
    "Костин И.С.", "Мишуткин В.В.", "Шаров А.А.",
]


def seed_staff():
    """Добавляет сотрудников из штатного списка, если их ещё нет."""
    init_db()
    n = 0
    for name in SEED_STAFF:
        if not q("SELECT 1 FROM staff WHERE lower(name)=lower(?)", (name,)):
            execq("INSERT INTO staff(name, created_at) VALUES(?,?)", (name, today_iso()))
            n += 1
    print("seed_staff: добавлено %s из %s" % (n, len(SEED_STAFF)))


# ---------------- запись данных ----------------

def expand(ranges):
    """Список (start, end) -> плоский список дат (с ограничением длины)."""
    days = []
    for a, b in ranges:
        if b < a:
            a, b = b, a
        if (b - a).days > MAX_RANGE_DAYS:
            b = a + timedelta(days=MAX_RANGE_DAYS)
        d = a
        while d <= b:
            days.append(d)
            d += timedelta(days=1)
    return days


def add_unavail(staff_id, ranges):
    n = 0
    for d in expand(ranges):
        n += execq("INSERT OR IGNORE INTO unavail(staff_id, day) VALUES(?,?)",
                   (staff_id, d.isoformat()))
    return n


def remove_unavail(staff_id, ranges):
    return _delete_days("unavail", staff_id, expand(ranges))


def _delete_days(table, staff_id, days):
    keys = [d.isoformat() for d in days]
    total = 0
    for i in range(0, len(keys), 100):
        chunk = keys[i:i + 100]
        marks = ",".join("?" * len(chunk))
        total += execq("DELETE FROM %s WHERE staff_id=? AND day IN (%s)" % (table, marks),
                       [staff_id] + chunk)
    return total


def _merge_spans(spans):
    spans = [sorted(s) for s in spans]
    changed = True
    while changed:
        changed = False
        for i in range(len(spans)):
            for j in range(i + 1, len(spans)):
                a1, b1 = spans[i]
                a2, b2 = spans[j]
                if not (b1 < a2 or b2 < a1):
                    spans[i] = [min(a1, a2), max(b1, b2)]
                    del spans[j]
                    changed = True
                    break
            if changed:
                break
    return [tuple(s) for s in spans]


def add_vacation(staff_id, ranges):
    spans = [(min(a, b), max(a, b)) for a, b in ranges]
    existing = q("SELECT id, d_from, d_to FROM vacations WHERE staff_id=?", (staff_id,))
    for r in existing:
        a = date.fromisoformat(r["d_from"])
        b = date.fromisoformat(r["d_to"])
        spans.append((a, b))
        execq("DELETE FROM vacations WHERE id=?", (r["id"],))
    spans = _merge_spans(spans)
    for a, b in spans:
        execq("INSERT INTO vacations(staff_id, d_from, d_to) VALUES(?,?,?)",
              (staff_id, a.isoformat(), b.isoformat()))
    return sum((b - a).days + 1 for a, b in spans)


def remove_vacations(staff_id, ranges):
    n = 0
    for a, b in ranges:
        if b < a:
            a, b = b, a
        n += execq("DELETE FROM vacations WHERE staff_id=? AND NOT (d_to < ? OR d_from > ?)",
                   (staff_id, a.isoformat(), b.isoformat()))
    return n


def add_duties(staff_id, ranges, note=None):
    n = 0
    for d in expand(ranges):
        n += execq("INSERT OR IGNORE INTO duties(staff_id, day, note) VALUES(?,?,?)",
                   (staff_id, d.isoformat(), note))
    return n


def remove_duties(staff_id, ranges):
    return _delete_days("duties", staff_id, expand(ranges))


# ---------------- парсер дат ----------------

MONTHS = [
    ("август", 8), ("сентябр", 9), ("октябр", 10), ("ноябр", 11),
    ("декабр", 12), ("январ", 1), ("феврал", 2), ("апрел", 4),
    ("март", 3), ("ма[йя]", 5), ("июн", 6), ("июл", 7),
]
MONTH_RE = "|".join(k for k, _ in MONTHS)

NUM_RE = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?![\d.])")
WORD_RE = re.compile(
    r"(?<![\d.])(\d{1,2})\s*(?:числа\s*)?(" + MONTH_RE + r")[а-я]*\.?(?:\s*(\d{2,4})\s*(?:года)?)?"
)
BARE_RE = re.compile(r"(?<![\d.])(\d{1,2})(?![\d.])")
RANGE_CHARS = set("—–-…")

VAC_RE = re.compile(r"отпуск|отпуска|отгул")
UNAVAIL_RE = re.compile(
    r"не\s+мог|не\s+смог|нельзя|не\s+дежур|невозможно|в\s+отъезде|командиров|боле[юу]|болен|болеет"
    r"|не\s+став|не\s+назнач|меня\s+не\s+будет|не\s+план|уберите\s+меня|не\s+хочу\s+дежур"
)


def _classify_sep(sep):
    core = sep.strip().strip(" \t,;()+").strip()
    if not core:
        return "list"
    if core in ("по", "до") or set(core) <= RANGE_CHARS:
        return "range"
    if core in ("и", "или", "а"):
        return "list"
    return "break"


def _collect_atoms(t):
    """Атомы дат: (start, end, day, month|None, year|None)."""
    raw = []
    for m in NUM_RE.finditer(t):
        y = None
        if m.group(3):
            yy = int(m.group(3))
            y = yy + 2000 if yy < 100 else yy
        raw.append([m.start(), m.end(), int(m.group(1)), int(m.group(2)), y])
    for m in WORD_RE.finditer(t):
        if any(not (m.start() >= e or m.end() <= s) for s, e, *_ in raw):
            continue
        word = m.group(2)
        month = next((v for k, v in MONTHS if re.match(k, word)), None)
        y = None
        if m.group(3):
            yy = int(m.group(3))
            y = yy + 2000 if yy < 100 else yy
        raw.append([m.start(), m.end(), int(m.group(1)), month, y])
    atoms = sorted(raw, key=lambda r: r[0])
    out, last_end = [], -1
    for a in atoms:
        if a[0] >= last_end:
            out.append({"s": a[0], "e": a[1], "day": a[2], "month": a[3], "year": a[4],
                        "word": a[3] is not None})
            last_end = a[1]
    used = [(o["s"], o["e"]) for o in out]
    for m in BARE_RE.finditer(t):
        s, e = m.span()
        if any(not (e <= us or s >= ue) for us, ue in used):
            continue
        out.append({"s": s, "e": e, "day": int(m.group(1)), "month": None, "year": None,
                    "word": False})
    out.sort(key=lambda o: o["s"])
    return out


def _month_for(atom, anchors, t):
    if atom["month"] is not None:
        return atom["month"]
    before = [a["month"] for a in anchors if a["s"] < atom["s"]]
    if before:
        return before[-1]
    after = [a["month"] for a in anchors if a["s"] > atom["s"]]
    if after:
        return after[0]
    return None


def _date_of(day, month, year, today):
    """Собирает дату, подтягивая «следующий» месяц/год для прошедших дат."""
    if month is None:
        if day < today.day:
            m, y = today.month + 1, today.year
            if m > 12:
                m, y = 1, y + 1
            month, year = m, y
        else:
            month, year = today.month, today.year
    if year is None:
        y = today.year
        if (month, day) < (today.month, today.day):
            y += 1
        year = y
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_dates(text, today=None):
    """Возвращает список диапазонов (start, end). [] — дат не найдено."""
    today = today or date.today()
    t = " " + text.lower() + " "
    atoms = _collect_atoms(t)
    if not atoms:
        return []

    # цепочки: атомы, соединённые разделителями list/range
    chains, cur = [], []
    for i, a in enumerate(atoms):
        kind = None
        if i > 0:
            kind = _classify_sep(t[atoms[i - 1]["e"]:a["s"]])
        if kind == "break":
            chains.append(cur)
            cur = []
        cur.append([a, kind])
    chains.append(cur)

    has_chisl = "числ" in t
    segments = []
    for chain in chains:
        keep = has_chisl or any(x[0]["month"] is not None for x in chain)
        seg = []
        chain_segs = []
        for a, kind in chain:
            if kind == "range" and seg:
                seg.append(a)
            else:
                if seg:
                    chain_segs.append(seg)
                seg = [a]
        if seg:
            chain_segs.append(seg)
        for seg in chain_segs:
            if not keep and len(seg) < 2:  # одиночное «голое» число — не дата
                continue
            segments.append(seg)

    if not segments:
        return []

    anchors = [a for a in atoms if a["month"] is not None]
    ranges = []
    for seg in segments:
        ds = []
        for a in seg:
            month = _month_for(a, anchors, t)
            d = _date_of(a["day"], month, a["year"], today)
            if d is not None:
                ds.append(d)
        if not ds:
            continue
        start, end = ds[0], ds[-1]
        if end < start:
            if end.month == start.month:
                end = date(end.year + 1, end.month, end.day)
            else:
                m, y = end.month + 1, end.year
                if m > 12:
                    m, y = 1, y + 1
                end = date(y, m, end.day)
        ranges.append((start, end))
    return ranges


def parse_request(text, today=None):
    """Классификация свободного сообщения: vacation / unavailable / ничего."""
    today = today or date.today()
    ranges = parse_dates(text, today)
    t = text.lower()
    if not ranges:
        return {"type": None, "ranges": []}
    if VAC_RE.search(t):
        typ = "vac"
    elif UNAVAIL_RE.search(t):
        typ = "unav"
    else:
        typ = None
    return {"type": typ, "ranges": ranges}


# ---------------- форматирование ----------------

def esc(s):
    return html.escape(str(s), quote=False)


def fmt_d(d):
    return d.strftime("%d.%m") if d.year == date.today().year else d.strftime("%d.%m.%Y")


def fmt_ranges(ranges):
    return ", ".join(fmt_d(a) if a == b else "%s–%s" % (fmt_d(a), fmt_d(b)) for a, b in ranges)


def group_days(days):
    """Отсортированные даты -> компактные диапазоны."""
    ds = sorted(set(days))
    out = []
    for d in ds:
        if out and (d - out[-1][1]).days == 1:
            out[-1][1] = d
        else:
            out.append([d, d])
    return [(a, b) for a, b in out]


def cmd_args(m):
    parts = (m.text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


# ---------------- подтверждения ----------------

PENDING = {}
PENDING_TTL = 3600


def _cleanup_pending():
    now = time.time()
    for k in [k for k, v in PENDING.items() if now - v["ts"] > PENDING_TTL]:
        PENDING.pop(k, None)


def describe(p):
    if p["type"] == "vac":
        return "отпуск " + fmt_ranges(p["ranges"])
    return "не может дежурить " + fmt_ranges(p["ranges"])


def ask_confirm(m, typ, ranges):
    staff = ensure_staff(m.from_user)
    _cleanup_pending()
    key = uuid.uuid4().hex[:8]
    PENDING[key] = {"staff_id": staff["id"], "user_id": m.from_user.id, "type": typ,
                    "ranges": ranges, "ts": time.time()}
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("✅ Запомнить", callback_data="ok:" + key),
           types.InlineKeyboardButton("✗ Нет", callback_data="no:" + key))
    sent = bot.reply_to(
        m,
        "📝 <b>%s</b>: %s\nЗаписать в график?" % (esc(staff["name"]), describe(PENDING[key])),
        reply_markup=kb,
    )
    PENDING[key]["msg"] = (m.chat.id, sent.message_id)


def apply_pending(p):
    if p["type"] == "vac":
        return add_vacation(p["staff_id"], p["ranges"])
    return add_unavail(p["staff_id"], p["ranges"])


# ---------------- обработчики ----------------

def register_handlers():
    @bot.message_handler(commands=["start", "help"])
    def cmd_start(m):
        bot.reply_to(m, HELP_TEXT)

    @bot.message_handler(commands=["график"])
    def cmd_grafik(m):
        if not MINIAPP_URL:
            bot.reply_to(m, "Мини-апп не настроен: задайте переменную окружения MINIAPP_URL.")
            return
        kb = types.InlineKeyboardMarkup()
        if m.chat.type == "private":
            kb.add(types.InlineKeyboardButton("📊 Открыть график",
                                              web_app=types.WebAppInfo(url=MINIAPP_URL)))
        else:
            kb.add(types.InlineKeyboardButton("📊 Открыть график", url=MINIAPP_URL))
        bot.reply_to(m, "График дежурств и отпусков:", reply_markup=kb)

    def _own_change(m, typ):
        arg = cmd_args(m)
        ranges = parse_dates(arg) if arg else []
        if not ranges:
            bot.reply_to(m, "Укажите даты, например: <code>/немогу 12.01–15.01</code> "
                            "или <code>/немогу 5–9 января</code>")
            return None
        staff = ensure_staff(m.from_user)
        return staff, ranges

    @bot.message_handler(commands=["немогу"])
    def cmd_nemogu(m):
        got = _own_change(m, "unav")
        if not got:
            return
        staff, ranges = got
        n = add_unavail(staff["id"], ranges)
        bot.reply_to(m, "✅ %s: не можете дежурить %s (%s дн.)" %
                        (esc(staff["name"]), fmt_ranges(ranges), n))

    @bot.message_handler(commands=["могу"])
    def cmd_mogu(m):
        got = _own_change(m, "unav")
        if not got:
            return
        staff, ranges = got
        n = remove_unavail(staff["id"], ranges)
        bot.reply_to(m, "✅ %s: снято «не могу» на %s (%s дн.)" %
                        (esc(staff["name"]), fmt_ranges(ranges), n))

    @bot.message_handler(commands=["отпуск"])
    def cmd_otpusk(m):
        got = _own_change(m, "vac")
        if not got:
            return
        staff, ranges = got
        n = add_vacation(staff["id"], ranges)
        bot.reply_to(m, "✅ %s: отпуск %s (%s дн.)" %
                        (esc(staff["name"]), fmt_ranges(ranges), n))

    @bot.message_handler(commands=["отменить_отпуск"])
    def cmd_cancel_vac(m):
        got = _own_change(m, "vac")
        if not got:
            return
        staff, ranges = got
        n = remove_vacations(staff["id"], ranges)
        bot.reply_to(m, "✅ Удалено отпусков: %s" % n)

    @bot.message_handler(commands=["мои"])
    def cmd_moi(m):
        staff = ensure_staff(m.from_user)
        lines = ["<b>%s</b>" % esc(staff["name"])]
        unav = q("SELECT day FROM unavail WHERE staff_id=? ORDER BY day", (staff["id"],))
        gr = group_days([date.fromisoformat(r["day"]) for r in unav])
        lines.append("Не может дежурить: " + (fmt_ranges(gr) if gr else "—"))
        vac = q("SELECT d_from, d_to FROM vacations WHERE staff_id=? ORDER BY d_from",
                (staff["id"],))
        if vac:
            vr = [(date.fromisoformat(r["d_from"]), date.fromisoformat(r["d_to"])) for r in vac]
            lines.append("Отпуска: " + fmt_ranges(vr))
        else:
            lines.append("Отпуска: —")
        duty = q("SELECT day FROM duties WHERE staff_id=? ORDER BY day", (staff["id"],))
        gd = group_days([date.fromisoformat(r["day"]) for r in duty])
        lines.append("Дежурства: " + (fmt_ranges(gd) if gd else "—"))
        bot.reply_to(m, "\n".join(lines))

    @bot.message_handler(commands=["кто_я"])
    def cmd_who(m):
        staff = ensure_staff(m.from_user)
        bot.reply_to(m, "Вы записаны как: <b>%s</b> (id %s, tg %s)" %
                        (esc(staff["name"]), staff["id"], m.from_user.id))

    @bot.message_handler(commands=["я"])
    def cmd_link_me(m):
        """Привязка аккаунта к фамилии из штатного списка: /я Карапетян"""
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
            bot.reply_to(m, "Вы уже записаны как <b>%s</b>. "
                            "Попросите админа удалить эту запись: /удалить_сотрудника %s"
                            % (esc(old["name"]), esc(old["name"])))
            return
        execq("UPDATE staff SET tg_id=? WHERE id=?", (m.from_user.id, r["id"]))
        bot.reply_to(m, "✅ Теперь вы в графике как <b>%s</b>." % esc(r["name"]))

    # ---------- админские ----------

    def _resolve_admin_target(m, tokens):
        """Возвращает (staff|None, date_part, problem|None)."""
        if not tokens:
            return None, "", "Укажите имя и даты: /дежурство Иванов 20.01-25.01"
        for k in range(1, min(3, len(tokens)) + 1):
            name_part = " ".join(tokens[:k])
            date_part = " ".join(tokens[k:])
            if not date_part:
                return None, "", "Не хватает дат: /дежурство Иванов 20.01-25.01"
            rows = find_staff(name_part)
            if len(rows) == 1:
                return rows[0], date_part, None
            if len(rows) > 1:
                names = ", ".join(esc(r["name"]) for r in rows[:10])
                return None, "", "Уточните, кого именно: %s" % names
        return None, "", "Сотрудник «%s» не найден. См. /сотрудники" % esc(tokens[0])

    def _admin_dates_cmd(m, verb):
        arg = cmd_args(m)
        tokens = arg.split()
        if not tokens:
            bot.reply_to(m, "Формат: /%s &lt;имя&gt; &lt;даты&gt;" % verb)
            return
        staff, date_part, problem = _resolve_admin_target(m, tokens)
        if problem:
            bot.reply_to(m, problem)
            return
        ranges = parse_dates(date_part)
        if not ranges:
            bot.reply_to(m, "Даты не распознаны: %s" % esc(date_part))
            return
        return staff, ranges

    @bot.message_handler(commands=["сотрудники"])
    def cmd_staff(m):
        if not is_admin(m.from_user.id):
            bot.reply_to(m, "Только для админов.")
            return
        rows = q("SELECT s.id, s.name, s.tg_id FROM staff s ORDER BY lower(s.name)")
        if not rows:
            bot.reply_to(m, "Сотрудников пока нет — они появятся после первых сообщений.")
            return
        lines = []
        for r in rows:
            u = q("SELECT COUNT(*) c FROM unavail WHERE staff_id=?", (r["id"],))[0]["c"]
            v = q("SELECT COUNT(*) c FROM vacations WHERE staff_id=?", (r["id"],))[0]["c"]
            d = q("SELECT COUNT(*) c FROM duties WHERE staff_id=?", (r["id"],))[0]["c"]
            tg = " (tg)" if r["tg_id"] else ""
            lines.append("%s. %s%s — не может: %s, отпусков: %s, дежурств: %s" %
                         (r["id"], esc(r["name"]), tg, u, v, d))
        bot.reply_to(m, "\n".join(lines))

    @bot.message_handler(commands=["имя"])
    def cmd_rename(m):
        if not is_admin(m.from_user.id):
            bot.reply_to(m, "Только для админов.")
            return
        arg = cmd_args(m)
        if "=" not in arg:
            bot.reply_to(m, "Формат: /имя &lt;запрос&gt; = &lt;Новое имя&gt;")
            return
        query, new_name = [x.strip() for x in arg.split("=", 1)]
        rows = find_staff(query)
        if len(rows) != 1:
            bot.reply_to(m, "Найдено сотрудников: %s" % len(rows))
            return
        execq("UPDATE staff SET name=? WHERE id=?", (new_name, rows[0]["id"]))
        bot.reply_to(m, "✅ Теперь это <b>%s</b>." % esc(new_name))

    @bot.message_handler(commands=["дежурство"])
    def cmd_duty(m):
        if not is_admin(m.from_user.id):
            bot.reply_to(m, "Только для админов.")
            return
        got = _admin_dates_cmd(m, "дежурство")
        if not got:
            return
        staff, ranges = got
        n = add_duties(staff["id"], ranges)
        bot.reply_to(m, "✅ Дежурство: <b>%s</b> %s (%s дн.)" %
                        (esc(staff["name"]), fmt_ranges(ranges), n))

    @bot.message_handler(commands=["снять_дежурство"])
    def cmd_unduty(m):
        if not is_admin(m.from_user.id):
            bot.reply_to(m, "Только для админов.")
            return
        got = _admin_dates_cmd(m, "снять_дежурство")
        if not got:
            return
        staff, ranges = got
        n = remove_duties(staff["id"], ranges)
        bot.reply_to(m, "✅ Снято дежурств: %s" % n)

    @bot.message_handler(commands=["удалить_немогу"])
    def cmd_del_unav(m):
        if not is_admin(m.from_user.id):
            bot.reply_to(m, "Только для админов.")
            return
        got = _admin_dates_cmd(m, "удалить_немогу")
        if not got:
            return
        staff, ranges = got
        n = remove_unavail(staff["id"], ranges)
        bot.reply_to(m, "✅ Удалено отметок «не могу»: %s" % n)

    @bot.message_handler(commands=["удалить_отпуск"])
    def cmd_del_vac(m):
        if not is_admin(m.from_user.id):
            bot.reply_to(m, "Только для админов.")
            return
        got = _admin_dates_cmd(m, "удалить_отпуск")
        if not got:
            return
        staff, ranges = got
        n = remove_vacations(staff["id"], ranges)
        bot.reply_to(m, "✅ Удалено отпусков: %s" % n)

    @bot.message_handler(commands=["удалить_сотрудника"])
    def cmd_del_staff(m):
        if not is_admin(m.from_user.id):
            bot.reply_to(m, "Только для админов.")
            return
        arg = cmd_args(m)
        rows = find_staff(arg)
        if len(rows) != 1:
            bot.reply_to(m, "Найдено сотрудников: %s" % len(rows))
            return
        sid = rows[0]["id"]
        for tbl in ("unavail", "duties"):
            execq("DELETE FROM %s WHERE staff_id=?" % tbl, (sid,))
        execq("DELETE FROM vacations WHERE staff_id=?", (sid,))
        execq("DELETE FROM staff WHERE id=?", (sid,))
        bot.reply_to(m, "✅ Сотрудник <b>%s</b> и все его записи удалены." % esc(rows[0]["name"]))
        seed_staff()  # если удалили кого-то из штатного списка — вернём (без tg_id)

    @bot.message_handler(commands=["все"])
    def cmd_all(m):
        if not is_admin(m.from_user.id):
            bot.reply_to(m, "Только для админов.")
            return
        rows = q("SELECT id, name FROM staff ORDER BY lower(name)")
        if not rows:
            bot.reply_to(m, "Пока пусто.")
            return
        lines = []
        for r in rows:
            sid = r["id"]
            unav = q("SELECT day FROM unavail WHERE staff_id=? ORDER BY day", (sid,))
            gr = group_days([date.fromisoformat(x["day"]) for x in unav])
            duty = q("SELECT day FROM duties WHERE staff_id=? ORDER BY day", (sid,))
            gd = group_days([date.fromisoformat(x["day"]) for x in duty])
            vac = q("SELECT d_from, d_to FROM vacations WHERE staff_id=? ORDER BY d_from", (sid,))
            vr = [(date.fromisoformat(v["d_from"]), date.fromisoformat(v["d_to"])) for v in vac]
            lines.append("<b>%s</b>\n  Не может: %s\n  Дежурства: %s\n  Отпуска: %s" % (
                esc(r["name"]),
                fmt_ranges(gr) if gr else "—",
                fmt_ranges(gd) if gd else "—",
                fmt_ranges(vr) if vr else "—"))
        bot.reply_to(m, "\n".join(lines))

    @bot.message_handler(commands=["админ"])
    def cmd_admin(m):
        arg = cmd_args(m)
        if ADMIN_CODE and arg == ADMIN_CODE:
            add_admin(m.from_user.id)
            bot.reply_to(m, "✅ Теперь вы админ этого бота.")
        elif is_admin(m.from_user.id):
            bot.reply_to(m, "Вы уже админ.")
        else:
            bot.reply_to(m, "Нужен код администратора: /админ &lt;код&gt; "
                            "(переменная окружения ADMIN_CODE).")

    # ---------- свободные сообщения ----------

    @bot.message_handler(func=lambda m: True, content_types=["text"])
    def on_text(m):
        if not m.text or m.text.startswith("/"):
            return
        if len(m.text) > MAX_TEXT_LEN:
            return
        if m.from_user and m.from_user.is_bot:
            return
        res = parse_request(m.text)
        if res["type"] is None:
            if res["ranges"]:
                # даты есть, но непонятно, отпуск это или «не могу» — тихо не реагируем
                return
            if VAC_RE.search(m.text.lower()) or UNAVAIL_RE.search(m.text.lower()):
                bot.reply_to(m, "Не понял даты 🙈 Напишите, пожалуйста, так: "
                                "«не могу 12–15 января» или «отпуск с 5 по 20 июля».")
            return
        ask_confirm(m, res["type"], res["ranges"])

    @bot.callback_query_handler(
        func=lambda c: c.data and (c.data.startswith("ok:") or c.data.startswith("no:")))
    def on_confirm(c):
        key = c.data.split(":", 1)[1]
        p = PENDING.pop(key, None)
        if not p:
            bot.answer_callback_query(c.id, "Уже неактуально")
            return
        allowed = c.from_user.id == p["user_id"] or is_admin(c.from_user.id)
        if not allowed:
            bot.answer_callback_query(c.id, "Подтвердить может только автор сообщения или админ")
            return
        chat_id, msg_id = p["msg"]
        if c.data.startswith("no:"):
            try:
                bot.edit_message_text("✗ Отменено.", chat_id, msg_id)
            except Exception:
                pass
            bot.answer_callback_query(c.id, "Отменено")
            return
        n = apply_pending(p)
        try:
            bot.edit_message_text("✅ Записано: %s (%s дн.)" % (esc(describe(p)), n),
                                  chat_id, msg_id)
        except Exception:
            pass
        bot.answer_callback_query(c.id, "Записано")


# ---------------- данные для мини-аппа ----------------

def dataset():
    staff = q("SELECT id, name FROM staff ORDER BY lower(name)")
    names = {r["id"]: r["name"] for r in staff}
    unav = {}
    for r in q("SELECT staff_id, day FROM unavail"):
        unav.setdefault(str(r["staff_id"]), []).append(r["day"])
    for k in unav:
        unav[k].sort()
    duty = {}
    for r in q("SELECT staff_id, day FROM duties"):
        duty.setdefault(str(r["staff_id"]), []).append(r["day"])
    for k in duty:
        duty[k].sort()
    vacs = []
    months = set()
    for r in q("SELECT staff_id, d_from, d_to FROM vacations ORDER BY d_from"):
        vacs.append({"id": r["staff_id"], "name": names.get(r["staff_id"], "?"),
                     "from": r["d_from"], "to": r["d_to"]})
        d = date.fromisoformat(r["d_from"])
        end = date.fromisoformat(r["d_to"])
        while d <= end:
            months.add(d.strftime("%Y-%m"))
            if d.day == 1:
                d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
            else:
                d = date(d.year, d.month, 1)
    for lst in list(unav.values()) + list(duty.values()):
        months.update(x[:7] for x in lst)
    t = date.today()
    months.add(t.strftime("%Y-%m"))
    nm = (t.replace(day=28) + timedelta(days=6)).replace(day=1)
    months.add(nm.strftime("%Y-%m"))
    return {
        "months": sorted(months),
        "today": t.isoformat(),
        "staff": [{"id": r["id"], "name": r["name"]} for r in staff],
        "unavail": unav,
        "duties": duty,
        "vacations": vacs,
    }


# ---------------- раздача мини-аппа ----------------

class MiniAppHandler(BaseHTTPRequestHandler):

    def _template_text(self):
        # ищем index.html и в корне проекта, и в папке miniapp/
        for p in (BASE_DIR / "index.html", BASE_DIR / "miniapp" / "index.html"):
            try:
                return p.read_text("utf-8")
            except OSError:
                continue
        return None

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html", "/miniapp", "/miniapp/"):
            tpl = self._template_text()
            if tpl is None:
                self._send(404, "index.html не найден (нет файла ни в корне проекта, "
                                 "ни в папке miniapp/)")
                return
            data = json.dumps(dataset(), ensure_ascii=False)
            body = tpl.replace("/*__DATA__*/null", data).encode("utf-8")
            self._send(200, body, "text/html; charset=utf-8")
        elif path in ("/api/schedule", "/data.json"):
            data = json.dumps(dataset(), ensure_ascii=False).encode("utf-8")
            self._send(200, data, "application/json; charset=utf-8")
        elif path == "/health":
            self._send(200, "ok", "text/plain; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_miniapp():
    if not MINIAPP_URL:
        print("miniapp: MINIAPP_URL не задан — кнопка «График» не появится, "
              "команда /график даст подсказку")
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", MINIAPP_PORT), MiniAppHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print("miniapp: раздаю график на порту %s" % MINIAPP_PORT)
        return srv
    except OSError as e:
        print("miniapp: не удалось занять порт %s: %s" % (MINIAPP_PORT, e))
        return None


# ---------------- запуск ----------------

def main():
    if telebot is None:
        raise SystemExit("Не установлен pyTelegramBotAPI: pip install pyTelegramBotAPI")
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN (переменная окружения).")
    init_db()
    seed_staff()
    register_handlers()
    start_miniapp()
    try:
        bot.set_my_commands([
            types.BotCommand("график", "Открыть график дежурств"),
            types.BotCommand("немогу", "Отметить дни «не могу»"),
            types.BotCommand("могу", "Снять отметку «не могу»"),
            types.BotCommand("отпуск", "Записать отпуск"),
            types.BotCommand("мои", "Мои отметки"),
            types.BotCommand("help", "Справка"),
        ])
    except Exception as e:
        print("bot: не удалось установить меню команд:", e)
    print("bot: запущен")
    bot.infinity_polling(skip_pending=True, timeout=30)


if __name__ == "__main__":
    main()
