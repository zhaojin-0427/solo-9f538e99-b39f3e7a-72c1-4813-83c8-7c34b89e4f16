# 交付报告：单面展墙 · 窗光直晒核对页

- 交付日期：2026-12-03
- 工作目录：`/workspace`（git 基线提交 `ec990be` 为空归档，本次全部为新增文件，未提交 git——用户未要求提交）
- 技术栈：Flask 3.0.3 + 原生 SVG/JavaScript 单页 + SQLite（WAL）+ Docker Compose（Gunicorn）
- 运行方式：`docker compose up --build` 后访问 <http://localhost:8000>；本地等价运行见 README.md

---

## 1. 需求逐条落实

| 需求 | 落实情况 |
| --- | --- |
| Flask 做单面展墙核对页 | `app/` Flask 应用，`GET /` 返回单页；左侧 SVG 展墙图、右侧录入/试挂/待挪/登记四个面板，无前端构建依赖 |
| 录入矩形光斑宽高 + 各测点时刻、左上角坐标 | 校正/录入表单含墙宽高、光斑宽高和可增删的测点表（时刻 `HH:MM:SS`/`HH:MM`、X、Y）；API 也接受数字秒数 |
| 相邻测点间匀速移动，只核对首末测点之间 | `app/geom.py` 对每段做 u∈[0,1] 线性插值；时段只在 `[t_first, t_last]` 内计算；单元测试覆盖两段折点合并 |
| 墙面图上框选矩形挂位 | SVG Pointer Events 拖框（支持鼠标/触摸，`touch-action:none`），坐标按 `getScreenCTM` 精确换算到 cm；也可手填坐标核对 |
| 列出直晒时段，擦边不算 | 四个穿越余量线性不等式求可行区间 + 中点正面积核验；仅边线/角点接触返回空时段。有 4 个专门擦边用例（末点共边、恒共边、角点相触、擦边后进入） |
| 校正提交期间另一窗口仍可查挂位 | SQLite WAL + `busy_timeout` + 毫秒级单事务；服务端多线程（Flask `threaded=True` / Gunicorn `gthread 8`）；948 请求并发实测 0 锁错误；浏览器脚本开第二窗口验证 |
| 登记只收按入账时实测全程不晒的位置 | `POST /api/positions` 服务端用**当时现行实测**复算，有正面积直晒即返回 `422 SUNLIT_REJECTED` 且不写库；登记快照 `meas_version` |
| 待挪清单按同一份现行实测列位置和时段，原登记保留 | `GET /api/tomove` 每次按 active 实测从 `positions` 实时派生；校正只新增实测版本并切换 active，**从不修改/删除 positions**；列表显示入账版本与现行版本 |
| 校正失败沿用原实测 | 全量校验先于写库；写入在 `BEGIN IMMEDIATE` 单事务内“插入新集+测点→切换 active→提交”，异常回滚；4 类非法载荷 + 空校正实测均 400 且版本不变；浏览器里重复时刻校正后提示“沿用现行实测 v2” |
| SQLite 存实测和挂位 | 3 张表：`measurement_sets`（版本/现行标记/尺寸/备注/时间）、`measurement_points`、`positions`；校正历史版本保留 |
| Docker Compose 启动后能网页试挂和校正 | `Dockerfile`（python:3.12-slim + gunicorn）、`docker-compose.yml`（8000 端口、命名卷 `wall-data`、healthcheck）、`docker-entrypoint.sh`（幂等建表种子）；页面全流程已在真实 Chromium 走通 |
| 交付前检查实际改动、走关键流程、写明实现/实测/未完成 | 本报告；测试与走查脚本均在 `tests/`、`scripts/`，截图在 `docs/screenshots/` |

## 2. 实现内容

### 2.1 核心算法（`app/geom.py`，无框架依赖、可独立测试）

- 时间解析：`HH:MM`、`HH:MM:SS[.f]`、数字秒；输出统一 `HH:MM:SS` 与中文时长。
- 对相邻测点段，设段内参数 u，光斑左上角 `S(u)=(x0+dx·u, y0+dy·u)`。直晒要求挂位与光斑在 x/y 上**同时正长度相交**，等价于四个线性余量严格为正：
  `g1=挂右-光左`、`g2=光右-挂左`、`g3=挂下-光上`、`g4=光下-挂上`（各为 `a+b·u`）。
- 由每个线性约束求 u 的开区间边界，交集非空后用区间中点核算真实重叠长度 > 1e-9（坐标单位），剔除零宽擦边与浮点噪声；端点时刻即临界擦边时刻，仅用作时段边界展示。
- 各段结果映射回秒并合并相交/相接段（容差 1e-6 s），输出 `start/end`（原始秒）、`start_label/end_label`、`duration`、`duration_label` 与总时长。
- 前端 `app/static/app.js` 内有同构的 `spotAt/overlapPositive`，仅用于时间轴拖动/播放时“此刻是否直晒”的实时徽标；**时段清单与登记闸门一律以后端结果为准**。

