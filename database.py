"""
Работа с базой данных SQLite.

ВАЖНО: это единственный файл в проекте, который напрямую обращается к базе
данных. Все остальные файлы вызывают функции отсюда и никогда не пишут SQL сами.

Таблицы:
  payments            — оплаты по чекам (один чек = один билет)
  guests              — выданные коды входа (= "билеты"), включая добавленных вручную
  admins              — список администраторов
  helpers             — список хэлперов
  recruiters          — известные ID рекрутеров из .env
  helper_applications — заявки и история решений
  price_history       — история изменений цены
  pending_purchases   — незавершённые покупки обычных пользователей (ждём чек / телефон)
  admin_pending_actions — незавершённые диалоги с админами (ждём новую цену / тег гостя / код для удаления и т.д.)

Два "pending"-состояния специально хранятся в базе, а не в памяти процесса —
чтобы при падении или перезапуске бота никто не "потерялся" на середине диалога.
"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from config import DB_PATH, DEFAULT_PRICE, SUPER_ADMIN_ID, RECRUITERS
from logger_setup import logger


@contextmanager
def get_connection():
    """
    Открывает соединение с базой данных и гарантированно закрывает его после
    использования. Если внутри блока ничего не упало — изменения сохраняются
    (commit), если упало — откатываются (rollback), чтобы не оставить
    "половину" операции в базе.
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Создаёт все таблицы, если их ещё нет. Вызывается один раз при старте бота."""
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_number  TEXT UNIQUE NOT NULL,
                amount          INTEGER NOT NULL,
                sender_user_id  INTEGER NOT NULL,
                sender_tag      TEXT,
                price_used      INTEGER NOT NULL,
                status          TEXT NOT NULL DEFAULT 'pending',
                created_at      TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS guests (
                code            TEXT PRIMARY KEY,
                tag_or_phone    TEXT NOT NULL,
                user_id         INTEGER,
                payment_id      INTEGER,
                added_by_admin  INTEGER,
                comment         TEXT,
                checked_in_at   TEXT,
                checked_in_by   INTEGER,
                created_at      TEXT NOT NULL,
                FOREIGN KEY (payment_id) REFERENCES payments (id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                user_id     INTEGER PRIMARY KEY,
                tag         TEXT,
                added_by    INTEGER,
                added_at    TEXT NOT NULL
            )
        """)

        # Хэлперы: помощники на входе (видят список гостей, добавляют гостей, отмечают вход)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS helpers (
                user_id     INTEGER PRIMARY KEY,
                tag         TEXT,
                added_by    INTEGER,
                added_at    TEXT NOT NULL
            )
        """)

        # Заявки и известные Telegram ID рекрутеров. Старые таблицы не меняются.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS recruiters (
                user_id     INTEGER PRIMARY KEY,
                username    TEXT UNIQUE NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS helper_applications (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                username    TEXT,
                full_name   TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'approved', 'rejected', 'closed')),
                created_at  TEXT NOT NULL,
                decided_at  TEXT,
                decided_by  INTEGER
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS helper_applications_one_pending
            ON helper_applications(user_id) WHERE status = 'pending'
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS helper_applications_user_history
            ON helper_applications(user_id, id DESC)
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS price_history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                price       INTEGER NOT NULL,
                changed_by  INTEGER NOT NULL,
                changed_at  TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_purchases (
                user_id         INTEGER PRIMARY KEY,
                stage           TEXT NOT NULL,
                price_locked    INTEGER,
                payment_id      INTEGER,
                created_at      TEXT NOT NULL
            )
        """)

        # Настройки бота (сейчас — только «открыта ли регистрация через бота»)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_settings (
                key     TEXT PRIMARY KEY,
                value   TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_pending_actions (
                admin_id    INTEGER PRIMARY KEY,
                action      TEXT NOT NULL,
                temp_tag    TEXT,
                created_at  TEXT NOT NULL
            )
        """)

    if get_current_price() is None:
        set_price(DEFAULT_PRICE, changed_by=SUPER_ADMIN_ID)
        logger.info(f"Установлена начальная цена билета по умолчанию: {DEFAULT_PRICE}")

    if not is_admin(SUPER_ADMIN_ID):
        add_admin(SUPER_ADMIN_ID, tag=None, added_by=SUPER_ADMIN_ID)
        logger.info(f"Супер-админ {SUPER_ADMIN_ID} добавлен в таблицу admins")


# ==================== ЦЕНА БИЛЕТА ====================

def get_current_price() -> Optional[int]:
    with get_connection() as conn:
        row = conn.execute("SELECT price FROM price_history ORDER BY id DESC LIMIT 1").fetchone()
        return row["price"] if row else None


def set_price(price: int, changed_by: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO price_history (price, changed_by, changed_at) VALUES (?, ?, ?)",
            (price, changed_by, datetime.now().isoformat()),
        )
    logger.info(f"Цена билета изменена на {price}₽ администратором {changed_by}")


# ==================== АДМИНЫ ====================

def is_admin(user_id: int) -> bool:
    with get_connection() as conn:
        return conn.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,)).fetchone() is not None


def add_admin(user_id: int, tag: Optional[str], added_by: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO admins (user_id, tag, added_by, added_at) VALUES (?, ?, ?, ?)",
            (user_id, tag, added_by, datetime.now().isoformat()),
        )
        # Админ — это больше, чем хэлпер: если человек был хэлпером, эта роль ему больше не нужна
        conn.execute("DELETE FROM helpers WHERE user_id = ?", (user_id,))
        _close_pending_helper_application(conn, user_id, added_by)
    logger.info(f"Админ {user_id} (@{tag}) добавлен пользователем {added_by}")


def get_all_admins() -> list:
    """Все администраторы: user_id, tag (может быть пустым), added_at."""
    with get_connection() as conn:
        return conn.execute(
            "SELECT user_id, tag, added_at FROM admins ORDER BY added_at"
        ).fetchall()


def remove_admin(user_id: int) -> bool:
    if user_id == SUPER_ADMIN_ID:
        return False
    with get_connection() as conn:
        conn.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
    logger.info(f"Админ {user_id} удалён")
    return True


# ==================== ХЭЛПЕРЫ ====================

def is_helper(user_id: int) -> bool:
    with get_connection() as conn:
        return conn.execute("SELECT 1 FROM helpers WHERE user_id = ?", (user_id,)).fetchone() is not None


def add_helper(user_id: int, tag: Optional[str], added_by: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO helpers (user_id, tag, added_by, added_at) VALUES (?, ?, ?, ?)",
            (user_id, tag, added_by, datetime.now().isoformat()),
        )
        _close_pending_helper_application(conn, user_id, added_by)
    logger.info(f"Хэлпер {user_id} (@{tag}) добавлен пользователем {added_by}")


def get_all_helpers() -> list:
    """Все хэлперы: user_id, tag (может быть пустым), added_at."""
    with get_connection() as conn:
        return conn.execute(
            "SELECT user_id, tag, added_at FROM helpers ORDER BY added_at"
        ).fetchall()


def remove_helper(user_id: int) -> bool:
    """Снимает роль хэлпера. Возвращает False, если такого хэлпера не было."""
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM helpers WHERE user_id = ?", (user_id,))
        removed = cur.rowcount > 0
    if removed:
        logger.info(f"Хэлпер {user_id} удалён")
    return removed


# ==================== РЕКРУТЕРЫ И ЗАЯВКИ ====================

def _utc_now():
    return datetime.now(timezone.utc)


def sync_recruiter(user_id: int, username: Optional[str]) -> str:
    """Сверяет актуальный username с .env и сохраняет ID.
    Возвращает new, known, removed или none.
    Это не выдаёт права администратора/хэлпера.
    """
    username = (username or "").lower()
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT username FROM recruiters WHERE user_id = ?", (user_id,)
        ).fetchone()
        if username not in RECRUITERS:
            if current:
                conn.execute("DELETE FROM recruiters WHERE user_id = ?", (user_id,))
                return "removed"
            return "none"
        if current and current["username"] == username:
            return "known"
        # Если ник перешёл другому аккаунту, старая привязка больше не действует.
        conn.execute("DELETE FROM recruiters WHERE username = ? OR user_id = ?", (username, user_id))
        conn.execute("INSERT INTO recruiters(user_id, username) VALUES (?, ?)", (user_id, username))
        return "new"


def is_recruiter(user_id: int) -> bool:
    """Проверка сохранённого ID по текущему списку из .env (для клавиатуры)."""
    with get_connection() as conn:
        row = conn.execute("SELECT username FROM recruiters WHERE user_id = ?", (user_id,)).fetchone()
    return bool(row and row["username"] in RECRUITERS)


def _has_staff_role(conn, user_id: int) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM admins WHERE user_id = ? UNION ALL SELECT 1 FROM helpers WHERE user_id = ?",
        (user_id, user_id),
    ).fetchone())


def _close_pending_helper_application(conn, user_id: int, decided_by: int) -> None:
    """Закрывает старую заявку при ручной выдаче роли, не считая это отказом."""
    conn.execute(
        """
        UPDATE helper_applications SET status = 'closed', decided_at = ?, decided_by = ?
        WHERE user_id = ? AND status = 'pending'
        """, (_utc_now().isoformat(), decided_by, user_id),
    )


def submit_helper_application(user_id: int, username: Optional[str], full_name: str) -> tuple:
    """Атомарно создаёт заявку или возвращает причину отказа в подаче.
    Результат: (created/pending/role/cooldown, число оставшихся суток).
    """
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _has_staff_role(conn, user_id):
            return "role", 0
        row = conn.execute(
            "SELECT * FROM helper_applications WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        if row and row["status"] == "pending":
            # Актуализируем отображаемое имя, не создавая вторую заявку.
            conn.execute(
                "UPDATE helper_applications SET username = ?, full_name = ? WHERE id = ?",
                (username, full_name, row["id"]),
            )
            return "pending", 0
        now = _utc_now()
        if row and row["status"] == "rejected":
            remaining = datetime.fromisoformat(row["decided_at"]) + timedelta(days=7) - now
            if remaining > timedelta(0):
                # Округление вверх: даже неполные сутки считаются за день.
                return "cooldown", remaining.days + bool(remaining.seconds or remaining.microseconds)
        conn.execute(
            """
            INSERT INTO helper_applications(user_id, username, full_name, created_at)
            VALUES (?, ?, ?, ?)
            """, (user_id, username, full_name, now.isoformat()),
        )
        return "created", 0


def get_pending_helper_applications() -> list:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM helper_applications WHERE status = 'pending' ORDER BY id"
        ).fetchall()


def get_pending_helper_application_ids() -> list:
    return [row["id"] for row in get_pending_helper_applications()]


def get_helper_application(application_id: int):
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM helper_applications WHERE id = ?", (application_id,)
        ).fetchone()


def decide_helper_application(application_id: int, recruiter_id: int, approve: bool) -> str:
    """Выдаёт роль и записывает решение в одной транзакции.
    Другой рекрутер или ручное назначение не смогут обработать заявку повторно.
    Проверка членства в группе проводится перед вызовом этой функции.
    """
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        recruiter = conn.execute(
            "SELECT username FROM recruiters WHERE user_id = ?", (recruiter_id,)
        ).fetchone()
        if not recruiter or recruiter["username"] not in RECRUITERS:
            return "forbidden"
        row = conn.execute(
            "SELECT * FROM helper_applications WHERE id = ?", (application_id,)
        ).fetchone()
        if not row or row["status"] != "pending":
            return "processed"
        if _has_staff_role(conn, row["user_id"]):
            _close_pending_helper_application(conn, row["user_id"], recruiter_id)
            return "role"
        now = _utc_now()
        status = "approved" if approve else "rejected"
        if approve:
            conn.execute(
                "INSERT INTO helpers (user_id, tag, added_by, added_at) VALUES (?, ?, ?, ?)",
                (row["user_id"], row["username"], recruiter_id, datetime.now().isoformat()),
            )
        conn.execute(
            "UPDATE helper_applications SET status = ?, decided_at = ?, decided_by = ? WHERE id = ?",
            (status, now.isoformat(), recruiter_id, application_id),
        )
        logger.info(f"Заявка хэлпера {application_id}: {status}, рекрутер {recruiter_id}")
        return status


# ==================== ОПЛАТЫ ====================

def receipt_exists(receipt_number: str) -> bool:
    with get_connection() as conn:
        return conn.execute(
            "SELECT 1 FROM payments WHERE receipt_number = ?", (receipt_number,)
        ).fetchone() is not None


def add_payment(
    receipt_number: str,
    amount: int,
    sender_user_id: int,
    sender_tag: Optional[str],
    price_used: int,
) -> Optional[int]:
    """Записывает оплату со статусом 'pending'. Возвращает id, либо None при дубле квитанции."""
    try:
        with get_connection() as conn:
            cursor = conn.execute(
                """INSERT INTO payments
                   (receipt_number, amount, sender_user_id, sender_tag, price_used, status, created_at)
                   VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
                (receipt_number, amount, sender_user_id, sender_tag, price_used, datetime.now().isoformat()),
            )
            return cursor.lastrowid
    except sqlite3.IntegrityError:
        logger.warning(f"Попытка повторной обработки квитанции {receipt_number}")
        return None


