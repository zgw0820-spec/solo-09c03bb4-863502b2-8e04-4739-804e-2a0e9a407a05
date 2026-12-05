"""Tests for the system-disk log quota (total bytes + alarm guarantee).

Run with ``python -m pytest tests/ -v``.  The conftest fixture points the
store at a fresh temporary pair of disks for every test.
"""

from __future__ import annotations

import importlib
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def store():
    import repair.store as m

    importlib.reload(m)
    m.ensure_layout()
    m.set_mounted(True)
    return m


@pytest.fixture()
def client(store):
    import repair.app as appm

    importlib.reload(appm)
    appm.store = store
    appm.app.config.update(TESTING=True)
    return appm.app.test_client()


def line_bytes(rec) -> int:
    return len(rec.encode().encode("utf-8"))


def probe_bytes(store, payload_len: int = 0, seq: int = 1) -> int:
    """Bytes of a line with an auto timestamp and the given payload length."""
    return line_bytes(store.Record(seq, store.now_ts(), "x" * payload_len))


def test_unconfigured_quota_is_unlimited(store):
    store.create_collector("c")
    store.set_mounted(False)
    store.append("c", "x" * 10000)
    snap = store.quota_snapshot()
    assert snap["configured"] is False
    assert snap["usage"]["written"] > 10000


def test_volume_writes_do_not_consume_system_quota(store):
    store.create_collector("alarm")
    store.create_collector("c")
    store.set_quota(100, "alarm", 40)
    store.append("c", "x" * 500)  # volume mounted: lands on the volume
    snap = store.quota_snapshot()
    assert snap["usage"]["total"] == 0
    assert snap["remaining"]["other_remaining"] == 60


def test_remaining_reflects_written_and_unused_guarantee(store):
    store.create_collector("alarm")
    store.create_collector("c")
    store.set_quota(1000, "alarm", 400)
    store.set_mounted(False)

    rec = store.append("c", "hello")
    n = line_bytes(rec)
    snap = store.quota_snapshot()
    assert snap["usage"]["written"] == n
    rem = snap["remaining"]
    assert rem["other_remaining"] == 600 - n
    assert rem["alarm_remaining"] == 1000
    assert rem["unused_guarantee"] == 400

    # The alarm collector writes: it eats into its own guarantee, which
    # shrinks the unused part and therefore *widens* the shared pool.
    rec2 = store.append("alarm", "a")
    m = line_bytes(rec2)
    rem = store.quota_snapshot()["remaining"]
    assert rem["alarm_remaining"] == 1000 - m
    assert rem["unused_guarantee"] == 400 - m
    assert rem["other_remaining"] == 1000 - (400 - m) - n


def test_utf8_payload_counted_in_bytes(store):
    store.create_collector("alarm")
    store.set_mounted(False)
    rec = store.append("alarm", "温度=18.5℃")
    n = line_bytes(rec)
    assert n > len(rec.encode())  # multibyte characters cost >1 byte
    assert store.quota_snapshot()["usage"]["written"] == n


def test_others_pool_exact_fit_then_rejected(store):
    store.create_collector("alarm")
    store.create_collector("c")
    store.set_mounted(False)
    store.set_quota(500, "alarm", 400)  # shared pool for others: 100 bytes

    payload_len = 100 - probe_bytes(store)
    rec = store.append("c", "y" * payload_len)
    assert line_bytes(rec) == 100
    assert store.quota_snapshot()["remaining"]["other_remaining"] == 0

    with pytest.raises(store.QuotaExceeded) as ei:
        store.append("c", "z")
    assert "余量不足" in str(ei.value)
    # refused: nothing written, nothing pending, no sequence consumed
    assert store.quota_snapshot()["usage"]["total"] == 100
    assert store.next_seq("c") == 2

    # the alarm collector can still use its guarantee
    rec2 = store.append("alarm", "g" * 100)
    rem = store.quota_snapshot()["remaining"]
    assert rem["alarm_remaining"] == 500 - line_bytes(rec2)


def test_refused_append_consumes_no_seq_and_no_pending(store):
    store.create_collector("alarm")
    store.create_collector("c")
    store.set_mounted(False)
    store.set_quota(120, "alarm", 100)  # shared pool: 20 bytes
    with pytest.raises(store.QuotaExceeded):
        store.append("c", "x" * 50)  # one line is far more than 20 bytes
    snap = store.quota_snapshot()
    assert snap["usage"]["total"] == 0
    assert snap["usage"]["pending"] == 0
    assert store.next_seq("c") == 1
    # the alarm collector's guarantee is untouched
    rec = store.append("alarm", "x" * 50)
    assert line_bytes(rec) <= 120