### 2.2 后端（`app/`）

- `db.py`：SQLite schema（含 CHECK 约束、索引、外键）、WAL/`synchronous=NORMAL`/`busy_timeout=8000`；空库种子 v1（400×260 墙、120×80 光斑、5 个测点 09:00–10:20 沿左下→右上）与 2 条全程不晒登记（A-01 右下、A-02 左上）；`insert_correction()` 单事务原子切换版本；DB 路径每次连接动态读 `WALL_DB`。
- `routes.py`：页面路由 + JSON API（`/api/health|state|check|positions|tomove|correct`）；矩形/数值/墙界校验；校正载荷逐条错误收集（≥2 测点、时刻可解析且严格递增不重复、尺寸正有限、≤500 测点、1MB 请求上限）；登记 422 闸门；统一 JSON 错误体。
- `__init__.py`：应用工厂，启动幂等建表。
- `wsgi.py`：Gunicorn/`python wsgi.py` 入口。

### 2.3 前端（`app/templates/index.html` + `static/app.js` + `styles.css`）

- 单页三列响应式布局（宽屏左图右栏，窄屏堆叠），暖纸色展墙风格。
- SVG 墙面：米黄墙底、10cm 细网格/50cm 主网格与坐标刻度；5 个实测光斑方框 + P1–P5 时刻标签 + 左上角虚线轨迹；已登记挂位按现行核对结果着绿色（全程不晒）/红色脉冲（待挪）并显示名称。
- 交互：拖动框选自动核对；坐标输入 + 核对按钮/回车；时间轴滑块与 12 秒压缩播放动画，实时显示当前光斑与“此刻直晒/不晒（擦边不计）”；核对结果时段表；安全才放开登记；校正表单回填现行实测、提交中按钮文案提示“其他窗口仍可查询”、失败逐条显示错误并保留页面旧实测。
- 待挪清单卡片含时段、入账/现行版本、“在图上定位”（蓝色 halo 高亮 + 滚动到图）与“以此位试挂核对”；已登记列表完整保留全部记录。顶栏版本徽标可点击刷新。

### 2.4 容器化

- `Dockerfile`：`python:3.12-slim`，先拷 `requirements.txt` 装依赖（Flask 3.0.3、gunicorn 23.0.0），再拷 `app/`、`wsgi.py`、入口脚本；`WALL_DB=/app/data/wall.db`；CMD 为
  `gunicorn -w 1 -k gthread --threads 8 --timeout 60 -b 0.0.0.0:8000 wsgi:app`。
- `docker-compose.yml`：服务 `wall-check`，端口 `8000:8000`，命名卷 `wall-data:/app/data`（重建容器数据保留，`down -v` 才清除），`restart: unless-stopped`，`/api/health` 健康检查。
- `docker-entrypoint.sh`：先 `python -m app.db` 幂等初始化，再 exec Gunicorn。

### 2.5 演示数据的设计（便于评审复现）

- v1 轨迹（全局匀速）：光斑左上 `(10,170)→(250,50)`，每 20 分钟一段。
  - 晒位示例 `[150,120,80×60]`：直晒 **09:06:40–10:13:20**（4000 秒）。
  - 种子 A-01 `[280,180,100×70]`、A-02 `[10,10,80×50]` 按 v1 全程不晒，故可登记。
- 校正 v2（表单/脚本已内置同一组）：轨迹改为 `(10,60)→(250,180)` 向右下，
  A-01 变为 **09:50:00–10:20:00（30 分钟）** 直晒并进入待挪；A-02 仅在 09:00 与光斑共边（擦边）仍不晒。

## 3. 实测结果（均为本沙箱真实执行）

### 3.1 自动化测试

命令：`python3 -m unittest discover -s tests`（Python 3.11.2，Flask 3.0.3）

```
Ran 24 tests in 0.060s
OK
```

