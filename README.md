# 单面展墙 · 窗光直晒核对页

纸本展品上墙前，布展员用本页核对**挂位什么时候会被窗光直晒**；展出期间，值班员用本页**排帘挡晒**——挡住直晒的同时，没晒到时尽量留自然光。

- 录入矩形光斑的**宽、高**，以及各测点的**时刻**与光斑**左上角坐标**；
- 光斑在相邻测点之间**匀速直线移动**，只核对**首末测点之间**；
- 在墙面图上**拖动框选矩形挂位**，列出全部**直晒时段**；**仅边线/角点接触（擦边）不计**；
- 登记闸门：**只收按入账时现行实测全程不晒的位置**，晒到的位置返回 422 且不入库；
- **校正**整组提交新实测，原子切换版本；校验/提交失败则**沿用原实测**，历史实测集保留；
- **待挪清单**按**同一份现行实测**从全部原登记实时派生，列出需要挪的位置与直晒时段，**原登记保留**；
- **值班排帘**：在展墙页勾选要保护的已登记挂位，填当前时刻、本班最多合帘次数、
  开帘后至少多久才能再合帘；从首测点起班、帘已开、可立即合帘，按现行实测排到末测点，
  **覆盖所选挂位余下的所有直晒且剩余合帘总时长最短**；排不出时明确说明冲突；
- **实际开合记录**：值班员按时序记下实际开合（首条须为合帘、开合交替、时刻递增），
  续排按实际帘态与最近开帘时刻计算，**已用合帘次数照扣**；