def mark_payment_sent(payment_id: int) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE payments SET status = 'sent' WHERE id = ?", (payment_id,))


def get_pending_payments() -> list:
    """Оплаты, застрявшие в статусе 'pending' — проверяется при каждом старте бота."""
    with get_connection() as conn:
        return conn.execute("SELECT * FROM payments WHERE status = 'pending'").fetchall()


# ==================== НЕЗАВЕРШЁННЫЕ ПОКУПКИ (обычные пользователи) ====================

def set_pending_purchase(
    user_id: int,
    stage: str,
    price_locked: Optional[int] = None,
    payment_id: Optional[int] = None,
) -> None:
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO pending_purchases (user_id, stage, price_locked, payment_id, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   stage = excluded.stage,
                   price_locked = excluded.price_locked,
                   payment_id = excluded.payment_id""",
            (user_id, stage, price_locked, payment_id, datetime.now().isoformat()),
        )


def get_pending_purchase(user_id: int):
    with get_connection() as conn:
        return conn.execute("SELECT * FROM pending_purchases WHERE user_id = ?", (user_id,)).fetchone()


def clear_pending_purchase(user_id: int) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM pending_purchases WHERE user_id = ?", (user_id,))


# ==================== РЕГИСТРАЦИЯ ЧЕРЕЗ БОТА: ОТКРЫТА / ЗАКРЫТА ====================

def is_registration_open() -> bool:
    """Принимает ли бот регистрации. Если настройка ещё не задана — регистрация открыта."""
    with get_connection() as conn:
        row = conn.execute("SELECT value FROM bot_settings WHERE key = 'registration_open'").fetchone()
    return row is None or row["value"] != "0"


def set_registration_open(is_open: bool) -> None:
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO bot_settings (key, value) VALUES ('registration_open', ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            ("1" if is_open else "0",),
        )


# ==================== НЕЗАВЕРШЁННЫЕ ДЕЙСТВИЯ АДМИНОВ ====================

def set_admin_pending_action(admin_id: int, action: str, temp_tag: Optional[str] = None) -> None:
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO admin_pending_actions (admin_id, action, temp_tag, created_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(admin_id) DO UPDATE SET
                   action = excluded.action,
                   temp_tag = excluded.temp_tag""",
            (admin_id, action, temp_tag, datetime.now().isoformat()),
        )