- `tests/test_geom.py`（14 例）：时刻解析/格式化；种子 v1 两登记位安全；晒位时段精确到秒（32800/36800）；v2 下 A-01 时段 35400/37200；A-02 擦边仍安全；4 个擦边/角点用例；擦边后进入计晒；全程覆盖；单点无区间；折点两段合并。
- `tests/test_api.py`（10 例，临时 SQLite + Flask test client）：健康/首页/静态资源；晒段 API；安全与擦边；超墙 400；晒位登记 422 且不入库；安全登记 201；4 类无效校正 400 且版本停留 v1、待挪为空；有效校正切 v2 且待挪派生正确；v2 后失败校正仍 v2；**用同一 DB 文件重建 app 后版本/登记/待挪全部恢复**。
- `node --check app/static/app.js` → 语法 OK（Node v22.23.4）；`python3 -m compileall app tests scripts wsgi.py` → 全部编译通过。
- `docker-compose.yml` 经 PyYAML 解析：服务 `wall-check`、`8000:8000`、卷 `wall-data`、healthcheck 齐备；`Dockerfile` 关键指令齐全；`docker-entrypoint.sh` 通过 `sh -n`/`bash -n`；`WALL_DB=... python3 -m app.db` 输出“SQLite 已初始化 … 现行实测 v1 … 测点 5 个，登记挂位 2 条”。

### 3.2 关键流程 HTTP 走查（对真实运行的服务）

命令：`WALL_DB=/tmp/wallflow/wall.db PORT=8010 python3 wsgi.py` 后
`python3 scripts/http_flow.py --base http://127.0.0.1:8010`

```
== 关键流程走查：http://127.0.0.1:8010 ==
  ✅ GET /api/health 200
  ✅ 首页 HTML 200 且含标题
  ✅ 静态 app.js / styles.css 可访问
  ✅ 种子现行实测为 v1、5 个测点、区间 09:00–10:20
  ✅ 试挂晒位：1 段直晒 09:06:40–10:13:20（4000s）
  ✅ 种子 A-01（右下）按 v1 全程不晒
  ✅ 擦边情形（末测点共边）不计直晒 — periods=[]
  ✅ 挂位超出墙范围被 400 拒绝
  ✅ 晒位登记返回 422 SUNLIT_REJECTED
  ✅ 被拒晒位未入库（仍只有 2 条种子登记）
  ✅ 全程不晒位置登记成功 201（走查安全位 T2，入账 v1）
  ✅ 4 类无效校正全部 400（宽高为 0 / 时刻重复 / 时刻不可解析 / 测点不足）
  ✅ 全部校正失败后现行实测仍为 v1；v1 下待挪清单为空
  ✅ 有效校正提交成功并切换 v2
  ✅ 待挪清单按现行 v2 派生：A-01 09:50:00–10:20:00（30 分），A-02 不在列；T2 09:56:40–10:20:00
  ✅ 同一份现行实测驱动试挂核对：A-01 现在晒 09:50–10:20
  ✅ 原登记全部保留（3 条），入账版本快照仍为 v1
  ✅ v2 之后再提交空校正仍被拒；校正失败沿用原实测：版本仍为 v2
== 结果：24 通过 / 0 失败 ==
```

**重启持久化**：杀掉 8010 进程后用同一 `WALL_DB` 重启，`GET /api/state` 仍为 v2、3 条登记、待挪 2 条且时段完整恢复。

### 3.3 并发（“校正提交期间另一窗口仍可查”）

对 Flask 多线程开发服务器（8011，独立空库）运行
`python3 scripts/concurrency_check.py`（4 写线程各 10 次有效校正并穿插 8 次必失败校正；12 读线程各 25 轮“核对→状态→待挪”；共 948 个请求）：

```
持续 2.37s；校正成功 40 次；核对请求 300 次；总请求 948
延迟(毫秒) p50=29.9 p95=55.5 p99=85.8 max=675.9
最终现行版本 v41（预期 v41，种子 v1 + 成功校正次数）
错误 0 条；自洽性异常 0 条
✅ 并发期间所有查询正常、校正串行生效、无锁错误
```

对 **Dockerfile 同款 Gunicorn 命令**（`gunicorn -w 1 -k gthread --threads 8 -b 127.0.0.1:8012 wsgi:app`，独立库）跑较小规模：507 请求、24 次校正全部成功、最终 v25=1+24、错误 0；延迟 p50=17.3ms / p95=37.8ms / max=92.9ms。

### 3.4 真实浏览器走查（Playwright + Chromium 1148）

`node scripts/browser_smoke.cjs`（1440×1000 无头 Chromium，指向全新 8013 实例）：

```
19/19 通过；页面脚本错误 0，控制台错误 1
```

唯一控制台 400 是脚本**故意提交重复时刻校正**触发的预期响应，页面正确显示失败提示。覆盖：首屏 v1 徽标与 SVG 5 光斑/2 登记渲染；鼠标拖框 `[150,120]→[230,180]` 自动核对出 `09:06:40–10:13:20` 且登记按钮禁用；改填安全位 `[300,180,80,60]` 核对通过并登记“浏览器试挂位 B1”；播放动画时间轴走动、实时徽标出现；表单填入 v2 五测点并提交→v2；待挪清单出现 A-01（09:50:00–10:20:00）与 B1（09:56:40–10:20:00），计数 2；重复时刻校正失败后徽标仍 v2、待挪仍 2；“在图上定位”出现蓝色 halo；**新开第二个浏览器窗口**直接看到同一份 v2 待挪清单且无脚本错误。

