# TESTS.md — predicted-predictions-week-01 机器人验证记录

验证时间：2026-12-27 04:00–04:05 UTC（12:00–12:05 CST）v0.2；
**v0.3 更新验证：2026-12-27 04:15–04:30 UTC（12:15–12:30 CST）**。
**v0.4 修补验证：2026-12-27 04:26–04:35 UTC（12:26–12:35 CST）**。
**v0.5 更新验证：2026-12-27 06:42–06:44 UTC（14:42–14:44 CST）**。
**v0.6 更新验证：2026-12-27 06:45–06:50 UTC（14:45–14:50 CST）**。
**v0.8 更新验证：2026-12-27 08:20–08:35 UTC（16:20–16:35 CST），见 §8**。
本地 Python 3.12.3（目标 3.13，代码只用 stdlib、无 3.13 专属语法）。
**全部 dry-run，不下真实订单，未用真实 API key 下单测试。**
唯一联网检查是 Polymarket gamma 公开 API 只读 GET（免 key）与 CLOB
`/price` 只读 GET（免 key，`token_id=` 参数，见 §3）。
**v0.8 的新增测试在仓库外**（`../tests/test_run_live.py`，包装器层测试；
bot.py 与 repo/config.json 一行不改，commit8 保持 b8f704fe，所以不进 repo/tests）。
**v1.0 更新验证：2026-12-27 09:00–09:10 UTC（17:00–17:10 CST），见 §9**。

## 1. 三种运行模式

| 模式 | 命令 | 结果 |
|---|---|---|
| `--check-config` 配置校验 | `python3 bot.py --check-config` | **通过，rc=0，输出 `CONFIG OK`**；坏配置（阈值 0.9、快慢窗口倒置）单测确认被拒 |
| `--dry-run` 全流程模拟 | `python3 bot.py --dry-run`（新鲜 state） | **通过，rc=0**：4 轮后每腿 4 个读数落盘，历史不足不交易（fills=0，orders=0，符合 §4.1） |
| `--dry-run` 端到端开仓 | 76 轮连续 dry-run（同一 state 文件） | **通过**：第 73 轮 d 首次 >0.8%（4.5%），第 74 轮连续确认后开仓；3 腿全部开 batch1，fills=3，tag `mf1.00000000.1798344062/63/64` 单调递增 |
| `--probe` 探针模式 | `python3 bot.py --probe` | **通过，rc=0**：只打印 3 市场×2 时段×2 尺寸矩阵与停手规则，fills=0，零下单 |
| `main.py` 沙箱入口 | 两次运行到不同输出目录 | **通过，rc=0/0**：两次输出与仓库内 `PREDICTED.json` 字节一致（`cmp` 通过） |
| Live 模式无 key | `python3 bot.py`（无 `CT_API_KEY`） | **通过，rc=2**：拒绝运行，`CT_API_KEY is required for live mode` |
| **v0.3 `--dry-run` 重跑** | `python3 bot.py --dry-run`（新鲜 state，2026-12-27 04:19 UTC） | **通过，rc=0**：首轮 3 腿读数落盘、历史不足不交易（fills=0，orders=0）；每腿 `quote_ts` 已记录（3 条） |
| **v0.3 76 轮重跑** | 76 轮连续 dry-run（同一 state 文件） | **通过**：3 腿全部开 batch1，fills=3，tag `mf1.00000000.1798345184/85/86` 单调递增，与 v0.2 轮次一致（第 73–74 轮开仓） |
| **v0.3 `--probe` 重跑** | `python3 bot.py --probe` | **通过，rc=0**：只打印矩阵，fills=0，零下单 |
| **v0.3 `main.py` 重跑** | 两次运行到不同输出目录 | **通过，rc=0/0**：两次输出与仓库内 `PREDICTED.json` 字节一致（`cmp` 通过） |
| **v0.3 Live 无 key** | `python3 bot.py`（无 `CT_API_KEY`） | **通过，rc=2**：拒绝运行 |
| **v0.4 `--check-config`** | `python3 bot.py --check-config` | **通过，rc=0，`CONFIG OK`**（含新增 `basis_halt_hours`） |
| **v0.4 `--dry-run` 重跑** | `python3 bot.py --dry-run`（新鲜 state） | **通过，rc=0**：首轮 3 腿读数落盘、历史不足不交易（fills=0，orders=0） |
| **v0.4 76 轮重跑** | 76 轮连续 dry-run（同一 state 文件，之前另有 1 轮新鲜 dry-run） | **通过**：3 腿全部开 batch1，fills=3，tag `mf1.00000000.1798345752/53/54` 单调递增；每笔模拟成交都进了 `basis_log`（basis 均为 +0.005，violations=0）。开仓在循环第 72–73 轮 = 全局第 73–74 轮，与 v0.2/v0.3 的轮次一致（多出的 1 轮是重跑前那次新鲜 dry-run） |
| **v0.4 `--probe` 重跑** | `python3 bot.py --probe` | **通过，rc=0**：只打印矩阵，fills=0，零下单；打印出 `basis_log` 已有条目 |
| **v0.4 `main.py` 重跑** | 两次运行（`MAKEFUN_BOT_DIR=.`，不同 `MAKEFUN_OUTPUT_DIR`） | **通过，rc=0/0**：两次输出与仓库内 `PREDICTED.json` 字节一致（`cmp` 通过）。注意：`main.py` 不接受位置参数，输出目录走环境变量 |
| **v0.4 Live 无 key** | `python3 bot.py`（无 `CT_API_KEY`） | **通过，rc=2**：拒绝运行 |
| **v0.5 `--check-config`** | `python3 bot.py --check-config` | **通过，rc=0，`CONFIG OK`**（含新增 `halve_market_max_slippage` 0.03、`halve_market_max_spread` 0.02） |
| **v0.5 76 轮 dry-run** | 76 轮连续 dry-run（同一 state 文件，`/tmp/pred-v05-dry/state.json`） | **通过**：3 腿全部开 batch1，fills=3，tag 单调递增；每笔模拟成交都进了 `basis_log`（3 条，violations=0）；每轮都打印 `QUOTES span=0s across 3 legs; readings are non-synchronous…`（dry-run 合成报价同秒，跨度 0 秒属预期；10 秒跨度是 live 现象，单测覆盖） |
| **v0.5 `--probe` 重跑** | `python3 bot.py --probe` | **通过，rc=0**：只打印矩阵，fills=0，零下单；打印出 `basis_log` 已有 3 条目 |
| **v0.5 `main.py` 重跑** | 两次运行（`MAKEFUN_BOT_DIR=.`，不同 `MAKEFUN_OUTPUT_DIR`） | **通过，rc=0/0**：两次输出与仓库内 `PREDICTED.json` 字节一致（`cmp` 通过） |
| **v0.6 `--check-config`** | `python3 bot.py --check-config` | **通过，rc=0，`CONFIG OK`**（含新键 `halve_market_max_slippage_rel` 0.03、`halve_market_min_slippage_pp` 0.005；旧键 `halve_market_max_slippage` 仅作回退） |
| **v0.6 76 轮 dry-run** | 76 轮连续 dry-run（同一 state 文件，`/tmp/pred-v06-dry/state.json`） | **通过**：3 腿全部开 batch1，fills=3，tag 单调递增；每笔模拟成交都进了 `basis_log`（3 条，violations=0）；每轮都打印 `QUOTES span=0s across 3 legs; readings are non-synchronous…`（dry-run 合成报价同秒，跨度 0 秒属预期） |
| **v0.6 `--probe` 重跑** | `python3 bot.py --probe` | **通过，rc=0**：只打印矩阵，fills=0，零下单；打印出 `basis_log` 已有 3 条目 |
| **v0.6 `main.py` 重跑** | 两次运行（`MAKEFUN_BOT_DIR=.`，不同 `MAKEFUN_OUTPUT_DIR`） | **通过，rc=0/0**：两次输出与仓库内 `PREDICTED.json` 字节一致（`cmp` 通过） |
| **v0.5 双边套利重算** | 新鲜 live 实测（`/book` + `/price`，3 市场，18 次调用全 200） | **通过，结论见 §3 末**：买入双边 1.001/1.010/1.001、卖出双边 0.999/0.990/0.999，双边均无套利；旧表作废。详见 `../arb-recalc-20261227.md` |
| **v0.4 `/price` live 核对** | 机器人自己的 `fetch_price_mid`（urllib）对 gamma 真实 token | **通过**：Cuba YES mid 0.1480（bid 0.141 / ask 0.155）、NO mid 0.8520（bid 0.845 / ask 0.859），见 §3 |
| Live 模式占位 commit8 | 代码路径 | live 下 commit8=`00000000` 时 `run_cycle` 直接拒绝交易并记日志（单测外代码审查确认；未用真 key 实测） |

