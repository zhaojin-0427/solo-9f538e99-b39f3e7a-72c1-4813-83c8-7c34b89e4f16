/* 真实浏览器 UI 走查（可选的人工/CI 验证脚本，不属于 Python 依赖）。
 *
 * 准备（在仓库外的目录安装 Playwright 以避免污染工作区）：
 *   mkdir -p /tmp/pwui && cd /tmp/pwui && npm init -y
 *   npm install playwright@1.49.0 && npx playwright install chromium
 * 运行（指向一个全新空库启动的服务，例如 PORT=8013 WALL_DB=/tmp/wallui/w.db python3 wsgi.py）：
 *   NODE_PATH=/tmp/pwui/node_modules BASE_URL=http://127.0.0.1:8013 \
 *     node /workspace/scripts/browser_smoke.cjs
 *
 * 脚本会：打开页面 -> 拖动框选晒位 -> 核对时段 -> 改填安全位并登记 ->
 * 在表单中提交 v2 校正 -> 验证待挪清单与时段 -> 提交无效校正验证沿用 v2 ->
 * 播放光斑动画 -> 截图。任何页面脚本错误都会令脚本退出码非 0。
 */

const path = require("path");

let chromium;
try {
  ({ chromium } = require("playwright"));
} catch (e) {
  console.error("无法加载 playwright，请先在 /tmp/pwui 安装：", e.message);
  process.exit(2);
}

const BASE = process.env.BASE_URL || "http://127.0.0.1:8013";
const SHOT_DIR = process.env.SHOT_DIR || "/tmp/pwui";

const V2_ROWS = [
  ["09:00:00", "10", "60"],
  ["09:20:00", "70", "90"],
  ["09:40:00", "130", "120"],
  ["10:00:00", "190", "150"],
  ["10:20:00", "250", "180"],
];

const results = [];
function check(name, cond, detail = "") {
  results.push({ name, ok: !!cond, detail });
  console.log(`${cond ? "  ✅" : "  ❌"} ${name}${detail ? " — " + detail : ""}`);
}

async function cmToClient(page, cmX, cmY) {
  return page.evaluate(({ cmX, cmY }) => {
    const svg = document.getElementById("wallSvg");
    const r = svg.getBoundingClientRect();
    // viewBox = 0 0 (墙宽*2) (墙高*2)，且 SVG 按比例自适应、无 letterbox。
    const vb = svg.viewBox.baseVal;
    const px = r.left + (cmX * 2 / vb.width) * r.width;
    const py = r.top + (cmY * 2 / vb.height) * r.height;
    return { px, py };
  }, { cmX, cmY });
}

async function dragRect(page, x0, y0, x1, y1) {
  const a = await cmToClient(page, x0, y0);
  const b = await cmToClient(page, x1, y1);
  await page.mouse.move(a.px, a.py);
  await page.mouse.down();
  await page.mouse.move(b.px, b.py, { steps: 8 });
  await page.mouse.up();
}