关键截图（已随交付放入 `docs/screenshots/`，中文使用文泉驿字体渲染）：

- `docs/screenshots/01-initial-sun-trial-v1.png`：v1 首屏，拖框晒位与时段结果、待挪为 0；
- `docs/screenshots/02-tomove-after-correction-v2.png`：v2 校正后墙面轨迹下移、待挪清单 2 条及时段；
- `docs/screenshots/03-failed-correction-keeps-v2.png`：无效校正红色报错与“仍沿用现行实测 v2”；
- `docs/screenshots/04-second-window.png`：另一窗口看到同一份现行实测。

> 沙箱默认无中文字体/浏览器库，截图环境是在 `/tmp` 下用 Debian bookworm deb 解包的私有库与文泉驿字体凑成的，仅用于本次验证；交付物本身不依赖这些（字体在查看者浏览器中渲染，容器也不需要字体）。

## 4. 未完成项与环境限制（如实说明）

1. **未能在本沙箱实际执行 `docker compose up --build`**：环境中没有 `docker`/`docker compose` 可执行文件、没有 `/var/run/docker.sock`，且无 root/sudo（`apt` 不可用）。已用以下等价手段覆盖容器路径：Compose/YAML 与 Dockerfile 静态校验、入口脚本语法检查、`python -m app.db` 初始化、以及**与 Dockerfile CMD 完全相同的 Gunicorn 参数**启动并通过 health/state/并发走查。在具备 Docker 与 PyPI 网络的机器上执行 `docker compose up --build` 应可直接启动；若构建网络受限，可在 Dockerfile 的 pip 行加内网镜像 `-i`。
2. 浏览器自动化依赖的 Chromium 系统库与 CJK 字体是在 `/tmp` 临时补齐的（未写入交付目录、未改系统）；`scripts/browser_smoke.cjs` 是可选验证脚本，缺 Playwright 时以退出码 2 明确提示，不影响应用与测试。
3. 产品范围按题面收敛，刻意未做：登录/权限与多用户；多面墙/多光斑；跨日时刻与时区；登记删除接口（题面要求原登记保留，待挪为派生视图）；校正历史的一键回滚 UI（历史实测集与测点已完整保留在 SQLite，加回滚接口即可）；待挪清单导出 CSV/打印。
4. 前端动画的实时日晒指示使用与后端同构的轻量几何，仅作演示；任何登记/清单结论均以后端权威计算为准（两套实现的关键数值已被同一组断言与浏览器联动验证）。
5. 本次未执行 git commit（用户未要求）；全部交付为工作区新增文件，`__pycache__`、`*.db*` 已由 `.gitignore` 排除。

## 5. 复现实验一览

```bash
# 后端与算法测试
python3 -m unittest discover -s tests -v

# 启动服务（任选其一）
docker compose up --build                 # 目标环境
WALL_DB=/tmp/demo.db PORT=8000 python3 wsgi.py   # 本地

# 关键流程与并发（另开终端）
python3 scripts/http_flow.py --base http://127.0.0.1:8000
python3 scripts/concurrency_check.py --base http://127.0.0.1:8000
# 浏览器走查（可选）
NODE_PATH=<playwright-node_modules> BASE_URL=http://127.0.0.1:8000 node scripts/browser_smoke.cjs
```

手工体验主线：打开页面即见 v1 演示数据 → 在墙图中部拖框（约 150,120 到 230,180）看到 `09:06:40–10:13:20` 且不能登记 → 改框右下角 `(300,180,80×60)` 核对通过并登记 → 在右侧校正表把 5 行测点改成报告 2.5 的 v2 数据并提交 → 待挪清单出现 A-01 `09:50:00–10:20:00` → 故意把两行时刻改成相同值提交，看到失败提示且页面仍是 v2。

---

# 第二阶段交付：值班员帘控排表（合帘挡晒 · 最短合帘时长）

- 交付日期：2026-12-03（在第一阶段「窗光直晒核对页」同一工程上增量开发，未破坏既有 24 例与 24 步走查）
- 工作目录：`/workspace`；新增 `app/curtain.py`、`app/curtain_routes.py`、`app/static/curtain.js`、`tests/test_curtain.py`、`scripts/curtain_flow.py`、截图 `docs/screenshots/05、06`；改动 `app/db.py`（两张帘控表＋助手）、`app/routes.py`（校正后标记旧表待重排）、`app/__init__.py`（注册蓝图）、`templates/index.html`、`static/app.js`（加载钩子）、`static/styles.css`、`tests/test_api.py`、`README.md`。
- 运行方式不变：`docker compose up --build` → <http://localhost:8000>，从展墙页「帘控排表」面板演示；数据仍在命名卷 `wall-data`（`/app/data/wall.db`）。