def test_failed_append_releases_pending_and_seq(store):
    store.create_collector("alarm")
    store.create_collector("c")
    store.set_mounted(False)
    store.set_quota(1000, "alarm", 100)
    with pytest.raises(store.AppendFailure):
        store.append("c", "boom", fail=True)
    snap = store.quota_snapshot()
    assert snap["usage"]["total"] == 0
    assert snap["remaining"]["other_remaining"] == 900
    assert store.next_seq("c") == 1
    rec = store.append("c", "ok")
    assert rec.seq == 1  # the failed attempt did not burn a sequence number


def test_delayed_append_holds_pending_and_others_write_first(store):
    store.create_collector("alarm")
    store.create_collector("c1")
    store.create_collector("c2")
    store.set_mounted(False)
    store.set_quota(300, "alarm", 100)  # shared pool: 200 bytes

    p1 = "a" * (150 - probe_bytes(store))  # c1's delayed line: 150 bytes
    done: list = []

    def slow():
        done.append(store.append("c1", p1, delay=0.6))

    t = threading.Thread(target=slow)
    t.start()
    deadline = time.time() + 3
    while time.time() < deadline:
        if store.quota_snapshot()["usage"]["pending"] > 0:
            break
        time.sleep(0.02)
    snap = store.quota_snapshot()
    assert snap["usage"]["pending"] == 150  # approved, not yet written
    assert snap["remaining"]["other_remaining"] == 50

    # another collector with remaining quota finishes first
    p2 = "b" * (50 - probe_bytes(store))
    rec2 = store.append("c2", p2)
    assert line_bytes(rec2) == 50
    assert t.is_alive()  # the delayed append is still sleeping

    # the shared pool is now exactly full: one more byte is refused
    with pytest.raises(store.QuotaExceeded):
        store.append("c2", "c")

    t.join(timeout=5)
    assert done and line_bytes(done[0]) == 150
    snap = store.quota_snapshot()
    assert snap["usage"]["pending"] == 0
    assert snap["usage"]["written"] == 200
    assert snap["remaining"]["other_remaining"] == 0


def test_rebuild_returns_quota_only_after_system_log_leaves(store):
    store.create_collector("alarm")
    store.create_collector("c")
    store.set_quota(1000, "alarm", 100)
    store.set_mounted(False)
    for i in range(3):
        store.append("c", f"row-{i}")
    used = store.quota_snapshot()["usage"]["written"]
    assert used > 0
    store.set_mounted(True)

    result: dict = {}

    def rb():
        result["r"] = store.rebuild("c", during_append="mid", stage_delay=0.5)

    t = threading.Thread(target=rb)
    t.start()
    time.sleep(0.2)  # mid-rebuild: the stranded log is still on the disk
    assert store.quota_snapshot()["usage"]["written"] == used
    t.join(timeout=15)
    assert "r" in result
    snap = store.quota_snapshot()
    assert snap["usage"]["written"] == 0  # returned once the file moved away
    assert snap["remaining"]["other_remaining"] == 900


def test_new_config_must_fit_usage_and_unused_guarantee(store):
    store.create_collector("alarm")
    store.create_collector("c")
    store.set_mounted(False)
    store.set_quota(1000, "alarm", 100)
    rec = store.append("c", "x" * 200)
    used = line_bytes(rec)

    # total too small for what is already written
    with pytest.raises(store.QuotaConfigError) as e1:
        store.set_quota(used - 1, "alarm", 10)
    assert "容不下" in str(e1.value)

    # guarantee does not fit next to the other collector's usage
    with pytest.raises(store.QuotaConfigError) as e2:
        store.set_quota(used + 50, "alarm", 100)  # only 50 left, needs 100
    assert "保底" in str(e2.value)

    # the old config is still in force
    assert store.quota_snapshot()["config"]["total_bytes"] == 1000

    # a config that fits both constraints takes effect
    store.set_quota(used + 100, "alarm", 100)
    assert store.quota_snapshot()["config"]["total_bytes"] == used + 100


