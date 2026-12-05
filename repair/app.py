"""Flask app: inspect, append, simulate mount/unmount, repair split logs,
and cap system-disk log bytes with an alarm-collector guarantee."""

from __future__ import annotations

from flask import Flask, jsonify, render_template, request

from . import store

app = Flask(__name__)


def _json_error(message: str, code: int = 400, **extra):
    return jsonify({"ok": False, "error": message, **extra}), code


def _name(value: str | None) -> str:
    try:
        return store.require_collector((value or "").strip())
    except ValueError as exc:
        raise ApiError(str(exc), 400) from exc


class ApiError(Exception):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@app.errorhandler(ApiError)
def _handle_api_error(exc: ApiError):
    return _json_error(exc.message, exc.status)


@app.get("/")
def index():
    store.ensure_layout()
    names = store.collectors()
    if not names:
        store.create_collector("demo")
        names = ["demo"]
    return render_template("index.html", collectors=names,
                           default_collector=names[0])


@app.get("/api/collectors")
def api_collectors():
    store.ensure_layout()
    return jsonify({"ok": True, "collectors": store.collectors()})


@app.post("/api/collectors")
def api_create():
    data = request.get_json(silent=True) or {}
    name = _name(data.get("collector"))
    if store.collector_exists(name):
        raise ApiError(f"collector already exists: {name}", 409)
    store.create_collector(name)
    return jsonify({"ok": True, "collector": name})


@app.get("/api/status")
def api_status():
    name = _name(request.args.get("collector"))
    return jsonify({"ok": True, **store.status(name)})


@app.get("/api/log")
def api_log():
    name = _name(request.args.get("collector"))
    disk = request.args.get("disk", "volume")
    if disk not in (store.VOLUME, store.SYSTEM, "plan"):
        raise ApiError("disk must be 'volume', 'system' or 'plan'", 400)
    if disk == "plan":
        plan = store.build_plan(name)
        lines = [r.encode().rstrip("\n") for r in plan.merged]
        path = "(plan)"
    else:
        lines = store.file_lines(name, disk)
        path = str(store.log_path(name, disk))
    return jsonify({
        "ok": True,
        "collector": name,
        "disk": disk,
        "path": path,
        "lines": lines,
    })


@app.post("/api/mount")
def api_mount():
    data = request.get_json(silent=True) or {}
    mounted = data.get("mounted")
    if not isinstance(mounted, bool):
        raise ApiError("mounted must be true or false", 400)
    store.set_mounted(mounted)
    return jsonify({"ok": True, "volume_mounted": store.volume_mounted()})


@app.post("/api/append")
def api_append():
    data = request.get_json(silent=True) or {}
    name = _name(data.get("collector"))
    payload = data.get("payload")
    if not isinstance(payload, str) or not payload.strip():
        raise ApiError("payload must be a non-empty string", 400)
    seq = data.get("seq")
    if seq in ("", None):
        seq = None
    else:
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            raise ApiError("seq must be an integer", 400) from None
    try:
        delay = float(data.get("delay") or 0)
    except (TypeError, ValueError):
        raise ApiError("delay must be a number", 400) from None
    try:
        rec = store.append(name, payload, seq=seq,
                           delay=max(0.0, min(delay, 60.0)),
                           fail=bool(data.get("fail")))
    except store.QuotaExceeded as exc:
        return _json_error(str(exc), 507, quota=store.quota_snapshot())
    except store.AppendFailure as exc:
        raise ApiError(str(exc), 503) from exc
    except ValueError as exc:
        raise ApiError(str(exc), 400) from exc
    return jsonify({
        "ok": True,
        "record": {"seq": rec.seq, "ts": rec.ts, "payload": rec.payload},
        "written_to": str(store.append_target(name)),
        "confirmed": True,
    })


@app.post("/api/rebuild")
def api_rebuild():
    data = request.get_json(silent=True) or {}
    name = _name(data.get("collector"))
    fail_at = data.get("fail_at") or None
    if fail_at not in (None, "before_swap", "append"):
        raise ApiError("fail_at must be 'before_swap', 'append' or null", 400)
    during_append = data.get("during_append") or None
    if during_append is None and fail_at == "append":
        # "fail the mid-rebuild append" needs an append to fail; supply one.
        during_append = "[injected failing append]"
    seq = data.get("during_append_seq")
    if seq in ("", None):
        seq = None
    else:
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            raise ApiError("during_append_seq must be an integer", 400) from None
    try:
        delay = float(data.get("stage_delay") or 0)
    except (TypeError, ValueError):
        raise ApiError("stage_delay must be a number", 400) from None
    try:
        result = store.rebuild(name, fail_at=fail_at, force=bool(data.get("force")),
                               during_append=during_append,
                               during_append_seq=seq,
                               stage_delay=max(0.0, min(delay, 30.0)))
    except store.RebuildError as exc:
        code = 422 if exc.stage == "problems" else 409
        return _json_error(str(exc), code, stage=exc.stage, swapped=exc.swapped,
                           original_intact=exc.original_intact,
                           status=store.status(name))
    except ValueError as exc:
        return _json_error(str(exc), 400)
    return jsonify({"ok": True, **result.to_dict(), "status": store.status(name)})


@app.get("/api/quota")
def api_quota():
    store.ensure_layout()
    return jsonify({"ok": True, **store.quota_snapshot()})


def _byte_field(data: dict, key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool):
        raise ApiError(f"{key} 必须是非负整数", 400)
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise ApiError(f"{key} 必须是非负整数", 400)
    if number < 0:
        raise ApiError(f"{key} 必须是非负整数", 400)
    return number


@app.post("/api/quota")
def api_quota_set():
    data = request.get_json(silent=True) or {}
    total = _byte_field(data, "total_bytes")
    guarantee = _byte_field(data, "guarantee_bytes")
    alarm = (data.get("alarm_collector") or "").strip()
    if not alarm:
        raise ApiError("alarm_collector 必填", 400)
    try:
        store.set_quota(total, alarm, guarantee)
    except store.QuotaConfigError as exc:
        # The new config does not fit; the response explains why and the
        # snapshot proves the old config is still in force.
        return _json_error(str(exc), 409, quota=store.quota_snapshot())
    except ValueError as exc:
        raise ApiError(str(exc), 400) from exc
    return jsonify({"ok": True, **store.quota_snapshot()})


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True})
