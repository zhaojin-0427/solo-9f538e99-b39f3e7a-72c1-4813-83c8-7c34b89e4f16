"use strict";
/* 帘控排表面板（值班员功能）：
 *  - 勾选已登记挂位、填当前时刻/本班合帘上限/开帘再合间隔 -> 调用后端最优排表；
 *  - 时间轴 SVG 展示直晒并集、计划/实际合帘块、实际开合记录与当前时刻；
 *  - 按时序记录实际开合，续排由后端按实际帘态/最近开帘时刻/已用次数计算；
 *  - 展示前核对依据，实测版本或开合指纹变化时旧表显示「待重排」。
 * 依赖 app.js 的全局工具：$ / esc / api / setMsg / fmtClock / state / positions / addPointRow。
 */

let curtainOverview = null;   // GET /api/curtain/overview
let curChecked = null;        // Set<position id>，null 表示尚未初始化（默认全选）

const CONFLICT_CODE_LABELS = {
  NO_CLOSE_BUDGET: "合帘次数不足",
  BUDGET_EXCEEDED: "已用次数超过本班上限",
  COOLDOWN_FIRST_CLOSE: "开帘冷却冲突",
  UNSOLVABLE: "无可行排法",
  INVALID_PARAM: "参数冲突",
  SCHEDULE_CONFLICT: "排表冲突",
};

/* 与 tests/test_api.py CURTAIN_V2 / CURTAIN_V3 同源的演示校正数据。 */
const CURTAIN_DEMO_SETS = {
  v2: {
    wall_width: 400, wall_height: 260, spot_width: 120, spot_height: 80,
    note: "演示校正 v2：光斑向右下，A-01 于 09:50:00–10:20:00 直晒",
    points: [
      ["09:00:00", "10", "60"], ["09:20:00", "70", "90"], ["09:40:00", "130", "120"],
      ["10:00:00", "190", "150"], ["10:20:00", "250", "180"],
    ],
  },
  v3: {
    wall_width: 400, wall_height: 260, spot_width: 120, spot_height: 80,
    note: "演示校正 v3：光斑两次扫过 A-01，形成两段分离直晒（拆分/冷却演示）",
    points: [
      ["09:00:00", "60", "60"], ["09:20:00", "200", "200"], ["09:40:00", "60", "60"],
      ["10:00:00", "200", "200"], ["10:20:00", "300", "220"],
    ],
  },
};

/* ------------------------------------------------------------------ */
/* 演示校正一键填入                                                    */
/* ------------------------------------------------------------------ */

function fillMeasureDemo(key) {
  const d = CURTAIN_DEMO_SETS[key];
  if (!d) return;
  $("wallWidth").value = d.wall_width;
  $("wallHeight").value = d.wall_height;
  $("spotWidth").value = d.spot_width;
  $("spotHeight").value = d.spot_height;
  $("measureNote").value = d.note;
  const body = $("pointsBody");
  body.innerHTML = "";
  d.points.forEach((p) => addPointRow(p[0], p[1], p[2]));
  setMsg(
    $("correctMsg"),
    "info",
    `已填入${key === "v2" ? " v2 右下轨迹" : " v3 双窗轨迹"}演示数据，点「提交校正（整组生效）」切换现行实测；` +
      "随后在下方「帘控排表」点生成排表。"
  );
  $("measureCard").scrollIntoView({ behavior: "smooth", block: "start" });
}
$("fillV2Btn").addEventListener("click", () => fillMeasureDemo("v2"));
$("fillV3Btn").addEventListener("click", () => fillMeasureDemo("v3"));

/* ------------------------------------------------------------------ */
/* 挂位选择器                                                          */
/* ------------------------------------------------------------------ */

