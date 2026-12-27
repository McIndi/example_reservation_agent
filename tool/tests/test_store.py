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


class _OverlapProbe:
    """Mixin: records any two storage calls that run at the same time."""

    def _probe(self, fn, *args):
        import time

        with self._guard:
            self.active += 1
            if self.active > 1:
                self.overlaps += 1
        time.sleep(0.0005)
        try:
            return fn(*args)
        finally:
            with self._guard:
                self.active -= 1

    def _load(self, *a):
        return self._probe(super()._load, *a)

    def _insert(self, *a):
        return self._probe(super()._insert, *a)

    def _save(self, *a):
        return self._probe(super()._save, *a)

    def _booked_times(self, *a):
        return self._probe(super()._booked_times, *a)


class _ProbedMemory(_OverlapProbe, MemoryStore):
    def __init__(self):
        import threading

        super().__init__()
        self._guard, self.active, self.overlaps = threading.Lock(), 0, 0


class _ProbedSqlite(_OverlapProbe, SqliteStore):
    def __init__(self, path):
        import threading

        super().__init__(path)
        self._guard, self.active, self.overlaps = threading.Lock(), 0, 0


@pytest.fixture(params=["memory", "sqlite"])
def probed(request, tmp_path):
    if request.param == "memory":
        yield _ProbedMemory()
    else:
        s = _ProbedSqlite(str(tmp_path / "t.db"))
        yield s
        s.close()


def test_threads_never_overlap_on_storage(probed):
    """Reads and writes from many threads must take turns on the backend."""
    from concurrent.futures import ThreadPoolExecutor

    ids = [probed.book_reservation(f"c{i}", MONDAY, SLOT_STARTS[i])["id"] for i in range(4)]

    def work(n):
        if n % 4 == 0:
            probed.check_availability(MONDAY)
        elif n % 4 == 1:
            probed.suggest_times(count=3, earliest_date=MONDAY)
        elif n % 4 == 2:
            probed.get_reservation(ids[n % 4])
        else:
            i = n % 16
            try:
                probed.book_reservation("x", "2030-01-08", SLOT_STARTS[i])
            except ReservationError:
                pass

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(work, range(160)))
    assert probed.overlaps == 0


# --- past dates and times -------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    """Pin the store's clock to Monday 2030-01-07 at 12:10."""
    import src.store as store_module
    from datetime import datetime

    monkeypatch.setattr(store_module, "_now", lambda: datetime(2030, 1, 7, 12, 10))


def test_today_skips_slots_that_have_started(store, clock):
    slots = store.check_availability(MONDAY)
    assert slots[0] == "12:30"
    assert "12:00" not in slots and "09:00" not in slots
    assert slots[-1] == "16:30"


def test_past_date_has_no_slots(store, clock):
    assert store.check_availability("2030-01-04") == []  # the Friday before


def test_suggest_times_starts_at_next_open_slot(store, clock):
    out = store.suggest_times(count=2, earliest_date=MONDAY)
    assert out == [{"date": MONDAY, "time": "12:30"}, {"date": MONDAY, "time": "13:00"}]


def test_suggest_times_moves_past_a_past_start_date(store, clock):
    out = store.suggest_times(count=1, earliest_date="2030-01-02")
    assert out == [{"date": MONDAY, "time": "12:30"}]


def test_book_past_date_refused(store, clock):
    with pytest.raises(ReservationError, match="in the past"):
        store.book_reservation("Ann", "2030-01-04", "10:00")


def test_book_started_slot_today_refused(store, clock):
    with pytest.raises(ReservationError, match="already started"):
        store.book_reservation("Ann", MONDAY, "12:00")
    assert store.book_reservation("Ann", MONDAY, "12:30")["time"] == "12:30"


def test_reschedule_into_the_past_refused(store, clock):
    r = store.book_reservation("Ann", "2030-01-08", "10:00")
    with pytest.raises(ReservationError, match="in the past"):
        store.reschedule_reservation(r["id"], "2030-01-04", "10:00")
    with pytest.raises(ReservationError, match="already started"):
        store.reschedule_reservation(r["id"], MONDAY, "09:00")
    assert store.get_reservation(r["id"])["date"] == "2030-01-08"


def test_reschedule_to_same_slot_is_allowed(store):
    r = store.book_reservation("Ann", MONDAY, "10:00")
    same = store.reschedule_reservation(r["id"], MONDAY, "10:00")
    assert (same["date"], same["time"], same["status"]) == (MONDAY, "10:00", "booked")
    assert "10:00" not in store.check_availability(MONDAY)


def test_same_slot_reschedule_does_not_free_the_slot_for_others(store):
    r = store.book_reservation("Ann", MONDAY, "10:00")
    store.reschedule_reservation(r["id"], MONDAY, "10:00")
    with pytest.raises(ReservationError, match="already booked"):
        store.book_reservation("Bob", MONDAY, "10:00")
