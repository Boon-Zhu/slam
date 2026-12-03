"use strict";
const $ = id => document.getElementById(id);
const down = new Set();
const keys = [...document.querySelectorAll("[data-key]")];
const nil = "00000000-0000-0000-0000-000000000000";
let token = "", status = {}, blocked = true, busy = false, timer, generation = 0;
async function api(action, data = {}) {
  const response = await fetch("/api/" + action, {
    method: "POST", cache: "no-store", headers: {"Content-Type": "application/json", Authorization: "Bearer " + token},
    body: JSON.stringify(data), signal: AbortSignal.timeout(2000)
  });
  if (!response.ok) throw Error("HTTP " + response.status);
  return response.json();
}
function paint() {
  $("connection").textContent = "本入口 " + status.connection + "　持权入口 " + (status.owner || "无");
  $("ready").textContent = status.ready ? "控制链就绪" : "控制链未就绪";
  $("reason").textContent = [status.reason, ...(status.reporting === "A_REPORT_STALE" ? ["设备错误上报已过期"] : []),
    ...(status.receipt_pending ? ["等待当前命令的关联回执"] : []),
    ...(status.alerts || []).map(a => a.code + " " + a.note),
    ...(status.active_holds || []).map(a => a.code)].join("　");
  $("settled").hidden = !status.stop?.written || Boolean(status.stop?.observed_by);
  $("rear").hidden = !status.pending_rear_ack || status.pending_rear_ack === nil;
  $("radar").hidden = !status.radar_fault_id || status.radar_fault_id === nil;
  keys.forEach(k => k.classList.toggle("active", down.has(k.dataset.key) &&
    !(k.dataset.key === "ArrowUp" && status.hide_forward_key) && !blocked));
  const {transfer, ...robotMapping} = status.mapping || {};
  $("mapping-status").textContent = JSON.stringify(status.mapping ? robotMapping : "建图未配置", null, 2);
  $("transfer-status").textContent = JSON.stringify(transfer || "接收器未配置", null, 2);
  const owner = status.owner === status.connection;
  const mapping = status.mapping;
  const active = mapping?.snapshot?.active_round;
  const live = active && !["saved", "abandoned"].includes(active.phase);
  const pending = mapping?.busy || mapping?.pending?.length;
  const preparation = mapping?.save_preparation;
  const task = mapping?.snapshot?.task;
  const options = mapping?.save_failure;
  $("mapping-prepare-save").disabled = !owner || !live || Boolean(pending) || task?.round_id === active?.round_id;
  $("mapping-retry").disabled = !owner || !options?.retry_allowed;
  $("save-failure-options").textContent = options?.retries_remaining == null ? "" :
    "剩余重试：" + options.retries_remaining + " 次　" +
    (options.reason || "") + (options.move_allowed ? "　可重新操作挪动机器人（须满足运动保护）" : "") +
    (options.transfer_allowed ? "　可传输数据到电脑" : "");
  $("mapping-prepare-save").textContent = preparation ? "重新全停并准备保存" : "结束并准备保存";
  $("mapping-commit-save").disabled = !owner || Boolean(pending) ||
    !preparation || preparation.command_id !== status.stop?.command_id ||
    preparation.instance_id !== mapping?.snapshot?.instance_id ||
    !status.stop?.written || status.stop?.observed_by !== status.connection;
  $("mapping-start").disabled = !owner || !mapping?.available || Boolean(live || pending || preparation);
  const select = $("transfer-task");
  const selection = select.value;
  const tasks = [...new Set((mapping?.snapshot?.files || [])
    .filter(f => f.round_id === active?.round_id).map(f => f.task_id))];
  select.replaceChildren(new Option("最近保存尝试", ""));
  for (const id of tasks) select.append(new Option(id, id));
  if (tasks.includes(selection)) select.value = selection;
  $("mapping-transfer").disabled = !owner || !mapping?.transfer_allowed || transfer?.state === "sending";
  $("mapping-fault").disabled = !owner || !live;
  $("mapping-abandon").disabled = !owner || !live || Boolean(pending || preparation);
  $("mapping-faults").replaceChildren();
  for (const fault of mapping?.faults || []) {
    if (fault.acknowledgement) continue;
    const button = document.createElement("button");
    button.textContent = "确认本次故障：" + fault.reason;
    button.disabled = !owner || !status.stop?.written;
    button.onclick = () => { forget(); act("mapping_ack_fault", {fault_id: fault.fault_id}); };
    $("mapping-faults").append(button);
  }
  $("details").textContent = JSON.stringify(status, null, 2);
}
function forget() {
  blocked = true;
  generation++;
  down.clear();
  keys.forEach(k => k.classList.remove("active"));
}
function fail(error) {
  forget();
  token = "";
  status = {};
  $("connection").textContent = "连接中断，恢复后请重新申请控制权";
  $("reason").textContent = String(error);
}
function snapshot() {
  const x = Number(down.has("ArrowUp")) - Number(down.has("ArrowDown"));
  const y = Number(down.has("ArrowLeft")) - Number(down.has("ArrowRight"));
  const turn = Number(down.has("KeyA")) - Number(down.has("KeyD"));
  const translation = [x > 0 ? "forward" : x < 0 ? "backward" : "",
    y > 0 ? "left" : y < 0 ? "right" : ""].filter(Boolean).join("_");
  return {translation: translation && translation + "_low",
          rotation: turn > 0 ? "turn_left_low" : turn < 0 ? "turn_right_low" : ""};
}
async function poll() {
  if (busy) return;
  busy = true;
  try {
    if (!token) token = (await api("connect", {interface: "browser"})).token;
    status = await api("status");
    if (!status.ok) throw Error(status.reason);
    if (status.connection === status.owner && (status.ready || status.can_refresh) && document.hasFocus() && !document.hidden) {
      const revision = generation;
      const c = await api("challenge");
      if (c.ok && revision === generation && document.hasFocus() && !document.hidden) {
        const targets = snapshot();
        if (!blocked || (!down.size)) {
          const result = await api("input", {...targets, challenge: c.challenge, remaining_ms: c.window_ms});
          if (result.ok) {
            status = result;
            if (revision === generation && !down.size) blocked = false;
          } else {
            blocked = true;
            $("reason").textContent = result.reason;
          }
        }
      }
    } else blocked = true;
    paint();
  } catch(error) { fail(error); }
  finally {
    busy = false;
    clearTimeout(timer);
    timer = setTimeout(poll, Math.max(1, status.refresh_ms || 200));
  }
}
async function act(action, data = {}) {
  try {
    const result = await api(action, data);
    if (!result.ok) $("reason").textContent = result.reason;
    if (result.session) { status = result; paint(); }
  } catch(error) { fail(error); }
}
$("mapping-transfer").onclick = () => act("mapping_transfer", {
  kinds: [...document.querySelectorAll("[data-map-kind]:checked")].map(k => k.dataset.mapKind),
  include_capture: $("transfer-capture").checked,
  task_id: $("transfer-task").value || null
});
$("mapping-prepare-save").onclick = () => { forget(); act("mapping_prepare_save"); };
$("mapping-retry").onclick = () => { forget(); act("mapping_prepare_save", {retry_of: status.mapping.snapshot.task.task_id}); };
$("mapping-commit-save").onclick = () => act("mapping_commit_save", {command_id: status.stop.command_id});
$("mapping-start").onclick = () => act("mapping_start", {capture_round: $("capture-round").value});
$("mapping-fault").onclick = () => { forget(); act("mapping_quality_fault", {reason: "操作者报告地图质量故障"}); };
$("mapping-abandon").onclick = () => { if (confirm("结束未保存轮？保留已有地图和数据。")) { forget(); act("mapping_abandon", {reason: "操作者结束未保存轮"}); } };
$("claim").onclick = () => act("claim");
$("stop").onclick = () => { forget(); act("stop"); };
$("settled").onclick = () => act("settled", {command_id: status.stop.command_id});
$("rear").onclick = () => act("ack_rear", {alert_id: status.pending_rear_ack});
$("radar").onclick = async () => {
  const context = {session_id: status.session?.session_id, alert_id: status.radar_fault_id};
  if (!confirm("已现场确认雷达故障，并授权本次降级操作？")) return;
  try {
    const review = await api("radar_review", context);
    if (!review.ok) { $("reason").textContent = review.reason; return; }
    await act("confirm_radar", {...context, review_id: review.review_id, human_authorization_id: crypto.randomUUID()});
  } catch(error) { fail(error); }
};
function loseFocus() {
  forget();
  if (status.owner && status.owner === status.connection) act("blur");
}
window.addEventListener("blur", loseFocus);
document.addEventListener("visibilitychange", () => { if (document.hidden) loseFocus(); });
window.addEventListener("pagehide", loseFocus);
function keyCode(e) {
  return e.code || ({a: "KeyA", A: "KeyA", d: "KeyD", D: "KeyD"}[e.key] || e.key);
}
window.addEventListener("keydown", e => {
  if (["INPUT", "TEXTAREA"].includes(e.target.tagName)) return;
  const code = keyCode(e);
  if (!keys.some(k => k.dataset.key === code)) return;
  e.preventDefault();
  if (!e.repeat && !blocked) { down.add(code); poll(); }
});
window.addEventListener("keyup", e => {
  if (down.delete(keyCode(e))) {
    generation++;
    if (!down.size) act("release");
    poll();
  }
});
poll();
