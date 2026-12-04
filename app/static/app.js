"use strict";
/* 单面展墙核对页前端：SVG 墙面、框选挂位、试挂核对、实测校正、登记与待挪清单。
 * 时段的权威计算在后端 /api/check；此处保留一份同构几何，仅用于时间轴拖动时的
 * “此刻是否直晒”实时指示。 */

const U = 2; // SVG 用户单位 / cm（视图坐标 = 厘米 * U）
const $ = (id) => document.getElementById(id);

const svg = $("wallSvg");
function makeLayer(id) {
  const g = document.createElementNS("http://www.w3.org/2000/svg", "g");
  g.setAttribute("id", id);
  return g;
}
const layerGrid = makeLayer("layerGrid");
const layerTraj = makeLayer("layerTraj");
const layerSpots = makeLayer("layerSpots");
const layerPositions = makeLayer("layerPositions");
const layerSweep = makeLayer("layerSweep");
const layerSelection = makeLayer("layerSelection");
[layerGrid, layerTraj, layerSpots, layerPositions, layerSweep, layerSelection]
  .forEach((g) => svg.appendChild(g));

let state = null;        // /api/state 的 state
let positions = [];      // /api/positions 的 positions
let trial = null;        // 当前试挂矩形 {x,y,w,h}（cm）
let checkResult = null;   // 最近一次 /api/check 结果
let highlightId = null;
let drag = null;
let scrubT = null;
let playing = false;
let rafId = null;

/* ------------------------------------------------------------------ */
/* 工具                                                                */
/* ------------------------------------------------------------------ */

function esc(value) {
  return String(value == null ? "" : value).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function r2(v) {
  return Math.round(v * 100) / 100;
}

function fmtClock(t) {
  if (t == null || !Number.isFinite(t)) return "--:--:--";
  const total = Math.floor(Math.abs(t) + 0.5);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(h)}:${pad(m)}:${pad(s)}`;
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let body = null;
  try { body = await res.json(); } catch (_) { /* 非 JSON */ }
  if (!res.ok || (body && body.ok === false)) {
    const err = new Error((body && body.error) || `请求失败（HTTP ${res.status}）`);
    err.status = res.status;
    err.body = body;
    throw err;
  }
  return body;
}

function setMsg(el, kind, text) {
  el.className = `msg ${kind || ""}`.trim();
  el.textContent = text || "";
}

/* ------------------------------------------------------------------ */
/* 前端同构几何（仅用于动画时刻的实时指示；时段以后端为准）              */
/* ------------------------------------------------------------------ */

function spotAt(points, t) {
  if (!points.length) return null;
  if (t <= points[0].t) return { x: points[0].x, y: points[0].y };
  const last = points[points.length - 1];
  if (t >= last.t) return { x: last.x, y: last.y };
  for (let i = 0; i < points.length - 1; i++) {
    const p0 = points[i], p1 = points[i + 1];
    if (t >= p0.t && t <= p1.t) {
      const u = p1.t === p0.t ? 0 : (t - p0.t) / (p1.t - p0.t);
      return { x: p0.x + (p1.x - p0.x) * u, y: p0.y + (p1.y - p0.y) * u };
    }
  }
  return null;
}

function overlapPositive(sx, sy, sw, sh, r) {
  const ox = Math.min(sx + sw, r.x + r.w) - Math.max(sx, r.x);
  const oy = Math.min(sy + sh, r.y + r.h) - Math.max(sy, r.y);
  return ox > 1e-9 && oy > 1e-9;
}

/* ------------------------------------------------------------------ */
/* SVG 渲染                                                            */
/* ------------------------------------------------------------------ */

function renderGrid() {
  const W = state.wall_width, H = state.wall_height;
  const Wu = W * U, Hu = H * U;
  let html = `<rect x="0" y="0" width="${Wu}" height="${Hu}" fill="#f7f2e3"/>`;
  for (let x = 10; x < W; x += 10) {
    const major = x % 50 === 0;
    html += `<line x1="${x * U}" y1="0" x2="${x * U}" y2="${Hu}"
      stroke="${major ? "#d6cbaa" : "#ece4cf"}" stroke-width="${major ? 1.1 : 0.6}"/>`;
  }
  for (let y = 10; y < H; y += 10) {
    const major = y % 50 === 0;
    html += `<line x1="0" y1="${y * U}" x2="${Wu}" y2="${y * U}"
      stroke="${major ? "#d6cbaa" : "#ece4cf"}" stroke-width="${major ? 1.1 : 0.6}"/>`;
  }
  for (let x = 0; x <= W; x += 50) {
    html += `<text x="${x * U + (x === 0 ? 4 : 0)}" y="${Hu - 5}" font-size="10.5"
      fill="#8a7d5c" text-anchor="${x === 0 ? "start" : "middle"}">${x}</text>`;
  }
  for (let y = 50; y <= H; y += 50) {
    html += `<text x="5" y="${y * U + 4}" font-size="10.5" fill="#8a7d5c">${y}</text>`;
  }
  html += `<text x="6" y="15" font-size="10.5" fill="#8a7d5c">原点 (0,0)，单位 cm</text>`;
  html += `<text x="${Wu - 6}" y="15" font-size="11" font-weight="700" fill="#7c6f4f"
    text-anchor="end">展墙 ${W} × ${H} cm</text>`;
  html += `<rect x="0" y="0" width="${Wu}" height="${Hu}" fill="none"
    stroke="#7c6f4f" stroke-width="2.5"/>`;
  layerGrid.innerHTML = html;
}

