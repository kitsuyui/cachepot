import concurrent.futures
import pathlib
import sqlite3
import tempfile
import time
import unittest.mock
from datetime import datetime, timedelta, timezone

import pytest

import cachepot.backend.sqlite as sqlite_backend
from cachepot.backend import CacheEntryTooLargeError
from cachepot.backend.sqlite import SQLiteCacheBackend

_CONTROLLED_CURRENT_TIME: list[datetime] = [datetime(1970, 1, 1)]
_CONTROLLED_LOCK_TIME: list[datetime] = [datetime(1970, 1, 1)]


class _ControlledDateTime:
    @classmethod
    def now(cls, tz: timezone | None = None) -> datetime:
        dt = _CONTROLLED_CURRENT_TIME[0]
        if tz is not None:
            return dt.replace(tzinfo=tz)
        return dt


class _AdvancingLock:
    def __enter__(self):
        _CONTROLLED_CURRENT_TIME[0] = _CONTROLLED_LOCK_TIME[0]
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        return None


def test_schema_version_is_set_on_new_database() -> None:
    """A freshly initialised database must have user_version = 2."""
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        conn = sqlite3.connect(f.name)
        SQLiteCacheBackend(conn)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == 2
        conn.close()


def test_schema_version_upgrades_unversioned_database() -> None:
    """An existing database with user_version = 0 is accepted and upgraded
    to version 2 without requiring a data migration."""
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        # Simulate a pre-versioning database: create the schema manually,
        # leave user_version at the SQLite default of 0.
        conn = sqlite3.connect(f.name)
        conn.execute(
            "CREATE TABLE cachepot"
            " (key BLOB PRIMARY KEY, value BLOB, expire_at timestamp)",
        )
        conn.commit()
        conn.close()

        # Opening with SQLiteCacheBackend must succeed and migrate
        # user_version to 2.
        with SQLiteCacheBackend(f.name) as backend:
            backend.save(b"k", b"v", expire_seconds=60)
            assert backend.load(b"k") == b"v"

        conn2 = sqlite3.connect(f.name)
        version = conn2.execute("PRAGMA user_version").fetchone()[0]
        assert version == 2
        conn2.close()


def test_schema_version_upgrades_v1_database_with_expire_index() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        conn = sqlite3.connect(f.name)
        conn.execute(
            "CREATE TABLE cachepot"
            " (key BLOB PRIMARY KEY, value BLOB, expire_at timestamp)",
        )
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        conn.close()

        SQLiteCacheBackend(f.name).close()

        conn2 = sqlite3.connect(f.name)
        version = conn2.execute("PRAGMA user_version").fetchone()[0]
        rows = conn2.execute("PRAGMA index_list('cachepot')").fetchall()
        index_names = {row[1] for row in rows}
        assert version == 2
        assert "idx_cachepot_expire_at" in index_names
        conn2.close()


def test_schema_version_raises_on_future_schema() -> None:
    """Opening a database whose user_version exceeds the current library
    version must raise RuntimeError rather than silently misinterpreting it."""
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        conn = sqlite3.connect(f.name)
        conn.execute("PRAGMA user_version = 999")
        conn.commit()
        conn.close()

        with pytest.raises(RuntimeError, match="schema version 999"):
            SQLiteCacheBackend(f.name)


def test_sqlite_connection() -> None:
    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(pathlib.Path(f.name))
        assert cachestore.load(b"1") is None
        cachestore.save(b"1", b"2", expire_seconds=1)
        assert cachestore.load(b"1") == b"2"
        cachestore.delete(b"1")
        assert cachestore.load(b"1") is None

    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name)
        assert cachestore.load(b"3") is None
        cachestore.save(b"3", b"4", expire_seconds=1)
        assert cachestore.load(b"3") == b"4"
        cachestore.delete(b"3")
        assert cachestore.load(b"3") is None


def test_sqlite_connection_text_factory_is_preserved() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE external (value TEXT)")
    conn.execute("INSERT INTO external (value) VALUES (?)", ("alpha",))

    cachestore = SQLiteCacheBackend(conn)
    cachestore.save(b"key", b"value", expire_seconds=1)

    assert conn.text_factory is str
    assert conn.execute("SELECT value FROM external").fetchone() == ("alpha",)
    assert cachestore.load(b"key") == b"value"


def test_sqlite_close_closes_connection() -> None:
    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name)
        cachestore.save(b"1", b"2", expire_seconds=1)
        cachestore.close()

        with pytest.raises(RuntimeError, match="already closed"):
            cachestore.load(b"1")


def test_sqlite_context_manager_closes_connection() -> None:
    with tempfile.NamedTemporaryFile() as f:
        with SQLiteCacheBackend(f.name) as cachestore:
            cachestore.save(b"1", b"2", expire_seconds=1)
            assert cachestore.load(b"1") == b"2"

        with pytest.raises(RuntimeError, match="already closed"):
            cachestore.load(b"1")