## 2. 单元测试（`tests/test_bot.py`，stdlib unittest，无网络）

命令：`python3 -m unittest discover -s tests`

**结果：69/69 通过，0 失败。**（v0.5 的 63 个全部仍过；v0.6 新增 6 个：/book 排序 4 个、极端价位滑点 2 个。）覆盖：

| 类别 | 数量 | 内容 |
|---|---|---|
| 信号逻辑 | 7 | 均线正/负交叉、历史不足返回 None、阈值边界（d 恰 0.8% 不触发）、连续 2 读确认（含 None 打断）、价格区间过滤 [0.15, 0.85]、极端价位保护（≤0.05/≥0.95 减半） |
| 冻结与熔断 | 7 | `close_only`/`status`/`tradable`/`resolution_status` 四字段各异常均判冻结；日亏 −1% → halt_new、−2% → flatten、−0.5% → ok；连续 3 亏暂停 12h；收尾三分支（盈利全平 / 微亏半平半留 / 大亏全平）+ 截止前返回 none；symbol 生成符合 kit 规则且 ≤64 字符 |
| Tag 与状态 | 5 | tag 正则 `mf1.<8hex>.<n>`、n 单调递增、重启后不重用（落盘重读后 n 更大）、state.json 落盘/恢复（fills=7、价格序列 2 条）、锁文件防重叠（第二实例 acquired=False）、过期锁（700 秒）可恢复 |
| Dry-run 流程 | 9 | 预置上升序列开仓（fills=1、tag 全合规、每轮 ≤1 单）；dry-run 零 POST（全部订单 status=simulated）；冻结腿不开仓且冻结读数不进均线（71 条不变）；历史不足（10 条）不交易；`--check-config` 好/坏；probe 零成交；**补成交检查点**（mock 时间 2026-12-30 13:00、fills=3 → 卖半买回，fills=5，topup_done=1）；**收尾全平**（mock 时间 2027-01-02 19:00、累计盈亏 0 → 全平，final 标志置位）；备用源 >3 读数禁新开仓 |
| **v0.3 价格源** | 4 | `/price` BUY=卖一 0.190、SELL=买一 0.180、mid=0.185（方向单测，mock `http_get_json`）；失败/坏 payload/交叉盘返回 None；`_fetch_prices` 走 `/price`（非 `/book`），mid 0.185、价差 0.01、quote_ts 有记录；时间戳差判定（空/单腿/恰 60 秒 → 不作废，61 秒 → 作废）。**该行方向已在 v0.4 废弃**：断言已按真实记录值改写（见 v0.4 价格方向行） |
| **v0.4 价格方向** | 3 | YES token 真实记录值 BUY 0.001 / SELL 0.002 → mid 0.0015、bid 0.001、ask 0.002；NO token BUY 0.998 / SELL 0.999 → mid 0.9985、bid 0.998、ask 0.999；回归锁：旧倒置映射（ask=BUY、bid=SELL）下这两组报价都算交叉盘会被拦掉，新映射必须接受；URL 断言 `token_id=tok123` 且不含 `tokenID=`；真交叉（BUY 0.190 > SELL 0.180）仍返回 None |
| **v0.4 basis 接线** | 8 | `record_basis` 违规计数 + 正常成交清零；阈值随价差缩放（价差 0.04 → 限 0.03，basis 0.025 不违规、0.035 违规）；连续 2 笔违规立即停手（`halted_until` + `halt_reason="basis halt"`，计数归零）；停手后新开仓被拦、价格止损平仓仍执行（fills=3：2 笔探针 + 1 笔平仓）；1 违规 + 1 正常 → 清零不停手；dry-run 市价模拟成交价 = 参考 mid（basis 0）；live 成交响应无成交价字段 → fills 照计、basis 不记、绝不编造；live `avg_fill_price` 0.53 → basis +0.03、部分成交标记、违规 +1 |
| **v0.5 减半滑点上限** | 4 | mid 不利变动 −8%（>3% 上限）→ 市价重试跳过、不下单、`market_tried` 仍 False、`market_deferred` 置位、不触发熔断；价差 0.05（>0.02 上限）→ 同样跳过；mid 不利变动 −2%（上限内）+ 价差 0.005 → 市价重试正常下单；跳过后价格回落到 −1% → 下轮市价重试下单 |
| **v0.5 报价跨度日志** | 1 | 两腿报价跨度 10 秒 → `last_quote_span_sec` 记 10.0，信号不作废（<60 秒），两腿正常开仓 |
| **v0.6 /book 排序** | 4 | 合成 book（bids 升序、asks 降序）→ 最优价 max(bids)=0.153、min(asks)=0.154、mid 0.1535，`[0]` 是 0.001/0.999 垃圾值；空 book/交叉 book/坏 payload/网络失败均返回 None；URL 用 `token_id=` 不含 `tokenID=` |
| **v0.6 极端价位滑点** | 2 | ref 0.05、mid 0.048（不利变动 0.002 点 < 下限 0.005）→ 市价重试正常下单（旧口径 0.0015 会跳过）；ref 0.05、mid 0.044（不利变动 0.006 点 > 下限）→ 跳过、`market_tried` 仍 False、`market_deferred` 置位、不触发熔断 |
| **v0.3 信号作废** | 3 | 两腿报价差 120 秒 → 不开仓（fills=0）；无 skew 对照 → 两腿都开（fills=2）；报价 skew 下价格止损仍执行（持仓腿平掉） |
| **v0.3 减半兜底** | 2 | 限价未成交 → 2 轮内不重复下单 → 601 秒后市价重试（kind `…-market-retry`、order_type `market`）→ 仍失败则进 `pending_clearance`、且 `halted_until` 仍为 None（不触发熔断、不停全盘）→ 迟成交（持仓缩小）清 pending；2027-01-02 18:30 仍 pending → 标志清空（接受市价计入） |
| **v0.3 收尾结算条件** | 1 | 微亏 −0.5% 分支：结算在截止（2027-01-02T23:47:00Z）之后的腿留一半（qty 3000→1500），结算在截止之前的腿全平 |
| **v0.3 入场门** | 2 | 2027-01-01 12:00 UTC 整点不再开仓；距到期 36h 的腿不开仓、远期腿正常开仓（48h 禁令） |
| **v0.3 补成交/探针计数** | 3 | 检查点无持仓 → fills 不变（3）、topup_done=0；探针单（kind=probe）计入同一 fills 计数器；合计数 20（≥6）→ 检查点不启动补成交 |
| **v0.3 熔断一日一次** | 1 | 日亏 −1.5% 时首轮减半（fills=1、qty 3000→1500、`circuit_halved_date` 置位），同日第二轮不再减半（fills 仍 1） |
| **v0.3 停手范围** | 3 | halt 期间不开新仓；halt 期间价格止损平仓仍执行；halt 期间补成交不启动（fills 不变） |
| **v0.3 tag 计数器** | 1 | n 初值 `int(time.time())`（>17 亿、与当前 epoch 秒差 <5 秒）属正常，不是 bug |