function renderTrajectoryAndSpots() {
  const pts = state.points;
  let traj = "";
  if (pts.length >= 2) {
    const d = pts.map((p, i) => `${i === 0 ? "M" : "L"} ${p.x * U} ${p.y * U}`).join(" ");
    traj += `<path d="${d}" fill="none" stroke="#b45309" stroke-width="1.6"
      stroke-dasharray="6 4" opacity="0.75"/>`;
    for (const p of pts) {
      traj += `<circle cx="${p.x * U}" cy="${p.y * U}" r="2.6" fill="#b45309"/>`;
    }
  }
  layerTraj.innerHTML = traj;

  let spots = "";
  pts.forEach((p, i) => {
    const x = p.x * U, y = p.y * U, w = state.spot_width * U, h = state.spot_height * U;
    const labelAbove = p.y >= 14;
    const ly = labelAbove ? y - 4 : y + 13;
    spots += `<g>
      <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="2"
        fill="rgba(217,119,6,0.13)" stroke="#d97706" stroke-width="1.6"/>
      <text x="${x + 4}" y="${ly}" font-size="10.5" font-weight="700" fill="#92400e"
        stroke="#f7f2e3" stroke-width="3" paint-order="stroke">P${i + 1} ${esc(p.t_label)}</text>
    </g>`;
  });
  layerSpots.innerHTML = spots;
}

function shortName(name) {
  const s = String(name || "");
  return s.length > 13 ? s.slice(0, 13) + "…" : s;
}

function renderPositionsLayer() {
  let html = "";
  for (const p of positions) {
    const x = p.x * U, y = p.y * U, w = p.w * U, h = p.h * U;
    const move = p.sunlit;
    const stroke = move ? "#dc2626" : "#16a34a";
    const fill = move ? "rgba(220,38,38,0.13)" : "rgba(22,163,74,0.10)";
    const hl = highlightId === p.id;
    html += `<g data-pos-id="${p.id}">
      ${hl ? `<rect class="highlight-halo" x="${x - 4}" y="${y - 4}" width="${w + 8}" height="${h + 8}"
        rx="5" fill="none" stroke="#2563eb" stroke-width="3"/>` : ""}
      <rect class="pos-rect ${move ? "pos-move-rect" : ""}" x="${x}" y="${y}"
        width="${w}" height="${h}" rx="2.5" fill="${fill}" stroke="${stroke}"
        stroke-width="${hl ? 4 : 2}"/>
      <text x="${x + 4}" y="${Math.max(13, y + 14)}" font-size="11.5" font-weight="800"
        fill="${stroke}" stroke="#fffdf7" stroke-width="3" paint-order="stroke">${esc(shortName(p.name))}</text>
    </g>`;
  }
  layerPositions.innerHTML = html;
}

function renderSelection() {
  let html = "";
  if (trial) {
    const x = trial.x * U, y = trial.y * U, w = trial.w * U, h = trial.h * U;
    html += `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="2"
      fill="rgba(37,99,235,0.10)" stroke="#2563eb" stroke-width="2.6"
      stroke-dasharray="7 4"/>
    <text x="${x + 4}" y="${Math.max(13, y - 5)}" font-size="11.5" font-weight="800"
      fill="#1d4ed8" stroke="#ffffff" stroke-width="3" paint-order="stroke">
      试挂 ${trial.w}×${trial.h}cm</text>`;
  }
  if (drag) {
    const x = Math.min(drag.start.x, drag.cur.x) * U;
    const y = Math.min(drag.start.y, drag.cur.y) * U;
    const w = Math.abs(drag.start.x - drag.cur.x) * U;
    const h = Math.abs(drag.start.y - drag.cur.y) * U;
    html += `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="2"
      fill="rgba(37,99,235,0.16)" stroke="#1d4ed8" stroke-width="2" stroke-dasharray="4 3"/>`;
  }
  layerSelection.innerHTML = html;
}

