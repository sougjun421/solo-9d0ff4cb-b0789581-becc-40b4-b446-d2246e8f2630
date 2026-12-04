# 虚拟闪存卷 · SSD 在线回收（GC）模拟器

用 Flask + SQLite 实现的虚拟闪存转换层（FTL），用来观察频繁改写后在线回收
需要额外搬迁多少页、擦除哪些块。

## 卷几何与规则

| 项目 | 取值 |
| --- | --- |
| 擦除块 | 6 个（B0~B5） |
| 每块物理页 | 4 页（全卷 24 个物理页 PPN0~23） |
| 开放逻辑页 | 16 个（LPN0~15） |
| 空白页底线 | 平时至少保留 4 个空白页 |

核心规则（与需求逐条对应）：

1. **写过的物理页不能原地改写**：主机写一律落到空白页（out-of-place），
   旧物理页立即标记为 `INVALID`，只有所在块被整块擦除后才回到 `FREE` 可再用。
2. **4 空白页底线**：回收空闲时，若写完会使空白页少于 4，则拒绝写入并保留原值。
3. **回收选块**：点击回收时自动挑选含失效页的块，失效页最多优先、同数取块号最小。
4. **逐页推进**：每次点击只处理回收块内一个物理页——有效页搬迁、失效/空白页跳过；
   4 页全部处理完后进入独立的擦除检查步骤，**确认块内没有有效页才允许整块擦除**。
5. **块外分配**：回收期间，搬迁写和主机新写都只能使用回收块之外的空白页。
6. **回收中写入准入**：设回收块剩余有效页数为 V、块外空白页数为 F。
   - 改写外部 LPN 需要 `F >= V+1`（V 页搬迁 + 1 页新写）；
   - 改写本块 LPN（其旧有效页就在回收块）需要 `F >= V`（该写同时消掉一个待迁页）；
   - 不满足则拒绝，原物理页与逻辑内容保持不变，统计计数也不增加。
7. **读回最近成功写入**：读取沿 LPN→PPN 映射取当前 VALID 页内容，被拒绝的写不影响读值。
8. **重启续跑**：所有页状态、映射、回收进度（回收块、下一处理位置）、统计和日志都在
   SQLite 中；进程或容器重启后自动恢复未完成的回收。
9. **统计**：页面显示主机写页数、搬迁写页数、各块擦除次数（另含总擦除、空白页数）。
10. **原子卷切换（复位 / 载入样例）**：复位与两个样例载入统一走 `switch_volume(kind)`，
    「清空旧表 → 重建 6 块 24 页骨架与计数/GC 初始行 → 写入样例」全部在
    **同一个 `BEGIN IMMEDIATE` 事务**内完成，最后才 `COMMIT`。
    - 提交前若业务报错、SQL 出错或进程被杀死，事务回滚，**当前生效的旧卷原样保留**
      （包括未完成回收的 `gc_status` 块号与 `next_off`、搬迁计数），重启后可从原进度续跑；
    - 提交是唯一生效点：成功后新卷（带单调递增的 `volume_meta.generation`）一次性完整
      对外可见，之后读写/回收都用新卷，重启打开同一库仍是新卷；
    - 读路径 `read_page()` 与 `state()` 每次在**独立连接的单个读事务（一致性快照）**
      内取数，因此一次刷新返回的页内容、LPN→PPN 映射、计数与 GC 进度永远对应同一份
      已提交的完整卷；切换进行中其他标签页刷新只会看到旧卷或新卷，不会看到半成品，
      也不会再因共享连接上的中间空表报 500。

## 修复的两个网页故障（本次改动）

- **复位时另一个标签页刷新报错**：旧 `reset()` 先 `DELETE` 六张表并 `commit()`，
  再由 `_init_schema()` 分第二步重建；中间存在「库已空、`gc_status`/`blocks` 行缺失」
  的已提交窗口，而所有读请求与写操作共用同一个 sqlite 连接，并发 `state()` 会取到
  `None` 行并抛 `TypeError`（HTTP 500）。现改为单事务原子切换 + 读快照独立连接，
  并给 `/` 与 `/api/state` 加 `Cache-Control: no-store`；前端改为 fetch 提交、
  按钮防重入、失败提示并刷新出保留的旧卷，另有 2.5s 轮询按卷代际/状态指纹自动同步
  其他标签页（正在输入时不强制刷新）。