- **待重排**：排表后实测被校正或开合记录有更新，旧排帘表自动标为「待重排」；
- 校正提交是 SQLite WAL 短事务，**提交期间另一窗口仍可查询/试挂**；
- 技术栈：Flask + 原生 SVG/JS 单页 + SQLite + Docker Compose。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
```

启动后浏览器打开 <http://localhost:8000>。

- 数据保存在命名卷 `wall-data`（容器内 `/app/data/wall.db`），`docker compose down`
  后再 `up`，实测校正与登记仍在；`docker compose down -v` 才会删除数据卷。
- 容器内置健康检查 `GET /api/health`。
- 首次启动会自动写入一套演示实测（v1，09:00–10:20，光斑 120×80 cm 沿左下→右上）
  和两条全程不晒的初始登记（A-01 右下、A-02 左上），打开即可试挂。

端口可在 `docker-compose.yml` 的 `ports` 调整（默认宿主 8000 → 容器 8000）。

## 本地直接运行（不用 Docker）

```bash
pip install -r requirements.txt          # 或 pip install --user Flask==3.0.3 gunicorn==23.0.0
export WALL_DB=/path/to/wall.db          # 可选，默认 ./data/wall.db
python -m app.db                         # 可选：显式初始化/种子
python wsgi.py                           # Flask 内置服务器，监听 0.0.0.0:8000
# 或生产方式：
gunicorn -w 1 -k gthread --threads 8 -b 0.0.0.0:8000 wsgi:app
```

> 本任务交付环境无 Docker 守护进程，因此 Docker 路线以配置与等价的 Gunicorn 命令
> 实测验证；应用本身在 Python 3.11 + Flask 3.0.3 下完成全部流程验证（见 REPORT.md）。

## 页面操作

1. **实测录入/校正**面板：填写墙宽高、光斑宽高，逐行添加测点（时刻可用
   `HH:MM` / `HH:MM:SS`，坐标单位 cm），点「提交校正（整组生效）」。
   校验错误会逐条列出，页面墙面与清单仍显示原实测。
2. **展墙图**：
   - 琥珀色虚线与方框是各测点的光斑位置和左上角轨迹；
   - 拖动时间轴或点「播放光斑轨迹」可查看任意时刻光斑位置；
   - 在墙面空白处**按住拖出矩形**即完成试挂，自动调用核对；也可在「试挂核对」
     面板手填坐标后点「核对」。
3. 核对结果列出每段直晒的起止时刻与时长；全程无正面积相交时才出现
   名称输入框与「登记挂位」按钮。
4. **待挪清单**实时列出当前现行实测下被晒的已登记位置及时段；点「在图上定位」
   高亮，点「以此位试挂核对」可把该矩形载入试挂面板调整。
5. **值班排帘**面板：
   - 「选择要保护的已登记挂位」默认勾选当前有直晒的挂位（即待挪位），可手动增减；
   - 填**当前时刻**（本班区间内）、**本班最多合帘次数**、**开帘后至少多少分钟才能再合帘**，
     点「生成排帘表」；
   - 结果给出开合动作时序（何时合、何时开）、每段合帘护住哪些挂位、剩余合帘总时长、
     已用/计划/剩余次数；排不出时逐条说明冲突（次数不足 / 开帘间隔不够）；
   - 「最新排帘表」区在依据变化（实测被校正、开合记录有更新）时把旧表标为**待重排**。
6. **实际开合记录**面板：填时刻后点「记合帘 / 记开帘」（首条须为合帘，之后交替、
   时刻递增）；面板实时推导当前帘态、最近开帘时刻与已用合帘次数；「清空」用于
   换班/演示重置。
7. 顶栏版本徽标显示现行实测版本，点击可手动刷新。

## 核对算法

坐标原点为墙面左上角，x 向右、y 向下。第 i 段（测点 `i`→`i+1`）内令
`u=(t-t_i)/(t_{i+1}-t_i)∈[0,1]`，光斑左上角：

```
S(u) = (x_i + (x_{i+1}-x_i)u, y_i + (y_{i+1}-y_i)u)
```

挂位矩形 `H=[hx,hx+hw]×[hy,hy+hh]`，光斑矩形 `R(u)=[Sx,Sx+W]×[Sy,Sy+H]`。
直晒要求四个穿越余量同时严格为正：

```
g1 = (hx+hw) - Sx > 0     g2 = (Sx+W) - hx > 0
g3 = (hy+hh) - Sy > 0     g4 = (Sy+H) - hy > 0
```

每个 `g(u)=a+b·u` 是线性函数，据此求出段内可行开区间（临界点即擦边时刻，
端点只用于标示时段边界），并用区间中点核验重叠面积为正（容差 1e-9 坐标单位，
剔除浮点噪声）。各段区间映射回时间后合并相接/相交段，得到最终直晒时段。
仅首末测点之间参与计算。

## 排帘算法

输入：所选挂位在 `[当前时刻, 末测点]` 内的直晒并集、实际帘态（由开合记录推导）、
最近开帘时刻、本班剩余合帘次数（上限 − 已用）、开帘最小间隔。

1. **归块**：相邻直晒时段间隔 < 开帘最小间隔时，开了也来不及再合，必须并入同一段
   合帘；间隔 ≥ 最小间隔的块间边界可以拆分。
2. **拆分**：每多拆一段就省下该间隔的合帘时长，但多用 1 次合帘；次数不够时，
   优先合并**间隔最小**的边界（各边界节省互相独立，贪心即最优）。
3. **当前已合**：首段可以「保持合帘」（不耗次数，代价是从当前时刻起算），也可以
   「先开帘透光、到点再合」（要求间隔够最小开帘时间，耗 1 次）——两者都算，
   取合帘总时长更短者（并列取耗次数少者）。
4. **冲突**：当前为开态且「最近开帘 + 最小间隔」晚于首个直晒起点，或剩余次数为 0
   而仍有直晒需要新合帘时，返回 409 并逐条说明。

班首无开合记录时为初始开态，可立即合帘（不受最小间隔限制）；晚于当前时刻的
“未来”记录不参与帘态推导。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 单页应用 |
| GET | `/static/app.js`, `/static/styles.css` | 前端资源 |
| GET | `/api/health` | 健康检查（含 SQLite 连通） |
| GET | `/api/state` | 现行实测集（墙/光斑尺寸、版本、测点、核对范围） |
| POST | `/api/check` | 试挂核对：`{x,y,w,h}` → 直晒时段、总时长、是否晒 |
| POST | `/api/positions` | 登记挂位 `{name,x,y,w,h}`；晒位返回 `422 SUNLIT_REJECTED` |
| GET | `/api/positions` | 全部登记 + 按现行实测实时计算的核对结果 |
| GET | `/api/tomove` | 待挪清单（现行实测下 `sunlit=true` 的登记 + 时段） |
| POST | `/api/correct` | 提交校正实测（整组校验 + 原子切换版本） |
| GET | `/api/curtain/events` | 实际开合记录列表；`?now=HH:MM:SS` 时附该时刻推导帘态 |
| POST | `/api/curtain/events` | 登记实际开合 `{t, action}`（首条须 close、交替、时序递增） |
| DELETE | `/api/curtain/events` | 清空开合记录（换班/演示重置） |
| POST | `/api/schedule` | 生成排帘表 `{position_ids, now, max_closes, min_open_seconds}`；冲突返回 `409 SCHEDULE_CONFLICT` |
| GET | `/api/schedule` | 最新排帘表 + 待重排核对（实测版本 / 开合记录依据比对） |

时刻字段接受 `"09:00:00"`、`"09:00"` 或数字秒数（如 `32400`）。
校正/登记的矩形必须完整落在墙内；测点至少 2 个、时刻严格递增、尺寸为正有限数。

### 校正请求示例

```bash
curl -s -X POST http://localhost:8000/api/correct \
  -H 'Content-Type: application/json' \
  -d '{
    "wall_width": 400, "wall_height": 260,
    "spot_width": 120, "spot_height": 80,
    "note": "午后复核实测",
    "points": [
      {"t": "09:00:00", "x": 10, "y": 60},
      {"t": "09:20:00", "x": 70, "y": 90},
      {"t": "09:40:00", "x": 130, "y": 120},
      {"t": "10:00:00", "x": 190, "y": 150},
      {"t": "10:20:00", "x": 250, "y": 180}
    ]}'