function renderCurtainPicker() {
  const box = $("curPosPicker");
  if (!box) return;
  if (!positions.length) {
    box.innerHTML = '<p class="placeholder">还没有已登记挂位：先在上方墙面拖框、核对通过后登记。</p>';
    return;
  }
  if (curChecked === null) curChecked = new Set(positions.map((p) => p.id));
  box.innerHTML = positions
    .map((p) => {
      const checked = curChecked.has(p.id) ? "checked" : "";
      const sunCls = p.sunlit ? " is-sun" : "";
      const tag = p.sunlit
        ? '<span class="tag tag-move">现行有直晒</span>'
        : '<span class="tag tag-safe">当前不晒</span>';
      return `
      <label class="cur-pick-item${sunCls}">
        <input type="checkbox" value="${p.id}" ${checked} aria-label="保护挂位 ${esc(p.name)}" />
        <span class="cpi-name" title="${esc(p.name)}">#${p.id} ${esc(p.name)}</span>
        ${tag}
        <span class="cpi-meta">(${p.x},${p.y}) ${p.w}×${p.h}</span>
      </label>`;
    })
    .join("");
  box.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
    cb.addEventListener("change", () => {
      const id = Number(cb.value);
      if (cb.checked) curChecked.add(id);
      else curChecked.delete(id);
    });
  });
}

function selectedPositionIds() {
  return Array.from(
    $("curPosPicker").querySelectorAll('input[type="checkbox"]:checked')
  ).map((cb) => Number(cb.value));
}

/* ------------------------------------------------------------------ */
/* 时间轴 SVG                                                          */
/* ------------------------------------------------------------------ */

function curX(t, t0, t1, padL, plotW) {
  if (t1 <= t0) return padL;
  return padL + ((t - t0) / (t1 - t0)) * plotW;
}

function curtainTimelineSvg(plan) {
  const res = plan.result || {};
  const params = res.params || plan.params || {};
  const t0 = state && state.range ? state.range.start : (params.now_t != null ? params.now_t : 0);
  const t1 = state && state.range ? state.range.end : 37200;
  const W = 780, H = 196, padL = 60, padR = 18, plotW = W - padL - padR;
  const x = (t) => curX(t, t0, t1, padL, plotW);
  const q = (v) => Math.round(v * 100) / 100;

  let svg = `<svg class="cur-timeline" viewBox="0 0 ${W} ${H}" role="img"
    aria-label="帘控排表时间轴：直晒并集、合帘块与实际记录">`;

  // 行底轨
  svg += `<text x="8" y="41" class="ct-row-label">直晒并集</text>`;
  svg += `<rect x="${padL}" y="28" width="${plotW}" height="22" rx="6" fill="#fdf1f1" stroke="#f0d2d2"/>`;
  svg += `<text x="8" y="87" class="ct-row-label">帘控排表</text>`;
  svg += `<rect x="${padL}" y="68" width="${plotW}" height="30" rx="7" fill="#f2f5ff" stroke="#d4defb"/>`;
  svg += `<text x="8" y="132" class="ct-row-label">实际记录</text>`;
  svg += `<line x1="${padL}" y1="130" x2="${padL + plotW}" y2="130" stroke="#e3ddcd" stroke-width="1.5"/>`;

  // 直晒并集片段
  (res.demand || []).forEach((d) => {
    const sx = q(x(d.start)), ex = q(x(d.end));
    svg += `<rect x="${sx}" y="32" width="${Math.max(2, ex - sx)}" height="14" rx="3"
      fill="rgba(220,38,38,0.30)" stroke="#dc2626" stroke-width="1.2">
      <title>直晒并集 ${d.start_label}–${d.end_label}（${d.duration_label}）</title></rect>`;
  });

  // 合帘块
  (res.blocks || []).forEach((b) => {
    const sx = q(x(b.start)), ex = q(x(b.end));
    const active = b.source === "actual_active";
    const fill = active ? "rgba(124,58,237,0.22)" : "rgba(37,99,235,0.20)";
    const stroke = active ? "#7c3aed" : "#2563eb";
    const dash = active ? ' stroke-dasharray="5 3"' : "";
    const w = Math.max(3, ex - sx);
    svg += `<rect x="${sx}" y="72" width="${w}" height="22" rx="4"
      fill="${fill}" stroke="${stroke}" stroke-width="1.8"${dash}>
      <title>${active ? "正在进行的实际合帘" : "计划合帘"} ${b.start_label}–${b.end_label}
        （块时长 ${b.duration_label}${b.remaining_label ? "，剩余 " + b.remaining_label : ""}）</title></rect>`;
    // 合/开边界圆点
    svg += `<circle cx="${sx}" cy="83" r="4.2" fill="#1d4ed8" stroke="#fff" stroke-width="1.2">
      <title>合帘 ${b.start_label}</title></circle>`;
    svg += `<circle cx="${ex}" cy="83" r="4.2" fill="#ffffff" stroke="#1d4ed8" stroke-width="2">
      <title>开帘 ${b.end_label}</title></circle>`;
  });

  // 实际开合记录
  (curtainOverview?.events || []).forEach((e) => {
    const cx = q(x(e.t));
    const close = e.kind === "close";
    const color = close ? "#dc2626" : "#16a34a";
    svg += `<circle cx="${cx}" cy="130" r="8.5" fill="${color}" stroke="#fff" stroke-width="1.5">
      <title>实际${close ? "合帘" : "开帘"} ${e.t_label}${e.note ? "：" + esc(e.note) : ""}</title></circle>`;
    svg += `<text x="${cx}" y="133.5" text-anchor="middle" font-size="9.5" font-weight="800" fill="#fff">${close ? "合" : "开"}</text>`;
  });

  // 当前时刻线
  const nowT = params.now != null ? params.now : (plan.params ? plan.params.now_t : t0);
  if (nowT != null && nowT >= t0 - 1 && nowT <= t1 + 1) {
    const nx = q(x(nowT));
    svg += `<line x1="${nx}" y1="22" x2="${nx}" y2="146" stroke="#2563eb" stroke-width="1.4"
      stroke-dasharray="4 3" opacity="0.6"/>`;
    const anchor = nx > W - 150 ? "end" : "start";
    const tx = nx > W - 150 ? nx - 5 : nx + 5;
    svg += `<text x="${tx}" y="15" text-anchor="${anchor}" font-size="10.5" font-weight="800" fill="#1d4ed8">
      当前 ${esc(params.now_label || fmtClock(nowT))}</text>`;
  }

  // 时间轴刻度（测点时刻）
  if (state && state.points) {
    svg += `<line x1="${padL}" y1="160" x2="${padL + plotW}" y2="160" stroke="#b9ae90" stroke-width="1.2"/>`;
    state.points.forEach((p) => {
      const px = q(x(p.t));
      svg += `<line x1="${px}" y1="160" x2="${px}" y2="165" stroke="#b9ae90" stroke-width="1.2"/>`;
      svg += `<text x="${px}" y="179" text-anchor="middle" font-size="10" fill="#8a7d5c"
        font-variant-numeric="tabular-nums">${esc(String(p.t_label || fmtClock(p.t)).slice(0, 5))}</text>`;
    });
  }
  svg += `</svg>`;
  return `<div class="cur-timeline-wrap">${svg}</div>
    <div class="cur-tl-legend">
      <span><i class="ct-sw ct-demand"></i>直晒并集（须遮挡）</span>
      <span><i class="ct-sw ct-plan-block"></i>计划合帘块</span>
      <span><i class="ct-sw ct-active-block"></i>实际合帘延续块</span>
      <span><i class="ct-dot ct-dot-close"></i>实际合帘</span>
      <span><i class="ct-dot ct-dot-open"></i>实际开帘</span>
    </div>`;
}