def test_use_after_close_raises_runtime_error() -> None:
    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name)
        cachestore.save(b"k", b"v", expire_seconds=60)
        cachestore.close()

        with pytest.raises(RuntimeError, match="already closed"):
            cachestore.save(b"k2", b"v2", expire_seconds=60)
        with pytest.raises(RuntimeError, match="already closed"):
            cachestore.load(b"k")
        with pytest.raises(RuntimeError, match="already closed"):
            cachestore.exists(b"k")
        with pytest.raises(RuntimeError, match="already closed"):
            cachestore.delete(b"k")
        with pytest.raises(RuntimeError, match="already closed"):
            cachestore.delete_expired()


def test_expire() -> None:
    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name)
        cachestore.save(b"1", b"2", expire_seconds=1)
        assert cachestore.load(b"1") == b"2"
        time.sleep(2)
        assert cachestore.load(b"1") is None


def test_injected_clock_makes_save_reproducible() -> None:
    fixed_datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def frozen_clock() -> datetime:
        return fixed_datetime

    with tempfile.NamedTemporaryFile() as f_a:
        cachestore_a = SQLiteCacheBackend(f_a.name, clock=frozen_clock)
        cachestore_a.save(b"key", b"value", expire_seconds=60)
        row_a = cachestore_a.conn.execute(
            "SELECT expire_at FROM cachepot WHERE key = ?",
            (b"key",),
        ).fetchone()

    time.sleep(0.05)

    with tempfile.NamedTemporaryFile() as f_b:
        cachestore_b = SQLiteCacheBackend(f_b.name, clock=frozen_clock)
        cachestore_b.save(b"key", b"value", expire_seconds=60)
        row_b = cachestore_b.conn.execute(
            "SELECT expire_at FROM cachepot WHERE key = ?",
            (b"key",),
        ).fetchone()

    assert row_a == row_b


def test_delete_expired() -> None:
    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name)
        cachestore.save(b"expired", b"value", expire_seconds=1)
        cachestore.save(b"live", b"value", expire_seconds=60)

        time.sleep(2)

        # expired row is filtered by load() but still physically present
        assert cachestore.load(b"expired") is None
        assert cachestore.load(b"live") == b"value"

        deleted = cachestore.delete_expired()
        assert deleted == 1

        # live row is unaffected
        assert cachestore.load(b"live") == b"value"

        # calling again with nothing expired returns 0
        assert cachestore.delete_expired() == 0


def test_save_automatically_cleans_expired_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 1, 1, 0, 0, 0)
    _CONTROLLED_CURRENT_TIME[0] = start

    with tempfile.NamedTemporaryFile() as f:
        monkeypatch.setattr(sqlite_backend, "datetime", _ControlledDateTime)
        monkeypatch.setattr(
            sqlite_backend,
            "_AUTOMATIC_EXPIRED_CLEANUP_INTERVAL",
            timedelta(seconds=0),
        )
        cachestore = SQLiteCacheBackend(f.name)
        cachestore.save(b"expired", b"value", expire_seconds=1)

        _CONTROLLED_CURRENT_TIME[0] = start + timedelta(seconds=2)
        cachestore.save(b"live", b"value", expire_seconds=60)

        rows = cachestore.conn.execute(
            "SELECT key FROM cachepot ORDER BY key",
        ).fetchall()
        assert rows == [(b"live",)]


def test_save_expiration_starts_after_lock_acquisition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 1, 1, 0, 0, 0)
    _CONTROLLED_CURRENT_TIME[0] = start
    _CONTROLLED_LOCK_TIME[0] = start + timedelta(seconds=11)

    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name)
        monkeypatch.setattr(sqlite_backend, "datetime", _ControlledDateTime)
        monkeypatch.setattr(cachestore, "_lock", _AdvancingLock())

        cachestore.save(b"delayed", b"value", expire_seconds=10)

        assert cachestore.load(b"delayed") == b"value"


def test_exists() -> None:
    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name)
        assert not cachestore.exists(b"k")
        cachestore.save(b"k", b"v", expire_seconds=60)
        assert cachestore.exists(b"k")
        cachestore.delete(b"k")
        assert not cachestore.exists(b"k")


def test_exists_does_not_return_true_for_expired() -> None:
    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name)
        cachestore.save(b"k", b"v", expire_seconds=1)
        assert cachestore.exists(b"k")
        time.sleep(2)
        assert not cachestore.exists(b"k")


def test_save_rejects_entries_larger_than_max_entry_bytes() -> None:
    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name, max_entry_bytes=3)

        with pytest.raises(CacheEntryTooLargeError, match="save"):
            cachestore.save(b"k", b"toolarge", expire_seconds=60)


def test_load_rejects_entries_larger_than_max_entry_bytes() -> None:
    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name, max_entry_bytes=3)
        cachestore.conn.execute(
            """\
INSERT INTO cachepot
            (key, value, expire_at)
     VALUES (?, ?, ?)""",
            (
                b"k",
                b"toolarge",
                (
                    datetime.now(timezone.utc) + timedelta(seconds=60)
                ).isoformat(),
            ),
        )
        cachestore.conn.commit()

        with pytest.raises(CacheEntryTooLargeError, match="load"):
            cachestore.load(b"k")


