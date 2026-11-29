"""Сховище статусів роботи з лідами (SQLite, без зовнішніх залежностей).

Ключ — osm_url запису: він стабільний між запусками пошуку, тож статуси й нотатки
не губляться, коли CSV міста перезаписується.
"""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_DB = "data/contacts.db"
# "Написав" без змін довше за цей час -> автоматично "Не відповіли".
WRITTEN_TIMEOUT_HOURS = 48

# Порядок = типовий шлях ліда. Назви показує переглядач.
STATUSES = {
    "not_contacted": "Не зв'язувались",
    "written": "Написав",
    "no_answer": "Не відповіли",
    "callback": "Передзвонити",
    "demo_sent": "Надіслав демо",
    "interested": "Зацікавлені",
    "won": "Угода",
    "not_interested": "Не цікаво",
    "closed": "СТО закрите",
    "bad_contact": "Невірний контакт",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (lead_id TEXT PRIMARY KEY, name TEXT, city TEXT, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id TEXT NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS history_lead ON history(lead_id);
"""


def connect(path=DEFAULT_DB):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # Міграція: колонка для контактів, знайдених вручну (Instagram, email…), — додаємо до старих баз.
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(contacts)")}
    if "extra" not in columns:
        conn.execute("ALTER TABLE contacts ADD COLUMN extra TEXT NOT NULL DEFAULT ''")
    # Міграція: коли саме встановили поточний статус (зміна нотатки таймер "Написав" не скидає).
    if "status_at" not in columns:
        conn.execute("ALTER TABLE contacts ADD COLUMN status_at TEXT NOT NULL DEFAULT ''")
        conn.execute("UPDATE contacts SET status_at = updated_at")
    conn.commit()
    return conn


def now():
    return datetime.now().isoformat(timespec="seconds")


def expire_written(conn, hours=WRITTEN_TIMEOUT_HOURS, at=None):
    """"Написав" довше за hours годин без зміни статусу -> "Не відповіли" (із записом в історії)."""
    at = at or datetime.now()
    cutoff = (at - timedelta(hours=hours)).isoformat(timespec="seconds")
    stamp = at.isoformat(timespec="seconds")
    note = f"автоматично: {hours // 24} доби без відповіді"
    with conn:
        expired = [row["lead_id"] for row in conn.execute("SELECT lead_id FROM contacts WHERE status = 'written' AND status_at != '' AND status_at <= ?", (cutoff,))]
        for lead_id in expired:
            conn.execute("UPDATE contacts SET status = 'no_answer', status_at = ?, updated_at = ? WHERE lead_id = ?", (stamp, stamp, lead_id))
            conn.execute("INSERT INTO history (lead_id, status, note, created_at) VALUES (?, 'no_answer', ?, ?)", (lead_id, note, stamp))
    return expired


def get_all(conn):
    """Усі ліди, з якими вже працювали: {lead_id: {status, note, updated_at, history: [...]}}."""
    expire_written(conn)
    result = {row["lead_id"]: {**dict(row), "history": []} for row in conn.execute("SELECT * FROM contacts")}
    for row in conn.execute("SELECT lead_id, status, note, created_at FROM history ORDER BY id DESC"):
        if row["lead_id"] in result:
            result[row["lead_id"]]["history"].append({"status": row["status"], "note": row["note"], "created_at": row["created_at"]})
    return result


def update(conn, lead_id, status=None, note=None, name="", city="", extra=None):
    """Змінює статус, нотатку і/або ручні контакти. None — залишити як було.

    В історію потрапляють лише зміни статусу чи нотатки (не ручних контактів).
    """
    if not lead_id or not isinstance(lead_id, str):
        raise ValueError("не вказано lead_id")
    if status is not None and status not in STATUSES:
        raise ValueError(f"невідомий статус: {status}")
    with conn:
        old = conn.execute("SELECT status, note, extra FROM contacts WHERE lead_id = ?", (lead_id,)).fetchone()
        old_status, old_note, old_extra = (old["status"], old["note"], old["extra"]) if old else ("not_contacted", "", "")
        status = old_status if status is None else status
        note = old_note if note is None else str(note).strip()[:2000]
        extra = old_extra if extra is None else str(extra).strip()[:2000]
        if old and (old_status, old_note, old_extra) == (status, note, extra):
            return get_all(conn)[lead_id]  # нічого не змінилось — не засмічуємо історію
        stamp = now()
        # status_at змінюється лише при зміні статусу (або для нового запису).
        status_at = stamp if (not old or old_status != status) else conn.execute("SELECT status_at FROM contacts WHERE lead_id = ?", (lead_id,)).fetchone()["status_at"]
        conn.execute("INSERT INTO contacts (lead_id, name, city, status, note, extra, updated_at, status_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(lead_id) DO UPDATE SET status = excluded.status, note = excluded.note, extra = excluded.extra, updated_at = excluded.updated_at, status_at = excluded.status_at, name = excluded.name, city = excluded.city", (lead_id, name, city, status, note, extra, stamp, status_at))
        if (old_status, old_note) != (status, note):
            conn.execute("INSERT INTO history (lead_id, status, note, created_at) VALUES (?, ?, ?, ?)", (lead_id, status, note, stamp))
    return get_all(conn)[lead_id]


def load_statuses(path=DEFAULT_DB):
    """Лише {lead_id: status} — для CSV. Якщо бази ще немає, повертає порожній словник і не створює її."""
    if not Path(path).exists():
        return {}
    conn = connect(path)
    try:
        expire_written(conn)
        return {row["lead_id"]: row["status"] for row in conn.execute("SELECT lead_id, status FROM contacts")}
    finally:
        conn.close()
