# 港务耗油核查 · 最少换班翻转分析

Flask + SQLite 的内网审计小工具：上传按时间排列、**最多 14 班**的 CSV 班报（每班含“现用 / 备选”两份**整份**日志，各自填报整数升的加注量与耗油量），录入实测期初/期末存量、舱容量、耗油限额。系统：

1. 按“上班末存量 + 加注量 − 耗油量”逐班续算，检查现用账是否闭合（班末存量不得越出 `[0, 舱容量]`，期末必须恰好等于实测期末存量）；
2. **现用账不闭合则不作超额比较、不做翻转搜索**，只列出越界 / 期末差异；
3. 现用账闭合时，结论口径为 `总耗油 > 限额 → 超额`，否则（含恰好相等）为未超额；
4. 枚举全部 `2^N`（`N≤14`，最多 16384）种“整份二选一”选单，只保留闭合账，找出使结论翻转且**换单数最少**的一套，列出所换班次、翻转后总耗油与逐班存量轨迹；找不到会明确说明；
5. 网页可把现用班报标记为“已核实”（SQLite 留痕，可撤销，撤销也记录时间）；已核实班次在所有方案中强制使用现用；
6. 历史方案入库；核实后，任何使用了这些班次备选的旧方案立即标记 **“已不可用”** 并列出冲突班次，不再作为可用方案展示；仍可用的旧方案会另外标注是否仍是当前最少换班最优解；
7. **轨迹瘦身**：结果 JSON 里的逐班存量轨迹（`baseline.stocks`、`plan.stocks`、`plan.closure.stocks`）只要能由“班报 + 当时选单”逐值还原，落库时就不再逐班存储，改存瘦身标记 `{"__slimmed_stocks__": true}`，读取时按结果内保存的选单实时还原；旧轨迹有任何一点对不上就保留原值。核查页可对单个航次**分批**瘦身旧数据（每批一个事务，某批写入失败整批回滚、保持原样可查、可重试，处理期间其他航次照常保存搜索）；按原方案号仍可打开当时的轨迹。

---

## 一、用 Docker Compose 启动

```bash
docker compose up --build
```

启动后访问：

- <http://localhost:8000>
- <http://localhost:5000>（同样映射到容器 8000，照顾使用 Flask 默认端口习惯的检查方）

SQLite 数据库保存在命名卷 `audit-data` 的 `/data/audit.db`，容器内 `AUDIT_DB=/data/audit.db`。`docker-compose.yml` 自带 `/healthz` 健康检查。

> 若 8000/5000 被占用，改 `docker-compose.yml` 的 `ports` 左侧宿主机端口即可。

### 不用 Docker 的本地试跑

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 方式 A：gunicorn（与镜像内命令一致）
AUDIT_DB=./data/audit.db gunicorn -b 127.0.0.1:8000 wsgi:app

