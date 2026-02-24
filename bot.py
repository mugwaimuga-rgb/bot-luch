#!/usr/bin/env python3
"""
Telegram-бот записи к специалистам
Кабинеты: 403, 404, 405 | Время: 8:00-21:00 (шаг 1 час) | Часовой пояс: Якутск
"""

import logging
import sqlite3
import calendar as cal_module
import uuid
import asyncio
import io
import csv
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ConversationHandler, ContextTypes
)

# ══════════════════════════════════════════════════════════════
# КОНФИГУРАЦИЯ
# ══════════════════════════════════════════════════════════════
TOKEN = "8086309522:AAEPISRpNVxSmIBz4ZwxFhbw20JlTTswU1I"
TZ    = ZoneInfo("Asia/Yakutsk")  # Якутское время

# Впишите ваш user_id после команды /id (без кавычек!)
ADMIN_IDS = [482670521]  # Пример: [123456789, 987654321]

# Впишите user_id специалистов после того как они напишут /id вашему боту
SPECIALISTS_DICT = {
    # 111111111: "Татьяна",
    # 222222222: "Сарыал",
    # 333333333: "Анна",
    # 444444444: "Михаил",
    # 555555555: "Вероника",
    # 666666666: "Анжелика",
}

# Список специалистов для меню записи
SPECIALISTS = ["Татьяна", "Сарыал", "Анна", "Михаил", "Вероника", "Анжелика"]
ROOMS       = ["403", "404", "405"]
TIME_SLOTS  = [f"{h:02d}:00" for h in range(8, 22)]  # 08:00 … 21:00 (14 слотов)

MONTHS_RU = [
    "", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"
]

# ══════════════════════════════════════════════════════════════
# СОСТОЯНИЯ ConversationHandler
# ══════════════════════════════════════════════════════════════
(S_MENU, S_DATE, S_SPEC, S_ROOM, S_TIME,
 S_DUR, S_CLIENT, S_COMMENT, S_CONFIRM) = range(9)

# ══════════════════════════════════════════════════════════════
# БАЗА ДАННЫХ
# ══════════════════════════════════════════════════════════════
DB = "bookings.db"

