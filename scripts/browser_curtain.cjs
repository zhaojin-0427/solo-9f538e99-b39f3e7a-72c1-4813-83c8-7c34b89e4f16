/* 值班排帘的真实浏览器 UI 走查（可选验证脚本，不属于 Python 依赖）。
 *
 * 准备（在仓库外安装，避免污染工作区）：
 *   mkdir -p /tmp/pwui && cd /tmp/pwui && npm init -y
 *   npm install playwright-core && npx playwright-core install chromium
 * 运行（指向一个全新空库启动的服务，例如 PORT=8015 WALL_DB=/tmp/wallui2/w.db python3 wsgi.py）：
 *   NODE_PATH=/tmp/pwui/node_modules BASE_URL=http://127.0.0.1:8015 \
 *     node /workspace/scripts/browser_curtain.cjs
 *
 * 流程：v1 页面登记早晒位 P1 -> 表单提交 v2 校正 -> 排帘卡自动勾选待晒挂位 ->
 * 生成排帘表（2 段合帘共 50 分钟）-> 记实际开合 -> 09:30 续排照扣 ->
 * 再记一条开合后旧表“待重排”-> 截图。页面脚本错误会导致非零退出码。
 */

const path = require("path");

let chromium;
try {
  ({ chromium } = require("playwright-core"));
} catch (e) {
  try {
    ({ chromium } = require("playwright"));
  } catch (e2) {
    console.error("无法加载 playwright-core/playwright：", e2.message);
    process.exit(2);
  }
}

const BASE = process.env.BASE_URL || "http://127.0.0.1:8015";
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
  results.push({ name, ok: !!cond });
  console.log(`${cond ? "  ✅" : "  ❌"} ${name}${detail ? " — " + detail : ""}`);
}