注：tag 初值说明此前只在 TESTS.md 以示例 tag `mf1.00000000.1798344062`
隐含体现，v0.3 已在 README（Orders 条）与本表末行写明。

## 3. 价格源只读验证

- Polymarket gamma 公开 API `GET /markets?...limit=2`：**通**，返回真实市场
  （首条 `Commanders vs. Vikings`，体育市场——正好验证选腿时须排除体育）。
- **v0.3（2026-12-27 04:15 UTC）**：gamma 再取两页（limit=30, offset=30）
  通，拿到未结束市场的真实 token（如 Buttigieg YES token，
  gamma bestBid 0.071 / bestAsk 0.072）。
- **`/price` 浏览器侧只读 GET 未证实也未证伪**：对已结束的体育市场 token
  与未结束的 Buttigieg token，`GET /price?tokenID=…&side=BUY/SELL` 两次
  都返回上游 400（浏览器 fetcher 层拒绝）。这**不能**证明端点已死——
  strategy §4.1 的实测（2026-12-27 12:10 CST，同一 token `/price` 200、
  12 次调用 9.25 秒）用的是正常 HTTP 客户端，而浏览器 fetcher 可能因
  UA/头被拒；也不能证明端点还活着。**提交前必须由协调员用机器人自己的
  urllib 路径（`fetch_price_mid`）实跑一次 `/price` 再确认**；若该路径也
  400，则主源假设崩了、须立即停手上报。代码侧已按 strategy v0.3 写死：
  `/book` GET、`books` POST 在代码里已无任何调用点（grep 0 命中），
  `/price` 解析与 BUY/SELL 方向由单测覆盖（mock 响应）。