function renderSweep() {
  if (!state) return;
  const t = scrubT == null ? state.range.start : scrubT;
  const sp = spotAt(state.points, t);
  if (!sp) { layerSweep.innerHTML = ""; return; }
  const x = sp.x * U, y = sp.y * U;
  const w = state.spot_width * U, h = state.spot_height * U;
  layerSweep.innerHTML = `
    <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="2"
      fill="rgba(234,88,12,0.16)" stroke="#ea580c" stroke-width="2.6"/>
    <text x="${x + 4}" y="${Math.max(13, y - 5)}" font-size="11" font-weight="800"
      fill="#9a3412" stroke="#fff7ed" stroke-width="3" paint-order="stroke">
      当前光斑 ${fmtClock(t)}</text>`;
  updateLiveBadge(t);
}

function updateLiveBadge(t) {
  const badge = $("liveBadge");
  if (!trial) { badge.hidden = true; return; }
  const sun = overlapPositive(
    spotAt(state.points, t).x, spotAt(state.points, t).y,
    state.spot_width, state.spot_height, trial
  );
  badge.hidden = false;
  badge.className = `live-badge ${sun ? "sun" : "clear"}`;
  badge.textContent = `此刻 ${fmtClock(t)}：${sun ? "直晒" : "不晒（擦边不计）"}`;
}

function renderWall() {
  const W = state.wall_width, H = state.wall_height;
  svg.setAttribute("viewBox", `0 0 ${W * U} ${H * U}`);
  renderGrid();
  renderTrajectoryAndSpots();
  renderPositionsLayer();
  renderSelection();
  const slider = $("timeScrub");
  slider.min = String(state.range.start);
  slider.max = String(state.range.end);
  slider.step = "1";
  if (scrubT == null || scrubT < state.range.start || scrubT > state.range.end) {
    scrubT = state.range.start;
  }
  slider.value = String(Math.round(scrubT));
  $("scrubLabel").textContent = fmtClock(scrubT);
  renderSweep();
}

/* ------------------------------------------------------------------ */
/* 指针框选                                                            */
/* ------------------------------------------------------------------ */

function evtToCm(event) {
  const ctm = svg.getScreenCTM();
  const pt = svg.createSVGPoint();
  pt.x = event.clientX;
  pt.y = event.clientY;
  const p = pt.matrixTransform(ctm.inverse());
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
  return {
    x: r2(clamp(p.x / U, 0, state.wall_width)),
    y: r2(clamp(p.y / U, 0, state.wall_height)),
  };
}

svg.addEventListener("pointerdown", (e) => {
  if (!state) return;
  e.preventDefault();
  drag = { start: evtToCm(e), cur: evtToCm(e), pointerId: e.pointerId };
  try { svg.setPointerCapture(e.pointerId); } catch (_) {}
  renderSelection();
});

svg.addEventListener("pointermove", (e) => {
  if (!drag) return;
  drag.cur = evtToCm(e);
  renderSelection();
});

function endDrag(e) {
  if (!drag) return;
  const a = drag.start, b = drag.cur;
  drag = null;
  try { svg.releasePointerCapture(e.pointerId); } catch (_) {}
  const x = r2(Math.min(a.x, b.x));
  const y = r2(Math.min(a.y, b.y));
  const w = r2(Math.abs(a.x - b.x));
  const h = r2(Math.abs(a.y - b.y));
  renderSelection();
  if (w >= 3 && h >= 3) {
    trial = { x, y, w, h };
    syncTrialInputs();
    runCheck();
  }
}
svg.addEventListener("pointerup", endDrag);
svg.addEventListener("pointercancel", () => { drag = null; renderSelection(); });

/* ------------------------------------------------------------------ */
/* 播放 / 时间轴                                                       */
/* ------------------------------------------------------------------ */

function stopPlay() {
  playing = false;
  if (rafId) cancelAnimationFrame(rafId);
  rafId = null;
  $("btnPlay").textContent = "▶ 播放光斑轨迹";
}

function startPlay() {
  if (!state) return;
  if (playing) { stopPlay(); return; }
  playing = true;
  $("btnPlay").textContent = "⏸ 暂停";
  const span = state.range.end - state.range.start;
  if (scrubT == null || scrubT >= state.range.end - 0.5) scrubT = state.range.start;
  let last = performance.now();
  let simT = scrubT;
  const frame = (now) => {
    if (!playing) return;
    const dtMs = now - last;
    last = now;
    simT += (dtMs / 1000) * (span / 12); // 全程压缩到约 12 秒
    if (simT >= state.range.end) {
      setScrub(state.range.end);
      stopPlay();
      return;
    }
    setScrub(simT);
    rafId = requestAnimationFrame(frame);
  };
  rafId = requestAnimationFrame(frame);
}

function setScrub(t) {
  scrubT = t;
  const slider = $("timeScrub");
  slider.value = String(Math.round(t));
  $("scrubLabel").textContent = fmtClock(t);
  renderSweep();
}