(async () => {
  const browser = await chromium.launch({
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage", "--force-color-profile=srgb"],
  });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  const pageErrors = [];
  const consoleErrors = [];
  page.on("pageerror", (e) => pageErrors.push(String(e && e.stack || e)));
  page.on("console", (msg) => {
    if (msg.type() === "error") {
      const t = msg.text();
      if (!/favicon\.ico|Failed to load resource.*favicon/i.test(t)) consoleErrors.push(t);
    }
  });

  try {
    await page.goto(BASE + "/", { waitUntil: "networkidle", timeout: 30000 });
    await page.waitForFunction(() => document.getElementById("versionText").textContent.includes("v1"), { timeout: 10000 });
    const badge = await page.textContent("#versionText");
    check("页面加载并显示种子现行实测 v1", /v1/.test(badge), badge.trim());

    // 初始 SVG 图层已渲染（网格/5 个光斑/2 条登记）
    const spotRects = await page.locator("#layerSpots rect").count();
    const posRects = await page.locator("#layerPositions rect.pos-rect").count();
    check("墙面 SVG 渲染 5 个测点光斑与 2 个登记位", spotRects === 5 && posRects === 2,
      `spotRects=${spotRects}, posRects=${posRects}`);

    // 1) 拖动框选晒位 [150,120,80,60] => 09:06:40–10:13:20
    await dragRect(page, 150, 120, 230, 180);
    await page.waitForSelector("#trialResult .result-sun", { timeout: 10000 });
    const sunText = await page.textContent("#trialResult");
    check("拖框晒位后列出直晒时段 09:06:40–10:13:20",
      sunText.includes("09:06:40") && sunText.includes("10:13:20"),
      sunText.replace(/\s+/g, " ").trim().slice(0, 120));
    const regDisabledWhenSun = await page.isDisabled("#registerBtn");
    check("晒位时登记按钮禁用", regDisabledWhenSun);
    await page.screenshot({ path: path.join(SHOT_DIR, "ui-1-sun-trial.png"), fullPage: true });

    // 2) 改填安全位 {300,180,80,60} 并核对、登记
    await page.fill("#trialX", "300");
    await page.fill("#trialY", "180");
    await page.fill("#trialW", "80");
    await page.fill("#trialH", "60");
    await page.click("#checkBtn");
    await page.waitForSelector("#trialResult .result-safe", { timeout: 10000 });
    const safeText = await page.textContent("#trialResult");
    check("安全位核对通过（全程无直晒/擦边排除）", safeText.includes("全程无直晒"),
      safeText.replace(/\s+/g, " ").trim().slice(0, 100));
    check("安全位时登记按钮可用", await page.isEnabled("#registerBtn"));
    await page.fill("#regName", "浏览器试挂位 B1");
    await page.click("#registerBtn");
    await page.waitForFunction(
      () => document.getElementById("registerMsg").textContent.includes("已登记"),
      { timeout: 10000 }
    );
    const regMsg = await page.textContent("#registerMsg");
    check("网页登记成功并提示依据 v1", /已登记/.test(regMsg) && /v1/.test(regMsg), regMsg.trim());
    await page.waitForFunction(() => document.querySelectorAll("#positionList .pos-card").length === 3);
    check("已登记列表变为 3 条（原种子保留）", true);

    // 3) 播放轨迹动画，确认时间轴/实时徽标工作
    await page.click("#btnPlay");
    await page.waitForTimeout(1200);
    const scrub = await page.textContent("#scrubLabel");
    const badgeHidden = await page.locator("#liveBadge").isHidden();
    check("播放光斑轨迹后时间轴走动且实时徽标出现", /\d{2}:\d{2}:\d{2}/.test(scrub) && !badgeHidden,
      `scrub=${scrub}, badgeHidden=${badgeHidden}`);
    await page.click("#btnPlay"); // 暂停
    await page.screenshot({ path: path.join(SHOT_DIR, "ui-2-safe-registered.png"), fullPage: true });

    // 4) 在实测表单中提交 v2 校正（5 行测点）
    const rows = page.locator("#pointsBody tr");
    await rows.first().waitFor();
    const rowCount = await rows.count();
    check("校正表单含 5 行测点", rowCount === 5, `rows=${rowCount}`);
    for (let i = 0; i < V2_ROWS.length; i++) {
      const [t, x, y] = V2_ROWS[i];
      await page.fill(`#pointsBody tr:nth-child(${i + 1}) .pt-time`, t);
      await page.fill(`#pointsBody tr:nth-child(${i + 1}) .pt-x`, x);
      await page.fill(`#pointsBody tr:nth-child(${i + 1}) .pt-y`, y);
    }
    await page.fill("#measureNote", "浏览器走查校正：光斑下移");
    await page.click("#submitCorrectBtn");
    await page.waitForFunction(
      () => document.getElementById("correctMsg").textContent.includes("v2"),
      { timeout: 15000 }
    );
    const correctMsg = await page.textContent("#correctMsg");
    check("网页提交校正成功并切换 v2", /校正已生效/.test(correctMsg) && /v2/.test(correctMsg),
      correctMsg.replace(/\s+/g, " ").trim().slice(0, 120));
    await page.waitForFunction(
      () => document.getElementById("tomoveCount").textContent !== "–",
      { timeout: 10000 }
    );
    const tomoveText = await page.textContent("#tomoveList");
    const tomoveCount = await page.textContent("#tomoveCount");
    check("待挪清单按现行 v2 列出 A-01 与时段 09:50:00–10:20:00",
      tomoveText.includes("挂位 A-01 · 右下") &&
      tomoveText.includes("09:50:00") && tomoveText.includes("10:20:00"),
      `count=${tomoveCount.trim()}`);
    check("待挪清单同时包含新登记的 B1（09:56:40 起）",
      tomoveText.includes("浏览器试挂位 B1") && tomoveText.includes("09:56:40"));
    const versionNow = await page.textContent("#versionText");
    check("顶栏版本徽标更新为 v2", /v2/.test(versionNow), versionNow.trim());
    await page.screenshot({ path: path.join(SHOT_DIR, "ui-3-after-correction.png"), fullPage: true });

    // 5) 提交无效校正（两行时刻相同）-> 服务端 400 -> 沿用 v2
    await page.fill("#pointsBody tr:nth-child(2) .pt-time", "09:00:00");
    await page.click("#submitCorrectBtn");
    await page.waitForFunction(
      () => document.getElementById("correctMsg").textContent.includes("校正失败"),
      { timeout: 15000 }
    );
    const failMsg = await page.textContent("#correctMsg");
    check("无效校正后页面提示失败且沿用原实测 v2",
      /校正失败，原实测保留/.test(failMsg) && /v2/.test(failMsg),
      failMsg.replace(/\s+/g, " ").trim().slice(0, 160));
    const versionAfterFail = await page.textContent("#versionText");
    const tomoveAfterFail = await page.textContent("#tomoveCount");
    check("失败后版本仍为 v2、待挪数仍为 2", /v2/.test(versionAfterFail) && tomoveAfterFail.trim() === "2",
      `version=${versionAfterFail.trim()}, tomove=${tomoveAfterFail.trim()}`);
    await page.screenshot({ path: path.join(SHOT_DIR, "ui-4-failed-correction.png"), fullPage: true });

    // 6) 列表“在图上定位”按钮
    await page.click('#tomoveList button[data-action="locate"][data-id="1"]');
    await page.waitForTimeout(500);
    const halo = await page.locator("#layerPositions .highlight-halo").count();
    check("点「在图上定位」出现蓝色高亮 halo", halo >= 1, `halo=${halo}`);

    // 7) 另一窗口视角：新开页面直接查待挪（模拟另一窗口并发可见同一份现行实测）
    const page2 = await browser.newPage({ viewport: { width: 1200, height: 800 } });
    const p2errs = [];
    page2.on("pageerror", (e) => p2errs.push(String(e)));
    await page2.goto(BASE + "/", { waitUntil: "networkidle" });
    await page2.waitForFunction(() => document.getElementById("versionText").textContent.includes("v2"), { timeout: 10000 });
    const p2Tomove = await page2.textContent("#tomoveList");
    check("另一窗口打开即看到同一份 v2 待挪清单",
      p2Tomove.includes("挂位 A-01 · 右下") && p2Tomove.includes("09:50:00"), "");
    check("第二窗口无页面脚本错误", p2errs.length === 0, p2errs.join("; "));
    await page2.screenshot({ path: path.join(SHOT_DIR, "ui-5-second-window.png"), fullPage: true });
  } finally {
    await browser.close();
  }

  console.log("\n== 浏览器走查结果 ==");
  const failed = results.filter((r) => !r.ok);
  for (const r of results) console.log(`${r.ok ? "PASS" : "FAIL"}  ${r.name}`);
  console.log(`\n${results.length - failed.length}/${results.length} 通过；页面脚本错误 ${pageErrors.length}，控制台错误 ${consoleErrors.length}`);
  if (pageErrors.length) console.log("PAGE ERRORS:\n" + pageErrors.join("\n"));
  if (consoleErrors.length) console.log("CONSOLE ERRORS:\n" + consoleErrors.join("\n"));
  process.exit(failed.length === 0 && pageErrors.length === 0 ? 0 : 1);
})().catch((e) => {
  console.error("浏览器走查异常：", e);
  process.exit(2);
});