- **v0.4（2026-12-27 04:27–04:29 UTC）：`/price` 已用机器人自己的 urllib
  路径实跑确认，上一条的待确认项关闭。** 发现并修掉一个新 bug：代码原用
  的参数名 `tokenID=` 会被服务端以 400 `{"error":"Invalid token id"}`
  拒掉——12 个 token 全部 400（gamma 与 CLOB 自身 `/markets` 两个来源，
  含 Cuba、Satoshi、Israel–Iran 候选市场；默认 UA 则得 Cloudflare 403
  error 1010）。官方文档的参数是 `token_id`（下划线）；改 `token_id=`
  后 6 次调用全部 200，且每次 BUY < SELL：Cuba YES BUY 0.141 / SELL
  0.155、NO BUY 0.845 / SELL 0.859；另两次：Grizzlies YES 0.972/0.976、
  NO 0.024/0.028；U.S. invade Cuba YES 0.063/0.065、NO 0.935/0.937。
  机器人自己的 `fetch_price_mid` 对 Cuba token 实测：YES mid 0.1480
  （bid 0.141 / ask 0.155）、NO mid 0.8520（bid 0.845 / ask 0.859）——
  方向纠正（BUY=bid、SELL=ask）与参数名修正互相印证，主源 live 可用。
- `/books` POST 批量：按 strategy §10.9 结论**不使用**（已实测不可靠）。
- `/prices-history` 回填：代码已实现，未在本次做 live 调用（dry-run 用确定性合成价；live 价格路径待提交后实盘 probe）。
- **v0.5（2026-12-27 06:41 UTC）：双边套利按正确方向重算，旧表作废。**
  新鲜 live 实测（`/book` + `/price`，3 市场 × YES/NO 双边，18 次调用全部 200）：
  Cuba（短端）买入双边 1.001 / 卖出双边 0.999；Satoshi（长端）1.010 / 0.990；
  Lisnard（长端）1.001 / 0.999——**双边均无套利**；深度全部达标（最小一腿 Satoshi YES
  bid 1c 内 $839.71 > $500），但价格侧无一达标（卖出双边最高 0.999，距 1.01 阈值差 0.011），
  无真机会。`/book` 与 `/price` 在 6 个 token 上完全一致（差值 0.000）。
  注意：`/book` 的 bids 升序、asks 降序，最优价必须取 max(bids)/min(asks)，
  直接取 `[0]` 会得到 0.001/0.999 的垃圾值——备用源若切 `/book` 必须按 max/min 取价。
  详见 `../arb-recalc-20261227.md`（单点快照，不得当作持续有效的套利结论）。

## 4. 安全检查

- 仓库内无密钥：`register.json` 不在 repo 内（`.gitignore` 含 `register.json`、
  `state/`、`.env`）；grep 命中 11 行全是 `CT_API_KEY` 变量名 / 占位符说明，
  无密钥值。`commit8.txt` 为占位符 `00000000`，README 已写明提交后更新。
- `state.json` 默认路径在仓库外（`~/workspace/makefun/predictions-week/state/`）。
- `PREDICTED.json` 与 `~/workspace/makefun/predictions-week/PREDICTED.json`
  一致（handle `northstar-forecast`）。

## 5. 未验证 / 时间门控项（诚实标注，须提交后实盘做）

1. **限价单语义**（下单/撤单/部分成交计数）：dry-run 模拟成交，venue 真实行
   为未知；须 entry 1 提交拿到 commit8 后最小尺寸 probe。
2. **basis 分布**（3 市场×2 时段×2 尺寸）：`--probe` 只打印矩阵，未下真实订单；
   须协调员指令后实盘做。**v0.4 已接线**：每次真实成交后自动算 basis 记入
   `basis_log`，超阈值 `basis_violations` 加 1，连续 2 笔超即自动停新开仓
   （平仓不停）；成交响应里没有 fill 价时不记 basis、走人工核对。自动触发
   的时序漏洞也已修：违规在记下的当时就停手，不等 cycle 末（见 §7 第 3 条）。
3. **部分成交计数口径**：按保守口径（1 单最多 1 次）规划；须实盘后用 window
   快照核对自计 fills 与官方 counts。
4. **冻结字段翻转样本**：字段存在已验证，冻结时实际如何翻转未见过实盘样本；
   首次遇到记日志并上报。