$("btnPlay").addEventListener("click", startPlay);
$("timeScrub").addEventListener("input", (e) => {
  stopPlay();
  setScrub(Number(e.target.value));
});

/* ------------------------------------------------------------------ */
/* 实测表单                                                            */
/* ------------------------------------------------------------------ */

function addPointRow(tLabel, x, y) {
  const tr = document.createElement("tr");
  tr.innerHTML = `
    <td><input type="time" step="1" class="pt-time" value="${esc(tLabel || "")}" aria-label="测点时刻" /></td>
    <td><input type="number" step="0.1" class="pt-x" value="${x == null || x === "" ? "" : esc(x)}" aria-label="X 坐标" /></td>
    <td><input type="number" step="0.1" class="pt-y" value="${y == null || y === "" ? "" : esc(y)}" aria-label="Y 坐标" /></td>
    <td><button type="button" class="row-del" title="删除该测点" aria-label="删除测点">✕</button></td>`;
  tr.querySelector(".row-del").addEventListener("click", () => {
    tr.remove();
  });
  $("pointsBody").appendChild(tr);
}

function fillMeasureForm(s) {
  $("wallWidth").value = s.wall_width;
  $("wallHeight").value = s.wall_height;
  $("spotWidth").value = s.spot_width;
  $("spotHeight").value = s.spot_height;
  $("measureNote").value = s.note || "";
  const body = $("pointsBody");
  body.innerHTML = "";
  s.points.forEach((p) => addPointRow(p.t_label, p.x, p.y));
}

$("addPointBtn").addEventListener("click", () => {
  let nextLabel = "";
  const rows = $("pointsBody").querySelectorAll("tr");
  const last = rows[rows.length - 1];
  if (last) {
    const tv = last.querySelector(".pt-time").value;
    const m = /^(\d{2}):(\d{2}):(\d{2})$/.exec(tv);
    if (m) {
      const sec = Number(m[1]) * 3600 + Number(m[2]) * 60 + Number(m[3]) + 600;
      nextLabel = fmtClock(sec);
    }
  }
  addPointRow(nextLabel, "", "");
});

$("measureForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("submitCorrectBtn");
  const msgEl = $("correctMsg");
  const rows = Array.from($("pointsBody").querySelectorAll("tr"));
  const points = rows.map((tr) => ({
    t: tr.querySelector(".pt-time").value,
    x: Number(tr.querySelector(".pt-x").value),
    y: Number(tr.querySelector(".pt-y").value),
  }));
  const payload = {
    wall_width: Number($("wallWidth").value),
    wall_height: Number($("wallHeight").value),
    spot_width: Number($("spotWidth").value),
    spot_height: Number($("spotHeight").value),
    note: $("measureNote").value,
    points,
  };

  // 前端粗校验，后端仍为权威校验。
  const clientErrors = [];
  if (![payload.wall_width, payload.wall_height, payload.spot_width, payload.spot_height].every((v) => Number.isFinite(v) && v > 0)) {
    clientErrors.push("墙宽高与光斑宽高都必须是大于 0 的数字");
  }
  if (points.length < 2) clientErrors.push("至少需要 2 个测点");
  points.forEach((p, i) => {
    if (!p.t) clientErrors.push(`第 ${i + 1} 个测点缺少时刻`);
    if (!Number.isFinite(p.x) || !Number.isFinite(p.y)) clientErrors.push(`第 ${i + 1} 个测点坐标未填写或不是数字`);
  });
  if (clientErrors.length) {
    setMsg(msgEl, "err", "校正未提交：\n· " + clientErrors.join("\n· "));
    return;
  }

  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = "校正提交中…（其他窗口仍可查询）";
  setMsg(msgEl, "info", "正在原子提交校正…");
  try {
    const r = await api("/api/correct", { method: "POST", body: JSON.stringify(payload) });
    stopPlay();
    scrubT = null;
    setMsg(msgEl, "ok", r.message);
    await loadState();
  } catch (err) {
    const details = err.body && Array.isArray(err.body.errors) ? err.body.errors : [];
    const suffix = state ? ` 页面墙面与清单仍沿用现行实测 v${state.version}。` : "";
    setMsg(
      msgEl,
      "err",
      `校正失败，原实测保留：${err.message}${details.length ? "\n· " + details.join("\n· ") : ""}${suffix}`
    );
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
});

/* ------------------------------------------------------------------ */
/* 试挂核对                                                            */
/* ------------------------------------------------------------------ */

function syncTrialInputs() {
  if (!trial) return;
  $("trialX").value = trial.x;
  $("trialY").value = trial.y;
  $("trialW").value = trial.w;
  $("trialH").value = trial.h;
}

