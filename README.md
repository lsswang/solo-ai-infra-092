# 医疗影像分层稳健一致性校验服务 与 质控复核派单台

医联体质控中心多院区双盲影像阅片一致性核验的可运行交付。针对题目中的三个怪象
给出可验证的工程答案，并内置三组硬指标验收（**当前环境实测 47/47 全部通过**，
完整输出见 [`ACCEPTANCE_REPORT.txt`](./ACCEPTANCE_REPORT.txt)）。

## 一、问题根因（为什么 98% 一致却打出 30 分、合池会掩盖滑坡）

### 1. 旧“常规纠偏一致度算法”就是 Cohen's Kappa，在高度偏斜筛查里必然失真

固定整数对照表（`medqc/scenarios.py: CANONICAL_SKEW_CELLS`，N=100000）：

| 医生A ＼ 医生B | B 异常(正) | B 正常(负) | 行计 |
|---|---:|---:|---:|
| **A 异常(正)** | aa=320 | ab=500 | 820 |
| **A 正常(负)** | ba=850 | bb=98330 | 99180 |
| 列计 | 1170 | 98830 | 100000 |

- 正常片占比 `98330/100000 = 98.33%`（>95%）；
- 两位医生原始一致率 `Po = (320+98330)/100000 = 1973/2000 = 0.9865`（98.65%，>98%）；
- 但机会一致率 `Pe = 0.98029`（两人都几乎只报“正常”，蒙也能蒙对 98%）；
- `Kappa = (Po−Pe)/(1−Pe) = 155203/492703 ≈ 0.3150` —— 旧系统直接拿 Kappa×100
  当质控分，正是**三十分出头的惨淡低分**。这是经典的“Kappa 患病率悖论”：
  极端边际偏斜把 Pe 推高，超额一致相对剩余空间极小；全员同一标签时 Kappa 还会
  因 `1−Pe=0` 退化未定义。

### 2. 合池（整表微权）评估被大科室体量绑架

同一院区叠加一个疑难专科层（N=1000，一致仅 600，`s=3/5=0.60`）：

- 合池微权一致度 = `(98650+600)/(100000+1000) = 397/404 ≈ 0.9827` ——
  上万张普查片把疑难小组 60% 的滑坡彻底掩盖，看起来“优秀免检”；
- 普查层扩大 10 倍后合池分 further 抬到 `9871/10010 ≈ 0.9861`（被体量拽偏）；
  疑难层扩大 10 倍则把合池分拉到 `2093/2200 ≈ 0.9514`。微权分数随体量任意摆动。

## 二、新服务的指标设计（每条不变量都有精确断言）

**分层精确一致率 + 固定定权宏观聚合**：

```
s_k = (aa_k + bb_k) / N_k                 # 第 k 个病种分层的双盲一致率（Fraction 既约）
S   = Σ_k w_k · s_k / Σ_k w_k             # 院区跨层综合一致度
```

- `w_k` 是分层定标权重（默认必填两层等权 `1:1`），**只由分层配置决定，与该层
  阅片总量无关**。任一层同分布扩量 10 倍，`s_k` 不变 → `S` 精确不变
  （场景中恒为 `3173/4000 = 0.79325`，浮点漂移为 0）；
- 标签整体对调只把四格镜像 `(aa,ab,ba,bb)→(bb,ba,ab,aa)`，一致格 `aa+bb`
  不变 → `S` 严格不变；
- 双人彻底一致时 `s_k=1`，故 `S=1`，与正负比例、是否全员单标签无关
  （Kappa 在全员单标签时恰恰退化）；
- 全部分数用 `fractions.Fraction` 整数精确运算，红线比较
  `S < 17/20 (0.85)` 也是精确比较：恰等于 0.85 仍放行；
- **缺任一必填病种分层 → 院区 `comparable=False, score=None`，标记“不可比”**，
  派单台转 `INCOMPARABLE_HOLD`，绝不生拼假分。

官方指标保留 `Cohen's Kappa` 仅作失真对照与诊断输出，不参与裁决。

## 三、数据管线与两条实现路线

原始流水字段：`胶片 ID / 版本序号 / 院区 / 病种分层 / 医生A结论 / 医生B结论`
（结论词表“正常/异常、阴性/阳性、N/P、0/1”等由 `LabelCodec` 归一为 0/1）。

版本纪律（`medqc/engine.py`）：

- 每片只采信 `version` 最大的一版；`version < 当前` → `STALE_VERSION` 丢弃；
  `version == 当前` → `DUPLICATE_RETRANSMIT` 幂等滤除（改判必须携带更高版本）；