5. **第二批进场**（≥30 分钟间隔）与 **36h stale 止损**：时间门控逻辑已写，
   未在测试里等满真实时长；只做了代码审查。
6. **每日重选**（00:05 UTC）与 **每日 00:10 日结**：只在 mock 时间测试了
   收尾分支；真实 gamma 前 500 重选须 live 跑一次核对。
7. **predicted.gg 只读 GET**（instruments/账户）：本次未调用（无 key 在手，
   且任务要求不下单测试）；部署前由协调员用已有 key 只读核对一次。
8. **`/price` 主源 live 确认**（v0.3 新增）：见 §3——浏览器侧 GET 两次上游
   400，未证实未证伪；须协调员用机器人自己的 urllib 路径实跑一次再确认，
   否则第一轮 live 价格拉取就可能全失败（失败时机器人整轮跳过、不交易，
   不会误下单，但会丢信号）。**v0.4 已确认**：机器人自己的 urllib 路径
   实跑通过（Cuba YES/NO mid 0.1480/0.8520），但前提是参数名 `token_id=`——
   旧的 `tokenID=` 全部 400，见 §3 与 §6 第 5 条。
9. **live 成交价字段名未验证（v0.4 新增）**：`_extract_fill_price` 按
   `avg_fill_price` / `avg_price` / `fill_price` / `filled_price` /
   `execution_price` 的顺序从订单对象、再从 receipt 里取；predicted.gg
   订单响应实际用什么字段还没见过真响应。取不到时只记日志、不编造 basis，
   是安全的；但若字段名全对不上，basis 永远记不上、停手规则形同虚设——
   第一笔真实成交后须核对 `basis_log` 是否有该笔记录。
10. **双边套利重算已验证（v0.5，2026-12-27 14:41 CST；v0.6 标注单点快照）**：见 §3 末——买入双边
    1.001/1.010/1.001、卖出双边 0.999/0.990/0.999，双边均无套利（该时点，3 市场），旧表作废；
    非结构性结论，适用范围只限 Polymarket 参考价，成交价侧须等 basis 实测。
    四项验证剩三项：套利重算已过，冻结半过，限价单语义与 basis 分布 blocked（等 commit8）。

## 7. v0.3 实现时发现的矛盾 / 缺口（strategy.md v0.3 之外）

1. **§2.3 与 §4.1 对 `/price` 的说法直接冲突（v0.4 已解决）**：§2.3 说“`/price` 端点不要用”
   （BUY 价看起来像买价、会算出虚假套利），§4.1 说主源改用 `/price`、
   “BUY 价是卖一、SELL 价是买一”。v0.4 实测裁定：§2.3 的 v0.4 纠正为准
   （BUY=bid、SELL=ask，6 token 全部 BUY < SELL），代码、README、strategy
   §4.1 末句已全部按此改写，单测用真实记录值锁定；§2.3 原警告句已由 v0.4
   纠正段取代，不再是有效指令。
2. **收尾留仓条件 v0.2 代码用的是 24h 代理**：旧代码要求留仓腿到期 > now+24h；
   在 2027-01-02 18:00 决策时等于要求到期 > 2027-01-03 18:00，比 v0.3 的
   “结算在截止 2027-01-02T23:47:00Z 之后”更严。v0.3 已按截止时刻精确改写
   （`expiry > WINDOW_END`），单测覆盖新旧分界（12:00 到期 → 全平）。
3. **basis 停手规则没有自动触发路径（缺口，v0.4 已修）**：`basis_violations`
   在 v0.3 只在 `default_state` 里初始化为 0、只在 run_cycle 末尾被读，没有任何
   代码路径会把它加 1。v0.4 接线：`place_order`（唯一单一下单路径）每次成交
   后经 `record_basis` 算 basis 记入 `basis_log`，超 `max(0.02, 价差×0.75)`
   则 `basis_violations` 加 1、否则清零；连续 2 笔超即**当时**停新开仓
   （`halted_until`=now+12h，只停新开仓、不停平仓）；run_cycle 末尾的判断
   留作兜底。另修一个时序漏洞：若只在 cycle 末判断，同轮里一笔正常成交会
   把计数清零、第 2 笔违规的停手永远触发不了——所以触发点放在记账当时。
   dry-run 模拟成交走同一路径（限价单按限价、市价单按参考 mid 记）。
   无成交价的成交（响应里没有 fill 价字段）不记 basis、记日志走人工核对。
4. **`/price` 浏览器侧 400（见 §3）**：不是代码问题，但它是 v0.3 最大
   的未验证点——主源切换的全部依据是 strategy 里 12:10 CST 的一次实测；
   本次用浏览器 fetcher 复核两次都上游 400，未能独立复现。已列入 §5 第 8 条。
5. **tag 计数器初值此前只在示例 tag 里隐含**：README/TESTS 原先没有明说
   n 从 epoch 秒起步；v0.3 已在 README 与本文件写明（见 §2 末行）。

## 6. 验证中修掉的 bug（6 个）

1. `place_order` 对 state dict 调 `state.save()` → AttributeError；改为
   `save_fn` 回调透传（`main` 传 `store.save`），n 在发单前落盘。
2. dry-run 合成价从哈希基价起步，与预置历史断层导致信号算不出；改为从
   上一读数延续（+0.15%/轮漂移）。
3. gamma 备用价只计数未真正取价、>3 备用读数禁开仓未执行；补上 gamma
   bestBid/bestAsk 回退映射与开仓拦截，并加单测。
