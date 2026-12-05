"""Seed the simulated disks with the incident scenario.

Run inside the container / on the host with the app's env vars:

    SYS_DISK_DIR=... LOG_VOLUME_DIR=... python -m repair.seed

Scenario (collector ``demo``):

* volume log holds sequences 1-6 (written before the incident),
* the volume then unmounts and the collector keeps writing on the system
  disk: sequences 7-9,
* the volume is remounted and the collector writes sequence 11 to the
  volume log (``10`` was lost, i.e. a hole),
* one record (seq 8) also reached the volume log before the crash, with the
  same content (a duplicate), and one (seq 9) with a different payload
  (a conflict), so the page has something to point out.

The seed only writes the raw files; use the page (or the tests) to repair.
"""

from __future__ import annotations

import sys

from . import store

TS = "2026-12-05T09:00:{:02d}+00:00"


def seed(collector: str = "demo") -> None:
    store.ensure_layout()
    store.require_collector(collector)
    vol = store.log_path(collector, store.VOLUME)
    sysp = store.log_path(collector, store.SYSTEM)
    for p in (vol, sysp):
        if p.exists():
            p.unlink()
    store.set_mounted(True)

    volume_rows = [
        (1, TS.format(1), "sensor-01 boot"),
        (2, TS.format(2), "sensor-01 ok"),
        (3, TS.format(3), "sensor-01 ok"),
        (4, TS.format(4), "sensor-01 warn"),
        (5, TS.format(5), "sensor-01 ok"),
        (6, TS.format(6), "sensor-01 unmount expected"),
    ]
    _write(vol, volume_rows)

    # Volume unmounted: the collector spills to the system disk.
    system_rows = [
        (7, TS.format(7), "sensor-01 volume gone"),
        (8, TS.format(8), "sensor-01 spilled 8"),
        (9, TS.format(9), "sensor-01 spilled 9"),
    ]
    _write(sysp, system_rows)

    # Remount: collector resumes on the volume; 10 never made it.
    _append(vol, (11, TS.format(11), "sensor-01 back on volume"))

    # Two records from the outage also exist on the volume with different
    # history: 8 identical (dedupe), 9 conflicting (report).
    _append(vol, (8, TS.format(8), "sensor-01 spilled 8"))
    _append(vol, (9, TS.format(9), "sensor-01 volume copy 9"))


def _write(path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for seq, ts, payload in rows:
            fh.write(store.Record(seq, ts, payload).encode())


def _append(path, row) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        seq, ts, payload = row
        fh.write(store.Record(seq, ts, payload).encode())


if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else "demo"
    seed(name)
    print(f"seeded collector {name!r}:")
    print("  volume:", store.file_lines(name, store.VOLUME))
    print("  system:", store.file_lines(name, store.SYSTEM))
    print("  plan:", store.build_plan(name).to_dict())