function readTrialInputs() {
  const x = Number($("trialX").value);
  const y = Number($("trialY").value);
  const w = Number($("trialW").value);
  const h = Number($("trialH").value);
  if (![x, y, w, h].every(Number.isFinite) || w <= 0 || h <= 0) {
    return null;
  }
  return { x: r2(x), y: r2(y), w: r2(w), h: r2(h) };
}

function periodsHtml(periods, mini) {
  if (!periods || !periods.length) {
    return '<div class="result-foot">无直晒时段（擦边不计）</div>';
  }
  const cls = mini ? "mini-periods" : "period-list";
  return `<ul class="${cls}">${periods
    .map(
      (p) => `<li><span class="p-range">${esc(p.start_label)} – ${esc(p.end_label)}</span>
        <span class="p-dur">${esc(p.duration_label)}</span></li>`
    )
    .join("")}</ul>`;
}

function renderCheckResult(res) {
  checkResult = res;
  const box = $("trialResult");
  if (!res.sunlit) {
    box.innerHTML = `
      <div class="result-safe">
        <div class="result-title">✅ 核对通过：首末测点之间全程无直晒</div>
        <div>核对范围：${esc(res.range.start_label)} – ${esc(res.range.end_label)}（现行实测 v${esc(res.active_version)}）</div>
        <div class="result-foot">两个矩形仅边线/角点接触的“擦边”情形已排除，可登记该挂位。</div>
      </div>`;
    $("registerBtn").disabled = false;
  } else {
    box.innerHTML = `
      <div class="result-sun">
        <div class="result-title">⛅ 存在 ${res.periods.length} 段直晒，合计 ${esc(res.total_sun_label)}</div>
        ${periodsHtml(res.periods)}
        <div class="result-foot">核对范围 ${esc(res.range.start_label)}–${esc(res.range.end_label)}；
          按入账时现行实测，该位置<b>不能登记</b>，可调整框选后重新核对。</div>
      </div>`;
    $("registerBtn").disabled = true;
  }
}

async function runCheck() {
  const rect = readTrialInputs();
  if (!rect) {
    $("trialResult").innerHTML =
      '<p class="placeholder">请填写完整且宽高为正的挂位坐标，或在墙面图上拖框。</p>';
    $("registerBtn").disabled = true;
    return;
  }
  trial = rect;
  renderSelection();
  try {
    const res = await api("/api/check", { method: "POST", body: JSON.stringify(rect) });
    renderCheckResult(res);
  } catch (err) {
    checkResult = null;
    $("registerBtn").disabled = true;
    $("trialResult").innerHTML =
      `<div class="result-sun"><div class="result-title">核对失败</div>${esc(err.message)}</div>`;
  }
}

$("checkBtn").addEventListener("click", runCheck);
["trialX", "trialY", "trialW", "trialH"].forEach((id) => {
  $(id).addEventListener("keydown", (e) => { if (e.key === "Enter") runCheck(); });
});

$("registerBtn").addEventListener("click", async () => {
  if (!trial || !checkResult || checkResult.sunlit) return;
  const btn = $("registerBtn");
  const msgEl = $("registerMsg");
  const name = $("regName").value.trim() || `挂位（${trial.x},${trial.y}）`;
  btn.disabled = true;
  setMsg(msgEl, "info", "正在登记…");
  try {
    const r = await api("/api/positions", {
      method: "POST",
      body: JSON.stringify({ name, ...trial }),
    });
    setMsg(msgEl, "ok", r.message);
    $("regName").value = "";
    highlightId = r.position ? r.position.id : highlightId;
    await loadPositions();
    renderPositionsLayer();
  } catch (err) {
    if (err.status === 422 && err.body && err.body.code === "SUNLIT_REJECTED") {
      renderCheckResult(err.body);
      setMsg(msgEl, "err", err.body.error);
    } else {
      setMsg(msgEl, "err", `登记失败：${err.message}`);
    }
  } finally {
    btn.disabled = !(checkResult && !checkResult.sunlit);
  }
});

/* ------------------------------------------------------------------ */
/* 列表：待挪清单 + 全部登记                                            */
/* ------------------------------------------------------------------ */

function positionCardHtml(p, inMove) {
  const cardCls = `pos-card ${p.sunlit ? "move" : "safe"} ${highlightId === p.id ? "highlight" : ""}`;
  return `
  <div class="${cardCls}" data-card-id="${p.id}">
    <div class="pos-head">
      <span class="pos-name">${esc(p.name)}</span>
      <span class="tag ${p.sunlit ? "tag-move" : "tag-safe"}">${p.sunlit ? "待挪 · 有直晒" : "全程不晒"}</span>
    </div>
    <div class="pos-meta">
      #${p.id} · 左上角 (${p.x}, ${p.y}) · ${p.w}×${p.h}cm<br/>
      登记 ${esc(p.created_at || "-")} · 入账实测 v${p.meas_version} · 现行 v${p.active_version}
    </div>
    ${p.sunlit ? periodsHtml(p.periods, !inMove) : ""}
    <div class="pos-actions">
      <button type="button" class="btn-link" data-action="locate" data-id="${p.id}">📍 在图上定位</button>
      <button type="button" class="btn-link" data-action="trial" data-id="${p.id}">🧪 以此位试挂核对</button>
    </div>
  </div>`;
}