4. **`fetch_price_mid` BUY/SELL 方向写反（v0.4，关键）**：`ask = BUY 的 price`、
   `bid = SELL 的 price`，再加 `ask < bid → None` 校验，导致全部有效报价
   都被拦掉、live 永远拿不到价。改为 `bid = BUY`、`ask = SELL`，校验不变；
   文件头注释、docstring、README、strategy §4.1 末句一并纠正；单测改用
   真实记录值（YES BUY 0.001 / SELL 0.002、NO BUY 0.998 / SELL 0.999）
   并加回归锁（旧倒置映射会把这两组报价判无效）。
5. **`/price` 参数名 `tokenID=` 全部 400（v0.4，新发现）**：官方文档参数是
   `token_id`；`tokenID=` 下 12 个 token（gamma 与 CLOB `/markets` 两个
   来源）全部 400 `{"error":"Invalid token id"}`，改 `token_id=` 后全部
   200。只修方向不修参数名，live 依然拿不到价。已改 `fetch_price_mid`
   的 URL 与 docstring、strategy §4.1，并加 URL 断言单测。
6. **`basis_violations` 没有任何写入路径（v0.4，缺口）**：见 §7 第 3 条——
   已接线（`place_order` → `record_basis`），连续 2 笔超阈值当时停新开仓。

## 8. v0.8 更新验证（2026-12-27 08:20–08:35 UTC / 16:20–16:35 CST）

v0.8 改的全部是仓库外的东西：strategy.md（文档）、live-config-v0.8.json
（新配置文件）、run_live.py（包装器）、`../tests/test_run_live.py`
（包装器测试）；**bot.py 与 repo/config.json 一行没动**，git 上这两个文件
与 b8f704fe 提交时一致（见 §8.4 的校验）。

### 8.1 单元测试

| 套件 | 命令 | 结果 |
|---|---|---|
| 机器人（旧） | `python3 -m unittest discover -s repo/tests` | **69/69 通过**，0 失败（v0.6 的 69 个全部仍过） |
| 包装器（新） | `python3 -m unittest discover -s tests` | **19/19 通过**，0 失败 |
| 合计 | | **88/88 通过** |

包装器 19 个测试的覆盖（`../tests/test_run_live.py`）：

| 类别 | 数量 | 内容 |
|---|---|---|
| 分档阈值 | 4 | 档位边界（0.60→0.05、0.6999→0.05、0.70→0.04、0.7999→0.04、0.80→0.03、0.90→0.03）、档外返回 None、每档阈值大于成本下限（0.05>0.0483、0.04>0.0371、0.03>0.0263）、`validate_live_config` 接受 v0.8、拒绝低于成本下限的档（0.04 < 0.0483 报错）、拒绝不连续档、拒绝止损高档不严于基准档 |
| 分档入场门控 | 7 | 门控单元：d=0.02（过 0.012、不够 0.05 档）拒单且 stub 未调用；d=0.06×2 放行；平仓 kind 不拦；同一腿已有未解决开仓单时拦第二笔、该单 filled 后放行；dry-run 集成：0.65 腿 d∈(0.012,0.05) 两轮不开仓且 tag_seq 不变；0.65 腿 d>0.05 两轮后开仓 fills=1；跨档同 cycle：0.65 腿 d~0.03 不开、0.85 腿 d~0.033 开（fills=1，只开 0.85 腿）；出场不分档：持仓腿 d≈−0.016 两轮后信号反转平仓 |
| 分档止损 | 3 | 0.85 腿 −6% 触发、−4% 不触发、0.80 腿 −6% 触发（边界含入）；0.65 腿 −6% 不触发、−9% 触发、祖父腿 0.294 腿 −8.2% 触发（−8% 档）；pending guard 跨 kind：已有未解决 overlay-take-half 单时价格止损不重复下单，取消后放行 |
| 乐观档算术 | 2 | §1.1 精确公式重算：6 天 +0.0375% + 2 天 flat → MPPM +0.1026 ≈ +0.10；6×0.015×0.025 = +0.225%、每天 +0.0375%；strategy.md 含 +0.225%/+0.0375%，旧算式“约 +0.18%”已不在 |
| 幂等 / 故障注入 | 3 | 见 §8.2 |

### 8.2 幂等保护与 dry-run 故障注入验证

注入方法：FakeVenue（只实现 reconcile 用的 GET），不联网、不下单。
三项注入全部在 `../tests/test_run_live.py::TestIdempotencyFaultInjection`：

| 注入 | 过程 | 结果 |
|---|---|---|
| POST 响应丢失（幽灵单） | tag_seq=102，orders_today 只有 tag 100（filled），tag 101 被消耗但无记录；venue 按 tag 查到 tag 101 已 filled | 对账找回幽灵单 1 次：fills 10→11、basis_log +1、幽灵记录追加（kind ghost-recovered）；第二遍对账 ghosts_found=0，fills 仍 11、basis_log 仍 1 |
| 重复跑两次对账 | 同一 accepted 记录（venue 已 filled），reconcile 连跑两次 | 第一次 fills 10→11、basis_log 1 条；第二次 fills 仍 11、basis_log 仍 1、tag_seq 不变；第二次 filled 计数 0 |
| 重试下单 | tag 计数器连续取号 + dry-run 下两单 | tag 严格单调递增、两单 tag 不同且序号连续（n、n+1），tag_seq 等于最后一个 n；被拒/失败的单不回收 tag，重试永远是新 tag |