/* ------------------------------------------------------------------ */
/* 排表结果渲染                                                        */
/* ------------------------------------------------------------------ */

function conflictHtml(body) {
  const conflicts = body.conflicts || [];
  const items = conflicts
    .map((c) => {
      const label = CONFLICT_CODE_LABELS[c.code] || c.code;
      return `<div class="cur-conflict-item"><span class="cci-code">${esc(label)}</span>
        <span class="cci-body">${esc(c.message || "")}<code class="cci-raw">${esc(c.code)}</code></span></div>`;
    })
    .join("");
  return `
  <div class="cur-conflict" role="alert">
    <div class="result-title">🚫 排不出表：${esc(body.error || "存在约束冲突")}</div>
    <div class="cur-conflict-list">${items}</div>
    <div class="result-foot">本次未生成排表、不改动已有记录。可调整「当前时刻 / 最多合帘次数 / 开帘间隔 / 所选挂位」后重试；
      若冲突来自实际开合记录，可在下方核对记录或开始新班。</div>
  </div>`;
}

function planResultHtml(plan) {
  const res = plan.result;
  if (!res) {
    return '<p class="placeholder">排表数据缺失，请重新生成。</p>';
  }
  const s = res.summary || {};
  const stale = plan.status === "stale" || (plan.basis_check && plan.basis_check.changed);
  const staleReasons =
    (plan.basis_check && plan.basis_check.reasons && plan.basis_check.reasons.length
      ? plan.basis_check.reasons
      : plan.stale_reason ? [plan.stale_reason] : []);

  let html = "";
  if (stale) {
    html += `
    <div class="cur-stale-banner">
      <div class="csb-text">⚠ 旧表 #${plan.id} 已标记为<b>「待重排」</b>：${esc(staleReasons.join("；") || "排表依据已变化")}</div>
      <button type="button" class="btn btn-mini btn-primary" data-cur-action="rerun">按最新依据续排</button>
    </div>`;
  }

  html += `
  <div class="cur-summary-chips">
    <div class="csc csc-main"><span class="csc-k">剩余合帘总时长（最短）</span>
      <span class="csc-v">${esc(s.total_closed_label || "0 秒")}</span></div>
    <div class="csc"><span class="csc-k">本次新增合帘</span>
      <span class="csc-v">${s.planned_closes ?? 0} 次</span></div>
    <div class="csc"><span class="csc-k">已用 / 上限</span>
      <span class="csc-v">${res.derived?.used_closes ?? 0} / ${plan.params?.max_closes ?? "?"} 次</span></div>
    <div class="csc"><span class="csc-k">直晒并集合计</span>
      <span class="csc-v">${esc(s.demand_label || "0 秒")}</span></div>
    <div class="csc ${s.forced_extra_closed_seconds > 0 ? "csc-warn" : "csc-ok"}">
      <span class="csc-k">约束导致多合</span>
      <span class="csc-v">${esc(s.forced_extra_closed_label || "0 秒")}</span></div>
    <div class="csc csc-ok"><span class="csc-k">相比一整块连续合帘省光</span>
      <span class="csc-v">${esc(s.natural_light_saved_label || "0 秒")}</span></div>
  </div>`;

  if (res.message) {
    html += `<div class="cur-plan-note">✅ ${esc(res.message)}</div>`;
  }

  // 时间轴 SVG 渲染在页面下方的全宽卡片 #curTimelineFull（侧栏宽度不足）。

  const actions = res.actions || [];
  if (actions.length) {
    html += `
    <div class="cur-action-table-wrap">
      <table class="cur-action-table">
        <thead><tr><th style="width:42px">#</th><th style="width:96px">时刻</th><th style="width:76px">动作</th><th>安排依据</th></tr></thead>
        <tbody>${actions
          .map((a) => {
            const close = a.type === "close";
            return `<tr>
              <td class="cat-seq">${a.seq || ""}</td>
              <td class="cat-time">${esc(a.t_label)}</td>
              <td><span class="act-badge ${close ? "act-close" : "act-open"}">${close ? "合帘" : "开帘"}</span></td>
              <td class="cat-reason">${esc(a.reason || "")}</td>
            </tr>`;
          })
          .join("")}</tbody>
      </table>
    </div>`;
  }

  const protectedList = res.protected || [];
  if (protectedList.length) {
    html += `<details class="cur-protected">
      <summary>覆盖依据：所选 ${protectedList.length} 个已登记挂位的现行实测直晒时段</summary>
      <ul class="cur-protected-list">${protectedList
        .map((p) => {
          const periods = (p.periods || [])
            .map((pp) => `<li><span class="p-range">${esc(pp.start_label)}–${esc(pp.end_label)}</span>
              <span class="p-dur">${esc(pp.duration_label)}</span></li>`)
            .join("");
          return `<li><div class="cp-name">#${p.id} ${esc(p.name)}
              <span class="muted">入账 v${p.meas_version} · 现行 v${plan.basis_version}</span></div>
            ${periods ? `<ul class="mini-periods">${periods}</ul>` : '<div class="cp-none">现行实测下无直晒</div>'}
          </li>`;
        })
        .join("")}</ul></details>`;
  }
  return html;
}

