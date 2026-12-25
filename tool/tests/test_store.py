"""Store tests. Every rule runs against both backends."""
from __future__ import annotations

import pytest

from src.store import (
    MemoryStore,
    ReservationError,
    SLOT_STARTS,
    SqliteStore,
    open_store,
)

MONDAY = "2030-01-07"
SATURDAY = "2030-01-12"


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        yield MemoryStore()
    else:
        s = SqliteStore(str(tmp_path / "r.db"))
        yield s
        s.close()


def test_slot_grid():
    assert len(SLOT_STARTS) == 16
    assert SLOT_STARTS[0] == "09:00"
    assert SLOT_STARTS[1] == "09:30"
    assert SLOT_STARTS[-1] == "16:30"
    assert "17:00" not in SLOT_STARTS


def test_open_day_lists_full_grid(store):
    assert store.check_availability(MONDAY) == SLOT_STARTS


def test_weekend_has_no_slots_and_refuses_booking(store):
    assert store.check_availability(SATURDAY) == []
    with pytest.raises(ReservationError, match="weekend"):
        store.book_reservation("Ann", SATURDAY, "09:00")


def test_book(store):
    r = store.book_reservation("  Ann  ", MONDAY, "10:00")
    assert r["customer_name"] == "Ann"
    assert (r["date"], r["time"], r["status"]) == (MONDAY, "10:00", "booked")
    assert "10:00" not in store.check_availability(MONDAY)
    assert store.get_reservation(r["id"]) == r


def test_double_book(store):
    store.book_reservation("Ann", MONDAY, "10:00")
    with pytest.raises(ReservationError, match="already booked"):
        store.book_reservation("Bob", MONDAY, "10:00")


def test_cancel_frees_slot(store):
    r = store.book_reservation("Ann", MONDAY, "10:00")
    assert store.cancel_reservation(r["id"])["status"] == "cancelled"
    assert "10:00" in store.check_availability(MONDAY)
    store.book_reservation("Bob", MONDAY, "10:00")


def test_cancel_twice_refused(store):
    r = store.book_reservation("Ann", MONDAY, "10:00")
    store.cancel_reservation(r["id"])
    with pytest.raises(ReservationError, match="already cancelled"):
        store.cancel_reservation(r["id"])


def test_unknown_id(store):
    for call in (store.get_reservation, store.cancel_reservation):
        with pytest.raises(ReservationError, match="No reservation"):
            call("nope")
    with pytest.raises(ReservationError, match="No reservation"):
        store.reschedule_reservation("nope", MONDAY, "10:00")


@pytest.mark.parametrize("bad", ["", "2030-13-01", "tomorrow", "2030-1-7x"])
def test_bad_date(store, bad):
    with pytest.raises(ReservationError, match="not a valid date"):
        store.check_availability(bad)
    with pytest.raises(ReservationError, match="not a valid date"):
        store.book_reservation("Ann", bad, "10:00")


@pytest.mark.parametrize("bad", ["09:15", "17:00", "8:00", ""])
def test_bad_time(store, bad):
    with pytest.raises(ReservationError, match="30-minute slot"):
        store.book_reservation("Ann", MONDAY, bad)


@pytest.mark.parametrize("name", ["", "   ", None])
def test_empty_name(store, name):
    with pytest.raises(ReservationError, match="customer_name is required"):
        store.book_reservation(name, MONDAY, "10:00")


def test_reschedule(store):
    r = store.book_reservation("Ann", MONDAY, "10:00")
    moved = store.reschedule_reservation(r["id"], MONDAY, "11:00")
    assert (moved["date"], moved["time"]) == (MONDAY, "11:00")
    assert "10:00" in store.check_availability(MONDAY)
    store.book_reservation("Bob", MONDAY, "11:30")
    with pytest.raises(ReservationError, match="already booked"):
        store.reschedule_reservation(r["id"], MONDAY, "11:30")
    with pytest.raises(ReservationError, match="weekend"):
        store.reschedule_reservation(r["id"], SATURDAY, "09:00")


def test_reschedule_cancelled_refused(store):
    r = store.book_reservation("Ann", MONDAY, "10:00")
    store.cancel_reservation(r["id"])
    with pytest.raises(ReservationError, match="cancelled"):
        store.reschedule_reservation(r["id"], MONDAY, "11:00")


def test_suggest_times(store):
    store.book_reservation("Ann", MONDAY, "09:00")
    out = store.suggest_times(count=2, earliest_date=MONDAY)
    assert out == [{"date": MONDAY, "time": "09:30"}, {"date": MONDAY, "time": "10:00"}]
    with pytest.raises(ReservationError):
        store.suggest_times(count=0)


def test_sqlite_survives_restart(tmp_path):
    path = str(tmp_path / "data" / "r.db")
    first = SqliteStore(path)
    kept = first.book_reservation("Ann", MONDAY, "10:00")
    gone = first.book_reservation("Bob", MONDAY, "10:30")
    first.cancel_reservation(gone["id"])
    first.close()

    second = SqliteStore(path)
    try:
        assert second.get_reservation(kept["id"]) == kept
        assert second.get_reservation(gone["id"])["status"] == "cancelled"
        assert "10:00" not in second.check_availability(MONDAY)
        assert "10:30" in second.check_availability(MONDAY)
        with pytest.raises(ReservationError, match="already booked"):
            second.book_reservation("Cy", MONDAY, "10:00")
    finally:
        second.close()


def test_sqlite_index_blocks_second_writer(tmp_path):
    """Even if the lock is bypassed, the file refuses a double booking."""
    path = str(tmp_path / "r.db")
    a, b = SqliteStore(path), SqliteStore(path)
    try:
        a.book_reservation("Ann", MONDAY, "10:00")
        with pytest.raises(ReservationError, match="already booked"):
            b.book_reservation("Bob", MONDAY, "10:00")
    finally:
        a.close()
        b.close()


def test_open_store_uses_env(tmp_path, monkeypatch):
    monkeypatch.delenv("RESERVATION_DB", raising=False)
    assert isinstance(open_store(), MemoryStore)
    monkeypatch.setenv("RESERVATION_DB", str(tmp_path / "x.db"))
    s = open_store()
    assert isinstance(s, SqliteStore)
    s.close()
