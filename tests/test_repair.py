"""End-to-end tests for the repair tool.

Run with ``python -m pytest tests/ -v``.  Each test points the store at a
fresh temporary pair of directories via environment variables, so tests never
touch the real /data trees.
"""

from __future__ import annotations

import importlib
import sys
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


def lines(store, disk, collector="c"):
    return store.file_lines(collector, disk)


def test_split_logs_merge_and_stay_appendable(store):
    store.create_collector("c")
    # 1..3 on the volume
    for i in range(1, 4):
        store.append("c", f"r{i}", seq=i)
    # volume unmounts; 4..6 go to the system disk
    store.set_mounted(False)
    for i in range(4, 7):
        store.append("c", f"r{i}", seq=i)
    store.set_mounted(True)
    # 7 on the volume after remount: the incident's two same-named files
    store.append("c", "r7", seq=7)

    plan = store.build_plan("c")
    assert plan.ok
    assert plan.duplicates == 0
    assert [r.seq for r in plan.merged] == list(range(1, 8))

    result = store.rebuild("c")
    assert result.plan.ok
    merged = [ln.split("\t") for ln in lines(store, store.VOLUME)]
    assert [int(x[0]) for x in merged] == list(range(1, 8))
    # one file remains; the stranded system-disk copy is retired
    assert not store.log_path("c", store.SYSTEM).exists()
    assert store.build_plan("c").ok

    # still appendable, and the new record lands in the same file
    store.append("c", "r8")
    replanned = [int(ln.split("\t")[0]) for ln in lines(store, store.VOLUME)]
    assert replanned == list(range(1, 9))


def test_same_seq_same_content_merged_to_one(store):
    store.create_collector("c")
    ts = "2026-12-05T09:00:00+00:00"
    store.append("c", "same", seq=1, ts=ts)
    store.set_mounted(False)
    store.append("c", "same", seq=1, ts=ts)  # identical record, other file
    store.set_mounted(True)
    store.append("c", "next", seq=2, ts=ts)

    plan = store.build_plan("c")
    assert plan.duplicates == 1
    out = [ln for ln in lines(store, store.VOLUME) if ln.startswith("1\t")]
    assert out == [f"1\t{ts}\tsame"]


def test_gap_reported_and_original_log_kept(store):
    store.create_collector("c")
    ts = "2026-12-05T09:00:00+00:00"
    store.append("c", "a", seq=1, ts=ts)
    store.append("c", "b", seq=2, ts=ts)
    # system disk holds 4 but 3 is lost
    store.set_mounted(False)
    store.append("c", "d", seq=4, ts=ts)
    store.set_mounted(True)

    plan = store.build_plan("c")
    gap = [p for p in plan.problems if p.kind == "gap"]
    assert [p.seq for p in gap] == [3]
    assert not plan.ok

    before = store.log_path("c", store.VOLUME).read_text()
    with pytest.raises(store.RebuildError) as ei:
        store.rebuild("c")
    assert ei.value.stage == "problems"
    assert not ei.value.swapped
    # original log untouched and still the live file
    assert store.log_path("c", store.VOLUME).read_text() == before
    assert store.log_path("c", store.SYSTEM).exists()
    # we can keep appending to the original log
    store.append("c", "more", seq=5)
    assert lines(store, store.VOLUME)[-1].split("\t")[2] == "more"


def test_conflict_reported_and_original_record_kept(store):
    store.create_collector("c")
    ts = "2026-12-05T09:00:00+00:00"
    store.append("c", "original", seq=1, ts=ts)
    store.set_mounted(False)
    store.append("c", "spilled", seq=1, ts=ts)  # conflicting content
    store.set_mounted(True)
    store.append("c", "two", seq=2, ts=ts)

    plan = store.build_plan("c")
    conflicts = [p for p in plan.problems if p.kind == "conflict"]
    assert [p.seq for p in conflicts] == [1]
    assert not plan.ok
    # original log still says "original"
    assert lines(store, store.VOLUME)[0].split("\t")[2] == "original"
    with pytest.raises(store.RebuildError):
        store.rebuild("c")
    # forced merge keeps the original record, writes the conflict seq once
    result = store.rebuild("c", force=True)
    seq1 = [ln for ln in lines(store, store.VOLUME) if ln.startswith("1\t")]
    assert len(seq1) == 1
    assert seq1[0].split("\t")[2] == "original"
    assert result.plan.to_dict()["problem_seqs"] == [1]


def test_append_during_rebuild_is_in_switched_file(store):
    store.create_collector("c")
    for i in range(1, 4):
        store.append("c", f"r{i}", seq=i)
    store.set_mounted(False)
    for i in range(4, 6):
        store.append("c", f"r{i}", seq=i)
    store.set_mounted(True)

    result = store.rebuild("c", during_append="mid", during_append_seq=6,
                           stage_delay=0.3)
    assert result.appended_during_rebuild["seq"] == 6
    seqs = [int(ln.split("\t")[0]) for ln in lines(store, store.VOLUME)]
    assert seqs == list(range(1, 7))
    body = lines(store, store.VOLUME)[-1].split("\t")[2]
    assert body == "mid"

    # writes after the switch land in the new file as well
    store.append("c", "after")
    assert seqs + [7] == [int(ln.split("\t")[0])
                         for ln in lines(store, store.VOLUME)]