def db_cols(table):
    with sqlite3.connect(DB) as c:
        try:
            return {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
        except sqlite3.OperationalError:
            return set()

def db_init():
    with sqlite3.connect(DB) as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                date          TEXT NOT NULL,
                time          TEXT NOT NULL,
                specialist    TEXT NOT NULL,
                room          TEXT NOT NULL,
                user_id       INTEGER NOT NULL,
                user_name     TEXT,
                client_name   TEXT,
                phone         TEXT,
                comment       TEXT,
                status        TEXT DEFAULT 'active',
                reminder_sent INTEGER DEFAULT 0,
                group_id      TEXT,
                created       TEXT DEFAULT (datetime('now'))
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS blocks (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                date       TEXT NOT NULL,
                time       TEXT NOT NULL,
                specialist TEXT,
                room       TEXT,
                reason     TEXT,
                created_by INTEGER,
                created    TEXT DEFAULT (datetime('now'))
            )
        """)
        # Миграция для старых баз данных
        cols = db_cols("bookings")
        if cols:
            for col, definition in [
                ("client_name",   "TEXT"),
                ("phone",         "TEXT"),
                ("comment",       "TEXT"),
                ("status",        "TEXT DEFAULT 'active'"),
                ("reminder_sent", "INTEGER DEFAULT 0"),
                ("group_id",      "TEXT"),
            ]:
                if col not in cols:
                    c.execute(f"ALTER TABLE bookings ADD COLUMN {col} {definition}")

# ── Чтение/запись ─────────────────────────────────────────────
def db_conflict(date_s, time, spec, room):
    with sqlite3.connect(DB) as c:
        if c.execute("SELECT 1 FROM bookings WHERE date=? AND time=? AND specialist=? AND status='active'",
                     (date_s, time, spec)).fetchone():
            return f"Специалист {spec} уже занят в {time}"
        if c.execute("SELECT 1 FROM bookings WHERE date=? AND time=? AND room=? AND status='active'",
                     (date_s, time, room)).fetchone():
            return f"Кабинет {room} уже занят в {time}"
        if c.execute("SELECT 1 FROM blocks WHERE date=? AND time=? AND (specialist IS NULL OR specialist=?)",
                     (date_s, time, spec)).fetchone():
            return f"Время {time} заблокировано"
    return None

def db_save_group(date_s, times, spec, room, uid, uname,
                  client_name=None, phone=None, comment=None):
    gid = str(uuid.uuid4())
    with sqlite3.connect(DB) as c:
        for tm in times:
            c.execute(
                "INSERT INTO bookings(date,time,specialist,room,user_id,user_name,"
                "client_name,phone,comment,status,reminder_sent,group_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,'active',0,?)",
                (date_s, tm, spec, room, uid, uname, client_name, phone, comment, gid)
            )
    return gid

def db_list(date_s):
    with sqlite3.connect(DB) as c:
        return c.execute(
            "SELECT time, specialist, room, client_name "
            "FROM bookings WHERE date=? AND status='active' ORDER BY time, room",
            (date_s,)
        ).fetchall()

def db_busy_spec(date_s, spec):
    with sqlite3.connect(DB) as c:
        return {r[0] for r in c.execute(
            "SELECT time FROM bookings WHERE date=? AND specialist=? AND status='active'",
            (date_s, spec))}

def db_busy_room(date_s, room):
    with sqlite3.connect(DB) as c:
        return {r[0] for r in c.execute(
            "SELECT time FROM bookings WHERE date=? AND room=? AND status='active'",
            (date_s, room))}

def db_busy_blocks(date_s, spec=None, room=None):
    q, params = "SELECT time FROM blocks WHERE date=?", [date_s]
    if spec is not None:
        q += " AND (specialist IS NULL OR specialist=?)"
        params.append(spec)
    if room is not None:
        q += " AND (room IS NULL OR room=?)"
        params.append(room)
    with sqlite3.connect(DB) as c:
        return {r[0] for r in c.execute(q, params)}

def db_my(uid):
    with sqlite3.connect(DB) as c:
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        return c.execute(
            "SELECT group_id, date, MIN(time), COUNT(time), specialist, room "
            "FROM bookings WHERE user_id=? AND status='active' AND date>=? "
            "GROUP BY group_id ORDER BY date, MIN(time)",
            (uid, today)
        ).fetchall()

def db_delete_group(gid, uid):
    with sqlite3.connect(DB) as c:
        cur = c.execute(
            "UPDATE bookings SET status='cancelled' WHERE group_id=? AND user_id=?",
            (gid, uid))
        return cur.rowcount > 0

def db_admin_delete_group(gid):
    with sqlite3.connect(DB) as c:
        cur = c.execute("UPDATE bookings SET status='cancelled' WHERE group_id=?", (gid,))
        return cur.rowcount > 0

# ══════════════════════════════════════════════════════════════
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ══════════════════════════════════════════════════════════════
def add_hours_str(t: str, k: int) -> str:
    return f"{int(t[:2]) + k:02d}:00"

def continuous_free_hours(date_s, start_time, spec, room):
    busy = (db_busy_spec(date_s, spec) |
            db_busy_room(date_s, room) |
            db_busy_blocks(date_s, spec, room))
    count = 0
    for k in range(len(TIME_SLOTS)):
        tt = add_hours_str(start_time, k)
        if tt not in TIME_SLOTS or tt in busy:
            break
        count += 1
    return count

# ══════════════════════════════════════════════════════════════
# КЛАВИАТУРЫ
# ══════════════════════════════════════════════════════════════
def make_calendar(year, month):
    today = datetime.now(TZ).date()
    rows = []
    rows.append([
        InlineKeyboardButton("◀", callback_data=f"CP_{year}_{month}"),
        InlineKeyboardButton(f"{MONTHS_RU[month]} {year}", callback_data="NOP"),
        InlineKeyboardButton("▶", callback_data=f"CN_{year}_{month}"),
    ])
    rows.append([InlineKeyboardButton(d, callback_data="NOP")
                 for d in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")])
    for week in cal_module.monthcalendar(year, month):
        row = []
        for day in week:
            if day == 0:
                row.append(InlineKeyboardButton(" ", callback_data="NOP"))
            else:
                d = date(year, month, day)
                if d < today:
                    row.append(InlineKeyboardButton("·", callback_data="NOP"))
                else:
                    mark = "📍" if d == today else ""
                    row.append(InlineKeyboardButton(
                        f"{mark}{day}",
                        callback_data=f"D_{year}_{month:02d}_{day:02d}"
                    ))
        rows.append(row)
    rows.append([InlineKeyboardButton("🔙 Главное меню", callback_data="BACK_MENU")])
    return InlineKeyboardMarkup(rows)

def menu_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📅 Записаться",            callback_data="ACT_BOOK")],
        [InlineKeyboardButton("🗓 Расписание на сегодня", callback_data="ACT_TODAY")],
        [InlineKeyboardButton("📋 Расписание на дату",    callback_data="ACT_SCHED")],
        [InlineKeyboardButton("📝 Мои записи / Отмена",  callback_data="ACT_MINE")],
    ])

def back_menu_kb():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔙 Главное меню", callback_data="BACK_MENU")
    ]])

def spec_kb():
    rows = []
    for i in range(0, len(SPECIALISTS), 2):
        row = [InlineKeyboardButton(SPECIALISTS[i], callback_data=f"SP_{SPECIALISTS[i]}")]
        if i + 1 < len(SPECIALISTS):
            row.append(InlineKeyboardButton(SPECIALISTS[i+1], callback_data=f"SP_{SPECIALISTS[i+1]}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("🔙 Выбрать дату", callback_data="BACK_DATE")])
    return InlineKeyboardMarkup(rows)

def room_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🚪 Кабинет {r}", callback_data=f"RM_{r}") for r in ROOMS],
        [InlineKeyboardButton("🔙 Назад", callback_data="BACK_SPEC")],
    ])

def time_kb(date_s, spec, room):
    busy = (db_busy_spec(date_s, spec) |
            db_busy_room(date_s, room) |
            db_busy_blocks(date_s, spec, room))
    rows, row = [], []
    for i, t in enumerate(TIME_SLOTS):
        if t in busy:
            row.append(InlineKeyboardButton(f"❌ {t}", callback_data="BUSY"))
        else:
            row.append(InlineKeyboardButton(f"✅ {t}", callback_data=f"TM_{t}"))
        if len(row) == 3 or i == len(TIME_SLOTS) - 1:
            rows.append(row); row = []
    rows.append([InlineKeyboardButton("🔙 Назад", callback_data="BACK_ROOM")])
    return InlineKeyboardMarkup(rows)

async def show_main_menu(update: Update, text="👋 Главное меню. Что хотите сделать?"):
    kb = menu_kb()
    if update.message:
        await update.message.reply_text(text, reply_markup=kb)
    else:
        await update.callback_query.edit_message_text(text, reply_markup=kb)
    return S_MENU

def schedule_text(date_s, rows):
    if not rows:
        return f"📋 На {date_s} записей нет."
    lines = [f"📋 Расписание на {date_s}:\n"]
    for t, sp, rm, cn in rows:
        client = f" │ 👤 {cn}" if cn else ""
        lines.append(f"🕐 {t} │ {sp} │ Каб.{rm}{client}")
    return "\n".join(lines)

# ══════════════════════════════════════════════════════════════
# КОМАНДЫ (вне ConversationHandler)
# ══════════════════════════════════════════════════════════════
async def cmd_id(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = upd.effective_user
    await upd.message.reply_text(
        f"🪪 Ваш Telegram ID:\n`{u.id}`\n\n"
        f"Имя: {u.full_name}\n"
        f"Username: @{u.username or 'не задан'}\n\n"
        f"Скопируйте цифры и отправьте администратору.",
        parse_mode="Markdown"
    )

async def cmd_my_schedule(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid  = upd.effective_user.id
    spec = SPECIALISTS_DICT.get(uid)
    if not spec:
        await upd.message.reply_text("⛔ Ваш ID не привязан к специалисту.\nНапишите /id и передайте цифры администратору.")
        return
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    with sqlite3.connect(DB) as c:
        rows = c.execute(
            "SELECT date, time, room, client_name, comment "
            "FROM bookings WHERE specialist=? AND status='active' AND date>=? ORDER BY date, time",
            (spec, today)
        ).fetchall()
    if not rows:
        await upd.message.reply_text(f"📅 {spec}: предстоящих записей нет.")
        return
    lines = [f"📅 Расписание специалиста {spec}:\n"]
    for d, t, r, cn, cm in rows[:40]:
        client = cn or "Без имени"
        comm   = f" ({cm})" if cm else ""
        lines.append(f"{d} {t} │ Каб.{r} │ {client}{comm}")
    await upd.message.reply_text("\n".join(lines))

async def cmd_block(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid  = upd.effective_user.id
    spec = SPECIALISTS_DICT.get(uid)
    is_admin = uid in ADMIN_IDS
    if not spec and not is_admin:
        await upd.message.reply_text("⛔ Нет доступа.")
        return
    parts = upd.message.text.strip().split()
    if len(parts) < 3:
        await upd.message.reply_text("Формат: /block ГГГГ-ММ-ДД ЧЧ:00 причина\nПример: /block 2026-03-01 13:00 Обед")
        return
    ds      = parts[1]
    tm      = parts[2]
    reason  = " ".join(parts[3:]) if len(parts) > 3 else "Без причины"
    with sqlite3.connect(DB) as c:
        c.execute("INSERT INTO blocks(date,time,specialist,reason,created_by) VALUES(?,?,?,?,?)",
                  (ds, tm, spec, reason, uid))
    await upd.message.reply_text(f"✅ Заблокировано: {ds} {tm}\n🔕 Причина: {reason}")

async def cmd_stats(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid  = upd.effective_user.id
    spec = SPECIALISTS_DICT.get(uid)
    is_admin = uid in ADMIN_IDS
    if not spec and not is_admin:
        await upd.message.reply_text("⛔ Нет доступа.")
        return
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    mon   = (datetime.now(TZ) - timedelta(days=datetime.now(TZ).weekday())).strftime("%Y-%m-%d")
    with sqlite3.connect(DB) as c:
        if spec and not is_admin:
            day  = c.execute("SELECT COUNT(*) FROM bookings WHERE date=? AND specialist=? AND status='active'", (today, spec)).fetchone()[0]
            week = c.execute("SELECT COUNT(*) FROM bookings WHERE date>=? AND date<=? AND specialist=? AND status='active'", (mon, today, spec)).fetchone()[0]
            text = f"📊 Статистика — {spec}:\n\n🗓 Сегодня: {day} записей\n📅 За эту неделю: {week} записей"
        else:
            day  = c.execute("SELECT COUNT(*) FROM bookings WHERE date=? AND status='active'", (today,)).fetchone()[0]
            week = c.execute("SELECT COUNT(*) FROM bookings WHERE date>=? AND date<=? AND status='active'", (mon, today)).fetchone()[0]
            by_spec = c.execute("SELECT specialist, COUNT(*) FROM bookings WHERE date=? AND status='active' GROUP BY specialist ORDER BY 2 DESC", (today,)).fetchall()
            lines = [f"📊 Статистика (все):\n\n🗓 Сегодня: {day}\n📅 Неделя: {week}\n\nПо специалистам сегодня:"]
            for sp, cnt in by_spec:
                lines.append(f"  👤 {sp}: {cnt}")
            text = "\n".join(lines)
    await upd.message.reply_text(text)

async def cmd_export_day(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if upd.effective_user.id not in ADMIN_IDS:
        await upd.message.reply_text("⛔ Только для администраторов.")
        return
    ds = datetime.now(TZ).strftime("%Y-%m-%d")
    with sqlite3.connect(DB) as c:
        rows = c.execute(
            "SELECT date, time, specialist, room, client_name, phone, comment "
            "FROM bookings WHERE date=? AND status='active' ORDER BY time, room",
            (ds,)
        ).fetchall()
    buf = io.StringIO()
    w   = csv.writer(buf)
    w.writerow(["Дата", "Время", "Специалист", "Кабинет", "Клиент", "Телефон", "Комментарий"])
    w.writerows(rows)
    bio = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    bio.name = f"schedule_{ds}.csv"
    await upd.message.reply_document(InputFile(bio), caption=f"📤 Расписание на {ds}")

async def cmd_broadcast(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if upd.effective_user.id not in ADMIN_IDS:
        return
    text = upd.message.text.partition(" ")[2].strip()
    if not text:
        await upd.message.reply_text("Формат: /broadcast Текст рассылки")
        return
    ds = datetime.now(TZ).strftime("%Y-%m-%d")
    with sqlite3.connect(DB) as c:
        uids = [r[0] for r in c.execute(
            "SELECT DISTINCT user_id FROM bookings WHERE date=? AND status='active'", (ds,))]
    ok = 0
    for u in uids:
        try:
            await ctx.bot.send_message(chat_id=u, text=f"📢 Сообщение от администратора:\n\n{text}")
            ok += 1
        except:
            pass
    await upd.message.reply_text(f"📢 Рассылка завершена. Отправлено: {ok} пользователям.")

# ══════════════════════════════════════════════════════════════
# CONVERSATION HANDLERS
# ══════════════════════════════════════════════════════════════
async def cmd_start(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    return await show_main_menu(upd)

async def cmd_cancel(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await upd.message.reply_text("❌ Отменено. Введите /start.")
    return ConversationHandler.END

# ── S_MENU ────────────────────────────────────────────────────
async def menu_cb(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    await q.answer()
    d = q.data

    if d == "ACT_BOOK":
        ctx.user_data.clear()
        ctx.user_data["mode"] = "book"
        now = datetime.now(TZ)
        await q.edit_message_text("📅 Выберите дату:", reply_markup=make_calendar(now.year, now.month))
        return S_DATE

    if d == "ACT_TODAY":
        ds   = datetime.now(TZ).strftime("%Y-%m-%d")
        rows = db_list(ds)
        await q.edit_message_text(schedule_text(ds, rows), reply_markup=back_menu_kb())
        return S_MENU

    if d == "ACT_SCHED":
        ctx.user_data["mode"] = "view"
        now = datetime.now(TZ)
        await q.edit_message_text("📅 Выберите дату для просмотра:", reply_markup=make_calendar(now.year, now.month))
        return S_DATE

    if d == "ACT_MINE":
        rows = db_my(q.from_user.id)
        if not rows:
            await q.edit_message_text("📝 У вас нет предстоящих записей.", reply_markup=back_menu_kb())
            return S_MENU
        lines = ["📝 Ваши записи:\n"]
        btns  = []
        for gid, dt, tm_start, count, sp, rm in rows:
            dur = f" ({count} ч.)" if count > 1 else ""
            lines.append(f"📅 {dt} 🕐 {tm_start}{dur} │ {sp} │ Каб.{rm}")
            btns.append([InlineKeyboardButton(f"❌ Отменить {dt} {tm_start}", callback_data=f"DEL_{gid}")])
        btns.append([InlineKeyboardButton("🔙 Главное меню", callback_data="BACK_MENU")])
        await q.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(btns))
        return S_MENU

    if d.startswith("DEL_"):
        gid = d[4:]
        ok  = db_delete_group(gid, q.from_user.id)
        msg = "✅ Запись отменена." if ok else "⚠️ Ошибка отмены."
        await q.edit_message_text(msg, reply_markup=back_menu_kb())
        return S_MENU

    if d == "BACK_MENU":
        return await show_main_menu(upd)

# ── S_DATE ────────────────────────────────────────────────────
async def date_cb(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    await q.answer()
    d = q.data

    if d == "NOP":
        return S_DATE
    if d == "BACK_MENU":
        return await show_main_menu(upd)

    if d.startswith("CP_") or d.startswith("CN_"):
        pref, y, m = d.split("_"); y, m = int(y), int(m)
        if pref == "CP":
            m -= 1
            if m == 0:  m, y = 12, y - 1
        else:
            m += 1
            if m == 13: m, y = 1, y + 1
        await q.edit_message_reply_markup(make_calendar(y, m))
        return S_DATE

    if d.startswith("D_"):
        _, y, mo, dy = d.split("_")
        ds = f"{y}-{mo}-{dy}"
        ctx.user_data["date"] = ds
        if ctx.user_data.get("mode") == "view":
            rows = db_list(ds)
            await q.edit_message_text(schedule_text(ds, rows), reply_markup=back_menu_kb())
            return S_MENU
        await q.edit_message_text(f"📅 {ds}\n\n👤 Выберите специалиста:", reply_markup=spec_kb())
        return S_SPEC

# ── S_SPEC ────────────────────────────────────────────────────
async def spec_cb(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    await q.answer()
    if q.data == "BACK_DATE":
        now = datetime.now(TZ)
        await q.edit_message_text("📅 Выберите дату:", reply_markup=make_calendar(now.year, now.month))
        return S_DATE
    if q.data.startswith("SP_"):
        ctx.user_data["spec"] = q.data[3:]
        await q.edit_message_text(
            f"📅 {ctx.user_data['date']}\n👤 {ctx.user_data['spec']}\n\n🚪 Выберите кабинет:",
            reply_markup=room_kb()
        )
        return S_ROOM

# ── S_ROOM ────────────────────────────────────────────────────
async def room_cb(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    await q.answer()
    if q.data == "BACK_SPEC":
        await q.edit_message_text(
            f"📅 {ctx.user_data['date']}\n\n👤 Выберите специалиста:",
            reply_markup=spec_kb()
        )
        return S_SPEC
    if q.data.startswith("RM_"):
        ctx.user_data["room"] = q.data[3:]
        ds, spec, room = ctx.user_data["date"], ctx.user_data["spec"], ctx.user_data["room"]
        await q.edit_message_text(
            f"📅 {ds}\n👤 {spec}\n🚪 Кабинет {room}\n\n🕐 Выберите ВРЕМЯ НАЧАЛА (✅ свободно │ ❌ занято):",
            reply_markup=time_kb(ds, spec, room)
        )
        return S_TIME

# ── S_TIME ────────────────────────────────────────────────────
async def time_cb(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    await q.answer()

    if q.data == "BUSY":
        await q.answer("⛔ Это время уже занято!", show_alert=True)
        return S_TIME

    if q.data == "BACK_ROOM":
        ds, spec = ctx.user_data["date"], ctx.user_data["spec"]
        await q.edit_message_text(
            f"📅 {ds}\n👤 {spec}\n\n🚪 Выберите кабинет:",
            reply_markup=room_kb()
        )
        return S_ROOM

    if q.data.startswith("TM_"):
        start = q.data[3:]
        ctx.user_data["start_time"] = start
        ds, spec, room = ctx.user_data["date"], ctx.user_data["spec"], ctx.user_data["room"]

        max_run = min(continuous_free_hours(ds, start, spec, room), 6)
        if max_run == 0:
            await q.answer("Это время уже занято!", show_alert=True)
            return S_TIME

        btns, row = [], []
        for n in range(1, max_run + 1):
            row.append(InlineKeyboardButton(f"{n} ч.", callback_data=f"DUR_{n}"))
            if len(row) == 3: btns.append(row); row = []
        if row: btns.append(row)
        btns.append([InlineKeyboardButton("🔙 Назад", callback_data="BACK_TIME")])

        await q.edit_message_text(
            f"📅 {ds}\n👤 {spec}\n🚪 Кабинет {room}\n🕐 Начало: {start}\n\n⏳ Выберите длительность:",
            reply_markup=InlineKeyboardMarkup(btns)
        )
        return S_DUR

# ── S_DUR ─────────────────────────────────────────────────────
async def dur_cb(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    await q.answer()

    if q.data == "BACK_TIME":
        ds, spec, room = ctx.user_data["date"], ctx.user_data["spec"], ctx.user_data["room"]
        await q.edit_message_text(
            f"📅 {ds}\n👤 {spec}\n🚪 Кабинет {room}\n\n🕐 Выберите ВРЕМЯ НАЧАЛА:",
            reply_markup=time_kb(ds, spec, room)
        )
        return S_TIME

    if q.data.startswith("DUR_"):
        n     = int(q.data[4:])
        start = ctx.user_data["start_time"]
        ctx.user_data["times"] = [add_hours_str(start, k) for k in range(n)]
        await q.edit_message_text(
            "📝 Введите ваше Имя и Телефон одним сообщением.\n"
            "Пример: Иванова Мария, +7 999 123-45-67\n\n"
            "Или отправьте «-», чтобы пропустить."
        )
        return S_CLIENT

# ── S_CLIENT ──────────────────────────────────────────────────
async def client_msg(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = upd.message.text.strip()
    ctx.user_data["client_name"] = None if text == "-" else text
    await upd.message.reply_text(
        "💬 Добавьте комментарий к записи (цель визита, пожелания).\n\n"
        "Или отправьте «-», чтобы пропустить."
    )
    return S_COMMENT

# ── S_COMMENT ─────────────────────────────────────────────────
async def comment_msg(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = upd.message.text.strip()
    ctx.user_data["comment"] = None if text == "-" else text

    ds, spec, room = ctx.user_data["date"], ctx.user_data["spec"], ctx.user_data["room"]
    times  = ctx.user_data["times"]
    cn, cm = ctx.user_data.get("client_name"), ctx.user_data.get("comment")

    end_time = add_hours_str(times[-1], 1)
    txt = (
        f"📋 Подтвердите запись:\n\n"
        f"📅 Дата: {ds}\n"
        f"🕐 Время: {times[0]} – {end_time} ({len(times)} ч.)\n"
        f"👤 Специалист: {spec}\n"
        f"🚪 Кабинет: {room}\n"
    )
    if cn: txt += f"🧾 Клиент: {cn}\n"
    if cm: txt += f"💬 Комментарий: {cm}\n"

    await upd.message.reply_text(txt, reply_markup=InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Подтвердить", callback_data="YES"),
        InlineKeyboardButton("❌ Отмена",      callback_data="NO"),
    ]]))
    return S_CONFIRM

# ── S_CONFIRM ─────────────────────────────────────────────────
async def confirm_cb(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    await q.answer()

    if q.data == "NO":
        return await show_main_menu(upd, "❌ Запись отменена.")

    if q.data == "YES":
        ds, spec, room = ctx.user_data["date"], ctx.user_data["spec"], ctx.user_data["room"]
        times = ctx.user_data["times"]
        uid   = q.from_user.id
        uname = q.from_user.username or q.from_user.first_name

        for tm in times:
            err = db_conflict(ds, tm, spec, room)
            if err:
                await q.edit_message_text(f"❌ {err}\n\nПожалуйста, выберите другое время.", reply_markup=back_menu_kb())
                return S_MENU

        db_save_group(
            ds, times, spec, room, uid, uname,
            client_name=ctx.user_data.get("client_name"),
            phone=ctx.user_data.get("phone"),
            comment=ctx.user_data.get("comment")
        )
        end_time = add_hours_str(times[-1], 1)
        await q.edit_message_text(
            f"✅ Запись подтверждена!\n\n"
            f"📅 {ds}\n"
            f"🕐 {times[0]} – {end_time} ({len(times)} ч.)\n"
            f"👤 {spec} │ 🚪 Каб.{room}\n\n"
            f"Ждём вас! 🙌",
            reply_markup=back_menu_kb()
        )
        return S_MENU

# ══════════════════════════════════════════════════════════════
# ФОНОВАЯ ЗАДАЧА: НАПОМИНАНИЯ (по Якутскому времени)
# ══════════════════════════════════════════════════════════════
async def reminder_loop(app: Application):
    while True:
        try:
            target = datetime.now(TZ) + timedelta(hours=1)
            ds     = target.strftime("%Y-%m-%d")
            tm     = target.strftime("%H:00")
            with sqlite3.connect(DB) as c:
                rows = c.execute(
                    "SELECT id, user_id, specialist, room, date, time "
                    "FROM bookings WHERE status='active' AND reminder_sent=0 AND date=? AND time=?",
                    (ds, tm)
                ).fetchall()
            for bid, uid, spec, room, d, t in rows:
                try:
                    await app.bot.send_message(
                        chat_id=uid,
                        text=f"⏰ Напоминание!\n\nУ вас запись сегодня в {t} по якутскому времени\n👤 {spec}\n🚪 Кабинет {room}"
                    )
                    with sqlite3.connect(DB) as c:
                        c.execute("UPDATE bookings SET reminder_sent=1 WHERE id=?", (bid,))
                except:
                    pass
        except:
            pass
        await asyncio.sleep(60)  # проверяем каждую минуту

async def post_init(app: Application):
    app.create_task(reminder_loop(app))

# ══════════════════════════════════════════════════════════════
# ЗАПУСК
# ══════════════════════════════════════════════════════════════
logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)

def main():
    db_init()
    app = Application.builder().token(TOKEN).post_init(post_init).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            S_MENU:    [CallbackQueryHandler(menu_cb)],
            S_DATE:    [CallbackQueryHandler(date_cb)],
            S_SPEC:    [CallbackQueryHandler(spec_cb)],
            S_ROOM:    [CallbackQueryHandler(room_cb)],
            S_TIME:    [CallbackQueryHandler(time_cb)],
            S_DUR:     [CallbackQueryHandler(dur_cb)],
            S_CLIENT:  [MessageHandler(filters.TEXT & ~filters.COMMAND, client_msg)],
            S_COMMENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, comment_msg)],
            S_CONFIRM: [CallbackQueryHandler(confirm_cb)],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        allow_reentry=True,
    )

    # ConversationHandler (основной)
    app.add_handler(conv)

    # Команды вне диалога (работают в любой момент)
    app.add_handler(CommandHandler("id",           cmd_id))
    app.add_handler(CommandHandler("my_schedule",  cmd_my_schedule))
    app.add_handler(CommandHandler("block",        cmd_block))
    app.add_handler(CommandHandler("stats",        cmd_stats))
    app.add_handler(CommandHandler("export_day",   cmd_export_day))
    app.add_handler(CommandHandler("broadcast",    cmd_broadcast))

    logging.info("🤖 Бот запущен! Часовой пояс: Якутск (UTC+9)")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