## 6. 本阶段需求逐条落实

| 题面要求 | 落实情况 |
| --- | --- |
| 挡住纸本展品直晒，没晒到时尽量留自然光 | 排表以**所选挂位直晒时段并集**为必须合帘区间；目标函数为**剩余合帘总时长最小**。DP 优先在合规间隙拆分合帘块（开帘采光），实测 v2 A-01 单窗最优即精确覆盖 09:50–10:20（1800s，零多余合帘）；v3 双窗在额度/冷却允许时拆成两块（37 分 9 秒＝直晒并集），对比“一整块”1 小时 5 分 43 秒省下 28 分 34 秒采光 |
| 展墙页选要保护的已登记挂位 | 帘控面板多选框来自 `GET /api/positions` 全部已登记挂位（含坐标/尺寸/现行晒况标签），默认全选；后端按 id 去重、校验存在性与数量（≤200），每个挂位用**现行实测**经 `geom.analyze` 重算时段 |
| 填当前时刻、本班最多合帘几次、开帘后至少多久才能再合帘 | 表单三项＋快捷定位首/末测点；API `POST /api/curtain/plans {position_ids, now, max_closes, min_open_gap(秒)}`，服务端严格校验（时刻须在首末测点之间、次数为 0–500 整数、间隔 0–7 天有限数），前端分钟输入 ×60 |
| 班从首测点开始，帘已开，可立即合帘 | 无实际记录时按初始开态处理，第一块合帘不受冷却约束（引擎 `anchor_cooldown=False`）；时间轴与所有时段统一在 `[t_first,t_last]` 实测时钟上 |
| 按现行实测排到末测点，覆盖所选挂位余下所有直晒 | 需求并集裁剪到 `[now, t_last]`（“余下”）；结果含每个所选挂位的完整时段明细与并集片段；独立 `validate_plan` 复核每个片段都被合帘块覆盖，否则引擎自我报错不入库 |
| 剩余合帘总时长最短 | 分组 DP 求精确最优（非贪心）：`dp[k][i]` 枚举末块起点，成本＝块跨度，冷却作为边界约束；300 组随机小实例与暴力枚举最优逐一相等（`tests/test_curtain.py::TestDpAgainstBruteForce`） |
| 按时序记下实际开合 | `curtain_events` 流水表＋`POST /api/curtain/events`（kind/t/note，时刻限班次区间）；前端表单记录后即时更新推导芯片与列表；记录按 `(t,id)` 排序 |
| 续排按实际帘态和最近开帘时刻算，已用次数照扣 | `derive_actual` 扫描流水得 `state(open/closed)`、`used_closes`（每条 close 计数，重复记录也照扣）、`last_open_t/last_close_t`；排表锚点只取 `t≤now` 的记录；OPEN 态首合受“最近开帘＋间隔”约束；CLOSED 态枚举“正在进行的实际合帘块”免费延续前缀（该次 close 已计用过），剩余预算 `max_closes-used_closes` |
| 排不出就说明冲突 | 不可行返回 **409 `SCHEDULE_CONFLICT`**＋结构化 `conflicts`：`NO_CLOSE_BUDGET`（上限 0/次数用尽仍有晒）、`BUDGET_EXCEEDED`（已用超上限）、`COOLDOWN_FIRST_CLOSE`（冷却窗内起晒，附 `earliest_close_t`/`shortfall_seconds`）、`UNSOLVABLE`；前端红色冲突面板逐条中文说明＋错误码；冲突不写排表行 |
| 排表期间仍可校正和记实际开合 | 全部走现有 SQLite WAL＋短事务与多线程 Flask/Gunicorn；校正/记录接口与排表接口独立；实测 948 请求并发校正/查询 0 锁错误，另做 12 并发“记录＋排表＋总览”×4 并发校正混合负载 0 错误 |
| 展示前核对实测与开合记录，依据变了旧表标待重排 | 排表存 `basis_version` 与开合记录 SHA1 指纹；校正成功事务后把所有 current 排表置 `stale`（带 v1→v2 原因）；新增事件把最新排表置 `stale`；`POST /api/curtain/verify-basis` 实时比对并落标记；`GET /overview` 返回 `basis_check`；前端红徽“#N 待重排”＋横幅＋「按最新依据续排」 |
| 记录存入现有 SQLite 卷 | 两张新表建在同一 `WALL_DB`（容器内 `/app/data/wall.db`，命名卷 `wall-data`）；`CREATE TABLE IF NOT EXISTS` 幂等，旧卷启动自动补表；API 测试用同库重建 app 验证帘控数据恢复 |
| Docker Compose 启动、从展墙页演示 | compose/Dockerfile 无需新增依赖（新模块都在 `app/` 与 `app/static/` 内，随 `COPY app ./app` 入镜像）；compose YAML、healthcheck、入口脚本校验通过；沙箱无 docker 守护进程，改用**与 Dockerfile CMD 完全相同的 Gunicorn 参数**＋真实 Chromium 完成端到端验证（见第 8 节限制） |
| 收尾核对、试跑关键流程、说明成果/实测/待补 | 本报告第 7、8 节；测试与走查脚本均可复现 |

