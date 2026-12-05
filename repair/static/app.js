"use strict";

const $ = (id) => document.getElementById(id);
const collector = () => $("collector").value;

async function api(path, options) {
  const res = await fetch(path, options);
  let body;
  try { body = await res.json(); } catch { body = { ok: false, error: "响应不是 JSON" }; }
  if (!res.ok || !body.ok) {
    const err = new Error(body.error || `HTTP ${res.status}`);
    err.body = body;
    err.status = res.status;
    throw err;
  }
  return body;
}

function setResult(el, message, kind) {
  el.textContent = message;
  el.className = "result " + (kind || "");
}

function esc(s) { return s.replace(/[&<>]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;"}[c])); }

function renderProblems(problems) {
  const ul = $("problems");
  ul.innerHTML = "";
  if (!problems.length) {
    ul.innerHTML = "<li>未发现缺号或同号冲突。</li>";
    return;
  }
  for (const p of problems) {
    const li = document.createElement("li");
    li.className = p.kind;
    const seq = p.seq == null ? "" : `序号 ${p.seq} · `;
    li.textContent = `${seq}${p.kind === "gap" ? "缺号" : p.kind === "conflict" ? "同号内容不同" : "无法解析"} — ${p.detail}`;
    ul.appendChild(li);
  }
}

async function refreshQuota() {
  const q = await api("/api/quota");
  const sel = $("quotaAlarm");
  const names = Array.from($("collector").options).map((o) => o.value);
  const prev = sel.value;
  sel.innerHTML = "";
  for (const n of names) {
    const opt = document.createElement("option");
    opt.value = n;
    opt.textContent = n;
    sel.appendChild(opt);
  }
  if (q.configured) {
    sel.value = q.config.alarm_collector;
    if (document.activeElement !== $("quotaTotal")) $("quotaTotal").value = q.config.total_bytes;
    if (document.activeElement !== $("quotaGuarantee")) $("quotaGuarantee").value = q.config.guarantee_bytes;
    const r = q.remaining;
    const u = q.usage;
    $("quotaMeta").textContent =
      `当前额度：总 ${q.config.total_bytes} 字节 · 报警采集器 ${r.alarm_collector} 保底 ${q.config.guarantee_bytes} 字节` +
      `（未用保底 ${r.unused_guarantee} 字节）`;
    $("quotaUsage").textContent =
      `已落盘 ${u.written} 字节 · 待写 ${u.pending} 字节 · ` +
      `报警采集器还可写 ${r.alarm_remaining} 字节 · 普通采集器还可写 ${r.other_remaining} 字节（共用余量）`;
  } else {
    if (prev && names.includes(prev)) sel.value = prev;
    $("quotaMeta").textContent = "未设置额度：系统盘日志字节数不受限制。";
    $("quotaUsage").textContent =
      `已落盘 ${q.usage.written} 字节 · 待写 ${q.usage.pending} 字节`;
  }
  const parts = Object.entries(q.usage.collectors)
    .map(([n, c]) => `${n}: ${c.total} 字节（落盘 ${c.written} / 待写 ${c.pending}）`);
  if (parts.length) $("quotaUsage").textContent += ` ｜ ${parts.join("，")}`;
}

async function saveQuota(ev) {
  ev.preventDefault();
  const body = {
    total_bytes: Number($("quotaTotal").value),
    alarm_collector: $("quotaAlarm").value,
    guarantee_bytes: Number($("quotaGuarantee").value),
  };
  try {
    await api("/api/quota", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    setResult($("quotaResult"), "额度设置已生效。", "ok");
  } catch (e) {
    setResult($("quotaResult"), `额度设置未生效：${e.message}`, "err");
  }
  await refresh();
}

async function refresh() {
  const name = collector();
  try {
    const st = await api(`/api/status?collector=${encodeURIComponent(name)}`);
    const badge = $("mountBadge");
    badge.textContent = st.volume_mounted ? "日志卷已挂载" : "日志卷已脱挂";
    badge.className = "badge " + (st.volume_mounted ? "mounted" : "unmounted");
    $("toggleMount").textContent = st.volume_mounted ? "卸载日志卷（模拟脱挂）" : "重新挂载日志卷";

    $("volPath").textContent = st.volume.path;
    $("sysPath").textContent = st.system.path;
    $("volMeta").textContent = st.volume.exists
      ? `${st.volume.records} 条 · 最大序号 ${st.volume.last_seq}${st.volume.bad_lines.length ? " · " + st.volume.bad_lines.length + " 行异常" : ""}`
      : "文件不存在";
    $("sysMeta").textContent = st.system.exists
      ? `${st.system.records} 条 · 最大序号 ${st.system.last_seq}${st.system.bad_lines.length ? " · " + st.system.bad_lines.length + " 行异常" : ""}`
      : "文件不存在（或已合并归档）";

    const [vol, sys] = await Promise.all([
      api(`/api/log?collector=${encodeURIComponent(name)}&disk=volume`),
      api(`/api/log?collector=${encodeURIComponent(name)}&disk=system`),
    ]);
    $("volLines").textContent = vol.lines.length ? vol.lines.slice(-200).join("\n") : "（空）";
    $("sysLines").textContent = sys.lines.length ? sys.lines.slice(-200).join("\n") : "（空）";

    const plan = st.plan;
    $("planMeta").textContent =
      `合并后 ${plan.records} 条 · 区间 ${plan.first_seq}–${plan.last_seq} · 合并重复 ${plan.duplicates_merged} 条 · ` +
      (plan.ok ? "可安全切换" : "存在问题，需确认");
    renderProblems(plan.problems);
    const planLines = await api(`/api/log?collector=${encodeURIComponent(name)}&disk=plan`);
    $("planLines").textContent = planLines.lines.length ? planLines.lines.slice(-200).join("\n") : "（空）";

    await refreshQuota();
  } catch (e) {
    setResult($("appendResult"), e.message, "err");
  }
}

async function toggleMount() {
  const currently = $("mountBadge").textContent.includes("日志卷已挂载");
  try {
    await api("/api/mount", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mounted: !currently }),
    });
    await refresh();
  } catch (e) { alert(e.message); }
}