# 方式 B：Flask 自带服务器
python wsgi.py            # 监听 0.0.0.0:8000
# 或 flask --app app run --port 5000
```

跑测试：

```bash
.venv/bin/python -m pytest tests/ -q
```

---

## 二、30 秒试用路径（网页自带示例）

首页右侧“② 没有数据？先试这份班报” → **“一键载入并试跑”**，参数会自动填好：

- 期初 1000 L、期末 720 L、舱容 2000 L、限额 1650 L。

这份 5 班示例是专门设计的，演示效果：

| 操作 | 结果 |
| --- | --- |
| 载入后 | 现用账闭合；总耗油 **1780 L > 1650 L**，结论“耗油超额” |
| 点“枚举全部 32 种选单…” | **至少换 1 张：第 3 班 → 备选**；总耗油降到 **1630 L ≤ 1650 L**，结论翻转为“未超额” |
| 在第 3 班行点“标记已核实”（暂不重新搜索） | 旧方案 #1 立即显示灰色 **“已不可用”**，并注明“第 3 班现用班报已核实……” |
| 再次搜索 | 第 3 班被强制现用，新的最少方案为 **换 2 张：第 1、4 班**，总耗油同样为 1630 L；新方案标“当前可用·仍是最少换班最优解”，旧 #1 仍标“已不可用” |
| 再核实第 1 班后搜索 | 明确显示 **“找不到结论相反的闭合账”**；方案 #1、#2 均为“已不可用” |

另有“**现用账不闭合示例（4 班）**”一键载入：第 2 班现用班末存量 950 L 超过舱容量 800 L，页面只给不闭合诊断并写明“按规则不作比较”。

首页和导航栏都可下载 `sample_shifts.csv`（即 `app/assets/sample_shifts.csv`）。

---

## 三、CSV 格式

推荐 UTF-8（带 BOM 也可），每行一班、**按时间先后排列**，最多 14 行数据：

```csv
班次,时间,现用加注量,现用耗油量,备选加注量,备选耗油量
1,08:00,400,300,250,250
2,12:00,200,400,200,420
...
```

- 四个油量值都必须是**非负整数升**（小数、空值、负数会报具体行号错误）；
- `班次`、`时间` 列可选，仅用于展示；行顺序即时间顺序，程序不重新排序；
- 表头做了常见别名兼容：`cur_refuel/cur_consume/alt_refuel/alt_consume`、`current_* / active_* / alternative_*` 等中英文写法；
- 也兼容“现用/备选”长表（`班次,日志类型,加注量,耗油量`，每班两行）以及 4/5/6 列无表头位置兜底；
- 中文 Windows 导出的 GB18030/GBK 文件可自动解码。

---

## 四、核查口径与算法

对班次 `i=1..N`，设期初存量 `S0`，第 `i` 班整份选择 `x_i∈{现用,备选}`，对应加注 `R_i(x_i)`、耗油 `C_i(x_i)`：

```
S_i = S_{i-1} + R_i(x_i) − C_i(x_i)
闭合 ⇔ 对所有 i：0 ≤ S_i ≤ 舱容量，且 S_N = 实测期末存量
```

- 越下界报“小于 0”，越上界报“超过舱容量”，逐班列出；
- 期末不等时给出计算值 / 实测值 / 差值；
- 最优方案选择键为 `(换单数, 所换班次编号元组字典序)`，因此结果稳定可复现；同换单数的并列方案数也会展示；
- 已核实班次对应 bit 在枚举前直接屏蔽；
- 全部组合仅 `2^14=16384`，无需第三方求解器；整数参数走 `int` 快速运算，非整数参数用 `Decimal` 精确比较。14 班满配单次搜索实测约 **0.2 s**。

---

## 五、页面路由与 JSON API

页面（服务端渲染，无外部 CDN 依赖）：

| 方法 & 路径 | 作用 |
| --- | --- |
| `GET /` | 新建核查（参数 + 文件/粘贴文本）、示例、历史列表 |
| `POST /cases` | 上传 CSV 创建核查（表单） |
| `POST /cases/demo/<sample\|unclosed>` | 一键载入内置示例 |
| `GET /cases/<id>` | 核查详情：闭合检查、基准结论、班报/核实、搜索、旧方案 |
| `POST /cases/<id>/verify` | 标记/撤销核实（表单字段 `pos` 为 0 基序号，`action=verify\|unverify`） |
| `POST /cases/<id>/search` | 按当前核实状态搜索并保存方案 |
| `GET /cases/<id>/plans/<pid>` | 按原方案号打开当时保存的结果与逐班轨迹（瘦身轨迹读取时还原） |
| `POST /cases/<id>/slim` | 对本航次旧方案与最近一次搜索分批瘦身（表单 `batch_size`，默认 20） |
| `POST /cases/<id>/delete` | 删除核查 |
| `GET /samples/<key>.csv` | 下载示例 CSV |
| `GET /healthz` | 健康检查 |

JSON API：

```bash
# 无状态核算（不落库）；verified 为 1 基班次号
curl -s -X POST http://localhost:8000/api/analyze \
  -H 'Content-Type: application/json' \
  -d '{"initial_stock":1000,"final_stock":720,"capacity":2000,
       "fuel_limit":1650,"verified":[3],
       "csv_text":"班次,现用加注量,现用耗油量,备选加注量,备选耗油量\n..."}'