## 7. 实现要点

### 7.1 排表引擎 `app/curtain.py`（纯 Python，可独立单测）

- 需求：`union_demand` 复用 `geom.merge_intervals` 对多个挂位时段取并集；`clip_intervals` 裁剪到剩余锚点区间。
- 状态：`ActualState`＋`derive_actual(events, as_of=None)`；`events_signature` 取记录指纹。
- 优化：`_best_partition` 对片段做至多 `budget` 块的 DP（O(K·m²)，K≤min(上限, 片段数)，服务端上限 500），
  同成本优先块数少；`solve_schedule` 分 OPEN（初始豁免／真实开帘冷却锚点）与 CLOSED（枚举实际块前缀 p=0..m，
  p=0 表示立即开帘采光）两条路径，候选按 `(剩余总成本, 新增块数, -p)` 取最优。
- 输出：`blocks`（planned / actual_active，含起止标签、块时长、剩余时长、覆盖片段）、
  `actions`（带序号、合/开、时刻、中文依据、是否消耗次数）、`summary`（最短合帘总时长、计划合帘数、
  剩余预算、直晒合计、`forced_extra_closed`、相对一整块的 `natural_light_saved`）、`protected` 逐挂位时段。
- 防护：`validate_plan` 独立复核覆盖/次数/冷却；引擎自检失败转 `ScheduleConflict`，不会把非法表入库。

### 7.2 后端 `app/curtain_routes.py` + `app/db.py`

- 6 个端点（见 README API 表）；参数错误统一 400＋`errors[]`，冲突 409；JSON 中文不转义。
- `curtain_plans.result_json` 存完整引擎输出；`GET /overview` 一次返回记录、推导态、最新表（含实时 `basis_check`）。
- `routes.correct` 在原子切换版本成功后调用 `mark_curtain_plans_stale`（失败仅记日志，不影响校正主流程）；
  事件写入后调用 `mark_latest_curtain_plan_stale`；`reset_curtain_data` 单事务清空两张帘控表。

### 7.3 前端 `templates/index.html` + `static/curtain.js` + `styles.css`

- 右侧新增「帘控排表」卡片：挂位多选、三项参数、快捷时刻、推导芯片、生成按钮、摘要 chips、动作表、
  逐挂位时段 `<details>`、冲突面板、待重排横幅、实际记录表单与流水、核对/新班按钮。
- 页面下方新增**全宽帘控时间轴卡片**（原生 SVG，viewBox 780×196，随宽度缩放，窄屏横向滚动）：
  测点刻度、当前时刻虚线、直晒并集红带、计划合帘蓝块（合＝实心蓝点／开＝空心点）、
  实际延续紫虚线块、实际记录红/绿「合/开」圆点，均带 `<title>` 悬停说明与图例。
- 校正表单新增「填入 v2 / v3 演示数据」按钮；`app.js` 在 `loadPositions/loadState` 增加
  `renderCurtainPicker/loadCurtainOverview` 钩子（typeof 守卫，curtain.js 后加载也安全）。
- 事件提交后芯片先用响应里的 `derived` 即时更新，再拉总览；记录时刻自动对齐当前时刻输入。
- 新增样式沿用暖纸/靛蓝帘控主色，含 stale 脉冲、冲突码标签、响应式（≤560px 表单/芯片重排）。

### 7.4 演示数据设计（评审可复现）

- v2（既有校正示例）：A-01 单窗 `09:50:00–10:20:00`，适合讲清“精确覆盖、最少合帘”。
- v3（本阶段新增，页面一键填入）：轨迹两次进入 A-01 作用区，得到两段窗
  `09:14:17–09:25:43` 与 `09:54:17–10:20:00`，间隙 1714.3s；同一组数据可演示
  「额度足、间隔 0 → 两块最优（37 分 9 秒）」与「间隔 1800s → 冷却强制合并（1 小时 5 分 43 秒，多合 28 分 34 秒）」。