async function appendRecord(ev) {
  ev.preventDefault();
  const body = {
    collector: collector(),
    payload: $("payload").value,
    seq: $("seq").value === "" ? null : parseInt($("seq").value, 10),
    delay: parseFloat($("delay").value || "0"),
    fail: $("appendFail").checked,
  };
  const btn = ev.target.querySelector("button[type=submit]");
  btn.disabled = true;
  try {
    const r = await api("/api/append", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    setResult($("appendResult"), `已确认：序号 ${r.record.seq} → ${r.written_to}`, "ok");
    $("payload").value = "";
    $("seq").value = "";
    await refresh();
  } catch (e) {
    setResult($("appendResult"), `追加失败：${e.message}`, "err");
  } finally { btn.disabled = false; }
}

async function rebuild(ev) {
  const btn = $("rebuildBtn");
  btn.disabled = true;
  const body = {
    collector: collector(),
    fail_at: $("failAt").value || null,
    during_append: $("duringAppend").value || null,
    during_append_seq: $("duringSeq").value === "" ? null : parseInt($("duringSeq").value, 10),
    stage_delay: parseFloat($("stageDelay").value || "0"),
    force: $("force").checked,
  };
  try {
    const r = await api("/api/rebuild", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const mid = r.appended_during_rebuild
      ? `；重建期间已确认追加序号 ${r.appended_during_rebuild.seq}` : "";
    setResult($("rebuildResult"),
      `切换完成：${r.records} 条，区间 ${r.first_seq}–${r.last_seq}，合并重复 ${r.duplicates_merged} 条，用时 ${r.elapsed_ms}ms${mid}`, "ok");
  } catch (e) {
    const b = e.body || {};
    let msg = `修复未完成：${e.message}`;
    if (b.swapped) msg += "（已切换，新文件可继续使用）";
    else if (b.original_intact) msg += "（原日志未被改动，仍可读取）";
    if (b.status) {
      const probs = (b.status.plan.problems || []).map((p) => `${p.kind}@${p.seq}`).join(", ");
      if (probs) msg += `；问题：${probs}`;
    }
    setResult($("rebuildResult"), msg, "err");
  } finally { btn.disabled = false; await refresh(); }
}

$("collector").addEventListener("change", refresh);
$("refresh").addEventListener("click", refresh);
$("toggleMount").addEventListener("click", toggleMount);
$("appendForm").addEventListener("submit", appendRecord);
$("rebuildBtn").addEventListener("click", rebuild);
$("quotaForm").addEventListener("submit", saveQuota);
refresh();