结论：**三项注入下 fills_count、basis_log、tag_seq 均无重复**。机制见
strategy.md §10.1 (vi)：补记只对 accepted/unknown 记录执行且补记后立即改状态；
tag 先落盘后发单、永不回收；overlay pending guard 按腿拦任何 kind 的未解决单；
入场门控拦同一腿未解决的开仓单。已知残余窗口（strategy.md §10.1 (vi) 末段）：
幽灵单未找回且对账当轮又限流时，同一腿可能多下一笔 resting 买单（仓位约 3%，
仍在上限内），不是已消除。

### 8.3 其他验证（v0.8 全套重跑）

| 检查 | 命令 / 方法 | 结果 |
|---|---|---|
| `--check-config`（仓库内配置） | `python3 repo/bot.py --check-config` | **CONFIG OK，rc=0** |
| `--check-config`（live v0.8 配置） | `python3 repo/bot.py --check-config --config live-config-v0.8.json` | **CONFIG OK，rc=0**（signal_threshold 0.012 在 [0.001, 0.05] 内，2×batch=target 关系保持） |
| 包装器配置校验 | `validate_live_config(live-config-v0.8.json)` | **0 问题**；坏档（0.04 < 成本下限 0.0483）被拒 |
| bot dry-run | `python3 repo/bot.py --dry-run` | **rc=0**，首轮 3 腿读数落盘、历史不足不交易（fills=0） |
| run_live dry-run ×2 | `python3 run_live.py --config live-config-v0.8.json --dry-run`（连跑 2 轮） | **两轮 rc=0**；live state.json 哈希不变（scratch state 隔离，见 §8.4） |
| strategy 三份同步 | `cmp strategy.md strategy-draft.md`、`cmp strategy.md repo/strategy.md` | **全等**（1110 行） |
| config.json 合法 | `python3 -m json.tool repo/config.json`、`live-config-v0.8.json` | **均合法**；v0.8 = v0.7 + 3 个新键（diff 验证） |
| 密钥扫描 | grep 密钥值 / 认领码 | **干净**：repo 内无密钥值、无认领码（见 §8.4） |
| bot.py / config.json 未动 | `git diff --stat`（repo 内） | 只有 strategy.md / README.md / TESTS.md 有改动（见 §8.4） |

### 8.4 未改动证明与状态

- `git -C repo status --short`（v0.8 交付时）：bot.py 与 repo/config.json
  不在改动列表里；改动只有 strategy.md、README.md（v0.8 模板草稿，未 commit）、
  TESTS.md。
- live state.json 哈希：run_live dry-run 前后一致（scratch
  `state.json.dryrun` 隔离，live state 未被触碰）。
- 本次验证**没有产生任何实盘订单**：全部 dry-run / FakeVenue 模拟；
  没有部署 cron，没有跑 live。

## 9. v1.0 更新验证（2026-12-27 09:00–09:10 UTC / 17:00–17:10 CST）

v1.0 改的是入场 + 出场双分批：bot.py（每腿 5 批建仓 + 5 批出场，`entry_progress` /
`exit_progress` 落盘，熔断全平跳过分批）与 run_live.py（overlay 出场分批、
祖父腿定时出场、pending guard 覆盖出场批）都改了；repo/config.json 一行没动，
commit8 仍是 b8f704fe（未 commit）；live 配置升到 `../live-config-v1.0.json`
（= v0.8 + 6 个新键，diff 验证：只新增，无修改、无删除）。

### 9.1 单元测试

| 套件 | 命令 | 结果 |
|---|---|---|
| 机器人（旧+新） | `python3 -m unittest discover -s repo/tests` | **78/78 通过**，0 失败（v0.6–v0.8 的 69 个全部仍过；v1.0 新增 9 个） |
| 包装器（旧+新） | `python3 -m unittest discover -s tests` | **27/27 通过**，0 失败（v0.8 的 19 个全部仍过；v1.0 新增 8 个） |
| 合计 | | **105/105 通过** |

机器人 9 个新测试的覆盖（`repo/tests/test_bot.py::TestBatchingV10`）：

| 内容 | 断言 |
|---|---|
| 入场 5 批 | 5 轮 dry-run 后 fills=5，kind 为 open-batch1–5，每批约 600/mid（~1150 张），5 批合计 = 腿仓位，tag 严格单调递增；第 6 轮不再加批 |
| 入场间隔 | batch_gap 1800 秒时第 2 轮不加批；把 last_batch_ts 拨回 1801 秒前才出 batch2 |
| 祖父腿不续批 | 无 mirror、无 entry_progress 的 venue 腿按“已建满”计（5/5），不加仓 |
| 出场 5 批 | 信号反转后 5 轮出完，kind 为 signal-reversal-exit-batch1–5，每批 200/1000 张，tag 严格单调递增，出完 exit_progress 清空 |
| 出场锁定 | 第 1 批出完后把价格序列改成上涨（d 转正），第 2 批照出不中止，无买入单 |
| 出场间隔 | `_close_leg_batched` 直测：间隔内第 2 次调用 0 单、进度不消耗；拨回 1801 秒后批 2–5 跑完，第 5 批 finished=True |
| 被拒单不回收 tag | 真实 place_order 路径 mock HTTP 400：被拒单 tag 被消耗、fills 不计；重试是新 tag（n+1），无重用 |
| 熔断跳过分批 | 日亏 −2.1% 且已有 2/5 批出场进度时，一单全平（kind `circuit`，1000 张），exit_progress 作废 |
| 配置校验 | v1.0 配置（5×0.006=0.03）通过；0.007（5×0.007≠0.03）被拒；exit_batches=11 被拒；无分批键的旧配置仍通过 |