## 8. 实测结果（均为本沙箱真实执行）

### 8.1 自动化测试

命令：`python3 -m unittest discover -s tests`（Python 3.11.2，Flask 3.0.3；先以 get-pip 引导 pip 并 `--user` 安装依赖）

```
Ran 58 tests in 0.236s
OK
```

- `tests/test_geom.py` 14 例（基线，全保留）。
- `tests/test_curtain.py` 24 例：状态推导/指纹、并集裁剪、单窗精确覆盖、三窗全拆、
  K=2 最优拆分（与暴力枚举对照）、冷却边界（等于间隔可拆、小于强制合并）、
  次数 0/超用/照扣、真实开帘锚点冷却冲突与满足、CLOSED 续排三种形态（晒中开在段末、
  间隙立即开再合、零预算一直合到末段兜底）、v2/v3 真实几何场景，以及 **300 组随机实例
  DP 成本＝暴力最优且通过 `validate_plan`**。
- `tests/test_api.py` 20 例：原 10 例基线流程不变；新增 `CurtainApiTest` 10 例（独立临时库＋
  patch `get_db_path`）覆盖空总览、v1 空表、7 类参数 400、v2 校正自动 stale、v2 A-01 精确表、
  事件记录与 10:00 续排（0 新增合帘/剩余 1200s）、409 两类冲突码与最早合帘时刻、
  verify-basis 一致→变化标记、V3 双窗拆分与冷却合并、同库重建持久化、reset 只清帘控数据。
- `node --check app/static/app.js app/static/curtain.js scripts/browser_smoke.cjs` 全部通过；
  `python3 -m compileall app tests scripts wsgi.py` 通过。

### 8.2 HTTP 关键流程（真实运行服务）

- 新增 `scripts/curtain_flow.py`，对全新库服务（`WALL_DB=/tmp/curtainflow/wall.db PORT=8020 python3 wsgi.py`）：

```
== 帘控排表关键流程走查：http://127.0.0.1:8020 ==
  26 步全部 ✅（页面含帘控面板/curtain.js、空总览、v1 无需合帘、v2 校正旧表 stale、
  A-01 09:50–10:20/1800s/1 次、动作序列、实际合帘记录、10:00 续排剩 20 分且只建议 10:20 开、
  reset、NO_CLOSE_BUDGET 409、COOLDOWN_FIRST_CLOSE 最早 10:18、verify 一致/变化、
  V3 双窗 09:14:17+09:54:17/37 分 9 秒、30 分间隔强制合并多合 28 分 34 秒、历史、参数 400）
== 结果：26 通过 / 0 失败 ==
```

- 基线 `scripts/http_flow.py` 对全新库 8010 实例回归：**24 通过 / 0 失败**（含 v2 待挪 A-01/B1、
  无效校正沿用 v2、原登记保留等），证明增量未破坏既有功能。
- 并发 `scripts/concurrency_check.py`（8011 全新库，948 请求：4 写线程 40 次有效校正＋穿插失败校正，
  12 读线程 300 轮核对/状态/待挪）：

```
持续 2.08s；校正成功 40 次；核对请求 300 次；总请求 948
延迟 p50=25.2 p95=51.5 p99=120.7 max=204.6 ms；最终 v41；错误 0；自洽性异常 0
```

  每次校正后的帘控 stale 标记 UPDATE 未引入锁错误。
- 额外混合负载（`/tmp/curtaindev/mixed_load.py`，未入交付）：12 线程各发
  事件＋排表＋总览，另 4 线程并发校正，**12/12 成功、0 错误、0.15s**；落库 12 条事件
  （6 合 6 开，推导 open/used=6）、12 张排表、版本 v41→v45。
- Dockerfile 同款 Gunicorn（`gunicorn -w 1 -k gthread --threads 8 -b 127.0.0.1:8012 wsgi:app`，
  独立库）：`/api/health` 200、帘控排表 200；`WALL_DB=... python -m app.db` 幂等初始化，
  `sqlite_master` 含 `curtain_events/curtain_plans` 等 6 张表且旧库可重复执行。
- `docker-compose.yml` 经 PyYAML 解析（服务 `wall-check`、`8000:8000`、卷 `wall-data:/app/data`、
  healthcheck 齐备）；`docker-entrypoint.sh` 通过 `sh -n`/`bash -n`；Dockerfile 关键 COPY/CMD 齐备。

### 8.3 真实浏览器走查（Playwright 1.49 + Chromium 131 / build 1148，无头）

扩展 `scripts/browser_smoke.cjs` 新增 7 组帘控断言后，对全新 8013 实例（v1 种子）完整跑通：