- **样例载入中途退出留下半个样例、原回收续不上**：旧 `seed_demo_*` 先 `reset()`
  提交空白卷（原 GC 进度被清），随后每条主机写各自提交，进程中途退出就留下部分样例。
  现样例构建在切换事务内以 `commit=False` 复用同一套写入/准入逻辑，中途退出整体回滚；
  已用「第 2 代 demo2 + GC 3 步 → 子进程在第 12 次样例写时 `os._exit(137)` →
  重开库」实测：旧卷 `gc=B0 next_off=3、relocation=1、host_writes=18` 原样保留，
  续跑搬迁 LPN3、擦除 B0，16 个逻辑页内容全部正确。

## 目录结构

```
.
├── app.py              # Flask 路由（网页表单 + JSON API）
├── storage.py          # 虚拟闪存核心：页状态、映射、GC 准入与逐页推进、原子卷切换、快照读
├── templates/index.html# 单页控制台（物理页色块、逻辑页表、日志、操作面板、AJAX/多标签同步）
├── tests.py            # 17 项自测（存储层 15 + HTTP 层 2）
├── verify_fix.py       # 修复验收脚本：HTTP 并发读、SIGKILL 重启续跑、切换中途崩溃回滚、Compose 核对
├── demo.py             # HTTP 演练脚本（两个样例 + 重启续跑）
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

SQLite 表：`blocks`（擦除次数）、`pages`（24 个物理页状态/归属/内容）、
`mappings`（LPN→PPN）、`gc_status`（回收进度，单行）、`stats`（计数）、
`logs`（审计日志）、`volume_meta`（当前卷代际/类型，单行；旧库启动时自动补建并标记 legacy）。

## 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:5000
```

SQLite 数据库放在命名卷 `flash-data:/data/flash.db`，容器重启/重建后数据保留。
容器内用 gunicorn 单 worker + 多线程运行，写操作由进程内 `threading.Lock` 串行化，
因此**不要把 worker 调成多个**（多进程会绕过这把锁）。

### 本地直接运行

```bash
pip install -r requirements.txt
python app.py            # 默认数据库 ./data/flash.db，可用 FLASH_DB 覆盖
```

## 网页与 API

- `GET /`：控制台。绿色=空白 FREE、蓝色=有效 VALID、红色=失效 INVALID；
  橙色边框为当前回收块，`▶ 下一步` 标出待处理物理页；右上角显示当前卷代际
  （`volume.generation`/`kind`）与同步状态。页面脚本以 fetch 调用下列接口，
  成功后整页刷新为最新完整卷；复位/样例切换期间按钮禁用并提示；每 2.5s 轮询
  `/api/state`，发现代际/状态指纹变化且用户未在输入时自动刷新，实现多标签页同步。
  禁用 JavaScript 时所有表单仍按原方式 POST → 302 + flash 工作。
- `POST /write`（表单字段 `lpn`,`content`）：主机写；加头 `Accept: application/json` 返回 JSON。
- `POST /read`（字段 `lpn`）：读回最近成功写入内容（走一致性快照）。
- `POST /gc`：回收推进一步（空闲时先自动选块）。
- `POST /demo/1`、`POST /demo/2`：原子载入演练样例（失败回滚、原卷保留）；`POST /reset`：原子复位空白卷。
- `GET /api/state`：完整状态 JSON（含 `volume` 代际；所有表来自同一读快照）。
- 非预期服务端错误在 JSON 请求下返回 `500 {"ok":false,"error":...（原卷已保留）}`，
  供网页与脚本解析。

## 演练样例

页面上有两个一键载入的样例，也可用脚本驱动（默认地址可用 `FLASH_BASE` 覆盖）：

```bash
python demo.py --case 1   # 全失效块：B0/B1 各 4 个失效页，回收零搬迁直接擦除
python demo.py --case 2   # 混合块：B0 含 2 失效 + 2 有效页，回收需搬迁 LPN2、LPN3
```

重启续跑演练：

```bash
python demo.py --case 2 --stop-after 3   # 回收做 3 步后停下
docker compose restart                   # 或重启 python 进程（DB 文件保留）
python demo.py --resume --case 2         # 从下一物理页继续到擦除完成
```

## 自测与实测结果

### 单元/集成自测

运行：`python -m unittest -v tests.py`（共 **17 项**：存储层 15 + HTTP 层 2；
未安装 Flask 时自动跳过 HTTP 层，存储层用例仅依赖标准库）。

新增的回归用例（`test_12`~`test_15`）直接针对本次故障：

- `test_12_switch_failure_preserves_old_volume_and_gc`：样例 2 回收 3 步
  （`gc=B0 next_off=3、relocation=1`）后，在切换事务的样例写入中途注入异常，
  断言事务回滚、旧代际 demo2 与 GC 进度/计数/页状态完整，且同一连接可继续
  搬迁 LPN3 并擦除 B0；