def get_admin_pending_action(admin_id: int):
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM admin_pending_actions WHERE admin_id = ?", (admin_id,)
        ).fetchone()


def clear_admin_pending_action(admin_id: int) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM admin_pending_actions WHERE admin_id = ?", (admin_id,))


# ==================== ГОСТИ / КОДЫ ВХОДА ====================

def code_exists(code: str) -> bool:
    with get_connection() as conn:
        return conn.execute("SELECT 1 FROM guests WHERE code = ?", (code,)).fetchone() is not None


def add_guest(
    code: str,
    tag_or_phone: str,
    user_id: Optional[int] = None,
    payment_id: Optional[int] = None,
    added_by_admin: Optional[int] = None,
    comment: Optional[str] = None,
) -> None:
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO guests (code, tag_or_phone, user_id, payment_id, added_by_admin, comment, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (code, tag_or_phone, user_id, payment_id, added_by_admin, comment, datetime.now().isoformat()),
        )
    logger.info(f"Выдан код {code} для {tag_or_phone}")


def remove_guest(code: str) -> bool:
    with get_connection() as conn:
        cursor = conn.execute("DELETE FROM guests WHERE code = ?", (code,))
        removed = cursor.rowcount > 0
    if removed:
        logger.info(f"Гость с кодом {code} удалён")
    return removed