def test_failure_before_swap_preserves_confirmed_records(store):
    store.create_collector("c")
    for i in range(1, 4):
        store.append("c", f"r{i}", seq=i)
    store.set_mounted(False)
    for i in range(4, 6):
        store.append("c", f"r{i}", seq=i)
    store.set_mounted(True)

    before = store.log_path("c", store.VOLUME).read_text()
    with pytest.raises(store.RebuildError) as ei:
        store.rebuild("c", fail_at="before_swap")
    assert ei.value.stage == "swap"
    assert not ei.value.swapped
    assert store.log_path("c", store.VOLUME).read_text() == before
    assert lines(store, store.VOLUME)  # confirmed records still readable
    assert store.log_path("c", store.SYSTEM).exists()

    # a retry works and yields the full merged log
    store.rebuild("c")
    assert [int(x.split("\t")[0]) for x in lines(store, store.VOLUME)] == [1, 2, 3, 4, 5]


def test_failed_append_during_rebuild_keeps_original_log(store):
    store.create_collector("c")
    for i in range(1, 3):
        store.append("c", f"r{i}", seq=i)
    store.set_mounted(False)
    store.append("c", "r3", seq=3)
    store.set_mounted(True)
    store.append("c", "r4", seq=4)

    before = store.log_path("c", store.VOLUME).read_text()
    with pytest.raises(store.RebuildError) as ei:
        store.rebuild("c", during_append="boom", during_append_seq=5,
                      fail_at="append", stage_delay=0.2)
    assert ei.value.stage == "append"
    assert store.log_path("c", store.VOLUME).read_text() == before
    # no half-written record was introduced
    assert [ln.split("\t")[2] for ln in lines(store, store.VOLUME)] == \
           ["r1", "r2", "r4"]


def test_rebuild_refused_when_volume_unmounted(store):
    store.create_collector("c")
    store.append("c", "r1", seq=1)
    store.set_mounted(False)
    with pytest.raises(store.RebuildError) as ei:
        store.rebuild("c")
    assert ei.value.stage == "precondition"


def test_api_flow(client, store):
    r = client.post("/api/mount", json={"mounted": True})
    assert r.status_code == 200
    r = client.post("/api/collectors", json={"collector": "c"})
    assert r.status_code == 200
    for i in range(1, 4):
        r = client.post("/api/append", json={"collector": "c", "payload": f"r{i}",
                                             "seq": i})
        assert r.status_code == 200 and r.json["confirmed"] is True
    client.post("/api/mount", json={"mounted": False})
    for i in range(4, 6):
        client.post("/api/append", json={"collector": "c", "payload": f"r{i}",
                                         "seq": i})
    client.post("/api/mount", json={"mounted": True})
    client.post("/api/append", json={"collector": "c", "payload": "r6", "seq": 6})

    st = client.get("/api/status?collector=c").json
    assert st["plan"]["ok"] is True

    r = client.post("/api/rebuild", json={"collector": "c"})
    assert r.status_code == 200
    assert r.json["records"] == 6

    log = client.get("/api/log?collector=c&disk=volume").json["lines"]
    assert [int(x.split("\t")[0]) for x in log] == [1, 2, 3, 4, 5, 6]

    # simulate a failed append through the API
    r = client.post("/api/append", json={"collector": "c", "payload": "x",
                                         "seq": 7, "fail": True})
    assert r.status_code == 503
    assert int(client.get("/api/log?collector=c&disk=volume").json["lines"][-1]
               .split("\t")[0]) == 6

    # simulate switch failure through the API
    r = client.post("/api/rebuild", json={"collector": "c",
                                           "fail_at": "before_swap"})
    assert r.status_code == 409
    log = client.get("/api/log?collector=c&disk=volume").json["lines"]
    assert [int(x.split("\t")[0]) for x in log] == [1, 2, 3, 4, 5, 6]


def test_api_rebuild_append_failure_without_payload(client):
    client.post("/api/collectors", json={"collector": "c"})
    for i in range(1, 4):
        client.post("/api/append", json={"collector": "c", "payload": f"r{i}", "seq": i})
    client.post("/api/mount", json={"mounted": False})
    client.post("/api/append", json={"collector": "c", "payload": "r4", "seq": 4})
    client.post("/api/mount", json={"mounted": True})
    before = client.get("/api/log?collector=c&disk=volume").json["lines"]
    r = client.post("/api/rebuild", json={"collector": "c", "fail_at": "append"})
    assert r.status_code == 409
    assert r.json["stage"] == "append"
    assert r.json["original_intact"] is True
    after = client.get("/api/log?collector=c&disk=volume").json["lines"]
    assert after == before


def test_api_rebuild_with_mid_append_and_failure(client):
    client.post("/api/collectors", json={"collector": "c"})
    for i in range(1, 4):
        client.post("/api/append", json={"collector": "c", "payload": f"r{i}", "seq": i})
    client.post("/api/mount", json={"mounted": False})
    for i in range(4, 6):
        client.post("/api/append", json={"collector": "c", "payload": f"r{i}", "seq": i})
    client.post("/api/mount", json={"mounted": True})

    r = client.post("/api/rebuild", json={
        "collector": "c", "during_append": "mid", "during_append_seq": 6,
        "stage_delay": 0.3, "fail_at": "before_swap"})
    assert r.status_code == 409
    # the mid-rebuild append was confirmed and is still readable
    log = client.get("/api/log?collector=c&disk=volume").json["lines"]
    assert any(x.split("\t")[2] == "mid" for x in log)

    r = client.post("/api/rebuild", json={"collector": "c"})
    assert r.status_code == 200
    log = client.get("/api/log?collector=c&disk=volume").json["lines"]
    seqs = [int(x.split("\t")[0]) for x in log]
    assert seqs == [1, 2, 3, 4, 5, 6]
    assert log[-1].split("\t")[2] == "mid"