(async () => {
  const browser = await chromium.launch({
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1100 } });
  const pageErrors = [];
  const consoleErrors = [];
  page.on("pageerror", (e) => pageErrors.push(String((e && e.stack) || e)));
  page.on("console", (msg) => {
    if (msg.type() === "error") {
      const t = msg.text();
      if (!/favicon\.ico|Failed to load resource.*favicon/i.test(t)) consoleErrors.push(t);
    }
  });

  try {
    await page.goto(BASE + "/", { waitUntil: "networkidle", timeout: 30000 });
    await page.waitForFunction(
      () => document.getElementById("versionText").textContent.includes("v1"),
      { timeout: 10000 }
    );
    check("页面加载，显示现行实测 v1", true);

    // 排帘卡与开合记录卡已渲染
    check("排帘卡与开合记录卡渲染",
      (await page.locator("#scheduleCard").count()) === 1 &&
      (await page.locator("#eventsCard").count()) === 1);
    const nowVal = await page.inputValue("#schedNow");
    check("当前时刻默认填入首测点 09:00:00", nowVal === "09:00:00", nowVal);

    // 1) 试挂并登记早晒位 P1（10,60,60x50，v1 全程不晒）
    await page.fill("#trialX", "10");
    await page.fill("#trialY", "60");
    await page.fill("#trialW", "60");
    await page.fill("#trialH", "50");
    await page.click("#checkBtn");
    await page.waitForSelector("#trialResult .result-safe", { timeout: 10000 });
    await page.fill("#regName", "浏览器早晒位 P1");
    await page.click("#registerBtn");
    await page.waitForFunction(
      () => document.getElementById("registerMsg").textContent.includes("已登记"),
      { timeout: 10000 }
    );
    check("网页登记早晒位 P1（依据 v1）", true);

    // 2) 表单提交 v2 校正
    const rows = page.locator("#pointsBody tr");
    await rows.first().waitFor();
    for (let i = 0; i < V2_ROWS.length; i++) {
      const [t, x, y] = V2_ROWS[i];
      await page.fill(`#pointsBody tr:nth-child(${i + 1}) .pt-time`, t);
      await page.fill(`#pointsBody tr:nth-child(${i + 1}) .pt-x`, x);
      await page.fill(`#pointsBody tr:nth-child(${i + 1}) .pt-y`, y);
    }
    await page.click("#submitCorrectBtn");
    await page.waitForFunction(
      () => document.getElementById("correctMsg").textContent.includes("v2"),
      { timeout: 15000 }
    );
    check("网页提交校正并切换 v2", true);

    // 3) 排帘卡自动勾选两个待晒挂位
    await page.waitForFunction(() => {
      const cbs = document.querySelectorAll('#protectList input[type="checkbox"]:checked');
      return cbs.length === 2;
    }, { timeout: 10000 });
    const protectText = await page.textContent("#protectList");
    check("排帘卡自动勾选 A-01 与 P1（带直晒标签）",
      protectText.includes("挂位 A-01 · 右下") && protectText.includes("浏览器早晒位 P1")
      && protectText.includes("有直晒"));

    // 4) 生成排帘表：09:00 起、上限 3 次、间隔 10 分钟
    await page.click("#makeScheduleBtn");
    await page.waitForSelector("#scheduleResult .result-safe", { timeout: 10000 });
    const schedText = await page.textContent("#scheduleResult");
    check("排帘完成：合帘 09:00–09:20 与 09:50–10:20，共 50 分钟",
      schedText.includes("09:00:00") && schedText.includes("09:20:00")
      && schedText.includes("09:50:00") && schedText.includes("10:20:00")
      && schedText.includes("50 分"),
      schedText.replace(/\s+/g, " ").trim().slice(0, 160));
    check("排帘结果标注护住 P1 与 A-01",
      schedText.includes("浏览器早晒位 P1") && schedText.includes("挂位 A-01 · 右下"));
    const badge1 = await page.textContent("#scheduleStateBadge");
    check("排帘状态徽标为「有效」", badge1.trim() === "有效", badge1.trim());
    await page.screenshot({ path: path.join(SHOT_DIR, "curtain-1-schedule.png"), fullPage: true });

    // 5) 记实际开合：09:00 合、09:20 开
    await page.fill("#eventTime", "09:00:00");
    await page.click("#recordCloseBtn");
    await page.waitForFunction(
      () => document.getElementById("eventMsg").textContent.includes("已记录"),
      { timeout: 10000 }
    );
    await page.fill("#eventTime", "09:20:00");
    await page.click("#recordOpenBtn");
    await page.waitForFunction(
      () => document.querySelectorAll("#eventList .timeline li").length === 2,
      { timeout: 10000 }
    );
    check("按时序记下 09:00 合帘、09:20 开帘", true);

    // 交替校验：再记一次开帘应报错的提示
    await page.fill("#eventTime", "09:25:00");
    await page.click("#recordOpenBtn");
    await page.waitForFunction(
      () => document.getElementById("eventMsg").textContent.includes("应记"),
      { timeout: 10000 }
    );
    check("重复开帘被页面提示拒绝", true);

    // 6) 当前时刻改 09:30 -> 推导帘态 + 续排照扣
    await page.fill("#schedNow", "09:30:00");
    await page.dispatchEvent("#schedNow", "change");
    await page.waitForFunction(
      () => document.getElementById("curtainState").textContent.includes("已用合帘"),
      { timeout: 10000 }
    );
    const stateText = await page.textContent("#curtainState");
    check("09:30 推导：开帘中、最近开帘 09:20、已用 1 次",
      stateText.includes("开帘中") && stateText.includes("09:20:00"),
      stateText.replace(/\s+/g, " ").trim());
    await page.click("#makeScheduleBtn");
    await page.waitForFunction(
      () => document.getElementById("scheduleResult").textContent.includes("计划 1"),
      { timeout: 10000 }
    );
    const reschedText = await page.textContent("#scheduleResult");
    check("续排：已用 1 + 计划 1，合帘 09:50–10:20（30 分）",
      reschedText.includes("已用 1") && reschedText.includes("计划 1")
      && reschedText.includes("30 分") && !reschedText.includes("09:00:00 – 09:20:00"),
      reschedText.replace(/\s+/g, " ").trim().slice(0, 160));
    await page.screenshot({ path: path.join(SHOT_DIR, "curtain-2-reschedule.png"), fullPage: true });

    // 7) 再记一条实际开合 -> 旧表待重排
    await page.fill("#eventTime", "09:40:00");
    await page.click("#recordCloseBtn");
    await page.waitForFunction(
      () => document.getElementById("savedSchedule").textContent.includes("待重排"),
      { timeout: 10000 }
    );
    const savedText = await page.textContent("#savedSchedule");
    check("新增实际开合后旧表标「待重排」",
      savedText.includes("待重排") && savedText.includes("开合记录"),
      savedText.replace(/\s+/g, " ").trim().slice(0, 140));
    const badge2 = await page.textContent("#scheduleStateBadge");
    check("排帘状态徽标变为「待重排」", badge2.trim() === "待重排", badge2.trim());
    await page.screenshot({ path: path.join(SHOT_DIR, "curtain-3-stale.png"), fullPage: true });

    // 8) 清空记录（演示重置）-> 记录清空、表仍待重排
    page.once("dialog", (d) => d.accept());
    await page.click("#clearEventsBtn");
    await page.waitForFunction(
      () => document.querySelectorAll("#eventList .timeline li").length === 0
        && document.getElementById("eventMsg").textContent.includes("已清空"),
      { timeout: 10000 }
    );
    const evCount = await page.locator("#eventList .timeline li").count();
    check("清空开合记录后列表为空", evCount === 0, `剩余 ${evCount} 条`);
  } finally {
    await browser.close();
  }

  console.log("\n== 排帘浏览器走查结果 ==");
  const failed = results.filter((r) => !r.ok);
  for (const r of results) console.log(`${r.ok ? "PASS" : "FAIL"}  ${r.name}`);
  console.log(`\n${results.length - failed.length}/${results.length} 通过；页面脚本错误 ${pageErrors.length}，控制台错误 ${consoleErrors.length}`);
  if (pageErrors.length) console.log("PAGE ERRORS:\n" + pageErrors.join("\n"));
  if (consoleErrors.length) console.log("CONSOLE ERRORS:\n" + consoleErrors.join("\n"));
  process.exit(failed.length === 0 && pageErrors.length === 0 ? 0 : 1);
})().catch((e) => {
  console.error("排帘浏览器走查异常：", e);
  process.exit(2);
});