def get_all_guests() -> list:
    with get_connection() as conn:
        return conn.execute("SELECT * FROM guests ORDER BY created_at").fetchall()


def get_guests_with_user_id() -> list:
    """
    Гости, которым можно написать напрямую в Telegram (их user_id известен,
    потому что они сами оплачивали билет через бота).
    Гости, добавленные вручную админом по тегу/телефону, сюда не попадают —
    бот не знает их Telegram-аккаунт и физически не может им написать.
    """
    with get_connection() as conn:
        return conn.execute("SELECT * FROM guests WHERE user_id IS NOT NULL").fetchall()


def get_awaiting_receipt_user_ids(price_not: Optional[int] = None) -> list:
    """
    Люди, которые нажали «Зарегистрироваться», но не прислали чек (этап awaiting_receipt).
    Если указан price_not — берём только тех, у кого закреплена другая цена
    (то есть тех, кто начал регистрацию по старой цене).
    """
    with get_connection() as conn:
        if price_not is None:
            rows = conn.execute(
                "SELECT user_id FROM pending_purchases WHERE stage = 'awaiting_receipt'"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT user_id FROM pending_purchases "
                "WHERE stage = 'awaiting_receipt' AND (price_locked IS NULL OR price_locked != ?)",
                (price_not,),
            ).fetchall()
    return [r["user_id"] for r in rows]