function renderLists() {
  const move = positions.filter((p) => p.sunlit);
  const activeVersion = positions.length ? positions[0].active_version : (state ? state.version : "?");
  $("tomoveVersion").textContent = `（按现行实测 v${activeVersion}）`;
  const count = $("tomoveCount");
  count.textContent = String(move.length);
  count.className = `count-badge ${move.length ? "danger" : "ok"}`;

  const moveBox = $("tomoveList");
  if (!move.length) {
    moveBox.innerHTML =
      '<div class="empty-ok">🎉 现行实测下，所有已登记挂位均全程不晒，暂无待挪位置。</div>';
  } else {
    moveBox.innerHTML = move.map((p) => positionCardHtml(p, true)).join("");
  }

  $("regCount").textContent = `共 ${positions.length} 条（原登记保留）`;
  $("positionList").innerHTML = positions.length
    ? positions.slice().reverse().map((p) => positionCardHtml(p, false)).join("")
    : '<p class="placeholder">还没有登记挂位：先在图上框选一个全程不晒的位置。</p>';
}

function handleListClick(e) {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const id = Number(btn.dataset.id);
  const p = positions.find((q) => q.id === id);
  if (!p) return;
  if (btn.dataset.action === "locate") {
    highlightId = id;
    renderPositionsLayer();
    renderLists();
    svg.scrollIntoView({ behavior: "smooth", block: "center" });
  } else if (btn.dataset.action === "trial") {
    trial = { x: p.x, y: p.y, w: p.w, h: p.h };
    syncTrialInputs();
    runCheck();
    $("trialCard").scrollIntoView({ behavior: "smooth", block: "center" });
  }
}
$("tomoveList").addEventListener("click", handleListClick);
$("positionList").addEventListener("click", handleListClick);

/* ------------------------------------------------------------------ */
/* 值班排帘 + 实际开合记录                                              */
/* ------------------------------------------------------------------ */

let protectSelected = new Set();   // 排帘勾选的挂位 id
let protectTouched = false;        // 用户手动改动后不再自动跟随待挪集合
let curtainEvents = [];            // 实际开合记录
let savedSchedule = null;          // 最新排帘表（含待重排状态）

function schedParams() {
  const now = $("schedNow").value;
  const maxCloses = parseInt($("schedMaxCloses").value, 10);
  const minOpenMin = Number($("schedMinOpen").value);
  return {
    position_ids: Array.from(protectSelected).sort((a, b) => a - b),
    now,
    max_closes: Number.isInteger(maxCloses) ? maxCloses : -1,
    min_open_seconds: Number.isFinite(minOpenMin) ? minOpenMin * 60 : -1,
  };
}

function renderProtectList() {
  const box = $("protectList");
  if (!positions.length) {
    box.innerHTML = '<p class="placeholder">还没有已登记挂位。</p>';
    return;
  }
  box.innerHTML = positions.map((p) => {
    const checked = protectSelected.has(p.id) ? "checked" : "";
    const tag = p.sunlit
      ? `<span class="tag tag-move">有直晒 ${esc(p.total_sun_label)}</span>`
      : '<span class="tag tag-safe">全程不晒</span>';
    return `<label class="protect-item" data-id="${p.id}">
      <input type="checkbox" ${checked} data-id="${p.id}" />
      <span class="protect-name">${esc(p.name)}</span>${tag}
    </label>`;
  }).join("");
}

$("protectList").addEventListener("change", (e) => {
  const cb = e.target.closest('input[type="checkbox"]');
  if (!cb) return;
  protectTouched = true;
  const id = Number(cb.dataset.id);
  if (cb.checked) protectSelected.add(id);
  else protectSelected.delete(id);
});

function actionRowHtml(a) {
  const cls = a.action === "close" ? "act-close" : "act-open";
  const label = a.action === "close" ? "合帘" : "开帘";
  return `<li class="${cls}"><span class="act-time">${esc(a.t_label)}</span>
    <span class="act-label">${label}</span>
    <span class="act-note">${esc(a.note || "")}</span></li>`;
}

