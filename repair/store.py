"""Filesystem model for the two simulated disks and the repair algorithm.

Two local directories stand in for the hardware:

``SYS_DISK_DIR``
    the small system disk.  When the external log volume is not mounted the
    collector writes ``logs/<collector>.log`` here.
``LOG_VOLUME_DIR``
    the external log volume.  Its ``logs/<collector>.log`` is the normal
    append target.  When the volume is remounted after an outage, a second
    ``<collector>.log`` remains on the system disk.

A record is one line::

    <seq>\\t<ISO-8601 timestamp>\\t<payload>\\n

Sequence numbers are positive integers and payloads are single-line.

Invariants:

* The append target is resolved from the *live* mount state at write time.
* Readers see files written by a different process immediately: appends are
  ``write()`` + ``fsync``, and the switch is ``os.replace``.
* Appends are one ``write()`` of one line followed by ``flush``/``fsync``,
  serialized against a rebuild by a per-collector advisory lock.
* A repair never edits the original logs in place.  It writes a staged
  copy, fsyncs it, re-reads and compares it, then ``os.replace``s it over
  the volume log while holding the exclusive lock.  The plan is recomputed
  under that lock, so every append confirmed before the swap is in the new
  file, and every append after the swap goes to the new file naturally.
* System-disk log bytes are capped by a quota (see the "quota" section):
  a total byte budget plus a guaranteed minimum reserved for one alarm
  collector, counted as the UTF-8 bytes of complete log lines, both already
  on disk and approved-but-not-yet-written.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

TAB = "\t"
VOLUME = "volume"
SYSTEM = "system"


def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default)).expanduser()


SYS_DISK_DIR = _env_path("SYS_DISK_DIR", "/data/system-disk")
LOG_VOLUME_DIR = _env_path("LOG_VOLUME_DIR", "/data/log-volume")
STAGING = LOG_VOLUME_DIR / ".repair"
MOUNT_FLAG = LOG_VOLUME_DIR / ".mounted"


def root_of(disk: str) -> Path:
    return LOG_VOLUME_DIR if disk == VOLUME else SYS_DISK_DIR


def log_path(collector: str, disk: str) -> Path:
    return root_of(disk) / "logs" / f"{collector}.log"


def ensure_layout() -> None:
    for root in (SYS_DISK_DIR, LOG_VOLUME_DIR):
        (root / "logs").mkdir(parents=True, exist_ok=True)
    STAGING.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------- mount state


def volume_mounted() -> bool:
    return MOUNT_FLAG.exists()


def set_mounted(mounted: bool) -> None:
    ensure_layout()
    if mounted:
        MOUNT_FLAG.write_text("mounted\n", encoding="utf-8")
    else:
        try:
            MOUNT_FLAG.unlink()
        except FileNotFoundError:
            pass


def append_target(collector: str) -> Path:
    return log_path(collector, VOLUME if volume_mounted() else SYSTEM)


# ------------------------------------------------------------------ records


@dataclass(frozen=True)
class Record:
    seq: int
    ts: str
    payload: str
    source: str = ""  # disk name; not part of the on-disk content

    def encode(self) -> str:
        return f"{self.seq}{TAB}{self.ts}{TAB}{self.payload}\n"

    @property
    def content(self) -> tuple[int, str, str]:
        return (self.seq, self.ts, self.payload)


class BadLine(ValueError):
    def __init__(self, source: str, lineno: int, reason: str, text: str = "") -> None:
        super().__init__(f"{source}:{lineno}: {reason}")
        self.source = source
        self.lineno = lineno
        self.reason = reason
        self.text = text


def validate_ts(ts: str) -> bool:
    try:
        datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def parse_line(line: str, source: str, lineno: int) -> Record:
    text = line.rstrip("\n")
    if not text.strip():
        raise BadLine(source, lineno, "blank line", text)
    parts = text.split(TAB, 2)
    if len(parts) != 3:
        raise BadLine(source, lineno, "expected <seq>\\t<ts>\\t<payload>", text)
    seq_s, ts, payload = parts
    try:
        seq = int(seq_s)
    except ValueError:
        raise BadLine(source, lineno, f"sequence is not an integer: {seq_s!r}", text) from None
    if seq <= 0:
        raise BadLine(source, lineno, f"sequence must be positive: {seq}", text)
    if not validate_ts(ts):
        raise BadLine(source, lineno, f"invalid timestamp: {ts!r}", text)
    if "\r" in payload or "\n" in payload:
        raise BadLine(source, lineno, "payload contains a line break", text)
    return Record(seq, ts, payload)


def now_ts() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class FileRead:
    path: Path
    source: str = ""
    exists: bool = False
    records: list[Record] = field(default_factory=list)
    bad: list[BadLine] = field(default_factory=list)

    @property
    def last_seq(self) -> int:
        return max((r.seq for r in self.records), default=0)


def read_log(path: Path, source: str = "") -> FileRead:
    res = FileRead(path=path, source=source or path.stem)
    if not path.exists():
        return res
    res.exists = True
    with path.open("r", encoding="utf-8", newline="\n") as fh:
        for lineno, line in enumerate(fh, 1):
            if line.endswith("\n"):
                line = line[:-1]
            if not line:
                continue
            try:
                rec = parse_line(line, path.name, lineno)
            except BadLine as exc:
                res.bad.append(exc)
            else:
                res.records.append(Record(rec.seq, rec.ts, rec.payload, source))
    return res


def read_volume(collector: str) -> FileRead:
    return read_log(log_path(collector, VOLUME), VOLUME)


def read_system(collector: str) -> FileRead:
    return read_log(log_path(collector, SYSTEM), SYSTEM)


def source_reads(collector: str) -> list[FileRead]:
    """Both same-named files, system disk first, original volume log last.

    Volume last matters for conflict resolution: the original log's record
    is the one the repaired log keeps.
    """
    return [read_system(collector), read_volume(collector)]


# --------------------------------------------------------------- validation


def collector_exists(name: str) -> bool:
    return any(p.exists() for p in (log_path(name, VOLUME), log_path(name, SYSTEM)))


def collectors() -> list[str]:
    names: set[str] = set()
    for root in (SYS_DISK_DIR, LOG_VOLUME_DIR):
        logs = root / "logs"
        if not logs.is_dir():
            continue
        for p in logs.iterdir():
            if p.is_file() and p.suffix == ".log" and p.stem and not p.name.startswith("."):
                names.add(p.stem)
    return sorted(names)


def require_collector(name: str) -> str:
    if not name or len(name) > 64 or any(c in name for c in "-./\\ \t\n"):
        raise ValueError(f"invalid collector name: {name!r}")
    if not name.isascii() or not (name.isalnum() or "_" in name):
        raise ValueError(f"invalid collector name: {name!r}")
    return name


def create_collector(name: str) -> None:
    require_collector(name)
    ensure_layout()
    log_path(name, VOLUME).touch(exist_ok=True)


# ------------------------------------------------------------------ appends


class AppendFailure(Exception):
    pass


def next_seq(collector: str) -> int:
    """Next sequence = 1 + highest sequence visible on either disk."""
    best = 0
    for f in source_reads(collector):
        for rec in f.records:
            best = max(best, rec.seq)
    return best + 1


def append(
    collector: str,
    payload: str,
    *,
    seq: Optional[int] = None,
    ts: Optional[str] = None,
    delay: float = 0.0,
    fail: bool = False,
) -> Record:
    """Append one record the way the collector does.

    Approval happens first: while the volume is detached, the line's UTF-8
    bytes are reserved as *pending* against the system-disk quota, so a
    delayed append already counts while other collectors keep writing.  A
    refused approval raises :class:`QuotaExceeded` before anything is
    reserved.  While the volume is mounted the write does not touch the
    system disk and needs no quota; a mount flip between approval and write
    is settled at write time, before any byte is written.

    The target is resolved at write time, so a mount state change takes
    effect for the next write.  Sequence allocation, target resolution and
    the write all happen under the exclusive collector lock, so a record can
    never be allocated against a file that is about to be replaced, and two
    writes cannot claim the same sequence.  ``fail`` simulates a write
    failure *before* any byte is written (e.g. ENOSPC), so previously
    confirmed records remain intact and no partial record appears.

    A refused or failed append never consumes an automatic sequence number
    (sequences are derived from the log content at write time) and its
    pending quota is released as the failure propagates.
    """
    require_collector(collector)
    if not isinstance(payload, str) or not payload or "\n" in payload or "\r" in payload:
        raise ValueError("payload must be a non-empty single line")
    if seq is not None and (isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0):
        raise ValueError("seq must be a positive integer")
    if ts is not None and not validate_ts(ts):
        raise ValueError(f"invalid timestamp: {ts!r}")

    # ---- quota approval -------------------------------------------------
    # While the volume is detached the record will spill onto the system
    # disk, so its bytes are reserved as *pending* up front and a refused
    # approval raises QuotaExceeded before anything is reserved.  While the
    # volume is mounted the record does not threaten the system disk and no
    # quota is needed; if the mount flips before the write, the charge (or
    # the refund) happens at write time, before any byte is written.
    rec_ts = ts or now_ts()
    if volume_mounted():
        token: Optional[str] = None
        nbytes = 0
    else:
        est_seq = seq if seq is not None else _estimate_seq(collector)
        nbytes = len(Record(est_seq, rec_ts, payload).encode().encode("utf-8"))
        token = _quota_reserve(collector, nbytes, est_seq)
    try:
        with collector_lock(collector, exclusive=True):
            if delay:
                time.sleep(min(delay, 10.0))
            if fail:
                raise AppendFailure("injected append failure: no bytes written")
            chosen = seq if seq is not None else next_seq(collector)
            rec = Record(chosen, rec_ts, payload)
            actual = len(rec.encode().encode("utf-8"))
            # Resolve the target inside the lock so it cannot be swapped
            # between "which disk is mounted" and "which file to open".
            path = append_target(collector)
            on_system = path == log_path(collector, SYSTEM)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                if on_system:
                    # Settle the quota and write in one quota-lock hold, so a
                    # concurrent check can never count the same bytes both as
                    # pending and as already on disk.
                    with _quota_lock():
                        if token is None:
                            # The volume went away after approval: charge the
                            # system disk now, before a byte lands there.
                            token = _quota_reserve_locked(collector, actual,
                                                          chosen)
                        else:
                            # The sequence may have gained a digit while the
                            # append waited; top up (or refund) first.  A
                            # refusal here still writes nothing.
                            _quota_adjust_locked(token, collector,
                                                 actual - nbytes)
                        os.write(fd, rec.encode().encode("utf-8"))
                        os.fsync(fd)
                        _quota_forget_locked(token)
                        token = None
                else:
                    # Remounted (or never unmounted): nothing lands on the
                    # system disk, so any reservation is released unused.
                    if token is not None:
                        _quota_forget(token)
                        token = None
                    os.write(fd, rec.encode().encode("utf-8"))
                    os.fsync(fd)
            finally:
                os.close(fd)
    except BaseException:
        if token is not None:
            _quota_forget_quietly(token)
        raise
    if token is not None:
        _quota_forget_quietly(token)
    return rec


# ------------------------------------------------------------------- locking


_LOCKS_DIR = STAGING / "locks"


@contextmanager
def collector_lock(collector: str, *, exclusive: bool):
    _LOCKS_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(_LOCKS_DIR / f"{collector}.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# -------------------------------------------------------------------- quota
#
# The system disk is small: while the log volume is detached, chatty debug
# collectors can fill it and starve the alarm collector.  A quota config —
# total bytes for system-disk logs, one alarm collector, and a guaranteed
# minimum reserved for it — lives in ``SYS_DISK_DIR/quota.json``; appends
# that were approved but not written yet are tracked in
# ``quota-pending.json`` so every worker process sees the same accounting.
# Both files are read/updated under ``.quota.lock`` (flock).
#
# Accounting unit: the UTF-8 bytes of *complete* log lines, both for lines
# already on disk and for approved pending appends.
#
# Rules:
# * the alarm collector may use the whole total (its guarantee is a floor,
#   not a cap);
# * every other collector shares ``total - max(0, guarantee - alarm_used)``,
#   i.e. the total minus the alarm guarantee that is still unused;
# * a refused or failed append frees its pending bytes and never consumes an
#   automatic sequence number;
# * a rebuild returns quota only when the stranded log physically leaves the
#   system disk, because usage is measured from the live files.


class QuotaExceeded(Exception):
    """Append refused: the system-disk log quota has no room for it."""


class QuotaConfigError(ValueError):
    """New quota config does not fit current usage; the old config stays."""


QUOTA_CONFIG = SYS_DISK_DIR / "quota.json"
QUOTA_PENDING = SYS_DISK_DIR / "quota-pending.json"
QUOTA_LOCKFILE = SYS_DISK_DIR / ".quota.lock"
PENDING_TTL = 300.0  # seconds; a crashed worker's reservation expires


@contextmanager
def _quota_lock():
    ensure_layout()
    fd = os.open(QUOTA_LOCKFILE, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, obj) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def get_quota_config() -> Optional[dict]:
    """The active quota config, or ``None`` when no cap is configured."""
    cfg = _read_json(QUOTA_CONFIG)
    if not isinstance(cfg, dict):
        return None
    try:
        total = int(cfg["total_bytes"])
        guarantee = int(cfg["guarantee_bytes"])
        alarm = str(cfg["alarm_collector"])
    except (KeyError, TypeError, ValueError):
        return None
    if total < 0 or guarantee < 0:
        return None
    return {"total_bytes": total, "guarantee_bytes": guarantee,
            "alarm_collector": alarm, "updated": cfg.get("updated")}


def _pending_entries(now: Optional[float] = None) -> list[dict]:
    """Live (unexpired) pending-write reservations."""
    now = time.time() if now is None else now
    data = _read_json(QUOTA_PENDING)
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    live = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        try:
            if float(e.get("expires", 0)) > now:
                live.append(e)
        except (TypeError, ValueError):
            continue
    return live


def _save_pending(entries: list[dict]) -> None:
    _write_json(QUOTA_PENDING, {"entries": entries})


def _complete_line_bytes(path: Path) -> int:
    """Bytes of ``\\n``-terminated lines; a trailing partial line is ignored."""
    total = 0
    tail = b""
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            parts = (tail + chunk).split(b"\n")
            total += sum(len(p) + 1 for p in parts[:-1])
            tail = parts[-1]
    return total


def system_disk_written() -> dict[str, int]:
    """Complete-line UTF-8 bytes per collector log on the system disk."""
    out: dict[str, int] = {}
    logs = SYS_DISK_DIR / "logs"
    if logs.is_dir():
        for p in sorted(logs.iterdir()):
            if p.is_file() and p.suffix == ".log" and not p.name.startswith("."):
                out[p.stem] = _complete_line_bytes(p)
    return out


def _usage_locked(entries: list[dict]) -> dict:
    """Written + pending bytes, per collector and in total.  Lock held."""
    written = system_disk_written()
    pending: dict[str, int] = {}
    for e in entries:
        try:
            name = str(e["collector"])
            pending[name] = pending.get(name, 0) + int(e["bytes"])
        except (KeyError, TypeError, ValueError):
            continue
    per = {}
    for name in sorted(set(written) | set(pending)):
        w, p = written.get(name, 0), pending.get(name, 0)
        per[name] = {"written": w, "pending": p, "total": w + p}
    return {
        "collectors": per,
        "written": sum(written.values()),
        "pending": sum(pending.values()),
        "total": sum(written.values()) + sum(pending.values()),
    }


def _split_usage(cfg: dict, usage: dict) -> tuple[int, int, int]:
    """(alarm_used, others_used, still-unused alarm guarantee)."""
    alarm_used = usage["collectors"].get(cfg["alarm_collector"], {}).get("total", 0)
    others_used = usage["total"] - alarm_used
    unused = max(0, cfg["guarantee_bytes"] - alarm_used)
    return alarm_used, others_used, unused


def _denial_reason(cfg: dict, usage: dict, collector: str,
                   nbytes: int) -> Optional[str]:
    """Why ``collector`` may not write ``nbytes`` more, or None if it may."""
    alarm_used, others_used, unused = _split_usage(cfg, usage)
    total = cfg["total_bytes"]
    if collector == cfg["alarm_collector"]:
        if alarm_used + nbytes <= total:
            return None
        return (f"报警采集器 {collector} 本次需写 {nbytes} 字节，已用 "
                f"{alarm_used} 字节，超出系统盘日志总额度 {total} 字节"
                f"（剩余 {max(0, total - alarm_used)} 字节）")
    pool = total - unused
    if others_used + nbytes <= pool:
        return None
    return (f"普通采集器 {collector} 本次需写 {nbytes} 字节，共用余量不足："
            f"普通采集器已用 {others_used} 字节，可用上限 {pool} 字节"
            f"（总额度 {total} 扣除报警保底未用部分 {unused} 字节），"
            f"剩余 {max(0, pool - others_used)} 字节")


def _estimate_seq(collector: str) -> int:
    """Sequence an auto append is likely to get (for byte counting only)."""
    with _quota_lock():
        waiting = sum(1 for e in _pending_entries()
                      if e.get("collector") == collector)
    return next_seq(collector) + waiting


def _quota_reserve_locked(collector: str, nbytes: int, est_seq: int) -> str:
    """Approve an append (quota lock held): refuse or register pending bytes."""
    cfg = get_quota_config()
    entries = _pending_entries()
    if cfg is not None:
        reason = _denial_reason(cfg, _usage_locked(entries), collector, nbytes)
        if reason is not None:
            raise QuotaExceeded(reason)
    token = uuid.uuid4().hex
    entries.append({"id": token, "collector": collector, "bytes": nbytes,
                    "est_seq": est_seq, "created": now_ts(),
                    "expires": time.time() + PENDING_TTL})
    _save_pending(entries)
    return token


def _quota_reserve(collector: str, nbytes: int, est_seq: int) -> str:
    with _quota_lock():
        return _quota_reserve_locked(collector, nbytes, est_seq)


def _quota_adjust_locked(token: str, collector: str, delta: int) -> None:
    """Grow/shrink a reservation once the real sequence number is known."""
    if delta == 0:
        return
    entries = _pending_entries()
    for e in entries:
        if e.get("id") == token:
            if delta > 0:
                cfg = get_quota_config()
                if cfg is not None:
                    reason = _denial_reason(cfg, _usage_locked(entries),
                                            collector, delta)
                    if reason is not None:
                        raise QuotaExceeded(reason)
            e["bytes"] = int(e["bytes"]) + delta
            e["expires"] = time.time() + PENDING_TTL
            break
    _save_pending(entries)


def _quota_forget_locked(token: str) -> None:
    """Drop a reservation: written bytes now count on disk, failed ones free."""
    _save_pending([e for e in _pending_entries() if e.get("id") != token])


def _quota_forget(token: str) -> None:
    with _quota_lock():
        _quota_forget_locked(token)


def _quota_forget_quietly(token: str) -> None:
    try:
        _quota_forget(token)
    except OSError:
        # The write itself already succeeded (or the original error is
        # propagating); a stale entry expires on its own within PENDING_TTL.
        pass


def quota_snapshot() -> dict:
    """Config + usage + remaining writable bytes for the page."""
    ensure_layout()
    with _quota_lock():
        cfg = get_quota_config()
        usage = _usage_locked(_pending_entries())
    snap: dict = {"configured": cfg is not None, "usage": usage}
    if cfg is not None:
        alarm_used, others_used, unused = _split_usage(cfg, usage)
        total = cfg["total_bytes"]
        snap["config"] = cfg
        snap["remaining"] = {
            "alarm_collector": cfg["alarm_collector"],
            "alarm_used": alarm_used,
            "others_used": others_used,
            "unused_guarantee": unused,
            "alarm_remaining": max(0, total - alarm_used),
            "other_remaining": max(0, total - unused - others_used),
        }
    return snap


def set_quota(total_bytes: int, alarm_collector: str,
              guarantee_bytes: int) -> None:
    """Install a quota config.

    The new config takes effect only if it still holds everything already
    written or approved-pending *and* leaves room for the alarm guarantee
    that has not been used yet.  Otherwise :class:`QuotaConfigError` explains
    why and the old config stays in force.
    """
    if (isinstance(total_bytes, bool) or not isinstance(total_bytes, int)
            or total_bytes < 0):
        raise ValueError("total_bytes 必须是非负整数")
    if (isinstance(guarantee_bytes, bool) or not isinstance(guarantee_bytes, int)
            or guarantee_bytes < 0):
        raise ValueError("guarantee_bytes 必须是非负整数")
    require_collector(alarm_collector)
    if guarantee_bytes > total_bytes:
        raise QuotaConfigError(
            f"报警保底 {guarantee_bytes} 字节不能超过系统盘日志总额度 "
            f"{total_bytes} 字节，沿用旧配置")
    if not collector_exists(alarm_collector):
        raise QuotaConfigError(
            f"报警采集器不存在：{alarm_collector}，沿用旧配置")
    with _quota_lock():
        usage = _usage_locked(_pending_entries())
        alarm_used = usage["collectors"].get(alarm_collector, {}).get("total", 0)
        others_used = usage["total"] - alarm_used
        if usage["total"] > total_bytes:
            raise QuotaConfigError(
                f"新总额度 {total_bytes} 字节容不下系统盘已落盘和待写的 "
                f"{usage['total']} 字节（落盘 {usage['written']} + 待写 "
                f"{usage['pending']}），沿用旧配置")
        unused = max(0, guarantee_bytes - alarm_used)
        if others_used + unused > total_bytes:
            raise QuotaConfigError(
                f"扣除普通采集器已用 {others_used} 字节后只剩 "
                f"{total_bytes - others_used} 字节，装不下报警采集器 "
                f"{alarm_collector} 尚未用到的保底 {unused} 字节，沿用旧配置")
        _write_json(QUOTA_CONFIG, {
            "total_bytes": total_bytes,
            "alarm_collector": alarm_collector,
            "guarantee_bytes": guarantee_bytes,
            "updated": now_ts(),
        })


# ---------------------------------------------------------------- merge plan


@dataclass
class Problem:
    kind: str  # gap | conflict | bad_line
    seq: Optional[int]
    detail: str
    files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "seq": self.seq, "detail": self.detail,
                "files": self.files}


@dataclass
class Plan:
    collector: str
    merged: list[Record]
    duplicates: int
    problems: list[Problem]

    @property
    def blocking(self) -> list[Problem]:
        # Any of these makes a silent switch unsafe: gaps and conflicts
        # change data semantics, and bad lines would be dropped.
        return [p for p in self.problems if p.kind in ("gap", "conflict", "bad_line")]

    @property
    def ok(self) -> bool:
        return not self.blocking

    def to_dict(self) -> dict:
        return {
            "collector": self.collector,
            "records": len(self.merged),
            "first_seq": self.merged[0].seq if self.merged else 0,
            "last_seq": self.merged[-1].seq if self.merged else 0,
            "duplicates_merged": self.duplicates,
            "problems": [p.to_dict() for p in self.problems],
            "problem_seqs": [p.seq for p in self.problems if p.seq is not None],
            "ok": self.ok,
            "next_seq": (self.merged[-1].seq + 1) if self.merged else 1,
        }


def _problem_seqs(plan: Plan) -> list:
    """Problem sequence numbers; ``None`` (unparseable lines) last."""
    seqs = {p.seq for p in plan.blocking}
    return sorted((x for x in seqs if x is not None)) + ([None] if None in seqs else [])


def describe(r: Record) -> str:
    return f"ts={r.ts} payload={r.payload!r}"


def build_plan(collector: str) -> Plan:
    """Merge the two same-named logs by sequence number.

    * same seq, same content       -> one record, counted as a duplicate
    * same seq, different content  -> ``conflict`` at that seq; the original
      (volume) log's record is kept for the output and the problem seq is
      reported, never silently replaced
    * hole inside the observed range -> one ``gap`` problem per missing seq;
      nothing is invented, the original records are kept as they are
    * unparseable line             -> ``bad_line`` problem, line is skipped

    The output is in strictly increasing sequence order so it can be appended
    to.  A problematic plan is still produced for inspection, but the page
    flags it before offering a rebuild.
    """
    by_seq: dict[int, Record] = {}
    origin: dict[int, list[str]] = {}
    problems: list[Problem] = []
    duplicates = 0

    for f in source_reads(collector):
        label = f"{f.source}:{f.path.name}"
        for bad in f.bad:
            problems.append(Problem("bad_line", None, str(bad), [label]))
        for rec in f.records:
            if rec.seq not in origin:
                origin[rec.seq] = [label]
            elif label not in origin[rec.seq]:
                origin[rec.seq].append(label)
            prev = by_seq.get(rec.seq)
            if prev is None:
                by_seq[rec.seq] = rec
            elif prev.content == rec.content:
                duplicates += 1
            else:
                # Volume log is read last, so on conflict prefer the record
                # from the original log, as required: keep using the original.
                if rec.source == VOLUME or prev.source != VOLUME:
                    by_seq[rec.seq] = rec
                if not any(p.kind == "conflict" and p.seq == rec.seq for p in problems):
                    kept = by_seq[rec.seq]
                    other = prev if kept is not prev else rec
                    problems.append(Problem(
                        "conflict",
                        rec.seq,
                        f"sequence {rec.seq} differs between "
                        f"{', '.join(origin[rec.seq])}; keeping the original "
                        f"log's record ({describe(kept)}), discarding "
                        f"{describe(other)}",
                        sorted(set(origin[rec.seq])),
                    ))
    seqs = sorted(by_seq)
    if seqs:
        for missing in range(seqs[0], seqs[-1] + 1):
            if missing not in by_seq:
                problems.append(Problem(
                    "gap", missing,
                    f"sequence {missing} is missing between {seqs[0]} and {seqs[-1]}"))
    merged = [by_seq[s] for s in seqs]
    return Plan(collector, merged, duplicates, problems)


# ------------------------------------------------------------------- rebuild


class RebuildError(Exception):
    def __init__(self, stage: str, detail: str, *, swapped: bool,
                 original_intact: bool) -> None:
        super().__init__(f"{stage}: {detail}")
        self.stage = stage
        self.detail = detail
        self.swapped = swapped
        self.original_intact = original_intact


@dataclass
class RebuildResult:
    collector: str
    plan: Plan
    target: str
    appended_during_rebuild: Optional[dict]
    elapsed_ms: int

    def to_dict(self) -> dict:
        return {
            "collector": self.collector,
            "target": self.target,
            "appended_during_rebuild": self.appended_during_rebuild,
            "elapsed_ms": self.elapsed_ms,
            **self.plan.to_dict(),
        }


def rebuild(
    collector: str,
    *,
    fail_at: Optional[str] = None,
    during_append: Optional[str] = None,
    during_append_seq: Optional[int] = None,
    stage_delay: float = 0.0,
    force: bool = False,
) -> RebuildResult:
    """Merge the stranded system-disk log into the volume log, then switch.

    Phase 1 (no lock): a first pass computes and writes a staged copy.
    ``during_append`` is appended by a helper thread while the staging phase
    is deliberately slowed by ``stage_delay``, emulating a client writing
    through the page mid-rebuild.

    Phase 2 (exclusive lock): the plan is recomputed from disk, so any append
    that completed before the lock is included.  The staged file is
    rewritten, fsynced and verified.  Then ``os.replace`` switches the
    volume log atomically.  Appends blocked on the lock resume afterwards and
    go to the new inode via the same path.

    If the plan has gaps, conflicting duplicates or unparseable lines, the
    rebuild is refused and the original log keeps being used
    (``force=True`` overrides, keeping the original log's records and the
    missing sequences, and reporting every problem sequence).

    ``fail_at``:
      * ``"before_swap"`` - abort after verification, before the rename.
        The original log stays byte-for-byte intact and stays the live file;
        ``stage_dir`` (plan.json + copy of the original) is left as evidence.
      * ``"append"``      - the simulated mid-rebuild append fails before
        writing; the rebuild itself is aborted before the swap.

    The fix only applies while the volume is mounted; otherwise the
    collector would keep writing to the system disk and the split would
    simply reappear.
    """
    started = time.monotonic()
    require_collector(collector)
    ensure_layout()
    if not volume_mounted():
        raise RebuildError(
            "precondition", "log volume is not mounted; mount it before repairing",
            swapped=False, original_intact=True)

    gen = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
    stage_dir = STAGING / collector / gen
    stage_dir.mkdir(parents=True, exist_ok=True)
    stage_log = stage_dir / f"{collector}.log"
    target = log_path(collector, VOLUME)
    appended: Optional[dict] = None
    helper_error: Optional[Exception] = None

    try:
        # ---- phase 1: initial snapshot + staging (no lock held) ----------
        plan = build_plan(collector)
        if plan.blocking and not force:
            raise RebuildError(
                "problems",
                "sequence gaps, conflicts or unparseable lines found; original "
                f"log left in use (problem sequences: {_problem_seqs(plan)})",
                swapped=False, original_intact=True)
        _write_staged(stage_log, plan)

        if during_append is not None:
            # Issue the append from a helper thread, then spend stage_delay
            # "staging" so the write genuinely overlaps the rebuild.  The
            # helper takes the collector lock (free during phase 1) and
            # completes; phase 2 re-plans under the lock and must include it.
            helper = _start_append(collector, during_append, during_append_seq,
                                   fail=(fail_at == "append"))
            if stage_delay:
                time.sleep(min(stage_delay, 5.0))
            appended, helper_error = _finish_append(helper)
            if fail_at == "append" and helper_error is not None:
                raise RebuildError(
                    "append", "simulated append failed during rebuild",
                    swapped=False, original_intact=True)
            if helper_error is not None:
                raise RebuildError(
                    "append", f"append during rebuild failed: {helper_error}",
                    swapped=False, original_intact=True)

        with collector_lock(collector, exclusive=True):
            # ---- phase 2: re-plan under the lock -------------------------
            plan = build_plan(collector)
            if plan.blocking and not force:
                raise RebuildError(
                    "problems",
                    "sequence gaps or conflicts found; original log left in use "
                    f"(problem sequences: {_problem_seqs(plan)})",
                    swapped=False, original_intact=True)
            try:
                _write_staged(stage_log, plan)
            except OSError as exc:
                raise RebuildError("stage", str(exc), swapped=False,
                                   original_intact=True) from exc
            if not _verify(stage_log, plan):
                raise RebuildError("verify", "staged log does not match the plan",
                                   swapped=False, original_intact=True)

            (stage_dir / "plan.json").write_text(
                json.dumps({"collector": collector, "target": str(target),
                            "staged": str(stage_log), "plan": plan.to_dict(),
                            "created": now_ts()}, ensure_ascii=False, indent=2),
                encoding="utf-8")

            if fail_at == "before_swap":
                raise RebuildError("swap", "injected failure before atomic switch",
                                   swapped=False, original_intact=True)

            # Keep a copy of the original next to the evidence before the
            # switch, so even a post-switch fault is recoverable.
            if target.exists():
                _copy(target, stage_dir / "volume.log.orig")
            os.replace(stage_log, target)
            _fsync_dir(target.parent)

            placed = read_volume(collector)
            if [r.content for r in placed.records] != [r.content for r in plan.merged]:
                raise RebuildError("post_swap", "switched log does not match plan",
                                   swapped=True, original_intact=False)

        try:
            _retire(log_path(collector, SYSTEM), stage_dir)
        except OSError as exc:
            raise RebuildError(
                "cleanup",
                "switch succeeded but archiving the stranded system-disk log "
                f"failed: {exc}",
                swapped=True, original_intact=False) from exc

        _preserve_evidence(stage_dir, collector)
        return RebuildResult(collector, plan, str(target), appended,
                             int((time.monotonic() - started) * 1000))
    except RebuildError:
        # Staging evidence (plan.json, the original copy) is intentionally
        # left behind; the original log itself was never modified before the
        # swap, so the collector keeps working from it.
        raise


def _start_append(collector: str, payload: str, seq: Optional[int], *,
                  fail: bool) -> tuple[threading.Thread, dict]:
    """Start a mid-rebuild append on a helper thread."""
    box: dict = {}

    def worker():
        try:
            box["record"] = append(collector, payload, seq=seq, fail=fail)
        except Exception as exc:  # noqa: BLE001 - surfaced to the page
            box["error"] = exc

    t = threading.Thread(target=worker, name="mid-rebuild-append", daemon=True)
    t.start()
    return t, box


def _finish_append(helper: tuple[threading.Thread, dict]
                   ) -> tuple[Optional[dict], Optional[Exception]]:
    t, box = helper
    t.join(timeout=15)
    if t.is_alive():
        return None, RuntimeError("mid-rebuild append did not finish")
    rec = box.get("record")
    return ({"seq": rec.seq, "ts": rec.ts, "payload": rec.payload} if rec else None,
            box.get("error"))


def _write_staged(path: Path, plan: Plan) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for rec in plan.merged:
            fh.write(rec.encode())
        fh.flush()
        os.fsync(fh.fileno())


def _verify(path: Path, plan: Plan) -> bool:
    res = read_log(path)
    if res.bad:
        return False
    return [r.content for r in res.records] == [r.content for r in plan.merged]


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fin, dst.open("wb") as fout:
        shutil.copyfileobj(fin, fout)
        fout.flush()
        os.fsync(fout.fileno())


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _retire(system_log: Path, stage_dir: Path) -> None:
    """Archive the reconciled system-disk log, then remove it from the disk.

    The copy is kept under ``STAGING/archive/<collector>/<gen>/`` as audit
    evidence; it is removed from the system disk only after the switch has
    been verified.  ``os.replace`` may cross filesystems here, hence the
    copy-then-unlink fallback.
    """
    if not system_log.exists():
        return
    dst = stage_dir / "retired" / system_log.name
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(system_log, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copy2(system_log, dst)
        system_log.unlink()


# ----------------------------------------------------------------- helpers


def status(collector: str) -> dict:
    require_collector(collector)
    plan = build_plan(collector)
    vol = read_volume(collector)
    sysf = read_system(collector)
    return {
        "collector": collector,
        "volume_mounted": volume_mounted(),
        "append_target": str(append_target(collector)),
        "volume": _file_dict(vol),
        "system": _file_dict(sysf),
        "next_seq": next_seq(collector),
        "plan": plan.to_dict(),
    }


def _file_dict(f: FileRead) -> dict:
    return {
        "path": str(f.path),
        "exists": f.exists,
        "records": len(f.records),
        "last_seq": f.last_seq,
        "bad_lines": [str(b) for b in f.bad],
    }


def file_lines(collector: str, disk: str) -> list[str]:
    f = read_log(log_path(collector, disk), disk)
    return [r.encode().rstrip("\n") for r in f.records]


def _preserve_evidence(stage_dir: Path, collector: str) -> None:
    """Keep the audit trail of a successful switch, drop the scratch copy.

    ``plan.json``, the pre-switch original and the retired system-disk log
    remain under ``STAGING/archive/<collector>/<gen>/``.  The staged merged
    copy is byte-identical to the now-live file and is deleted.
    """
    archive = STAGING / "archive" / collector / stage_dir.name
    archive.parent.mkdir(parents=True, exist_ok=True)
    stage_copy = archive / f"{collector}.log"
    try:
        os.replace(stage_dir, archive)
    except OSError:
        shutil.copytree(stage_dir, archive, dirs_exist_ok=True)
        shutil.rmtree(stage_dir, ignore_errors=True)
    try:
        stage_copy.unlink()
    except FileNotFoundError:
        pass