def test_reopening_without_a_limit_preserves_unexpired_entries(
    tmp_path: pathlib.Path,
) -> None:
    path = tmp_path / "cache.db"
    with SQLiteCacheBackend(path, max_entries=None) as backend:
        expiry = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        backend.conn.executemany(
            "INSERT INTO cachepot (key, value, expire_at) VALUES (?, ?, ?)",
            ((str(i).encode(), b"v", expiry) for i in range(10_000)),
        )
        backend.conn.commit()

    with SQLiteCacheBackend(path) as backend:
        backend.save(b"new", b"v", expire_seconds=60)
        count = backend.conn.execute(
            "SELECT count(*) FROM cachepot",
        ).fetchone()
        assert count == (10_001,)
        assert backend.load(b"new") == b"v"


def test_max_entries_evicts_existing_entry_closest_to_expiry() -> None:
    with SQLiteCacheBackend(":memory:", max_entries=2) as backend:
        backend.save(b"short", b"v", expire_seconds=10)
        backend.save(b"long", b"v", expire_seconds=1000)
        backend.save(b"mid", b"v", expire_seconds=100)

        assert not backend.exists(b"short")
        assert backend.exists(b"long")
        assert backend.exists(b"mid")


def test_max_entries_retains_the_entry_just_saved() -> None:
    with SQLiteCacheBackend(":memory:", max_entries=1) as backend:
        backend.save(b"long", b"v", expire_seconds=1000)
        backend.save(b"short", b"v", expire_seconds=10)

        assert backend.exists(b"short")
        assert not backend.exists(b"long")


def test_max_entries_does_not_evict_when_replacing_a_key() -> None:
    with SQLiteCacheBackend(":memory:", max_entries=2) as backend:
        backend.save(b"a", b"1", expire_seconds=10)
        backend.save(b"b", b"1", expire_seconds=20)
        backend.save(b"a", b"2", expire_seconds=10)

        assert backend.load(b"a") == b"2"
        assert backend.exists(b"b")


def test_max_entries_converges_after_reopening_oversized_database() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        with SQLiteCacheBackend(f.name, max_entries=None) as backend:
            for key in (b"a", b"b", b"c", b"d"):
                backend.save(key, b"v", expire_seconds=60)

        with SQLiteCacheBackend(f.name, max_entries=2) as backend:
            backend.save(b"current", b"v", expire_seconds=60)
            count = backend.conn.execute(
                "SELECT count(*) FROM cachepot",
            ).fetchone()
            assert count == (2,)
            assert backend.exists(b"current")

        with SQLiteCacheBackend(f.name, max_entries=2) as backend:
            backend.save(b"next", b"v", expire_seconds=60)
            count = backend.conn.execute(
                "SELECT count(*) FROM cachepot",
            ).fetchone()
            assert count == (2,)
            assert backend.exists(b"next")


@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
def test_max_entries_rejects_invalid_values(bad: object) -> None:
    with pytest.raises(ValueError, match="max_entries"):
        SQLiteCacheBackend(
            ":memory:",
            max_entries=bad,  # type: ignore[arg-type]
        )


def _thread_worker(cachestore: SQLiteCacheBackend, i: int) -> None:
    key = str(i).encode()
    cachestore.save(key, key, expire_seconds=10)
    assert cachestore.load(key) == key
    cachestore.delete(key)


def test_sqlite_thread_safe() -> None:
    import functools

    with tempfile.NamedTemporaryFile() as f:
        cachestore = SQLiteCacheBackend(f.name)
        worker = functools.partial(_thread_worker, cachestore)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        with pool as executor:
            futures = [executor.submit(worker, i) for i in range(32)]
        results = [fut.result() for fut in futures]
    assert results == [None] * 32


def test_init_closes_internal_connection_on_execute_failure() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        db_path = f.name

    spy_holder: list[unittest.mock.MagicMock] = []
    real_connect = sqlite3.connect

    def patched_connect(
        path: object, **kwargs: object,
    ) -> sqlite3.Connection:
        real_conn = real_connect(path, **kwargs)  # type: ignore[call-overload]
        spy = unittest.mock.MagicMock(wraps=real_conn)
        spy.execute.side_effect = sqlite3.OperationalError("injected")
        spy_holder.append(spy)
        return spy

    with (
        unittest.mock.patch("sqlite3.connect", side_effect=patched_connect),
        pytest.raises(sqlite3.OperationalError, match="injected"),
    ):
        SQLiteCacheBackend(db_path)

    spy_holder[0].close.assert_called_once()


def test_init_does_not_close_caller_connection_on_failure() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        real_conn = sqlite3.connect(f.name)
        spy = unittest.mock.MagicMock(wraps=real_conn)
        spy.execute.side_effect = sqlite3.OperationalError("injected")

        with pytest.raises(sqlite3.OperationalError, match="injected"):
            SQLiteCacheBackend(spy)

        spy.close.assert_not_called()
        real_conn.close()