function renderScheduleResult(result, stale) {
  const box = $("scheduleResult");
  if (!result) { box.innerHTML = ""; return; }
  const staleBanner = stale
    ? `<div class="stale-banner">⚠ 待重排：${esc(stale.join("；"))}，本表仅作历史参考。</div>`
    : "";
  if (!result.feasible) {
    box.innerHTML = `${staleBanner}
      <div class="result-sun">
        <div class="result-title">⛔ 排不出（冲突）</div>
        <ul class="conflict-list">${(result.conflicts || []).map((c) => `<li>${esc(c)}</li>`).join("")}</ul>
        <div class="result-foot">可调整合帘次数上限 / 开帘间隔，或先处理当前帘态后重新生成。</div>
      </div>`;
    return;
  }
  const ivs = result.closed_intervals || [];
  const ivHtml = ivs.length
    ? `<ul class="mini-periods">${ivs.map((iv) =>
        `<li><span class="p-range">合帘 ${esc(iv.start_label)} – ${esc(iv.end_label)}</span>
         <span class="p-dur">${esc(iv.duration_label)}${iv.covers && iv.covers.length
           ? " · 护 " + esc(iv.covers.join("、")) : ""}</span></li>`).join("")}</ul>`
    : '<div class="result-foot">余下班次无直晒，无需合帘。</div>';
  box.innerHTML = `${staleBanner}
    <div class="result-safe">
      <div class="result-title">✅ 排帘完成（按现行实测 v${esc(result.meas_version ?? "")}）</div>
      <div>剩余合帘总时长 <b>${esc(result.total_closed_label)}</b> ·
        合帘次数：已用 ${result.used_closes} + 计划 ${result.closes_planned} ≤ 上限 ${result.max_closes}
        （排后剩余 ${result.closes_remaining_after} 次）</div>
      ${ivHtml}
      <div class="result-foot">动作时序：</div>
      <ul class="timeline">${(result.actions || []).map(actionRowHtml).join("")}</ul>
    </div>`;
}

async function makeSchedule() {
  const msgEl = $("scheduleMsg");
  const payload = schedParams();
  if (!payload.position_ids.length) {
    setMsg(msgEl, "err", "请先勾选至少一个要保护的已登记挂位。");
    return;
  }
  if (!payload.now) {
    setMsg(msgEl, "err", "请填写当前时刻。");
    return;
  }
  if (payload.max_closes < 0) {
    setMsg(msgEl, "err", "本班最多合帘次数必须是 ≥ 0 的整数。");
    return;
  }
  if (payload.min_open_seconds < 0) {
    setMsg(msgEl, "err", "开帘间隔必须 ≥ 0。");
    return;
  }
  const btn = $("makeScheduleBtn");
  btn.disabled = true;
  setMsg(msgEl, "info", "正在按现行实测排帘…");
  try {
    const r = await api("/api/schedule", { method: "POST", body: JSON.stringify(payload) });
    setMsg(msgEl, "ok", r.result.message);
    await refreshSavedSchedule();
  } catch (err) {
    if (err.status === 409 && err.body && err.body.result) {
      setMsg(msgEl, "err", err.body.result.message || "排不出（冲突）");
      await refreshSavedSchedule();
    } else {
      const details = err.body && Array.isArray(err.body.errors) ? "\n· " + err.body.errors.join("\n· ") : "";
      setMsg(msgEl, "err", `排帘失败：${err.message}${details}`);
    }
  } finally {
    btn.disabled = false;
  }
}

$("makeScheduleBtn").addEventListener("click", makeSchedule);

async function refreshSavedSchedule() {
  const box = $("savedSchedule");
  try {
    const r = await api("/api/schedule");
    savedSchedule = r.schedule;
    if (!r.schedule) {
      box.innerHTML = '<div class="saved-head muted">最新排帘表：还没有生成过。</div>';
      renderScheduleResult(null);
      const sb0 = $("scheduleStateBadge");
      sb0.textContent = "–";
      sb0.className = "count-badge";
      return;
    }
    const s = r.schedule;
    const headCls = s.stale ? "saved-head stale" : "saved-head fresh";
    const badge = s.stale ? "⚠ 待重排" : "✓ 依据未变";
    box.innerHTML = `
      <div class="${headCls}">
        最新排帘表 #${s.id}（${esc(s.created_at)} · 依据实测 v${s.meas_version} ·
        ${esc(s.now_label)} 起 · 保护 ${esc(s.position_names.join("、"))}）
        <span class="stale-tag">${badge}${s.stale ? "：" + esc(s.stale_reasons.join("；")) : ""}</span>
      </div>`;
    renderScheduleResult(s.result, s.stale ? s.stale_reasons : null);
    const sb = $("scheduleStateBadge");
    sb.textContent = s.stale ? "待重排" : (s.feasible ? "有效" : "冲突");
    sb.className = `count-badge ${s.stale ? "warn" : (s.feasible ? "ok" : "danger")}`;
  } catch (err) {
    box.innerHTML = `<div class="saved-head muted">排帘表状态读取失败：${esc(err.message)}</div>`;
  }
}

