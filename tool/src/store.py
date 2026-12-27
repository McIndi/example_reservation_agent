"""Reservation store: scheduling rules plus two storage backends.

Business hours: Monday-Friday, 09:00-17:00, server local time. Every
reservation is fixed at 30 minutes.

ReservationStore holds the rules. A backend only has to save and load
rows. MemoryStore keeps them in a dict and is used by the tests.
SqliteStore keeps them in one file, so bookings survive a restart. The
file must have a single writer: run one replica.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime, timedelta

BUSINESS_START_MINUTES = 9 * 60
BUSINESS_END_MINUTES = 17 * 60
SLOT_MINUTES = 30
DATE_FMT = "%Y-%m-%d"


class ReservationError(ValueError):
    """Raised for any request that breaks a scheduling rule."""


@dataclass
class Reservation:
    id: str
    customer_name: str
    date: str  # YYYY-MM-DD
    time: str  # HH:MM, 30-minute slot start
    status: str = "booked"  # booked | cancelled


def _slot_starts() -> list[str]:
    """Every 30-minute slot start time in one business day, as HH:MM."""
    starts = []
    minutes = BUSINESS_START_MINUTES
    while minutes + SLOT_MINUTES <= BUSINESS_END_MINUTES:
        starts.append(f"{minutes // 60:02d}:{minutes % 60:02d}")
        minutes += SLOT_MINUTES
    return starts


SLOT_STARTS = _slot_starts()


def _parse_date(value: str) -> date:
    try:
        return datetime.strptime(value, DATE_FMT).date()
    except ValueError as exc:
        raise ReservationError(f"'{value}' is not a valid date, use YYYY-MM-DD") from exc


def _validate_time(value: str) -> str:
    if value not in SLOT_STARTS:
        raise ReservationError(
            f"'{value}' is not a bookable 30-minute slot start. "
            f"Valid slots run {SLOT_STARTS[0]}-{SLOT_STARTS[-1]} in 30-minute steps."
        )
    return value


def _now() -> datetime:
    """Server local time. A function so tests can pin it."""
    return datetime.now()


def _is_past(d: date, time_str: str) -> bool:
    """True when the slot starts at or before the current moment."""
    start = datetime.strptime(f"{d.strftime(DATE_FMT)} {time_str}", f"{DATE_FMT} %H:%M")
    return start <= _now()


def _refuse_past(d: date, date_str: str, time_str: str) -> None:
    if d < _now().date():
        raise ReservationError(f"{date_str} is in the past")
    if _is_past(d, time_str):
        raise ReservationError(f"{date_str} {time_str} has already started")


def is_business_day(d: date) -> bool:
    return d.weekday() < 5  # Monday=0 ... Friday=4


def _to_dict(reservation: Reservation) -> dict:
    return {
        "id": reservation.id,
        "customer_name": reservation.customer_name,
        "date": reservation.date,
        "time": reservation.time,
        "status": reservation.status,
    }


class ReservationStore(ABC):
    """Scheduling rules. Subclasses supply four storage primitives."""

    def __init__(self) -> None:
        # One lock covers every check-then-write, so two threads cannot
        # both pass the availability check for the same slot.
        self._lock = threading.RLock()

    @abstractmethod
    def _load(self, reservation_id: str) -> Reservation | None: ...

    @abstractmethod
    def _insert(self, reservation: Reservation) -> None: ...

    @abstractmethod
    def _save(self, reservation: Reservation) -> None:
        """Write the changed date, time and status of an existing row."""

    @abstractmethod
    def _booked_times(self, date_str: str) -> set[str]: ...

    def _require(self, reservation_id: str) -> Reservation:
        reservation = self._load(reservation_id)
        if reservation is None:
            raise ReservationError(f"No reservation with id '{reservation_id}'")
        return reservation

    def available_slots(self, d: date) -> list[str]:
        if not is_business_day(d):
            return []
        # Reads take the lock too: the SQLite connection and the dict are
        # shared by every worker thread.
        with self._lock:
            taken = self._booked_times(d.strftime(DATE_FMT))
        # Past slots are never offered: a past date has none, today keeps
        # only the slots that have not started yet.
        return [t for t in SLOT_STARTS if t not in taken and not _is_past(d, t)]

    def check_availability(self, date_str: str) -> list[str]:
        return self.available_slots(_parse_date(date_str))

    def suggest_times(self, count: int = 3, earliest_date: str | None = None) -> list[dict]:
        if count < 1:
            raise ReservationError("count must be at least 1")
        start = _parse_date(earliest_date) if earliest_date else date.today()
        suggestions: list[dict] = []
        d = start
        # Bound the search so a fully-booked stretch cannot loop forever.
        for _ in range(60):
            for t in self.available_slots(d):
                suggestions.append({"date": d.strftime(DATE_FMT), "time": t})
                if len(suggestions) == count:
                    return suggestions
            d += timedelta(days=1)
        return suggestions

    def book_reservation(self, customer_name: str, date_str: str, time_str: str) -> dict:
        if not customer_name or not customer_name.strip():
            raise ReservationError("customer_name is required")
        d = _parse_date(date_str)
        t = _validate_time(time_str)
        if not is_business_day(d):
            raise ReservationError(f"{date_str} is a weekend; reservations run Monday-Friday")
        _refuse_past(d, date_str, t)
        with self._lock:
            if t not in self.available_slots(d):
                raise ReservationError(f"{date_str} {t} is already booked")
            reservation = Reservation(
                id=uuid.uuid4().hex[:8],
                customer_name=customer_name.strip(),
                date=date_str,
                time=t,
            )
            self._insert(reservation)
        return _to_dict(reservation)

    def get_reservation(self, reservation_id: str) -> dict:
        with self._lock:
            return _to_dict(self._require(reservation_id))

    def cancel_reservation(self, reservation_id: str) -> dict:
        with self._lock:
            reservation = self._require(reservation_id)
            if reservation.status == "cancelled":
                raise ReservationError(f"Reservation '{reservation_id}' is already cancelled")
            reservation.status = "cancelled"
            self._save(reservation)
        return _to_dict(reservation)

    def reschedule_reservation(self, reservation_id: str, new_date: str, new_time: str) -> dict:
        with self._lock:
            reservation = self._require(reservation_id)
            if reservation.status == "cancelled":
                raise ReservationError(
                    f"Reservation '{reservation_id}' is cancelled and cannot be rescheduled"
                )
            d = _parse_date(new_date)
            t = _validate_time(new_time)
            if not is_business_day(d):
                raise ReservationError(f"{new_date} is a weekend; reservations run Monday-Friday")
            _refuse_past(d, new_date, t)
            if (new_date, t) == (reservation.date, reservation.time):
                # Same slot: nothing to move, and the slot is not "taken"
                # by the reservation that already holds it.
                return _to_dict(reservation)
            if t not in self.available_slots(d):
                raise ReservationError(f"{new_date} {t} is already booked")
            reservation.date = new_date
            reservation.time = t
            self._save(reservation)
        return _to_dict(reservation)


class MemoryStore(ReservationStore):
    """Dict-backed store. Nothing survives the process. Used by the tests."""

    def __init__(self) -> None:
        super().__init__()
        self._rows: dict[str, Reservation] = {}

    def _load(self, reservation_id: str) -> Reservation | None:
        row = self._rows.get(reservation_id)
        return None if row is None else Reservation(**vars(row))

    def _insert(self, reservation: Reservation) -> None:
        self._rows[reservation.id] = Reservation(**vars(reservation))

    def _save(self, reservation: Reservation) -> None:
        self._rows[reservation.id] = Reservation(**vars(reservation))

    def _booked_times(self, date_str: str) -> set[str]:
        return {
            r.time for r in self._rows.values() if r.date == date_str and r.status == "booked"
        }


class SqliteStore(ReservationStore):
    """SQLite file store. Keep one process writing to the file."""

    def __init__(self, path: str) -> None:
        super().__init__()
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS reservations ("
            "id TEXT PRIMARY KEY, customer_name TEXT NOT NULL, "
            "date TEXT NOT NULL, time TEXT NOT NULL, status TEXT NOT NULL)"
        )
        # Backstop for the lock: the database itself refuses a second
        # booked row for one slot.
        self._db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS one_booking_per_slot "
            "ON reservations(date, time) WHERE status = 'booked'"
        )

    def close(self) -> None:
        self._db.close()

    def _load(self, reservation_id: str) -> Reservation | None:
        row = self._db.execute(
            "SELECT id, customer_name, date, time, status FROM reservations WHERE id = ?",
            (reservation_id,),
        ).fetchone()
        return None if row is None else Reservation(*row)

    def _insert(self, reservation: Reservation) -> None:
        try:
            self._db.execute(
                "INSERT INTO reservations VALUES (?, ?, ?, ?, ?)",
                (reservation.id, reservation.customer_name, reservation.date,
                 reservation.time, reservation.status),
            )
        except sqlite3.IntegrityError as exc:
            raise ReservationError(
                f"{reservation.date} {reservation.time} is already booked"
            ) from exc

    def _save(self, reservation: Reservation) -> None:
        try:
            self._db.execute(
                "UPDATE reservations SET date = ?, time = ?, status = ? WHERE id = ?",
                (reservation.date, reservation.time, reservation.status, reservation.id),
            )
        except sqlite3.IntegrityError as exc:
            raise ReservationError(
                f"{reservation.date} {reservation.time} is already booked"
            ) from exc

    def _booked_times(self, date_str: str) -> set[str]:
        rows = self._db.execute(
            "SELECT time FROM reservations WHERE date = ? AND status = 'booked'",
            (date_str,),
        ).fetchall()
        return {r[0] for r in rows}


def open_store() -> ReservationStore:
    """Build the store the server uses. RESERVATION_DB is a file path.

    Unset means memory only, which is fine for a local try-out and loses
    every booking on restart.
    """
    path = os.environ.get("RESERVATION_DB")
    return SqliteStore(path) if path else MemoryStore()