```

这套校正会让种子登记 A-01（`280,180,100×70`）在 **09:50:00–10:20:00** 被直晒，
随即出现在待挪清单中。

### 排帘请求示例

```bash
# 保护 A-01（id 1）与 P1（id 3）：09:00 起班，本班最多合 3 次，开帘后至少 10 分钟
curl -s -X POST http://localhost:8000/api/schedule \
  -H 'Content-Type: application/json' \
  -d '{"position_ids": [1, 3], "now": "09:00:00",
       "max_closes": 3, "min_open_seconds": 600}'

# 按时序记实际开合（首条须为合帘）
curl -s -X POST http://localhost:8000/api/curtain/events \
  -H 'Content-Type: application/json' -d '{"t": "09:00:00", "action": "close"}'
curl -s -X POST http://localhost:8000/api/curtain/events \
  -H 'Content-Type: application/json' -d '{"t": "09:20:00", "action": "open"}'

# 续排：已用 1 次照扣，按实际帘态与最近开帘时刻算
curl -s -X POST http://localhost:8000/api/schedule \
  -H 'Content-Type: application/json' \
  -d '{"position_ids": [1, 3], "now": "09:30:00",
       "max_closes": 3, "min_open_seconds": 600}'

# 展示前核对：最新排帘表是否待重排
curl -s http://localhost:8000/api/schedule
```

## 数据模型（SQLite）

- `measurement_sets`：实测集版本（`version` 唯一、`is_active` 现行标记、墙/光斑尺寸、备注、时间）；
  每次校正新增一行并在同一事务内把旧版本 `is_active=0`、新版本 `=1`，历史集永久保留。
- `measurement_points`：属于某个实测集的测点（`seq,t,t_label,x,y`）。
- `positions`：挂位登记（名称、矩形、`meas_version` 入账时的实测版本、登记时间）；
  校正不修改本表，待挪状态由查询时按现行实测派生。
- `curtain_events`：实际开合记录（时刻、`open`/`close`、登记时间），只增不改；
  交替与时序约束在路由层校验。
- `schedules`：每次生成的排帘表（参数快照、所用依据 `meas_version` + `events_last_id`、
  可行/冲突结果 JSON）；「待重排」在读取时按当前依据实时派生，不回写。

连接启用 `PRAGMA journal_mode=WAL`、`busy_timeout=8000`、外键开启；
写事务仅包含插入与标记切换，毫秒级完成。

## 测试与走查

```bash
python3 -m unittest discover -s tests -v     # 几何 14 例 + 排帘算法 20 例 + API 流程 25 例
python3 scripts/http_flow.py --base http://127.0.0.1:8010   # 对运行中的服务走 24 步关键流程
python3 scripts/curtain_flow.py --base http://127.0.0.1:8014  # 排帘 27 步关键流程（+ --check-persist 重启复核）
python3 scripts/concurrency_check.py --base http://127.0.0.1:8011  # 948 请求并发校正/查询
node --check app/static/app.js               # 前端语法检查
# 可选：真实 Chromium 走查（需自行 npm i playwright-core 并 npx playwright-core install chromium）
# NODE_PATH=/path/to/node_modules BASE_URL=http://127.0.0.1:8013 node scripts/browser_smoke.cjs
# NODE_PATH=/path/to/node_modules BASE_URL=http://127.0.0.1:8015 node scripts/browser_curtain.cjs
```

实测输出与交付核对见 **[REPORT.md](REPORT.md)**。

## 目录结构

```
.
├── app/
│   ├── __init__.py        # Flask 工厂
│   ├── geom.py            # 时间解析 + 匀速插值 + 严格相交时段算法
│   ├── scheduler.py       # 排帘规划：归块/拆分/保持或再合 + 帘态推导
│   ├── db.py              # SQLite schema / WAL / 种子 / 原子校正 / 开合记录 / 排帘表
│   ├── routes.py          # 页面与 JSON API、校验、登记闸门、排帘与待重排
│   ├── templates/index.html
│   └── static/{app.js,styles.css}
├── tests/                 # test_geom.py / test_api.py / test_scheduler.py / test_curtain_api.py（59 例）
├── scripts/               # http_flow.py / curtain_flow.py / concurrency_check.py / browser_smoke.cjs / browser_curtain.cjs
├── docs/screenshots/      # 真实浏览器走查截图（含中文渲染）
├── wsgi.py                # Gunicorn/Flask 入口
├── Dockerfile
├── docker-compose.yml
├── docker-entrypoint.sh
├── requirements.txt
├── README.md
└── REPORT.md              # 实现内容、实测结果与未完成项
```