- 乱序到达（新先旧后、整流洗牌、随机分批）最终状态与顺序无关；
- 每次采纳维护 `(院区, 分层)` 的 **4 个定标整数交叉频数累加器**；改判先把旧版
  贡献 `-1` 差量回滚、再把新版 `+1` 计入，单条 O(1)；分数查询时才把整数
  累加器按需化简为既约 `Fraction`，并附不可变版本快照供滞后老版本对照。

| 路线 | 实现 | 单条改判刷新实测（本机） | 特点 |
|---|---|---:|---|
| **A（选定）** 常驻整数交叉累加器 + 差量维护 | `medqc/engine.py: ConsistencyEngine` | 中位 **0.006 ms**，p99 0.008 ms，max 0.085 ms（2000 次） | 近瞬时；跨版本差量一致性靠“先回滚旧格再计新格”严格保证 |
| B（对照/独立 oracle）只存每片最新码，改判后院区局部重扫 | `medqc/route_b.py: RescanConsistencyService` | 中位 **1.16 ms**，p99 1.51 ms，max 1.58 ms（300 次，院区约 1.6 万片） | 逻辑最简单；耗时随院区片量线性增长，大科室会吃紧 |

另设**独立有理数基准** `medqc/baseline.py`（直白全量去重 + 重建 + Fraction），
不共享增量逻辑。18 万条整体洗牌切成 82 个随机批次喂路线 A，与基准逐院区、
逐分层比对交叉频数与既约分数，**差异为零**；路线 B 同样零偏差，三条实现互证。

## 四、质控复核派单台（`medqc/console.py` + `medqc/orders.py`）

派单台每次调取服务的 `CampusView(score, comparable, watermark_version/revision, 分层明细)`
与本侧 `CampusEnvironment(设备停机校准锁, 可用主任专家席位数)`，按优先级裁决：

1. 缺必填分层 / 不可比 → `INCOMPARABLE_HOLD`（不可比拒评，不造分不派单）；
2. `S ≥ 0.85` → `EXEMPT_PASS`（免检放行）；
3. `S < 0.85` 且 `calibration_locked=True` → `CALIBRATION_PAUSED`（校准暂停）；
4. `S < 0.85` 且 `available_experts == 0` → `NO_EXPERT_QUEUED`（无专家待排）；
5. `S < 0.85` 且设备未锁、有席位 → `DISPATCH_QC`，签发质控单。

资源状态只作用于本院区；邻院未停机且有空席时独立裁决、照旧派单，互不连坐。

**工单防篡改台账** `WorkOrderStore`：JSONL 只追加 + SHA-256 哈希链
（每条含 `seq/type/payload/prev_hash/hash`）。ORDER 载荷在签发瞬间固化
院区、精确分数 `num/den`、版本序号、红线值、环境、各层 cells 与原因；签出是
独立 SIGNOFF 链事件，不改原单。按单号重开回查始终是签发原貌；任何字段/文件
篡改都会被 `verify()` 捕获并可抛 `TamperDetected`。

验收中的派单台剧本（`medqc/scenarios.py: build_flip_scenario`）：

- C01 改判前 `(99/100 + 9/10)/2 = 189/200 = 0.945` → 免检、无单；
- 40 条 v2 改判把疑难层从 180/200 压到 140/200（四格变为 `(40,10,50,100)`），
  叠加一条 v1 滞后补传被 `STALE_VERSION` 丢弃 → 当前 `S = 169/200 = 0.845 < 0.85`；
- v1 历史快照对照仍判免检（189/200），当前版本翻为派发 `QC-20261211-0001`；
- 单拉校准锁 → 校准暂停；席位占满 → 无专家待排（均不产生工单）；
- 邻院 C02 同为 169/200、未锁、2 个空席 → 照旧签发 `QC-20261211-0002`；
- C03 只有普查层 → 不可比拒评；
- 两单签出王/李主任，落盘重开按号回查原貌一致；内存改字段与改 JSONL 文件
  两种篡改均被哈希链捕获。

## 五、运行方式

```bash
# 一键三组硬指标验收（47 项断言，退出码 0/1），输出同时见 ACCEPTANCE_REPORT.txt
python3 run_acceptance.py

# 仅跑 18 万规模基准（打印 JSON 标记行 @@MEDQC_BENCH@@）
python3 bench_scale.py

# 常规 pytest 套件（18 个用例）
python3 -m pytest tests/ -q

# 叙事演示（Kappa 悖论 + 合池掩盖 + 分层纠偏）
python3 -m medqc demo

# 或用包 CLI
python3 -m medqc accept | bench | demo
```

无第三方依赖（仅标准库；pytest 仅测试需要）。Python ≥ 3.10。

### 程序化 API 示例