- `test_13_successful_switch_persists_across_restart`：成功切换后代际 1→2→3
  单调递增，关闭并重新打开同一 DB（模拟重启）后仍是新卷，复位后为第 3 代空白卷；
- `test_14_concurrent_snapshot_reads_during_switches`：5 个读线程持续
  `state()` 并校验「空白计数=实际 FREE 页数、每个映射指向 VALID 且 lpn/内容
  一致、mappings 与 lpns 一致、GC 字段合法、代际合法」，主线程循环 50 次
  复位/样例切换，零不一致；
- `test_15_concurrent_read_page_during_switch`：4 线程在 60 次 blank/demo2
  切换风暴中并发 `read_page`，无底层异常/错位数据，风暴结束后最终卷读值与快照一致。

本环境实测（Python 3.11.2 + Flask 3.1.3 + Werkzeug 3.1.9，2 CPU 配额沙箱）：
`Ran 17 tests ... OK`，全套约 14s。

### 修复前复现（基线代码，留档）

- 并发复位竞态：6 个读线程对 400 次 `reset()` 循环刷新 `state()`，修复前
  **6 个读线程全部在首次读取即抛 `TypeError: 'NoneType' object is not
  subscriptable`**（`storage.state` 取到复位中间缺失的 `blocks/gc_status` 行），
  对应网页另一个标签页刷新得到 500。
- 中途退出留半个样例：先构造「demo2 + GC 3 步（B0 next_off=3、reloc=1）」旧卷，
  再按旧逻辑 `reset()` 后写 10 条样例并 `os._exit(137)`；重开库得到
  `gc=idle`、`mappings=10`、`VALID=10/FREE=14`、`host_writes=10` 的半个样例，
  原回收进度已随 reset 提交被清除。

### 修复后端到端验收：`python verify_fix.py`

脚本自动拉起服务并执行四个阶段（报告同时写入
`/tmp/flash-verify/verify-report.txt`，可用 `VERIFY_WORKDIR` 改目录、`--quick`
缩短压测）。本环境实测 **4/4 PASS**：

1. **HTTP 并发读取 vs 切换**（gunicorn，Dockerfile 同款命令
   `--workers 1 --threads 8 app:app`，10 读线程 × 18s，主控每 50ms 轮发
   `/reset`、`/demo/1`、`/demo/2`、`/gc`、`/write`）：
   `/api/state` 快照校验通过 **913 次、不一致 0**；`GET /` 237 次全部 200；
   `/read` 成功 241 次、切换到空白态的业务 409 共 164 次（正确行为）、异常 0；
   主控动作成功 50 次、业务 409 0、**5xx 0、连接异常 0、读线程异常 0**。
   （修复前同场景在存储层即出现 500。）
2. **SIGKILL 重启续跑（真实 HTTP）**：单进程服务载入样例 2 并回收 3 步后
   `kill -9`，用同一 DB 重启：`gen=2 kind=demo2 gc={active:true,block_id:0,
   next_off:3} host=18 reloc=1` 完整恢复；续跑一步搬迁 LPN3→PPN19、再一步
   擦除 B0（erases=1、relocation=2），16 个 LPN 经 `/read` 逐一比对全部正确。
3. **切换事务中途进程退出**：子进程在原子切换到 demo1 的第 12 次样例写时
   `os._exit(137)`（退出码 137）；重开库核验仍为第 2 代 demo2、
   `gc=B0 next_off=3`、`host=18/reloc=1`，随后续跑 `["relocated","erased"]`，
   16 个逻辑页内容全部正确。
4. **Docker Compose 配置**：本沙箱无 Docker 引擎（无 `docker`、无
   `/var/run/docker.sock`），已用 PyYAML 核对 `docker-compose.yml`
   （build=`.`、`5000:5000`、`FLASH_DB=/data/flash.db`、命名卷 `flash-data`），
   并以 Dockerfile 中完全相同的 gunicorn 命令完成阶段 1 的等价运行。

### 原网页演示（本地按 Compose 等价方式启动）

用 `python -m gunicorn --bind 127.0.0.1:5050 --workers 1 --threads 8 app:app`
（`FLASH_DB=/tmp/flash-demo/flash.db`）启动后实测：

- `GET /` 200（24.6KB），页面含卷代际徽标、同步状态点、AJAX 表单与轮询脚本；
  JS 通过 `node --check` 语法校验。
- 无 JS 表单回退：`POST /reset` 返回 302 → `/`，会话 flash 显示
  「已复位为空白卷（原子切换完成）」；连续两次 JSON 复位后
  `volume.generation` 1→2→3，空白页 24、GC 空闲。