function renderEvents() {
  const box = $("eventList");
  if (!curtainEvents.length) {
    box.innerHTML = '<p class="placeholder">尚无记录。班首帘已开，可立即合帘；第一条须记「合帘」。</p>';
  } else {
    box.innerHTML = `<ul class="timeline">${curtainEvents.map((e) =>
      `<li class="${e.action === "close" ? "act-close" : "act-open"}">
        <span class="act-time">${esc(e.t_label)}</span>
        <span class="act-label">${esc(e.action_label)}</span>
        <span class="act-note">#${e.id}</span></li>`).join("")}</ul>`;
  }
}

async function refreshEvents() {
  try {
    const now = $("schedNow").value;
    const r = await api("/api/curtain/events" + (now ? `?now=${encodeURIComponent(now)}` : ""));
    curtainEvents = r.events;
    renderEvents();
    const st = $("curtainState");
    if (r.derived) {
      const d = r.derived;
      st.innerHTML = `按当前时刻 <b>${esc(d.now_label)}</b> 推导：帘为<b>${esc(d.state_label)}</b> ·
        最近开帘 ${esc(d.last_open_label)} · 已用合帘 <b>${d.used_closes}</b> 次`;
    } else {
      st.textContent = `共 ${curtainEvents.length} 条记录，已用合帘 ${r.used_closes_total} 次。`;
    }
  } catch (err) {
    $("curtainState").textContent = `开合记录读取失败：${err.message}`;
  }
}

async function recordEvent(action) {
  const msgEl = $("eventMsg");
  const t = $("eventTime").value;
  if (!t) {
    setMsg(msgEl, "err", "请先填写实际开合的时刻。");
    return;
  }
  try {
    const r = await api("/api/curtain/events", {
      method: "POST",
      body: JSON.stringify({ t, action }),
    });
    setMsg(msgEl, "ok", r.message);
    await refreshEvents();
    await refreshSavedSchedule();   // 依据变了，旧表可能转为待重排
  } catch (err) {
    setMsg(msgEl, "err", `登记失败：${err.message}`);
  }
}

$("recordCloseBtn").addEventListener("click", () => recordEvent("close"));
$("recordOpenBtn").addEventListener("click", () => recordEvent("open"));
$("clearEventsBtn").addEventListener("click", async () => {
  if (!curtainEvents.length) return;
  if (!window.confirm("确定清空全部实际开合记录？（用于换班/演示重置，已有排帘表将转为待重排）")) return;
  try {
    const r = await api("/api/curtain/events", { method: "DELETE" });
    setMsg($("eventMsg"), "ok", r.message);
    await refreshEvents();
    await refreshSavedSchedule();
  } catch (err) {
    setMsg($("eventMsg"), "err", `清空失败：${err.message}`);
  }
});
$("schedNow").addEventListener("change", refreshEvents);

/* ------------------------------------------------------------------ */
/* 数据加载                                                            */
/* ------------------------------------------------------------------ */

async function loadPositions() {
  const r = await api("/api/positions");
  positions = r.positions;
  if (!protectTouched) {
    // 用户未手动改动前：勾选自动跟随“当前有直晒、需要保护”的挂位。
    protectSelected = new Set(positions.filter((p) => p.sunlit).map((p) => p.id));
  } else {
    const known = new Set(positions.map((p) => p.id));
    protectSelected.forEach((id) => { if (!known.has(id)) protectSelected.delete(id); });
  }
  renderLists();
  renderPositionsLayer();
  renderProtectList();
}

async function loadState() {
  const r = await api("/api/state");
  state = r.state;
  $("versionText").textContent =
    `现行实测 v${state.version} · 录入于 ${state.created_at} · 墙 ${state.wall_width}×${state.wall_height}cm`;
  $("versionBadge").title = "点击刷新现行实测与清单";
  fillMeasureForm(state);
  renderWall();
  if (!$("schedNow").value) $("schedNow").value = state.range.start_label;
  if (!$("eventTime").value) $("eventTime").value = state.range.start_label;
  await loadPositions();
  await Promise.all([refreshEvents(), refreshSavedSchedule()]);
  if (trial) runCheck();
}

$("versionBadge").addEventListener("click", async () => {
  const text = $("versionText");
  text.textContent = "刷新中…";
  try { await loadState(); } catch (err) { text.textContent = `刷新失败：${err.message}`; }
});

/* ------------------------------------------------------------------ */
/* 启动                                                                */
/* ------------------------------------------------------------------ */

loadState().catch((err) => {
  $("versionText").textContent = `无法连接服务：${err.message}`;
  $("trialResult").innerHTML =
    `<div class="result-sun"><div class="result-title">页面数据加载失败</div>${esc(err.message)}，请确认 Flask 服务已启动。</div>`;
});