```python
from medqc.engine import ConsistencyEngine
from medqc.console import DispatchConsole, CampusEnvironment
from medqc.orders import WorkOrderStore

engine = ConsistencyEngine()
engine.ingest_many(raw_records)          # 自动去重/版本过滤/差量累加
view = engine.campus_view("C01")         # 精确 Fraction 视图
print(view.comparable, view.score, view.score_text())

console = DispatchConsole(engine, store=WorkOrderStore("qc.jsonl"))
decision = console.evaluate(CampusEnvironment("C01",
                            calibration_locked=False, available_experts=3))
print(decision.verdict, decision.order_id)
```

## 六、验收指标与实测对照（本机：1 CPU / Python 3.11 / Linux）

| 硬指标 | 闸门 | 实测（见 ACCEPTANCE_REPORT.txt） |
|---|---:|---:|
| 证明旧 Kappa 在偏斜筛查暴跌 | 落在 ~0.31 | `Kappa=155203/492703≈0.3150`（31.5 分），Po=0.9865 |
| 证明合池被十倍扩量拽偏 | 分数变化且方向异常 | 合池 `397/404→9871/10010`（普查×10，+0.00344）；`→2093/2200`（疑难×10） |
| 新服务高偏斜稳健 | 高一致 | 分层分 `1973/2000=0.9865` |
| 十倍扩量零漂移 | 精确相等 | 三层数据集宏观分均为 `3173/4000` |
| 标签对调不变 | 精确相等 | 综合/分层 Fraction 全部相等，四格镜像 |
| 双人彻底一致给满 1 | 7 种正负比例 | 含 0%/100% 单标签，全部 `Fraction(1,1)` |
| 缺层拒评 | 不造分 | C03/空院区 `comparable=False, score=None` |
| 有理数精确对齐 | 零差异 | 18 万洗牌 82 批 vs 独立基准，差异=无；路线 B 亦零差异 |
| 派单台五项流程 | 全部正确 | 翻红线/老版本对照/锁/席位/邻院/拒评 17 项断言 |
| 工单防篡改 | 篡改可验 | 内存与 JSONL 文件篡改均 `TamperDetected` |
| 18 万全量算完 | ≤ 2500 ms | **约 240–315 ms**（含 18 万条确定性生成） |
| 单条改判刷新 | ≤ 2 ms | 路线 A max ≈ 0.085 ms（p99 ≈ 0.008 ms） |
| 进程峰值空间 | < 128 MB | **VmRSS 采样峰值 ≈ 54 MB**（含路线 B 对照负载） |

> 内存口径说明：基准进程的 128MB 闸门以运行期 `/proc/self/status` VmRSS
> 后台采样峰值为准（反映服务进程自身真实驻留）。验收器从重型父进程
> subprocess 拉起基准时，`getrusage(RUSAGE_SELF).ru_maxrss` 会继承 fork
> 时刻父进程的内核高水位（报告中参考值约 387MB，来自验收器自身构造百万条
> 扩量场景），并非基准服务的占用；直接运行 `python3 bench_scale.py` 时
> 两个口径一致（约 55MB）。

## 七、目录结构

```
medqc/
  model.py      记录/视图/快照模型、标签词表归一、红线与裁决常量
  metrics.py    CrossCounts 整数四格累加器、Kappa(对照)、分层宏观/合池分数、视图构造
  engine.py     路线 A：版本去重 + 差量累加 + 精确视图 + 版本快照台账
  baseline.py   独立有理数基准（全量去重重算）与差异比对
  route_b.py    路线 B：最新码 + 院区局部重扫（对照与互证）
  orders.py     哈希链 JSONL 工单台账（签发/签出/回查/验链/篡改异常）
  console.py    派单台策略状态机与裁决留痕
  scenarios.py  经典悖论表、翻红线剧本、18 万混带流水生成器与乱序分批
  bench.py      规模/时延/内存基准（RSS 采样 + 路线 A/B 计时）
  checks.py     47 项一体化验收检查
  cli.py demo.py __main__.py
run_acceptance.py   验收入口
bench_scale.py      基准入口
tests/test_medqc.py 18 个 pytest 用例
ACCEPTANCE_REPORT.txt 最近一次 47/47 验收完整输出
```

## 八、落地备注

- 核心为纯标准库、单线程确定性实现；若接入真实终端流，可把 `ConsistencyEngine`
  包成常驻服务（每院区一个引擎实例或按院区加锁），`ingest()` 即消息入口，
  `record_snapshot()` 在每个质控批次提交点钉版本，派单台按版本号拉取对照。
- 权重 `weights` 与 `required_strata` 可按医联体质控规范配置化；当前默认
  两个必填层为题目中的“普查大科室 / 疑难专科小组”。
- 哈希链台账的密钥化/HMAC、工单数据库持久化与鉴权可在生产化阶段叠加；
  当前实现提供的是可独立核验的只追加完整性基线。