包装器 8 个新测试的覆盖（`../tests/test_run_live.py::TestExitBatchingV10`）：

| 内容 | 断言 |
|---|---|
| overlay 价格止损 5 批 | dry-run 5 次调用，kind 为 overlay-price-stop-exit-batch1–5，每批 20/100 张，合计 100，进度清空 |
| overlay 出场间隔 | gap 1800 秒时第 2 次调用 0 动作；拨回 1801 秒后出 batch2 |
| pending guard 覆盖出场批 | batch1 未解决（accepted）时 batch2 被拦；filled 后放行 |
| 祖父腿定时出场 5 批 | Lisnard 腿（681.43 张，mid 0.293 无止损/无 stale）开始时间设过去后，5 批 kind 为 overlay-grandfathered-exit-exit-batch1–5，合计 681.43 张 |
| 祖父腿开始前不出场 | Satoshi 腿开始时间 2026-12-31 未到时 overlay 0 动作 |
| 门控放行出场批 | d 远低于各档时 signal-reversal-exit-batch3 与 overlay-price-stop-exit-batch1 都通过门控 |
| 门控下出场 5 批（集成） | 持仓腿 d≈−0.016，6 轮 gated cycle 后出完 5 批，fills=5，tag 严格单调递增、无重用 |
| 配置校验 | v1.0 通过；坏批分数（0.007）、exit_batches=0、坏开始时间均被拒；v0.8 配置（无分批键）仍通过 |

### 9.2 其他验证（v1.0 全套重跑）

| 检查 | 命令 / 方法 | 结果 |
|---|---|---|
| `--check-config`（仓库内配置） | `python3 repo/bot.py --check-config` | **CONFIG OK，rc=0** |
| `--check-config`（live v1.0 配置） | `python3 repo/bot.py --check-config --config live-config-v1.0.json` | **CONFIG OK，rc=0**（5×0.006=0.03，2×0.015=0.03  legacy 关系保持） |
| `--check-config`（live v0.8 配置，回退） | `python3 repo/bot.py --check-config --config live-config-v0.8.json` | **CONFIG OK，rc=0**（无分批键时走旧默认值） |
| 包装器配置校验 | `validate_live_config(live-config-v1.0.json)` | **0 问题**；坏批分数/坏批数/坏开始时间均被拒（单测覆盖） |
| bot dry-run | `python3 repo/bot.py --dry-run --state /tmp/v10-dry/state.json` | **rc=0**，首轮 3 腿读数落盘、历史不足不交易（fills=0）；**用 --state scratch，不碰 live state**（见 §9.3 教训） |
| run_live dry-run ×2 | `python3 run_live.py --config live-config-v1.0.json --dry-run`（连跑 2 轮） | **两轮 rc=0**；live state.json 哈希在两轮前后不变（c95ce385…，见 §9.3） |
| strategy 三份同步 | `cmp strategy.md strategy-draft.md`、`cmp strategy.md repo/strategy.md` | **全等**（1310 行） |
| config.json 合法 | `python3 -m json.tool repo/config.json`、`live-config-v1.0.json` | **均合法**；v1.0 = v0.8 + 6 个新键（diff 验证） |
| bot.py / config.json 未动证明 | `git -C repo diff --stat` + `cmp repo/config.json HEAD:config.json` | **config.json 与 HEAD 一致**；bot.py 有改动（v1.0 分批逻辑，见 §9.1）；commit8.txt 仍是 b8f704fe，未 commit |
| 密钥扫描 | grep 密钥值 / 认领码（repo/ 内） | **干净**：无密钥值、无认领码；唯一命中是 README 里原有的推荐码（v0.8 已有）与变量名 |

### 9.3 live state.json 哈希事件（诚实记录）

v1.0 验证中途，`python3 repo/bot.py --dry-run`（不带 `--state`）跑了一轮，
直接写了 live `state/state.json`：DEMO 腿读数从 5 行变 6 行、`last_cycle_ts`
变 09:04:43Z，哈希从 v0.8 记录的 65439122… 变掉。**这是验证流程的失误，
不是代码 bug**：bot.py 的 `--dry-run` 本来就会落盘 state（v0.8 验证时
DEMO 读数就是这么进 live state 的，1–5 行全是历次 dry-run 留下的），
只是这次没人先给它指 scratch。已手术回滚：删掉第 6 行读数、
`last_cycle_ts` 拨回 08:22:24Z（上一轮的整秒值，可考）、`quote_ts` 拨回
第 5 行读数时刻；回滚后 live 交易数据完整（orders_today 11 笔、
fills_count 10、tag_seq 1798355133、basis_log 10 条）。
回滚后哈希是 c95ce385…，与 65439122… 仍不同——差在 `quote_ts` 三个
微秒级时间戳上，那是 08:22 那轮 `time.time()` 的瞬时值，任何地方都没存备份
（`/tmp/state_before.txt` 只有哈希值本身），无法精确复原。
**教训（已执行）**：此后一切 `bot.py --dry-run` 必须带 `--state` 指 scratch
（本次验证的重跑已照此执行，rc=0）；run_live.py 的 dry-run 本来就用
scratch 隔离，本次两轮前后 live 哈希不变已验证。