function renderDerivedChip(d) {
  const chip = $("curDerivedChip");
  if (!chip || !d) return;
  chip.innerHTML =
    `实际帘态 <b class="${d.state === "closed" ? "dc-closed" : "dc-open"}">${esc(d.state_label || "?")}</b>` +
    ` · 已用合帘 <b>${d.used_closes ?? 0}</b> 次` +
    (d.last_open_label ? ` · 最近开帘 ${esc(d.last_open_label)}` : "");
}

function renderCurtainOverview() {
  if (!curtainOverview) return;
  const d = curtainOverview.derived || {};
  renderDerivedChip(d);

  const badge = $("curPlanBadge");
  const lp = curtainOverview.latest_plan;
  if (badge) {
    if (!lp) {
      badge.className = "plan-status-badge ps-none";
      badge.textContent = "未排表";
    } else if (lp.status === "stale" || (lp.basis_check && lp.basis_check.changed)) {
      badge.className = "plan-status-badge ps-stale";
      badge.textContent = `#${lp.id} 待重排`;
    } else {
      badge.className = "plan-status-badge ps-current";
      badge.textContent = `排表 #${lp.id} 现行`;
    }
  }

  const list = $("curEventList");
  if (list) {
    const events = curtainOverview.events || [];
    if (!events.length) {
      list.innerHTML = '<div class="cur-event-empty">暂无实际开合记录；排表后可按真实操作逐条补记。</div>';
    } else {
      list.innerHTML = events
        .slice()
        .reverse()
        .map((e) => {
          const close = e.kind === "close";
          return `<div class="cur-event-item">
            <span class="ev-badge ${close ? "ev-close" : "ev-open"}">${close ? "合帘" : "开帘"}</span>
            <span class="ev-time">${esc(e.t_label)}</span>
            <span class="ev-note">${esc(e.note || "")}</span>
            <span class="ev-created">记录于 ${esc(e.created_at || "")}</span>
          </div>`;
        })
        .join("");
    }
  }

  const box = $("curPlanResult");
  if (box) {
    box.innerHTML = lp ? planResultHtml(lp) : "";
  }

  // 全宽时间轴卡片
  const tlCard = $("curtainTimelineCard");
  const tlFull = $("curTimelineFull");
  if (tlCard && tlFull) {
    if (lp && lp.result) {
      tlCard.hidden = false;
      tlFull.innerHTML = curtainTimelineSvg(lp);
      const title = $("curTimelineTitle");
      if (title) {
        title.textContent =
          `排表 #${lp.id} · 当前时刻 ${lp.params?.now_label || ""} · 依据实测 v${lp.basis_version}` +
          (lp.status === "stale" ? " · 旧表待重排" : "");
      }
    } else {
      tlCard.hidden = true;
      tlFull.innerHTML = "";
    }
  }

  const et = $("curEventT");
  if (et && !et.value && state && state.range) et.value = state.range.start_label;
}