# 也可直接传结构化 shifts:
# {"initial_stock":..., "shifts":[{"cur_refuel":..,"cur_consume":..,
#   "alt_refuel":..,"alt_consume":..}], ...}
```

```text
GET  /api/cases
POST /api/cases                      # multipart：四参数 + csv_file；或 JSON csv_text/shifts
GET  /api/cases/<id>                 # 基准、当前最优、全部旧方案及 usability
POST /api/cases/<id>/verify          # JSON {"shift_no":3,"verified":true}
POST /api/cases/<id>/search
GET  /api/cases/<id>/plans/<pid>     # 按原方案号读回当时保存的完整结果（轨迹已还原）
POST /api/cases/<id>/slim            # JSON {"batch_size":20}，返回分批处理汇总
```

旧方案的可用性字段：`plans[].usability = {usable, conflicts, conflict_shift_nos}`；
`usable=false` 即“用了已核实班次的备选，不可继续显示为可用”。

**API 返回格式不变**：瘦身只改变落库内容，不改变任何既有接口的返回——`POST .../search`
直接返回内存中的完整结果；`GET /api/cases/<id>` 的 `last_result` 在读取时把瘦身标记
还原为逐班数组，字段与数值与瘦身前完全一致（`case` 对象字段集合也未变）。
即使两次搜索沿用同一方案号（换班集合相同、方案去重），最近一次搜索的
`last_result` 仍自含它当时的核实条件（`verified_positions`）与结果，读取时按结果内
保存的选单还原轨迹，不拿当前核实状态重算；方案号下保存的则是首次搜索时的快照。

---

## 六、代码结构与存储

```text
.
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── wsgi.py                     # gunicorn wsgi:app 入口
├── app/
│   ├── __init__.py             # create_app()、模块级 app、过滤器、建库
│   ├── core.py                 # CSV 解析、闭合核算、最少换班枚举（纯逻辑）
│   ├── storage.py              # sqlite3：cases/shifts/verifications/plans
│   ├── routes.py               # 页面 + JSON API
│   ├── sample_data.py
│   ├── assets/                 # 两份内置 CSV
│   ├── templates/              # base/index/case_detail/plan_detail
│   └── static/style.css
└── tests/                      # 39 个 pytest 用例（核心 + Flask 端到端 + 轨迹瘦身）
```

SQLite 表：

- `cases`：四个参数、原始文件名、最近一次搜索状态/结果 JSON（结果中可还原的逐班轨迹已瘦身）；
- `shifts`：按 `pos` 保存每班现用/备选四个整数；
- `verifications`：核实记录，重复核实 upsert，撤销写 `revoked_at`（保留留痕）；
- `plans`：每次找到的方案（换班列表、总耗油、结论、完整结果 JSON），相同换班集合去重；
  `slimmed_at` 记录瘦身处理时间（`NULL` = 尚未处理，是分批瘦身的处理对象；老库由
  `init_db` 自动 `ALTER TABLE` 补列）。

瘦身存储格式：结果 JSON 中可还原的逐班轨迹替换为 `{"__slimmed_stocks__": true}`，
选单（`closure.choices` / `plan.swaps`）、核实条件、汇总值等全部保留；还原只需
“班报 + 选单 + 航次参数”，与当前核实状态无关。`cases` 表未加列，其
`last_result_json` 是否瘦身靠标记本身判断。

---

## 七、交付前核对与实测结果

**核对方式**：通读全部改动、`python -m compileall app wsgi.py`、跑 pytest、用与镜像相同的 gunicorn 命令起真实 HTTP 服务并用 curl 走完整网页/API 流程（含一次分批瘦身与按方案号历史读回）。

**实测环境**：Linux x86_64，Python 3.11.2，Flask 3.1.3，gunicorn 27.0.1，pytest 9.2.0（沙箱内无系统 pip，使用 `python -m venv --without-pip` + get-pip 引导的 `/workspace/.venv`；该目录不进镜像、已被 `.gitignore` 忽略）。

1. **单元/端到端测试：`39 passed`**（`pytest tests/ -q` 全绿，约 3 s），覆盖：
   - 既有 25 项：示例基准闭合/超额、最优解与核实约束、不闭合不比较、14 班上限、CSV 各形态、页面与 API 全流程；
   - 新增 14 项（`tests/test_slim.py`）：瘦身/还原逐值一致（含非整数轨迹的字符串形式）、对不上保留原值、缺 `choices` 时按 `swaps` 还原、未找到方案的 baseline 轨迹也可瘦身；新搜索落库即瘦身而搜索/详情 API 返回完整轨迹、`case` 字段集合不变；旧方案分批瘦身（批次划分、`slimmed_at` 标记、重跑为空）、对不上的旧轨迹保留原值、**写失败整批回滚且可重试**、瘦身期间其他航次照常搜索保存、同一方案号沿用时最近一次搜索保留自己的核实条件、老库 `ALTER TABLE` 迁移。
2. **真实 gunicorn + 临时 SQLite 的 curl 黑盒走查**（2 worker，脚本见交付说明）：
   - 既有流程全绿：示例载入、“至少换 1 张：第 3 班”、核实后旧方案“已不可用”、再搜索“第 1、4 班”、再核实后“找不到结论相反的闭合账”；
   - 搜索后直查 SQLite：`plans.result_json` 与 `cases.last_result_json` 中三份轨迹均为 `{"__slimmed_stocks__": true}`，选单/`verified_positions` 保留；
   - `GET /api/cases/<id>` 的 `last_result` 还原为 `[1100,900,1150,800,720]`，`case` 字段集合与瘦身前一致；
   - 手工插入 3 条旧方案（完整轨迹、`slimmed_at=NULL`）→ `POST /api/cases/1/slim {"batch_size":2}`：分 2 批处理 3 条、9 份轨迹全部瘦身、`remaining_plans=0`，重跑 `processed=0`；
   - 按原方案号读回：`GET /api/cases/1/plans/4` 轨迹逐值一致，页面 `/cases/1/plans/4` 显示“当时的逐班闭合轨迹”与“轨迹已瘦身”；
   - 核实第 3 班→搜索→再核实第 2 班→搜索：两次沿用同一方案号，`last_result.verified_positions=[1,2]`（最近一次自己的条件），方案号下快照仍为 `[2]`（当时的条件）；
   - gunicorn 错误日志无 traceback。
3. **性能**：14 班满配全枚举平均约 **0.2 s/次**；瘦身/还原为 O(班数) 重算，详情页响应仍在几十毫秒级。
4. `docker-compose.yml` 已用 PyYAML 解析校验；Dockerfile 基于 `python:3.11-slim` + `pip install -r requirements.txt` + gunicorn `wsgi:app`，与本地实测命令一致。

---

## 八、未完成项 / 限制（如实说明）

1. **本交付沙箱内没有 docker / dockerd / podman，也没有 `/var/run/docker.sock`**，因此 **未能在本机实际执行 `docker compose up --build`**。已完成的替代验证是：YAML 解析通过、Dockerfile 命令与已实测的 gunicorn 启动方式一致、依赖在 Python 3.11 虚拟环境中全部安装并测试通过。首次在有 Docker 的环境构建时仍建议人工跑一次 `docker compose up --build`。
2. 环境中没有无头浏览器，未做截图像素级视觉核对；页面正确性通过 Flask 测试客户端断言与真实 HTTP 抓取的关键文案/徽章 grep 验证。
3. 轨迹还原依赖“班报与航次参数不变”：当前应用没有修改班报/参数的入口，因此还原恒定成立；若将来开放编辑，需先把被瘦身轨迹恢复为逐班落库再允许改数。
4. 瘦身以“轨迹”为粒度保留原值；单条方案 JSON 损坏时按“保留原值”处理并计入 `plans_kept`，不会拖垮同批其他行，但该条永远不会被瘦身（剩余数可能因此不为 0，属如实呈现）。
5. 按任务范围未做登录鉴权、多租户与 CSRF 防护；SECRET_KEY 在 compose 中给了默认值，正式内网部署请通过环境变量覆盖，并置于反向代理/鉴权之后。
6. CSV 没有官方固定 schema，解析器按题目语义做了常见中英文/长表/位置兜底；若审计方实际模板表头非常特殊，可能需要在 `app/core.py` 的别名表中增补列名。
7. 搜索为精确暴力枚举（14 班内瞬时完成）；若将来放宽班数上限，需要改为带约束的动态规划/搜索算法。
8. 核实“撤销”会保留 `verifications` 行并写 `revoked_at`，页面只展示当前有效核实状态；暂无独立的审计时间线页面（数据已留存，可直接查库）。