- `python demo.py --case 1`：B0 四页失效依次跳过（步骤 1~4），步骤 5 擦除 B0
  （擦除计数 1、空白页 4→8、搬迁 0），随后 B1 同样可擦。
- `python demo.py --case 2 --stop-after 3`：跳过 PPN0/PPN1、搬迁
  LPN2 PPN2(B0)→PPN18(B4)，停在 `next_off=3`，与重启续跑脚本衔接。
- 120 个并发 `GET /` 全部 200；gunicorn 日志无 Traceback/500。
- 另用 Flask test client 注入异常验证：`/api/state` 与 `/` 在服务端异常时
  返回可解析的 500 JSON；HTTP 层强制切换中途失败后，状态仍是旧的
  第 2 代 demo2、`gc=B0 next_off=3`。

### 既有业务规则回归（仍全部通过）

1. **回收中改写**（`test_05/06` + HTTP 复现）：样例 2 回收 B0 至仅剩 LPN3 有效、
   块外空白页耗尽到 1 时，改写外部 LPN5 返回 409「需求 2 个，仅 1 个」且原值不变；
   改写块内 LPN3 受理（需求降为 1），落点在回收块外，随后完成跳过与擦除。
2. **空间不足**（`test_03/11`）：20 次主机写后空白页=4，第 21 次写被 409 拒绝、
   原值读回不变、计数不增；回收擦除全失效块后空白页回到 8，同一写入重新受理。
3. **重启续跑**（`test_07` + 上述 verify 阶段 2/3 真实杀进程复现）：状态与计数
   持久化，重启后从 `next_off` 继续到擦除完成，16 个逻辑页内容全部可读且正确。
4. **搬迁量与擦除统计**：样例 2 完整回收搬迁 2 页、B0 擦除 1 次；样例 1 两个
   全失效块各 4 步跳过 + 1 步擦除，搬迁 0、两次擦除分别记在 B0、B1。

## 设计说明与余项

- 卷切换采用「单事务整卷重建 + 提交点生效」而非表级 rename：复位/样例的数据量很小
  （24 页 + 16 映射 + 日志），一个事务内重建最简单且对崩溃/错误天然原子；读路径用
  独立快照连接保证多表同版本。切换期间写锁（app 层 `write_lock` + 存储层
  `RLock`）会把切换与其他写串行化，切换事务本身为毫秒级（实测样例 2 重建约
  2~15ms，极端并发读风暴下因 2 CPU 配额与线程调度会变长，但不产生错误）。
- 回收期间允许空白页瞬时低于 4：此时分配受更严格的「保证剩余有效页迁完」准入约束，
  擦除完成后即恢复 4 页底线；这是 GC 腾空间的正常瞬态，已在 UI 与日志中区分
  「当前空白页」和「回收块外空白页」两个指标。
- 选块为贪心策略（失效页最多优先），未实现磨损均衡/冷热分离；块擦除次数已展示，
  可作为后续加入均衡策略的输入。
- 页内容按单条文本模拟（上限 4096 字符），不模拟 OOB、ECC、写入延迟与并行通道。
- 前端自动同步采用 2.5s 轮询 + 状态指纹整页刷新（未引入前端框架）；轮询在用户
  聚焦输入框时跳过自动刷新。未做真实浏览器多标签的自动化点击录像，JS 已通过
  `node --check` 且页面在 gunicorn 下实测渲染/接口正常。
- **Docker 复核（余项）**：本交付沙箱未安装 Docker 引擎（无 `docker` 与
  `/var/run/docker.sock`），因此未能实际执行 `docker compose up --build`；
  已核对 `docker-compose.yml`/`Dockerfile` 配置，并在本机用 Dockerfile 中完全
  相同的 gunicorn 命令（单 worker、8 线程、`app:app`）完成全部 HTTP 并发、
  杀进程重启与网页/demo 实测。在装有 Docker 的环境中执行
  `docker compose up --build` 后打开 http://localhost:5000 即可按上述步骤演示；
  命名卷 `flash-data` 中的旧库会在启动时自动补建 `volume_meta` 并沿用现有卷。
- 验收脚本 `verify_fix.py` 的阶段 3 用猴子补丁在切换事务内制造硬退出，属于确定性
  崩溃注入；脚本不修改生产代码，可在 CI 中直接运行（依赖仅标准库 + 已安装的
  Flask/gunicorn 用于阶段 1/2 的服务拉起；无 gunicorn 时阶段 1 会启动失败，
  可改用 `python app.py` 手工配合）。