async function loadCurtainOverview() {
  try {
    curtainOverview = await api("/api/curtain/overview");
    renderCurtainOverview();
  } catch (err) {
    const box = $("curPlanResult");
    if (box) {
      box.innerHTML = `<div class="cur-conflict"><div class="result-title">帘控数据加载失败</div>
        <div>${esc(err.message)}</div></div>`;
    }
  }
}

/* ------------------------------------------------------------------ */
/* 生成 / 续排                                                         */
/* ------------------------------------------------------------------ */

async function createCurtainPlan() {
  const ids = selectedPositionIds();
  const now = $("curNow").value;
  const maxClosesRaw = $("curMaxCloses").value;
  const gapMinRaw = $("curGapMin").value;
  const msgEl = $("curPlanMsg");
  const box = $("curPlanResult");

  const clientErrors = [];
  if (!ids.length) clientErrors.push("请至少勾选一个要保护的已登记挂位");
  if (!now) clientErrors.push("请填写当前时刻");
  const maxCloses = Number(maxClosesRaw);
  if (maxClosesRaw === "" || !Number.isInteger(maxCloses) || maxCloses < 0 || maxCloses > 500) {
    clientErrors.push("本班最多合帘次数须为 0–500 的整数");
  }
  const gapMin = Number(gapMinRaw);
  if (gapMinRaw === "" || !Number.isFinite(gapMin) || gapMin < 0) {
    clientErrors.push("开帘间隔（分钟）须为不小于 0 的数字");
  }
  if (clientErrors.length) {
    setMsg(msgEl, "err", "排表参数有误：\n· " + clientErrors.join("\n· "));
    return;
  }

  const btn = $("curPlanBtn");
  const oldText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "正在按现行实测计算最优排表…";
  setMsg(msgEl, "info", "正在汇总所选挂位的直晒并集并求解最短合帘时长…");
  try {
    const r = await api("/api/curtain/plans", {
      method: "POST",
      body: JSON.stringify({
        position_ids: ids,
        now,
        max_closes: maxCloses,
        min_open_gap: Math.round(gapMin * 60),
      }),
    });
    setMsg(msgEl, "ok", r.message);
    if (!$("curEventT").value) $("curEventT").value = now.length === 5 ? now + ":00" : now;
    await loadCurtainOverview();
    const badge = $("curPlanBadge");
    if (badge) badge.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) {
    if (err.status === 409 && err.body && err.body.conflicts) {
      setMsg(msgEl, "err", err.body.error || "排表冲突，详见下方说明");
      box.innerHTML = conflictHtml(err.body);
    } else if (err.status === 400 && err.body && Array.isArray(err.body.errors)) {
      setMsg(msgEl, "err", "排表参数校验未通过：\n· " + err.body.errors.join("\n· "));
    } else {
      setMsg(msgEl, "err", `排表失败：${err.message}`);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
}
$("curPlanBtn").addEventListener("click", createCurtainPlan);

$("curNowFirstBtn").addEventListener("click", () => {
  if (state && state.range) $("curNow").value = state.range.start_label;
});
$("curNowLastBtn").addEventListener("click", () => {
  if (state && state.range) $("curNow").value = state.range.end_label;
});

//  stale 横幅里的「按最新依据续排」（事件委托）
$("curPlanResult").addEventListener("click", (e) => {
  const btn = e.target.closest('[data-cur-action="rerun"]');
  if (btn) createCurtainPlan();
});

/* ------------------------------------------------------------------ */
/* 实际开合记录                                                        */
/* ------------------------------------------------------------------ */

$("curEventForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const kind = $("curEventKind").value;
  const t = $("curEventT").value || $("curNow").value;
  const note = $("curEventNote").value.trim();
  const msgEl = $("curVerifyMsg");
  if (!t) {
    setMsg(msgEl, "err", "请填写开合时刻（或先填写上方当前时刻）。");
    return;
  }
  const btn = $("curEventForm").querySelector("button[type=submit]");
  btn.disabled = true;
  try {
    const r = await api("/api/curtain/events", {
      method: "POST",
      body: JSON.stringify({ kind, t, note }),
    });
    setMsg(
      msgEl,
      "ok",
      `${r.message} 当前推导帘态：${r.derived.state_label}；本班已用合帘 ${r.derived.used_closes} 次。` +
        (r.latest_plan_marked_stale ? " 最新排表已标记「待重排」，可点「生成排表」续排。" : "")
    );
    renderDerivedChip(r.derived); // 立即反映记录结果，不必等总览刷新
    $("curEventNote").value = "";
    // 让排表时钟与记录时刻对齐，保证续排锚点一致。
    const full = t.length === 5 ? t + ":00" : t;
    $("curNow").value = full;
    await loadCurtainOverview();
  } catch (err) {
    setMsg(msgEl, "err", `实际记录失败：${err.message}`);
  } finally {
    btn.disabled = false;
  }
});

$("curVerifyBtn").addEventListener("click", async () => {
  const msgEl = $("curVerifyMsg");
  setMsg(msgEl, "info", "正在核对现行实测版本与开合记录指纹…");
  try {
    const r = await api("/api/curtain/verify-basis", { method: "POST" });
    setMsg(msgEl, r.changed ? "err" : "ok", r.message);
    await loadCurtainOverview();
  } catch (err) {
    setMsg(msgEl, "err", `依据核对失败：${err.message}`);
  }
});

$("curResetBtn").addEventListener("click", async () => {
  if (!window.confirm("开始新班将清空本机 SQLite 中的全部帘控开合记录与排表；\n实测校正与挂位登记保留。确定继续？")) {
    return;
  }
  const msgEl = $("curVerifyMsg");
  try {
    const r = await api("/api/curtain/reset", { method: "POST" });
    setMsg(msgEl, "ok", r.message);
    $("curPlanMsg").className = "msg";
    $("curPlanMsg").textContent = "";
    curChecked = null; // 重置后选择器恢复默认全选
    renderCurtainPicker();
    await loadCurtainOverview();
  } catch (err) {
    setMsg(msgEl, "err", `重置失败：${err.message}`);
  }
});
