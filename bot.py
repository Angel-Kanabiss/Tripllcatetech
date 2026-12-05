from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.exceptions import TelegramAPIError
from dotenv import load_dotenv


load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "data/requests.sqlite3"))
SUPPORT_USERNAME = "tripllcate"
MAX_DESCRIPTION_LENGTH = 3300

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("tripllcate_bot")


class UserFlow(StatesGroup):
    request_description = State()
    payment_receipt = State()


class AdminFlow(StatesGroup):
    quote_amount = State()
    quote_instructions = State()
    deliver_result = State()


MENU_REQUEST = "🧩 Подать запрос на скрипт"
MENU_PRIVATE = "🔒 Приватный скрипт · платно"
MENU_ORDERS = "📋 Мои заявки"
MENU_SUPPORT = "🛟 Техподдержка"

REQUEST_TYPES = {
    "standard": "Обычный запрос",
    "private": "Приватный заказ",
}
STATUSES = {
    "new": "Новая",
    "working": "В работе",
    "waiting_payment": "Ожидает оплату",
    "payment_review": "Проверка оплаты",
    "paid": "Оплачено",
    "ready": "Готово",
    "rejected": "Отклонена",
}


def db_connect() -> sqlite3.Connection:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    with db_connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                tg_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT NOT NULL DEFAULT '',
                last_name TEXT NOT NULL DEFAULT '',
                is_blocked INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(tg_id),
                kind TEXT NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                price TEXT,
                payment_info TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_requests_user_id ON requests(user_id);
            CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(status);
            """
        )


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def update_user(user: Any) -> None:
    now = now_iso()
    with db_connect() as conn:
        conn.execute(
            """INSERT INTO users (tg_id, username, first_name, last_name, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(tg_id) DO UPDATE SET
                 username=excluded.username,
                 first_name=excluded.first_name,
                 last_name=excluded.last_name,
                 updated_at=excluded.updated_at""",
            (
                user.id,
                user.username,
                user.first_name or "",
                user.last_name or "",
                now,
                now,
            ),
        )


def get_user(user_id: int) -> sqlite3.Row | None:
    with db_connect() as conn:
        return conn.execute("SELECT * FROM users WHERE tg_id = ?", (user_id,)).fetchone()


def is_blocked(user_id: int) -> bool:
    row = get_user(user_id)
    return bool(row and row["is_blocked"])


def create_request(user_id: int, kind: str, description: str) -> int:
    now = now_iso()
    with db_connect() as conn:
        cursor = conn.execute(
            "INSERT INTO requests (user_id, kind, description, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, kind, description, now, now),
        )
        return int(cursor.lastrowid)


def get_request(request_id: int) -> sqlite3.Row | None:
    with db_connect() as conn:
        return conn.execute(
            """SELECT r.*, u.username, u.first_name, u.last_name, u.is_blocked
               FROM requests r JOIN users u ON u.tg_id = r.user_id WHERE r.id = ?""",
            (request_id,),
        ).fetchone()


def set_status(request_id: int, status: str) -> None:
    with db_connect() as conn:
        conn.execute(
            "UPDATE requests SET status = ?, updated_at = ? WHERE id = ?",
            (status, now_iso(), request_id),
        )


def save_quote(request_id: int, price: str, payment_info: str) -> None:
    with db_connect() as conn:
        conn.execute(
            """UPDATE requests SET price = ?, payment_info = ?, status = 'waiting_payment', updated_at = ?
               WHERE id = ?""",
            (price, payment_info, now_iso(), request_id),
        )


def list_requests(limit: int = 8, offset: int = 0) -> list[sqlite3.Row]:
    with db_connect() as conn:
        return list(
            conn.execute(
                """SELECT r.*, u.username, u.first_name, u.last_name
                   FROM requests r JOIN users u ON u.tg_id = r.user_id
                   ORDER BY r.id DESC LIMIT ? OFFSET ?""",
                (limit, offset),
            ).fetchall()
        )


def list_user_requests(user_id: int, limit: int = 10) -> list[sqlite3.Row]:
    with db_connect() as conn:
        return list(
            conn.execute(
                "SELECT * FROM requests WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        )


def list_users(limit: int = 8, offset: int = 0) -> list[sqlite3.Row]:
    with db_connect() as conn:
        return list(
            conn.execute(
                "SELECT * FROM users ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        )


def toggle_user_block(user_id: int) -> bool:
    with db_connect() as conn:
        row = conn.execute("SELECT is_blocked FROM users WHERE tg_id = ?", (user_id,)).fetchone()
        if not row:
            return False
        new_value = 0 if row["is_blocked"] else 1
        conn.execute(
            "UPDATE users SET is_blocked = ?, updated_at = ? WHERE tg_id = ?",
            (new_value, now_iso(), user_id),
        )
        return bool(new_value)


def get_user_counts() -> tuple[int, int, int]:
    with db_connect() as conn:
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        open_requests = conn.execute(
            "SELECT COUNT(*) FROM requests WHERE status NOT IN ('ready', 'rejected')"
        ).fetchone()[0]
        blocked = conn.execute("SELECT COUNT(*) FROM users WHERE is_blocked = 1").fetchone()[0]
        return int(users), int(open_requests), int(blocked)


def count_requests() -> int:
    with db_connect() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0])


def count_users() -> int:
    with db_connect() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=MENU_REQUEST)],
            [KeyboardButton(text=MENU_PRIVATE)],
            [KeyboardButton(text=MENU_ORDERS), KeyboardButton(text=MENU_SUPPORT)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выбери действие",
    )


def inline(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in rows
        ]
    )


def admin_home_keyboard() -> InlineKeyboardMarkup:
    return inline(
        [
            [("📥 Заявки", "adm:requests:0"), ("👥 Участники", "adm:users:0")],
            [("📊 Статистика", "adm:stats"), ("💳 Как работает оплата", "adm:settings")],
        ]
    )


def request_admin_keyboard(request_id: int, kind: str) -> InlineKeyboardMarkup:
    rows: list[list[tuple[str, str]]] = []
    if kind == "private":
        rows.append([("💳 Назначить цену и оплату", f"req:quote:{request_id}")])
    rows.extend(
        [
            [("🛠 Взять в работу", f"req:work:{request_id}")],
            [("📦 Завершить и отправить результат", f"req:ready:{request_id}")],
            [("⛔ Отклонить", f"req:reject:{request_id}")],
        ]
    )
    return inline(rows)


def receipt_admin_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return inline(
        [[("✅ Подтвердить оплату", f"pay:approve:{request_id}"), ("❌ Отклонить чек", f"pay:reject:{request_id}")]]
    )


def display_name(row: sqlite3.Row) -> str:
    name = " ".join(part for part in (row["first_name"], row["last_name"]) if part).strip()
    return name or "Без имени"


def request_summary(row: sqlite3.Row, include_description: bool = True) -> str:
    username = f"@{row['username']}" if row["username"] else "не указан"
    lines = [
        f"Заявка #{row['id']} · {REQUEST_TYPES.get(row['kind'], row['kind'])}",
        f"Статус: {STATUSES.get(row['status'], row['status'])}",
        f"Заказчик: {display_name(row)} ({username})",
        f"Telegram ID: {row['user_id']}",
        f"Профиль: tg://user?id={row['user_id']}",
        f"Создана: {row['created_at']}",
    ]
    if row["price"]:
        lines.append(f"Цена: {row['price']} ₽")
    if include_description:
        lines.extend(["", "Описание:", row["description"]])
    return "\n".join(lines)


def user_card(row: sqlite3.Row) -> str:
    username = f"@{row['username']}" if row["username"] else "не указан"
    requests = list_user_requests(row["tg_id"], limit=10000)
    return (
        f"Участник: {display_name(row)}\n"
        f"Username: {username}\n"
        f"Telegram ID: {row['tg_id']}\n"
        f"Профиль: tg://user?id={row['tg_id']}\n"
        f"Доступ: {'ограничен' if row['is_blocked'] else 'разрешён'}\n"
        f"Всего заявок: {len(requests)}"
    )


async def require_admin(callback: CallbackQuery) -> bool:
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Нет доступа", show_alert=True)
        return False
    return True


async def notify_user(bot: Bot, user_id: int, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> bool:
    try:
        await bot.send_message(user_id, text, reply_markup=reply_markup)
        return True
    except TelegramAPIError as exc:
        log.warning("Не удалось отправить сообщение пользователю %s: %s", user_id, exc)
        return False


async def notify_admins(bot: Bot, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=reply_markup)
        except TelegramAPIError as exc:
            log.warning("Не удалось отправить сообщение админу %s: %s", admin_id, exc)


router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    update_user(message.from_user)
    if is_blocked(message.from_user.id):
        await message.answer("Доступ к боту ограничен. Если это ошибка, напиши в поддержку: @tripllcate")
        return
    await message.answer(
        "Привет! Это бот заявок Tripllcate.\n\n"
        "Опиши, какой скрипт нужен — заявка попадёт администратору. Для сложных приватных задач есть отдельный платный заказ: стоимость и способ оплаты согласуем до начала работы.",
        reply_markup=main_menu(),
    )


@router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    update_user(message.from_user)
    await message.answer(f"Твой Telegram ID: {message.from_user.id}\nUsername: @{message.from_user.username}" if message.from_user.username else f"Твой Telegram ID: {message.from_user.id}\nUsername не задан.")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=main_menu())


@router.message(Command("done"), AdminFlow.deliver_result)
async def cmd_done(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    data = await state.get_data()
    request_id = data.get("request_id")
    row = get_request(int(request_id)) if request_id else None
    if not row:
        await state.clear()
        await message.answer("Заявка не найдена.")
        return
    set_status(row["id"], "ready")
    await notify_user(bot, row["user_id"], f"✅ Скрипт по заявке #{row['id']} готов! Напиши @tripllcate, чтобы получить результат.")
    await state.clear()
    await message.answer(f"Заявка #{row['id']} закрыта как готовая. Клиенту отправлено уведомление.", reply_markup=main_menu())


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    await state.clear()
    update_user(message.from_user)
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Эта команда доступна только администратору.")
        return
    users, open_requests, blocked = get_user_counts()
    await message.answer(
        f"Панель администратора\nУчастников: {users}\nОткрытых заявок: {open_requests}\nОграничен доступ: {blocked}",
        reply_markup=admin_home_keyboard(),
    )


async def begin_request(message: Message, state: FSMContext, kind: str) -> None:
    update_user(message.from_user)
    if is_blocked(message.from_user.id):
        await message.answer("Доступ к боту ограничен. Поддержка: @tripllcate")
        return
    await state.clear()
    await state.update_data(kind=kind)
    await state.set_state(UserFlow.request_description)
    if kind == "private":
        await message.answer(
            "Опиши приватный скрипт: что он должен делать, для какой платформы/языка, какие требования к приватности и срокам.\n\n"
            "Сначала я передам задачу администратору. Он пришлёт цену и способ оплаты; работа начнётся после согласования оплаты.\n\n"
            "Отправь описание одним сообщением. Для отмены — /cancel."
        )
    else:
        await message.answer(
            "Опиши, какой скрипт нужен и что он должен делать. По возможности укажи язык/платформу и желаемый срок.\n\n"
            "Отправь описание одним сообщением. Для отмены — /cancel."
        )


@router.message(F.text == MENU_REQUEST)
async def menu_request(message: Message, state: FSMContext) -> None:
    await begin_request(message, state, "standard")


@router.message(F.text == MENU_PRIVATE)
async def menu_private(message: Message, state: FSMContext) -> None:
    await begin_request(message, state, "private")


@router.message(UserFlow.request_description)
async def receive_request_description(message: Message, state: FSMContext, bot: Bot) -> None:
    update_user(message.from_user)
    if is_blocked(message.from_user.id):
        await state.clear()
        await message.answer("Доступ к боту ограничен. Поддержка: @tripllcate")
        return
    if not message.text:
        await message.answer("Пока принимаю описание текстом. Отправь, пожалуйста, текст одним сообщением.")
        return
    description = message.text.strip()
    if len(description) < 5:
        await message.answer("Добавь немного деталей, чтобы я мог передать понятную задачу.")
        return
    if len(description) > MAX_DESCRIPTION_LENGTH:
        await message.answer(f"Описание слишком длинное. Уменьши его примерно до {MAX_DESCRIPTION_LENGTH} символов и отправь ещё раз.")
        return
    data = await state.get_data()
    kind = data.get("kind", "standard")
    request_id = create_request(message.from_user.id, kind, description)
    await state.clear()
    await message.answer(
        f"✅ Заявка #{request_id} отправлена администратору. Когда статус изменится, я напишу сюда.",
        reply_markup=main_menu(),
    )
    name = " ".join(part for part in (message.from_user.first_name, message.from_user.last_name) if part) or "Без имени"
    username = f"@{message.from_user.username}" if message.from_user.username else "не указан"
    admin_text = (
        f"🆕 Новая заявка #{request_id}\n"
        f"Тип: {REQUEST_TYPES[kind]}\n"
        f"Заказчик: {name}\n"
        f"Username: {username}\n"
        f"Telegram ID: {message.from_user.id}\n"
        f"Профиль: tg://user?id={message.from_user.id}\n\n"
        f"Описание:\n{description}"
    )
    await notify_admins(bot, admin_text, request_admin_keyboard(request_id, kind))


@router.message(F.text == MENU_ORDERS)
async def menu_orders(message: Message) -> None:
    update_user(message.from_user)
    if is_blocked(message.from_user.id):
        await message.answer("Доступ к боту ограничен. Поддержка: @tripllcate")
        return
    rows = list_user_requests(message.from_user.id)
    if not rows:
        await message.answer("У тебя пока нет заявок.", reply_markup=main_menu())
        return
    lines = ["Твои последние заявки:"]
    for row in rows:
        lines.append(
            f"\n#{row['id']} · {REQUEST_TYPES.get(row['kind'], row['kind'])} · {STATUSES.get(row['status'], row['status'])}"
            + (f" · {row['price']} ₽" if row["price"] else "")
        )
    await message.answer("\n".join(lines), reply_markup=main_menu())


@router.message(F.text == MENU_SUPPORT)
async def menu_support(message: Message) -> None:
    await message.answer("Поддержка и вопросы по заказам: @tripllcate", reply_markup=main_menu())


@router.message(UserFlow.payment_receipt)
async def receive_payment_receipt(message: Message, state: FSMContext, bot: Bot) -> None:
    update_user(message.from_user)
    if is_blocked(message.from_user.id):
        await state.clear()
        await message.answer("Доступ к боту ограничен. Поддержка: @tripllcate")
        return
    data = await state.get_data()
    request_id = int(data.get("request_id", 0))
    row = get_request(request_id)
    if not row or row["user_id"] != message.from_user.id or row["status"] != "waiting_payment":
        await state.clear()
        await message.answer("Эта заявка больше не ожидает подтверждения оплаты.", reply_markup=main_menu())
        return
    set_status(request_id, "payment_review")
    await state.clear()
    await message.answer("📨 Чек отправлен администратору на проверку. Напишу, когда оплата будет подтверждена.", reply_markup=main_menu())
    user_name = " ".join(part for part in (message.from_user.first_name, message.from_user.last_name) if part) or "Без имени"
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"🧾 Проверка оплаты по заявке #{request_id}\n"
                f"Заказчик: {user_name} (@{message.from_user.username or 'не указан'})\n"
                f"Telegram ID: {message.from_user.id}\n"
                f"Сумма: {row['price']} ₽\nЧек/сообщение отправлено следующим сообщением.",
                reply_markup=receipt_admin_keyboard(request_id),
            )
            await bot.copy_message(admin_id, message.chat.id, message.message_id)
        except TelegramAPIError as exc:
            log.warning("Не удалось передать чек админу %s для заявки %s: %s", admin_id, request_id, exc)


@router.callback_query(F.data.startswith("receipt:"))
async def callback_receipt(callback: CallbackQuery, state: FSMContext) -> None:
    request_id = int(callback.data.split(":")[1])
    row = get_request(request_id)
    if not row or row["user_id"] != callback.from_user.id or row["status"] != "waiting_payment":
        await callback.answer("Эта заявка не ожидает чек.", show_alert=True)
        return
    if is_blocked(callback.from_user.id):
        await callback.answer("Доступ ограничен.", show_alert=True)
        return
    await state.clear()
    await state.update_data(request_id=request_id)
    await state.set_state(UserFlow.payment_receipt)
    await callback.answer()
    if callback.message:
        await callback.message.answer("Пришли чек или подтверждение оплаты одним сообщением. Для отмены — /cancel.")


@router.callback_query(F.data.startswith("req:"))
async def callback_request_action(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not await require_admin(callback):
        return
    _, action, request_id_raw = callback.data.split(":", 2)
    request_id = int(request_id_raw)
    row = get_request(request_id)
    if not row:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return
    if row["status"] in {"ready", "rejected"}:
        await callback.answer("Заявка уже закрыта.", show_alert=True)
        return
    if action == "quote":
        if row["kind"] != "private":
            await callback.answer("Это не приватный заказ.", show_alert=True)
            return
        await state.clear()
        await state.update_data(request_id=request_id)
        await state.set_state(AdminFlow.quote_amount)
        await callback.answer()
        if callback.message:
            await callback.message.answer(f"Укажи цену для приватной заявки #{request_id} числом в рублях, например 2500.")
        return
    if action == "work":
        if row["kind"] == "private" and row["status"] not in {"paid", "working"}:
            await callback.answer("Сначала отправь клиенту цену и подтверди оплату.", show_alert=True)
            return
        set_status(request_id, "working")
        await notify_user(bot, row["user_id"], f"🛠 Заявка #{request_id} взята в работу.")
        await callback.answer("Статус обновлён")
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
        return
    if action == "ready":
        if row["kind"] == "private" and row["status"] not in {"paid", "working"}:
            await callback.answer("Приватный заказ можно завершить после подтверждения оплаты.", show_alert=True)
            return
        await state.clear()
        await state.update_data(request_id=request_id)
        await state.set_state(AdminFlow.deliver_result)
        await callback.answer()
        if callback.message:
            await callback.message.answer(
                f"Заявка #{request_id}: отправь клиенту файл/сообщение с результатом.\n"
                "После отправки бот отметит заказ готовым. Если нужно только уведомить клиента — отправь /done. Для отмены — /cancel."
            )
        return
    if action == "reject":
        set_status(request_id, "rejected")
        await notify_user(bot, row["user_id"], f"Заявка #{request_id} отклонена. Если хочешь уточнить причину, напиши @tripllcate.")
        await callback.answer("Заявка отклонена")
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
        return
    await callback.answer("Неизвестное действие", show_alert=True)


@router.message(AdminFlow.quote_amount)
async def receive_quote_amount(message: Message, state: FSMContext) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    if not message.text:
        await message.answer("Введи сумму текстом, например 2500.")
        return
    raw = re.sub(r"\s|₽|руб\.?", "", message.text.strip().lower()).replace(",", ".")
    try:
        amount = Decimal(raw)
        if amount <= 0 or amount > Decimal("100000000"):
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        await message.answer("Не распознал сумму. Введи положительное число, например 2500.")
        return
    amount_text = format(amount.normalize(), "f")
    await state.update_data(price=amount_text)
    await state.set_state(AdminFlow.quote_instructions)
    await message.answer("Теперь пришли клиенту инструкцию по оплате: реквизиты/способ оплаты и нужный комментарий.")


@router.message(AdminFlow.quote_instructions)
async def receive_quote_instructions(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    if not message.text or len(message.text.strip()) < 3:
        await message.answer("Отправь инструкцию по оплате обычным текстом.")
        return
    data = await state.get_data()
    request_id = int(data.get("request_id", 0))
    row = get_request(request_id)
    if not row or row["kind"] != "private":
        await state.clear()
        await message.answer("Приватная заявка не найдена.")
        return
    price = str(data["price"])
    payment_info = message.text.strip()[:2500]
    save_quote(request_id, price, payment_info)
    await state.clear()
    sent = await notify_user(
        bot,
        row["user_id"],
        f"💳 По приватной заявке #{request_id} согласована цена: {price} ₽.\n\n"
        f"Оплата:\n{payment_info}\n\n"
        "После оплаты нажми кнопку и отправь чек. Работа начнётся после подтверждения.",
        inline([[ ("📨 Отправить чек", f"receipt:{request_id}") ]]),
    )
    await message.answer(
        f"Цена сохранена, статус заявки #{request_id} — «Ожидает оплату»."
        + (" Инструкция отправлена клиенту." if sent else " Не удалось написать клиенту; попроси его открыть бота через /start.")
    )


@router.message(AdminFlow.deliver_result)
async def deliver_result(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user.id not in ADMIN_IDS:
        return
    data = await state.get_data()
    request_id = int(data.get("request_id", 0))
    row = get_request(request_id)
    if not row:
        await state.clear()
        await message.answer("Заявка не найдена.")
        return
    if row["kind"] == "private" and row["status"] not in {"paid", "working"}:
        await state.clear()
        await message.answer("Оплата по приватному заказу ещё не подтверждена. Заявка не закрыта.")
        return
    try:
        await bot.copy_message(row["user_id"], message.chat.id, message.message_id)
    except TelegramAPIError as exc:
        log.warning("Не удалось доставить результат по заявке %s: %s", request_id, exc)
        await message.answer("Не удалось передать сообщение клиенту. Проверь, что он запустил бота, и попробуй снова.")
        return
    set_status(request_id, "ready")
    await notify_user(bot, row["user_id"], f"✅ Скрипт по заявке #{request_id} готов. Если нужна помощь, напиши @tripllcate.")
    await state.clear()
    await message.answer(f"Результат отправлен клиенту, заявка #{request_id} отмечена готовой.", reply_markup=main_menu())


@router.callback_query(F.data.startswith("pay:"))
async def callback_payment_action(callback: CallbackQuery, bot: Bot) -> None:
    if not await require_admin(callback):
        return
    _, action, request_id_raw = callback.data.split(":", 2)
    request_id = int(request_id_raw)
    row = get_request(request_id)
    if not row or row["status"] != "payment_review":
        await callback.answer("Чек уже обработан или заявка не найдена.", show_alert=True)
        return
    if action == "approve":
        set_status(request_id, "paid")
        await notify_user(bot, row["user_id"], f"✅ Оплата по заявке #{request_id} подтверждена. Заказ принят в работу.")
        await callback.answer("Оплата подтверждена")
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
    elif action == "reject":
        set_status(request_id, "waiting_payment")
        text = (
            f"Не удалось подтвердить оплату по заявке #{request_id}. Проверь платёж и отправь чек ещё раз.\n\n"
            f"Инструкция по оплате:\n{row['payment_info'] or 'Напиши @tripllcate для уточнения.'}"
        )
        await notify_user(bot, row["user_id"], text, inline([[ ("📨 Отправить чек", f"receipt:{request_id}") ]]))
        await callback.answer("Чек отклонён")
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
    else:
        await callback.answer("Неизвестное действие", show_alert=True)


@router.callback_query(F.data == "adm:home")
async def callback_admin_home(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    users, open_requests, blocked = get_user_counts()
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(
            f"Панель администратора\nУчастников: {users}\nОткрытых заявок: {open_requests}\nОграничен доступ: {blocked}",
            reply_markup=admin_home_keyboard(),
        )


@router.callback_query(F.data.startswith("adm:requests:"))
async def callback_admin_requests(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    offset = int(callback.data.rsplit(":", 1)[1])
    rows = list_requests(limit=8, offset=offset)
    if not rows:
        text = "Заявок пока нет."
        markup = inline([[ ("⬅️ Панель", "adm:home") ]])
    else:
        buttons = []
        for row in rows:
            name = display_name(row)
            label = f"#{row['id']} · {name[:18]} · {STATUSES.get(row['status'], row['status'])}"
            buttons.append([(label[:60], f"adm:req:{row['id']}")])
        nav: list[tuple[str, str]] = []
        if offset > 0:
            nav.append(("⬅️ Назад", f"adm:requests:{max(0, offset - 8)}"))
        if count_requests() > offset + len(rows):
            nav.append(("Вперёд ➡️", f"adm:requests:{offset + 8}"))
        if nav:
            buttons.append(nav)
        buttons.append([("🏠 Панель", "adm:home")])
        text = "Заявки (сначала новые). Нажми на заявку, чтобы открыть карточку:"
        markup = inline(buttons)
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data.startswith("adm:req:"))
async def callback_admin_request_view(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    request_id = int(callback.data.rsplit(":", 1)[1])
    row = get_request(request_id)
    if not row:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    keyboard = request_admin_keyboard(request_id, row["kind"])
    keyboard.inline_keyboard.append([InlineKeyboardButton(text="⬅️ К заявкам", callback_data="adm:requests:0")])
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(request_summary(row), reply_markup=keyboard)


@router.callback_query(F.data.startswith("adm:users:"))
async def callback_admin_users(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    offset = int(callback.data.rsplit(":", 1)[1])
    rows = list_users(limit=8, offset=offset)
    if not rows:
        text = "Пока нет участников. Они появятся после /start."
        markup = inline([[ ("⬅️ Панель", "adm:home") ]])
    else:
        buttons = []
        for row in rows:
            username = f"@{row['username']}" if row["username"] else str(row["tg_id"])
            label = f"{display_name(row)[:18]} · {username[:22]}"
            buttons.append([(label[:60], f"adm:user:{row['tg_id']}")])
        nav: list[tuple[str, str]] = []
        if offset > 0:
            nav.append(("⬅️ Назад", f"adm:users:{max(0, offset - 8)}"))
        if count_users() > offset + len(rows):
            nav.append(("Вперёд ➡️", f"adm:users:{offset + 8}"))
        if nav:
            buttons.append(nav)
        buttons.append([("🏠 Панель", "adm:home")])
        text = "Участники. Открой карточку, чтобы посмотреть заявки или изменить доступ:"
        markup = inline(buttons)
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data.startswith("adm:user:"))
async def callback_admin_user_view(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    user_id = int(callback.data.rsplit(":", 1)[1])
    row = get_user(user_id)
    if not row:
        await callback.answer("Участник не найден", show_alert=True)
        return
    label = "✅ Разрешить доступ" if row["is_blocked"] else "🚫 Ограничить доступ"
    keyboard = inline(
        [
            [(label, f"adm:block:{user_id}")],
            [("📋 Заявки участника", f"adm:userreq:{user_id}")],
            [("⬅️ К участникам", "adm:users:0")],
        ]
    )
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(user_card(row), reply_markup=keyboard)


@router.callback_query(F.data.startswith("adm:block:"))
async def callback_admin_block_user(callback: CallbackQuery, bot: Bot) -> None:
    if not await require_admin(callback):
        return
    user_id = int(callback.data.rsplit(":", 1)[1])
    blocked = toggle_user_block(user_id)
    row = get_user(user_id)
    if not row:
        await callback.answer("Участник не найден", show_alert=True)
        return
    await callback.answer("Доступ ограничен" if blocked else "Доступ восстановлен")
    if blocked:
        await notify_user(bot, user_id, "Доступ к боту ограничен администратором. По вопросам напиши @tripllcate.")
    if callback.message:
        label = "✅ Разрешить доступ" if blocked else "🚫 Ограничить доступ"
        keyboard = inline(
            [
                [(label, f"adm:block:{user_id}")],
                [("📋 Заявки участника", f"adm:userreq:{user_id}")],
                [("⬅️ К участникам", "adm:users:0")],
            ]
        )
        await callback.message.edit_text(user_card(row), reply_markup=keyboard)


@router.callback_query(F.data.startswith("adm:userreq:"))
async def callback_admin_user_requests(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    user_id = int(callback.data.rsplit(":", 1)[1])
    user = get_user(user_id)
    rows = list_user_requests(user_id)
    if not user:
        await callback.answer("Участник не найден", show_alert=True)
        return
    text = f"Заявки участника {display_name(user)} (ID {user_id}):"
    buttons: list[list[tuple[str, str]]] = []
    for row in rows:
        label = f"#{row['id']} · {STATUSES.get(row['status'], row['status'])}"
        buttons.append([(label, f"adm:req:{row['id']}")])
    buttons.append([("⬅️ Карточка участника", f"adm:user:{user_id}")])
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(text if rows else text + "\nЗаявок нет.", reply_markup=inline(buttons))


@router.callback_query(F.data == "adm:stats")
async def callback_admin_stats(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    users, open_requests, blocked = get_user_counts()
    total = count_requests()
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(
            f"📊 Статистика\nУчастников: {users}\nВсего заявок: {total}\nОткрытых заявок: {open_requests}\nОграничен доступ: {blocked}",
            reply_markup=inline([[ ("🏠 Панель", "adm:home") ]]),
        )


@router.callback_query(F.data == "adm:settings")
async def callback_admin_settings(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(
            "💳 Приватные заказы\n\n"
            "Цена и платёжные реквизиты задаются вручную для каждой заявки: открой приватный заказ → «Назначить цену и оплату».\n"
            "Бот отправит клиенту сумму и твой текст с инструкцией. Чек придёт в админ-чат; после проверки нажми «Подтвердить оплату».\n\n"
            "Платёжного провайдера здесь нет — бот не принимает деньги и не проверяет банковские операции автоматически. Поддержка: @tripllcate.",
            reply_markup=inline([[ ("🏠 Панель", "adm:home") ]]),
        )


@router.message()
async def fallback(message: Message, state: FSMContext) -> None:
    update_user(message.from_user)
    if is_blocked(message.from_user.id):
        await message.answer("Доступ к боту ограничен. Поддержка: @tripllcate")
        return
    await message.answer("Выбери действие в меню или отправь /start.", reply_markup=main_menu())


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Скопируй .env.example в .env и добавь токен бота.")
    if not ADMIN_IDS:
        raise RuntimeError("Не задан ADMIN_IDS. Укажи числовой Telegram ID администратора в .env.")
    init_db()
    # Keep Telegram's default plain-text mode so user-provided request text is safe as-is.
    bot = Bot(token=BOT_TOKEN)
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(router)
    log.info("Бот запущен; администраторов: %d; база: %s", len(ADMIN_IDS), DATABASE_PATH)
    await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