```
26/26 通过；页面脚本错误 0，控制台错误 2
```

控制台 2 条 4xx 是脚本**故意触发**的负向流程（重复时刻校正 400、次数 0 排表 409），
页面均正确显示错误/冲突，无未捕获异常。帘控段覆盖：面板与 3 个挂位复选框渲染、
只选 A-01 排出 `09:50–10:20 / 30 分 / 1 次`、时间轴 SVG 与合/开徽标、徽标「排表 #N 现行」、
记录 09:50 合帘后芯片「已合帘·已用合帘 1」、10:00 续排首行动作 `10:20 开帘` 且主指标「20 分 0 秒」、
新班重置后上限 0 弹出含 `NO_CLOSE_BUDGET` 的结构化冲突、恢复参数重排并截图；
原 19 项（拖框核对、登记闸门、v2 校正、失败沿用、定位 halo、第二窗口）全部仍通过。

截图（已放入 `docs/screenshots/`，文泉驿正黑中文渲染正常）：

- `05-curtain-panel-v2.png`：帘控面板全要素（选择器、参数、推导芯片、摘要、动作表、记录区）；
- `06-curtain-timeline-v2.png`：全宽时间轴（红带/蓝块/当前线/刻度/图例精确对齐）；
- 浏览器脚本另在 `/tmp/pwui/shots4/` 留存 `ui-1..ui-7` 全流程截图（未全部入库）。

> 沙箱默认无 Chromium 系统库与中文字体：本次按第一阶段同样办法，把 Debian bookworm 的
> 76 个 deb（含 nss/atk/gbm 等 17 个直接缺失库及递归依赖、fonts-wqy-zenhei）解包到
> `/tmp/chromelibs/root`，以 `LD_LIBRARY_PATH` 启动浏览器；这些私有库与 Playwright 均在
> `/tmp`，**未写入交付目录、未改系统**；应用本身与容器镜像不依赖它们（容器内是 python:3.12-slim
> 运行 Flask，浏览器只在评审者机器上）。

## 9. 未完成项与环境限制（如实说明）

1. **本沙箱仍无 `docker`/`docker compose` 可执行文件与 daemon（无 root）**，未字面执行
   `docker compose up --build`；已用以下等价手段覆盖容器路径：compose/Dockerfile/入口静态校验、
   `python -m app.db` 建表（含新表幂等迁移）、**与 Dockerfile CMD 逐字相同的 Gunicorn 参数**
   启动并通过 health/排表/并发，以及真实 Chromium 端到端走查。在有 Docker 与 PyPI 网络的机器上
   `docker compose up --build` 应可直接启动；本阶段**未新增任何 pip 依赖**，镜像构建内容仅多了
   随 `COPY app ./app` 进入的 `curtain.py/curtain_routes.py` 与 `static/curtain.js`。
2. 产品范围按题面收敛，刻意未做：登录/多用户与权限；多面墙/多套帘或分挂位独立帘；
   跨日/真实墙钟时区（当前时刻与事件时刻统一使用实测 `HH:MM:SS` 时钟，限定首末测点区间）；
   开合记录的编辑/删除（流水按追加设计，可用「开始新班」清空）；实际动作与计划动作的逐条
   符合度打分（依据核对目前到版本＋指纹级，页面并排展示动作表与记录供人工核对）；
   排表导出/打印；帘控相关的容器化浏览器 CI。
3. DP 在极端输入（数百片段×500 次上限）下复杂度上界为 O(K·m²)，当前服务端把次数上限封到 500、
   测点数 ≤500，演示数据规模 m≪10；若未来接长班次需再做贪心/图优化。
4. 按惯例本次**未执行 git commit**（用户未要求）；工作区保持基线归档后的改动状态，
   `__pycache__`、`*.db*` 由 `.gitignore` 排除。新增/修改文件清单见本次收尾核对输出。

## 10. 复现命令（帘控部分）

```bash
python3 -m unittest discover -s tests -v          # 58 例
WALL_DB=/tmp/curtainflow/wall.db PORT=8020 python3 wsgi.py &
python3 scripts/curtain_flow.py --base http://127.0.0.1:8020   # 26/26
WALL_DB=/tmp/wallui/w.db PORT=8013 python3 wsgi.py &
NODE_PATH=/tmp/pwui/node_modules \
LD_LIBRARY_PATH=/tmp/chromelibs/root/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/root/lib/x86_64-linux-gnu:... \
BASE_URL=http://127.0.0.1:8013 node scripts/browser_smoke.cjs  # 26/26（无浏览器环境时脚本退出码 2 明确提示）
docker compose up --build                          # 目标环境（本沙箱无 docker）
```