def test_quota_config_input_validation(store):
    store.create_collector("alarm")
    with pytest.raises(ValueError):
        store.set_quota(-1, "alarm", 0)
    with pytest.raises(ValueError):
        store.set_quota(100, "alarm", True)
    with pytest.raises(store.QuotaConfigError):
        store.set_quota(100, "alarm", 200)  # guarantee exceeds total
    with pytest.raises(store.QuotaConfigError):
        store.set_quota(100, "ghost", 10)  # unknown collector
    with pytest.raises(ValueError):
        store.set_quota(100, "bad name", 10)
    # none of the failed attempts installed a config
    assert store.quota_snapshot()["configured"] is False


def test_concurrent_appends_never_exceed_pool(store):
    """A burst of racing appends is admitted exactly up to the shared pool.

    Regression test: a completed append must never be counted both as
    pending and as written, or the burst is admitted short of the pool.
    """
    store.create_collector("alarm")
    store.create_collector("c")
    store.set_mounted(False)
    store.set_quota(300, "alarm", 100)
    store.append("alarm", "ALARM cpu hot")  # 46 bytes -> others' pool 246

    line = probe_bytes(store, payload_len=32)  # 65 bytes per record
    assert 3 * line <= 246 < 4 * line

    results: list = []
    barrier = threading.Barrier(10)

    def worker():
        barrier.wait()
        try:
            results.append(("ok", store.append("c", "x" * 32).seq))
        except store.QuotaExceeded:
            results.append(("denied", 0))

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [r for r in results if r[0] == "ok"]
    assert len(ok) == 3  # exactly floor(246 / 65), no more, no less
    assert sorted(seq for _, seq in ok) == [1, 2, 3]  # dense, none burned
    snap = store.quota_snapshot()
    assert snap["remaining"]["others_used"] == 3 * line
    assert snap["usage"]["pending"] == 0


def test_api_quota_flow(client, store):
    client.post("/api/collectors", json={"collector": "alarm"})
    client.post("/api/collectors", json={"collector": "c"})

    r = client.get("/api/quota")
    assert r.status_code == 200 and r.json["configured"] is False

    r = client.post("/api/quota", json={"total_bytes": -5,
                                        "alarm_collector": "alarm",
                                        "guarantee_bytes": 0})
    assert r.status_code == 400
    r = client.post("/api/quota", json={"total_bytes": 100,
                                        "alarm_collector": "alarm",
                                        "guarantee_bytes": 200})
    assert r.status_code == 409  # guarantee > total; nothing installed
    assert client.get("/api/quota").json["configured"] is False

    r = client.post("/api/quota", json={"total_bytes": 300,
                                        "alarm_collector": "alarm",
                                        "guarantee_bytes": 200})
    assert r.status_code == 200
    assert r.json["remaining"]["other_remaining"] == 100
    assert r.json["remaining"]["alarm_remaining"] == 300

    # writes to the volume do not consume the system-disk quota
    r = client.post("/api/append", json={"collector": "c", "payload": "y" * 80})
    assert r.status_code == 200
    assert client.get("/api/quota").json["usage"]["total"] == 0

    # unmount: writes spill to the system disk and eat the shared pool
    client.post("/api/mount", json={"mounted": False})
    r = client.post("/api/append", json={"collector": "c", "payload": "y" * 60})
    assert r.status_code == 200
    q = client.get("/api/quota").json
    assert q["usage"]["written"] > 0
    assert q["remaining"]["other_remaining"] == 100 - q["usage"]["written"]

    # an oversized append is refused with a reason; no sequence is consumed
    seq_before = store.next_seq("c")
    r = client.post("/api/append", json={"collector": "c", "payload": "z" * 500})
    assert r.status_code == 507
    assert "余量不足" in r.json["error"]
    assert store.next_seq("c") == seq_before

    # a config that cannot hold current usage is refused, old one kept
    r = client.post("/api/quota", json={"total_bytes": 10,
                                        "alarm_collector": "alarm",
                                        "guarantee_bytes": 0})
    assert r.status_code == 409
    assert "容不下" in r.json["error"]
    assert client.get("/api/quota").json["config"]["total_bytes"] == 300

    # the alarm collector can still write within the total
    r = client.post("/api/append", json={"collector": "alarm", "payload": "!"})
    assert r.status_code == 200
    q = client.get("/api/quota").json
    assert q["remaining"]["alarm_remaining"] == \
        300 - q["usage"]["collectors"]["alarm"]["total"]
