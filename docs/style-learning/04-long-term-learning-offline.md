# 第四阶段离线验收记录：长期观察、持续修订与滑动复核

2027-01-01，中国标准时间，Windows x64，`arona-backend` 环境，Python 3.10.20，SQLite 3.53.2。代码基线为 `e3a60bf92f86493c1744f19c1c3c8bf8bc7ca910` 加本次未提交工作区。

**状态：2027-01-01 项目负责人确认正式签收。** 最终验收补验完成，确定性测试全部通过。最新全量 `accept04-chunkfix01` 的 59 个脚本全部退出 0，前后生产目录指纹一致；`accept04-portable01` 便携包和 `accept04-renderer01` 两项本地协议检查通过。此前四项故障与清理演练、归档升级验证保留有效。[原 Planner/Thought 对照的 40 组](04-long-term-learning-remote.md#人工评阅结果)与[真实自动发布正例的 18 组](04-long-term-learning-remote.md#正例的人工评阅结果)均经人工评阅合格；新批 `signoff04remotereplay01` 的 18 组由评阅者在本次会话确认全部「通过」（原表因编辑器问题未保存），见[最终远端补验](04-long-term-learning-remote.md#最终补验与共用回归)。所有产物位于仓库 `.temp/style-learning/04/`；测试数据库、日志、备份、请求记录和回放均使用隔离目录，未写入真实 `backend/data/`、`backend/logs/` 或私有配置。

## 实施范围

- Style 数据库升至 v5，v1 至 v4 升级前备份并校验绑定。长期学习新增 `learning_scope`、进度、运行、任务、分段、输入、观察、归纳、引用、决定、复核和清理表；v4 允许不同周期独立覆盖同一段序号，v5 修复已发布及历史正文对原始语境的删除依赖。
- 长期任务固定高水位、稳定分页游标、自然日补跑、首次回填边界、失败/恢复/暂停/重试和代次隔离。周任务会抽取未被每日观察消费的普通对话；月任务建立独立盲读观察流，随后与归纳和现行习惯独立比较。
- 观察、归纳、查源、修订和独立核验均使用独立 Style API；严格校验 `seq/revision/part/quote`、说话人、角色、时序、重复来源和 JSON 结构。撤回后的幸存观察会继续进入归纳、查源和修订下游；无幸存原文则保持停用。
- `StyleService` 启停长期 worker；`maintain_style.py` 提供长期状态、失败任务、重试、暂停、恢复、撤回重审和证据查看。旧 `proactive` 与旧 `memory` 未接入，现状以 `memory_v2`、Planner、Thought 和现有日志为准。
- 新增 `eval_style_long_term.py`、`eval_style_long_term_compare.py`、`build_style_path_review.py` 及隔离回归脚本。人工对照固定 A=Planner draft、B=Thought thought/speak；本地 Renderer/Generator 只做协议检查。

## 已执行离线命令

```powershell
python scripts/run_style_checks.py offline --stage 04 --run-id finaloffline05
python scripts/run_style_checks.py portable --stage 04 --run-id portable04final2
python scripts/run_style_checks.py renderer --stage 04 --run-id renderer04latest
```

结果：

- `finaloffline05/offline`：全部脚本退出码 0，包含前序对话、Memory V2、Planner、Thought、Style、迁移和日志回归，以及第四阶段升级、范围、提示词、调度、完整五步链路、周/月抽样、撤回幸存下游、来源角色和归纳 `examined` 契约、40 组评审契约测试。
- `portable04final2/offline/portable/check_dialogue_portable.py`：退出码 0，启动前后指纹一致；验证便携包无真实凭据、无业务数据、模板建库/升级、维护入口、回填关闭和健康检查。
- `renderer04latest/offline/renderer`：对话与 Style 的本地 Renderer/Generator 仅完成协议检查，不计入回复质量评分。
- `pathreview04offline/offline`：人工对照的固定 A/B、同题同条件配对、原始字段、`speak=false` 保留和防覆盖测试通过；Planner、Thought、学习提示词和 Style 注入回归通过。
- `pathreview04scene/offline`：逐题前文覆盖、评阅导出、Thought 和学习提示词回归通过。
- `publish04regression01/offline`：观察分段和日历修复后的全量离线回归 55/55 通过；`publish04portable01/offline/portable`：便携包验收通过；`publish04renderer01/offline/renderer`：两项本地协议检查通过。各运行的生产目录指纹均在前后保持一致。
- `publish04regressionfinal/offline`：54/55 通过，生产目录指纹一致。唯一失败为 `test_style_baseline_unit.py` 的「插话」提示词逐字比较：工作区 `backend/app/planner/prompts.py` 的两处重发约束已增加「补充消息不影响回答时」的例外，与冻结基线的无条件禁止不同。此差异独立于本次 Style 正例，未覆盖该修改或更新旧基线。
- [`drill04finalregression/offline`](../../.temp/style-learning/04/drill04finalregression/offline/report.md)：新增三个演练入口后共 58 个脚本，57 个通过。上述「插话」基线仍是唯一失败；故障、清理、回填、Style、Memory V2 和送达链路回归均通过。运行前后的真实数据、日志和配置指纹一致。
- [`signoff04plannerbaseline01`](../../.temp/style-learning/04/signoff04plannerbaseline01/offline/baseline/report.md)：负责人确认，只有在补充消息不影响回答时才允许沿用未发送草稿；已发送内容仍不得重复。仅将「插话」样本中两处对应措辞纳入预期，完整样本继续逐字比较。专项退出码 0，其余 25 组仍与冻结基线逐字一致。原全量报告保留，本次仅复跑基线专项。
- 编译检查：长期模块、维护入口、远端探针、配对、人工评测导出和测试脚本通过。
- 第四阶段固定合成时钟为 `LONG_TERM_NOW=2027-01-01T16:30:00`，覆盖发送记录及两条路径的模型请求；其它阶段的 `NOW` 沿用原值。

## 专项覆盖

- Style 库升级、备份、空库、回填开关、固定高水位、超过分页边界、任务领取/恢复、日历跨月补跑：通过。`publish04workercontract02` 另核对同一段序号在不同周期复用、v3 旧观察及其分段外键仍有效、后台每日补跑跨越连续空日也不漏查。
- 观察输入盲读、来源严格校验、观察/归纳/查源的 `examined` 原样回显契约、`style_check_sources` JSON 请求契约、首次无习惯修订只能使用 `reviews=[]` 与 `changes.add`：通过。归纳的 `examined` 明确限定为输入 item ID 的字符串数组，并拒绝模型自定义的对象数组；来源 `object` 只接受同 epoch、已发出且早于老师目标的阿洛娜台词，老师行只能作为 `context`。
- `publish04workercontract02`：五步发布回归使用带两个分段的 QQ 原文，只引用第二段；从归纳、查源到提交证据均保留该段对应的消息 ID。面对面无分段时继续使用 `part=null`。
- `publish04revisionfinal`：修订接受 `retain` 对象数组，拒绝把它写成字符串或引用 ID 数组，拒绝在停用操作中附带新正文；观察和查源的严格引用契约同步复测通过。
- `publish04verifybudget`：独立核验沿用同轮修订的 16384 token 默认预算，并保留对核验结果的严格校验；五步链路和撤回重审回归通过。
- 周抽样排除已由每日流消费的行，月独立观察流可读取完整窗口：通过 `test_style_learning_sampling_unit.py`。
- 部分撤回、失效载荷清空、无幸存依据结案、幸存观察自动进入归纳：通过 `test_style_learning_recall_unit.py`。
- 运行中取消、暂停、恢复、任务幂等、撤回/重置代次隔离和现有 Thought 异步重置回归：通过全量回归。
- [`test_style_store_unit.py`](../../backend/scripts/test_style_store_unit.py) 已验证未提交事务中进程退出后仍可读到完整旧版，以及处理 502 条到期变更时中途关闭、重开后继续对账。可独立保留的概括留在有效快照，依赖原文的正文和候选退出。发布与撤回交错另见下节。
- Thought 的逐题前文已在[真实自动发布正例](04-long-term-learning-remote.md#发布前发布后与改口后的回放)中核对实际远端请求。既有 40 组人工结论仍对应原固定前文样本。

## 故障与数据清理演练

**四项功能演练通过。** 从 `backend/` 运行下列命令（使用新编号）。模型采用确定性响应；SQLite、长期与实时消费者、删除维护入口及接收端使用实际代码。所有写入限于 `.temp/style-learning/04/` 的隔离副本，未连接远端服务，未改动已有人工评分。

```powershell
python scripts/run_style_checks.py offline --stage 04 --run-id <新编号> --only test_style_learning_faults_unit.py test_style_learning_cleanup_unit.py test_style_learning_backfill_unit.py
```

- **写盘失败。** [`test_style_learning_faults_unit.py`](../../backend/scripts/test_style_learning_faults_unit.py) 在写观察引用及发布事务登记结果版本时，用 SQLite 页数上限触发 `SQLITE_FULL`。故障后保持 v0，未出现孤立观察或半份发布；关闭、重新打开数据库并重试后只发布一次 v1，逐项比较习惯修订、有效观察、归纳、来源及输入记录，均与无故障对照一致。周复核另验证独立核验截断时保留进度缺口，重试只重复修订和核验。
- **发布与撤回。** 撤回先于提交时，旧核验被拒绝；重启后用剩余材料结案，保持 v0。用另一 SQLite 写连接在发布事务内尝试撤回，确认不能在最后一次核对与提交之间改动来源，提交后正常撤回。发布先于撤回时，旧 Planner 草稿和待发 Thought 意图均未送达，QQ 只记录已发第一段，后缀被拦截；重开后旧正文仍不生效。
- **永久删除。** [`test_style_learning_cleanup_unit.py`](../../backend/scripts/test_style_learning_cleanup_unit.py) 分别执行删除全部、仅删除老师所评价的阿洛娜台词。核对预览和拒绝确认后，再确认操作；子进程在对话库提交后、Style 对账前直接退出。旧缓存立即不可用；重启后当前及历史修订、逻辑库导出、候选、观察与归纳、下一次 Planner/Thought 实际构造的请求均无唯一标记。不可还原的独立概括、无关习惯和 Memory V2 记忆保留。也验证了仅补证后再停用、迟到观察与候选、旧 v4 在删除通知已消费和未消费两种状态下升级。此结论针对活动业务资料；既有日志、升级备份及导出文件仍须各自管理。
- **回填与新纠正。** [`test_style_learning_backfill_unit.py`](../../backend/scripts/test_style_learning_backfill_unit.py) 将 2,048 行合成旧 JSON 真正迁入对话库（1,024 句老师发言、1,024 句阿洛娜发言）。在第 3 页等待模拟模型响应时取消任务，最后成功页止于序号 400。已有历史反馈排队时，实时消费者先处理 #2049 的新纠正。重开后覆盖剩余 1,648 行，逐一核对 1–2,048 的来源版本与完成状态；故意让核验器放行旧批的冲突提议，发布事务仍拒绝。重试、跨日补跑与再次启动后维持 v2，仅新纠正为该修订的依据，全部 1,024 句历史老师输入均进入并完成明确反馈处理。与使用同材料、未中断观察页的顺序对照相比，发布历史、有效修订、观察、归纳、引用和输入状态均一致。

初次失败保留于 `drill04faultbaseline2`（观察缺引用、修订卡在 running）、`drill04backfillbaseline`（实时输入排在历史积压后）、`drill04deletebaseline`、`drill04legacybaseline`（被评价台词及候选正文残留）和 `drill04commitboundary`（提交间隙仍可写入撤回）。修复后见[专项运行报告](../../.temp/style-learning/04/drill04accepted/offline/report.md)：10 个脚本均通过，包含 6 个写入/并发/重试用例、8 个清理用例以及完整回填对照。另对[旧正例快照](../../.temp/style-learning/04/drill04archive/offline/summary.json)和[旧版写盘失败副本](../../.temp/style-learning/04/drill04archivepending/offline/summary.json)实际升级并核对：v0/v1/v2 仍保留原版本和有效正文，旧半成品观察清除后可从冻结页续做，归档原件未改。便携包验证见 [`drill04portable`](../../.temp/style-learning/04/drill04portable/offline/portable/report.md)。

**本次签收范围：**以上结果证明故障恢复与数据清理正确性；10 万／100 万条规模、长时间后台压力、延迟和资源占用不作为本次签收标准。

## 最终补验与修复（2027-01-01）

- **版本固定。** `accept04-a1/offline/manifest.json` 保存基线提交 `e3a60bf92f86493c1744f19c1c3c8bf8bc7ca910`、工作区 diff 摘要和各脚本、提示词、模块的 SHA-256，`accept04-finalmanifest/offline/manifest.json` 保存补验后的最终摘要；验收使用 `arona-backend` Python 3.10.20、SQLite 3.53.2、中国标准时间，新例统一使用 `LONG_TERM_NOW=2027-01-01T16:30:00`。
- **时间边界。** 修复每日周期漏掉“今天对应的刚结束自然日”的问题，周一零点后先补周日观察再做周/月归纳；观察语境只允许同一时间窗（每日反馈额外允许回看一个等长前日），并统一过滤 `learning_exclusions` 的明确关闭区间。`test_style_learning_schedule_unit.py` 新增最新完整日、窗口语境、周一/月初顺序和跨日排除用例；`test_style_learning_scope_unit.py`、`test_style_learning_faults_unit.py` 随修正更新并复测通过。
- **首次范围与抽样。** 修复周抽样仅补读“从未进入每日游标”的行的问题：现在从窗口内未被有效观察引用的普通发言中按日期和通道用固定种子抽选，记录方法、种子、场景未知和选中 ID 到运行 `coverage`，重跑保持一致；`observe/backfill` 已读行仍可被抽中，来源失效或关闭区间不会进入。新增 `test_style_learning_sampling_unit.py` 对种子、元数据、排除标记和恢复后任务的断言。
- **迁移复用证据。** `migration.py` 的 `reuse` 预览现在必须带授权范围内老师支持来源，导入时校验分段和版本，保存到批次 `source_before`；`verify_batch` 与 `cleanup_batch` 重新核对来源版本、分段和对话变更号。`test_style_learning_acceptance_unit.py` 覆盖“先迁移后回填”“先回填后迁移”、不重复发布、清理只移除旧表达、恢复和撤回后拒绝清理；`test_style_migration_unit.py`、`test_style_migration_contract_unit.py` 复测通过。
- **连续复核与人工干预。** 长期修订输入中的历史版本带上所属 `habit_id`，测试核对多对象不混淆；人工停用/维护决定纳入自动发布的保护边界，旧证据不能换 ID 复活，新明示仍可正常新增。新增无变化/无机会不改写无关条目、人工停用后新证据、人工维护 CLI (`status`、`jobs --failed`、`retry`、`pause/resume`) 和空历史/关闭区间的隔离断言。
- **观察批次输出预算。** 首次真实回填暴露单页 200 条目标迫使观察模型回显完整 `examined` 列表时输出被截断（`observe_call_truncated`）。观察调用现按每次最多 40 条新发言拆分，来源页仍按原事务保存，旧超大待处理页在重试时同样自动拆分；`test_style_learning_backfill_unit.py` 断言每次 `style_observe` 目标数不超过 40，并覆盖 2,048 行完整回填。
- **撤回、清理、重置与清空。** `test_style_learning_recall_unit.py` 的正例继续走完查源、修订、独立核验与最终版本；新增重置后代次隔离、旧证据不回流、原始对话保留、`clear_session` 不丢学习范围和进度、关闭期间记录不进入召回/抽样/反馈前文等断言。原有到期清理、永久删除、故障写盘、发布/撤回交错和 2,048 条回填演练保持通过。
- **最终命令结果。**
  - `python scripts/run_style_checks.py offline --stage 04 --run-id accept04-chunkfix01`：观察批次拆分修复后的 59 个脚本全部退出 0，启动前后指纹均为 `d4acb7f7c6fe64030103ee3d169505b3cd36e4e8f1ed336622ec920733d32ffc`。
  - `python scripts/run_style_checks.py portable --stage 04 --run-id accept04-portable01`：退出码 0。
  - `python scripts/run_style_checks.py renderer --stage 04 --run-id accept04-renderer01`：两项本地协议检查退出码 0，不参与回复质量评分。
- **提示词基线。** `test_style_baseline_unit.py` 保留负责人此前确认的「插话」已发草稿例外，并新增登记本次为事实边界加入的主动开口文字约束：仅在「没有被实际提供的图片、截图或物件细节」时禁止声称看到或看清；完整样本比较和其余基线仍逐字通过。
- **剩余边界。** 第三阶段遗留的旧 Memory V2 状态「船长」与新 QQ「Sensei」习惯冲突仍为已知后续待办，见[最终远端补验](04-long-term-learning-remote.md#最终补验与共用回归)；本轮未执行超大批次跨批归纳合并的独立规模演练，现有观察分页、来源去重和规则校验通过。