def clear_awaiting_receipt(user_ids: list) -> None:
    """Удаляет незавершённую регистрацию (этап «жду чек») у указанных людей."""
    with get_connection() as conn:
        for uid in user_ids:
            conn.execute(
                "DELETE FROM pending_purchases WHERE user_id = ? AND stage = 'awaiting_receipt'",
                (uid,),
            )


# ==================== ВХОД НА ТУРНИР (чек-ин) ====================

def check_in_guest(code: str, admin_id: int) -> Optional[dict]:
    """
    Пытается отметить гостя как пришедшего.
    Возвращает:
      None                                   — код не найден
      {"already": True, ...}                 — уже был отмечен ранее
      {"already": False, "tag_or_phone": ..} — только что отмечен, успех
    """
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM guests WHERE code = ?", (code,)).fetchone()
        if row is None:
            return None

        if row["checked_in_at"]:
            return {
                "already": True,
                "tag_or_phone": row["tag_or_phone"],
                "checked_in_at": row["checked_in_at"],
            }

        conn.execute(
            "UPDATE guests SET checked_in_at = ?, checked_in_by = ? WHERE code = ?",
            (datetime.now().isoformat(), admin_id, code),
        )
        return {"already": False, "tag_or_phone": row["tag_or_phone"]}


def get_last_checkin_by_admin(admin_id: int):
    """Последний вход, отмеченный ИМЕННО этим админом — для кнопки «отменить последний вход»."""
    with get_connection() as conn:
        return conn.execute(
            """SELECT * FROM guests
               WHERE checked_in_by = ? AND checked_in_at IS NOT NULL
               ORDER BY checked_in_at DESC LIMIT 1""",
            (admin_id,),
        ).fetchone()


def cancel_checkin(code: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE guests SET checked_in_at = NULL, checked_in_by = NULL WHERE code = ?", (code,)
        )
    logger.info(f"Отменена отметка о входе для кода {code}")


# ==================== СТАТИСТИКА ПО ПРИХОДУ ====================

def get_attendance_stats() -> dict:
    """
    total              — всего выдано билетов
    checked_in_count   — сколько уже отмечено на входе
    not_checked_in     — теги/телефоны тех, кто ещё не пришёл
    price_breakdown    — {цена: число оплативших по этой цене} (только по чекам)
    manual_count       — сколько гостей добавлено вручную админами (без чека)
    """
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT g.tag_or_phone, g.checked_in_at, p.price_used
            FROM guests g
            LEFT JOIN payments p ON g.payment_id = p.id
        """).fetchall()

    total = len(rows)
    checked_in_count = sum(1 for r in rows if r["checked_in_at"])
    not_checked_in = [r["tag_or_phone"] for r in rows if not r["checked_in_at"]]

    price_breakdown: dict = {}
    manual_count = 0
    for r in rows:
        if r["price_used"] is not None:
            price_breakdown[r["price_used"]] = price_breakdown.get(r["price_used"], 0) + 1
        else:
            manual_count += 1

    return {
        "total": total,
        "checked_in_count": checked_in_count,
        "not_checked_in": not_checked_in,
        "price_breakdown": price_breakdown,
        "manual_count": manual_count,
    }
