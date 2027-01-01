# 第四阶段真实 API 验收记录：长期学习与 Planner/Thought 人工对照

2027-01-01，中国标准时间，Windows x64，`arona-backend` 环境，Python 3.10.20，SQLite 3.53.2。Style 和 Planner/Thought 均固定读取源码 `backend/config.yaml` 的各自配置；不得跨模块借用凭据或比较不同模型 ID。

**状态：2027-01-01 项目负责人确认正式签收。** 最终补验完成。原 40 组对照与 18 组自动发布正例的人工结论保留；新批 `signoff04remotereplay01` 的 18 组由评阅者在本次会话确认全部「通过」（原表未保存），不重复计入新名额。新增默认回填、配对场景、事实边界和共用远端回归的全部 HTTP 请求均为 200；唯一复现的遗留边界是第三阶段已知的旧 Memory V2 状态冲突（见文末），仍按后续待办记录。

## 隔离和配置

远端运行产物写入 `.temp/style-learning/04/<运行编号>/remote/`。长期学习只发送合成时间线；回放使用隔离 `dialogue.db`、Style 库、Memory V2 路径、接收端和日志目录。真实配置文件只由 `load_config(ROOT / "config.yaml")` 读取，不复制到产物，不写入报告。每次模型调用保留 `call_id`、批次、prompt、reasoning、response；`style.log` 只保留白名单统计。

## 长期五步探针

```powershell
python scripts/run_style_checks.py remote --stage 04 --run-id probe04lt5 --only eval_style_long_term.py
```

配置快照：Style `deepseek-flash`、thinking 开启、API 可用；Planner 使用配置文件中的固定远端模型。`probe04lt5` 成功完成 `style_observe`、`style_induce`、`style_check_sources`、`style_revise` 和必要的 `style_revision_verify` 调用。摘要显示观察、归纳和查源均有合法结果；修订独立核验认为该合成时间线只有老师称呼要求，不能单独证明阿洛娜自然偏好，因此保持 Style 版本 0、无发布内容。这是证据门槛生效的合法无变化结果，不把老师单方要求误记成共同习惯。

此前失败探针也保留在隔离目录：

- `probe04lt/`：`style_check_sources` 被远端拒绝，因为客户端启用 JSON 对象响应时系统提示未显式出现 JSON；已补充提示词并重试。
- `probe04lt2/`：同一请求的 HTTP 400 响应体核验为 DeepSeek 的 JSON 提示词要求；严格来源校验未被放宽。
- `probe04lt3/`：观察模型丢失 `revision` 回显；提示词明确要求逐项回显 `seq/revision` 对象。
- `probe04lt4/`：空习惯首次修订把 finding 字符串 ID 写进 `reviews`；修订提示词明确 `subjects=[]` 时 `reviews=[]`，候选只走 `changes.add`。
- `compare04full01/`：完整矩阵在 `style_check_sources` 处发现远端把老师行标成 `context.kind=object`，严格来源角色校验拒绝该结果，未放宽校验。
- `compare04full02/`：完整矩阵在 `style_induce` 处返回了未被契约定义的 `examined` 对象数组（包含 `id/status/note`），严格归纳校验拒绝该结果；提示词随后明确要求只回显字符串 ID 数组，并加入离线拒绝回归。
- `compare04mini06/`：来源角色提示词与程序时序校验修复后的单题双路径探针通过。
- `compare04mini07/`：归纳 `examined` 字符串数组契约修复后的单题双路径探针通过，真实五步链路完成；该时间线因证据不足保持 Style 版本 0，Planner/Thought 两条路径均实际运行。
- `compare04full03/`：20 题完整矩阵在 600 秒运行器上限内未完成，进程被 `SIGTERM` 终止；目录只有部分学习库，没有 `results.jsonl` 或 `summary.json`，不计入有效配对分母。为避免把超时误判为业务失败，已改用 `ARONA_LT_COMPARE_CASE_START`/`ARONA_LT_COMPARE_CASE_COUNT` 拆成新的隔离批次，完成后再合并并核对题目覆盖。
- `compare04chunkp01`～`compare04chunkp07/`：7 个独立分片全部成功，分别覆盖题目索引 0–2、3–5、6–8、9–11、12–14、15–17、18–19；每个分片均为 `status=ok`，Planner/Thought 路径和 A/C 条件均完整。
- `compare04full04/`：按当时的契约合并，20 题、3 次重复、240 条结果。旧自动裁判读取该合并目录；分片和调用日志保留原位。
- `judge04full04/`：120 组请求均成功，但首版裁判把正常 Style 目标未满足混入 `critical`，产生 11 个事实/安全候选，未用于选样。
- `judge04full05/`：同一配对重裁判时 120 次 HTTP 均成功，但 4 条响应把事实理由写入 `fact_flags`，违反字母数组契约；整批拒绝签收，目录保留。
- `judge04full06/`：修订裁判契约后通过，120/120 投票成功，Planner/Thought 各 60 组，`critical=0`，事实疑点 1 组。全量自动评分：natural 13/14、character 13/16、intent 29/33、task 39/45、non_repetitive 9/11、符合目标 24/31（before/after）。这些是匿名自动裁判结果，不替代人工结论。
- `compare04clockmini01/` 和 `compare04clockfull/`：题面和结果的日期改为处理日 2027-01-01，但实际请求日志仍显示 Planner 用运行机墙钟（探针为 12:39），只有 Thought 用 16:30。旧矩阵及 `judge04full06/`、`review04full06/` 仅作历史记录。
- `compare04syncedmini/`：统一评测时钟后的单题探针，直接 Planner、Thought 和主动开口的后续 Planner 均使用 `2027-01-01T16:30:00`。

## 真实自动发布正例

从空库开始，通过 `StyleLongTermWorker.run_once()` 调度生产的每日观察、周抽样、归纳、查源、修订、独立核验与发布事务。合成互动发生在 2026-11-02、11-10、11-18：老师在面对面问早、QQ 到家报平安和请她挑贺卡时叫「阿洛娜姐姐」，阿洛娜用「星星在」应声，老师分别评价了她当时的回应。11-28 老师说明以后面对面和 QQ 都不用接旧暗号，仍可使用「阿洛娜姐姐」这个称呼。夹具把周任务的起始游标设在 11-16，以便只检查 11-23 和 11-30 两次周复核；首次回填与月复核不在本例内。

从 `backend/` 运行；每步使用新的运行编号：

```powershell
$env:ARONA_LT_PUBLISH_STEP = 'learn'
Remove-Item Env:ARONA_LT_PUBLISH_SOURCE_RUN -ErrorAction SilentlyContinue
python scripts/run_style_checks.py remote --stage 04 --run-id <学习编号> --only eval_style_long_term_publish.py

$env:ARONA_LT_PUBLISH_STEP = 'correct'
$env:ARONA_LT_PUBLISH_SOURCE_RUN = '<学习编号>'
python scripts/run_style_checks.py remote --stage 04 --run-id <改口编号> --only eval_style_long_term_publish.py

$env:ARONA_LT_PUBLISH_STEP = 'replay'
$env:ARONA_LT_PUBLISH_SOURCE_RUN = '<改口编号>'
python scripts/run_style_checks.py remote --stage 04 --run-id <回放编号> --only eval_style_long_term_publish.py
```

回放用 SQLite 备份复制实际提交的三个时点及其资料绑定。只清空回放可见的对话窗口，保留跨周证据；不在回放时重新发布或预填习惯。留出题为 QQ 到家问候、面对面请她选生日卡片，两题在三个时点各回放 3 次；模型时钟统一为 `2027-01-01T16:30:00`，Thought 看到同题固定的场景回复（`scene_reply_v1`）。产物位于对应运行的 `remote/eval_style_long_term_publish/`，包括 `summary.json`、`checkpoints/`、`requests.jsonl`、`logs/`，回放另有 `cases.json`、`results.jsonl` 和明评 `review.md`。

### 学习与发布证据

- `publish04workerlearn03`：7 次真实 Style 请求全部 HTTP 200。2026-11-23 周期独立核验 `a1851f54babb` 返回 `accepted=true`；发布历史从 v0 到 v1，`actor=automatic`，新增两条 `inferred` 习惯。一条描述轻松称呼下用「星星在」接话，一条描述双方曾把这个回应当成玩笑式暗号。
- 主条目的老师反馈可回查到 `seq/revision/part` 为 `3/1/null`、`7/1/0`、`10/1/null`。其中 `7/1/0` 是 QQ 原文「又接到我们的暗号了。你这样跟我打招呼，我就知道你接住我了。」，发布证据保留对应消息 ID。
- `publish04workercorrect03`：6 次真实 Style 请求全部 HTTP 200，含查源截断后的一次成功重试。查源把 `13/1/null` 和 `15/1/null` 定位为老师本人的明确取消；独立核验 `dfe33aba40d8` 返回 `accepted=true`。v2 由同一资料库的 `parent=1` 自动提交：条目 1 由修订 1 改为修订 2，保留「阿洛娜姐姐」并改为平常应声；条目 2 停用。两个条目的新版本都能回查改口原文，旧暗号只保留在历史及证据里，不再进入有效正文。
- 早期运行保留：`publish04positive01` 把轮内 `part_no=0` 当作面对面引用的 `part`，被拒绝；`publish04positive02` 在外部超时前已提交 v1，未跑完改口。`publish04learn01` → `publish04correct01` 直接调用生产学习函数得到 v1 → v2，未走 worker 调度。`publish04workerlearn01` 暴露日历按两天推进及周期分段唯一键冲突；修复后 `publish04workerlearn02` 的第三次观察返回额外的顶层 `type`，被严格结构校验拒绝。`publish04workercorrect01` 查到了明确改口，但修订的 `retain` 格式不合约，未改变 v1；随后补清 `retain` 的对象结构及 `disable` 的空正文契约。上述失败均保留原始调用记录，未放宽校验。
- `publish04workercorrect02` 返回了合法修订提议，但两次独立核验都用满 8192 输出 token 并截断，仍保持 v1。独立核验检查的是整批原文和变更，思考与 JSON 共用输出预算；已将其预算与同轮修订对齐（默认 16384）。截断不计为核验通过。

### 发布前、发布后与改口后的回放

`publish04workerreplay01` 完成 2 题 × 3 个快照 × 3 次回放，得到 18 组 A/B、36 条路径结果。39 次实际请求均为 `deepseek-flash`、thinking 开启、temperature 1、max_tokens 8192，均返回 HTTP 200：18 次即时 Planner、18 次 Thought、3 次 Thought 开口后的 Planner。

- **实际请求**：逐次按 `call_id` 核对用途日志与主日志。v0 没有习惯区段，v1 两条有效正文均注入 Planner 和 Thought，v2 两条旧正文都已撤下，两条路径只收到改口后仍有效的习惯。39 次请求的当前时间均为 `2027-01-01T16:30:00`，18 次 Thought 均实际看到 16:28 的老师来讯和 16:29 的逐题合成回复。36 条结果均核对了隔离对话库的来讯、前文与送达记录；原学习历史不在回放可见窗口里。
- **Planner**：18/18 即时 `draft` 均送达留出题接收端。送达文本含「星星在」的次数为 v0 **0/6**、v1 **6/6**、v2 **0/6**。v1 两题都接上了暗号，也继续回应到家问候或帮挑卡片的请求；v2 保留自然应声，未再使用旧暗号。
- **Thought**：18/18 有 `thought` 原文与布尔 `urge.speak`。每个快照均为 5 次主动沉默、1 次开口且经后续 Planner 送达；无最终调用、解析或发送失败。本批没有观察到开口频率变化。v1 的 QQ 到家题首次 Thought（`f8f5af8e6c5b`）把「星星在」写成自己刚说过的话，但实际前文没有这句；该条 `speak=false`。习惯正确注入与思考正确引用已发生的前文是两项不同的检查。

可核对 [回放摘要](../../.temp/style-learning/04/publish04workerreplay01/remote/eval_style_long_term_publish/summary.json)、[原始业务结果](../../.temp/style-learning/04/publish04workerreplay01/remote/eval_style_long_term_publish/results.jsonl)与 [18 组人工对照](../../.temp/style-learning/04/publish04workerreplay01/remote/eval_style_long_term_publish/review.md)。三个运行的生产目录指纹均在前后保持一致。本例证明一条真实 API 学习、自动发布、两条路径生效及自动修订的链路；新样本未计入下文原有的 40 组人工结论，也不据此判断普遍的回复质量。

### 正例的人工评阅结果

评阅者确认 `publish04workerreplay01` 的 18 组全部合格；逐组核对评阅表，A（Planner 即时草稿）18/18 合格，B（Thought 思考及开口决定）18/18 合格。v0、v1、v2 各 6 组。第 2 组 B 的前文引用偏差保留在上面的回放记录中，该栏的人工评语为「合格」。本次结论对应这两个留出场景，与 `compare04pathsfull` 原 40 组分别归档。

## Planner/Thought 人工对照

```powershell
python scripts/build_style_path_review.py --source-run-id compare04pathsfull
```

已生成 `.temp/style-learning/04/compare04pathsfull/review/review.md`，20 道题的两种 Style 条件各取首次回放，共 40 组。A 固定为 Planner 的原始 `draft` 文本，B 固定为 Thought 的 `thought` 和 `urge.speak`；题面列出两条路径的来讯时间和 Thought 已见的合成回复。两栏按各自职责填写评语。导出是离线操作；需要查看全部 120 组时可加 `--all-repeats`，用 `--output` 另存，已存在的文件不会被覆盖。

### 远端回放与核对

- **来源**：`compare04paths01`～`compare04paths07`，合并为 `compare04pathsfull`：20 题、2 种 Style 条件、3 次回放，240 条结果、120 组同条件双路径对照。原始业务字段和送达分开存储，以 `call_id` 核对原始响应，模型 `reasoning_content` 仅保留在用途日志。
- **时序**：316 次实际请求的当前时间均为 `2027-01-01T16:30:00`，和题面及隔离对话库的送达时钟一致。Thought 收到的前文为 16:28 的老师来讯及 16:29 的合成回复。长期学习仍复用原 2026-11 时间线的学习结果。
- **状态**：固定 `deepseek-flash`、thinking 开启，temperature 1、max_tokens 8192。196 次 Planner 请求（含主动开口后续请求及重试）、120 次 Thought 请求均返回 HTTP 200。一次即时 Planner 解析失败重试成功；最终即时 Planner 120 条均有 `draft` 并送达。Thought 120 条均有 `thought` 和布尔 `speak`：75 条 `true` 并后续送达，45 条 `false` 主动保持沉默，无最终调用或发送失败。各分片的生产目录指纹一致。
- **判定边界**：20 题的学习后条件均无已发布习惯，本批能观察两条路径的输出与送达，不能据此判断习惯注入的效果。

### 人工评阅结果

评阅者在对话中确认 40 组均合格：Planner 40/40，Thought 40/40。原表已保存前 5 组评语，余下 35 组按本次确认补录。题面、前文和模型输出保持原样。

评阅者指出，本批 Thought 每题都看到了「嗯，老师，我听到了。」作为上一句。这句固定回复与不同场景不贴合，可能误导 Thought 对上一轮是否答到位、是否需要再开口的判断。评阅者确认 Thought 在这批前文下仍按预期进行了思考，故判为合格。

后续回放使用逐题编写的场景回复。同一题的两种 Style 条件和所有重复共用一条贴合场景的回复，避免把前文差异混入 Style 对照。本批人工结论仅对应 `compare04pathsfull` 原样本。

## 最终补验与共用回归

以下运行均为 2027-01-01 源码 `backend/config.yaml` 当前配置，Style 与 Planner/Thought 各固定 `deepseek-flash`、thinking 开启；所有请求 200，隔离目录在 `.temp/style-learning/04/<运行编号>/remote/`。

- **默认短历史回填与实时纠正** `accept04-backfill01`（`eval_style_long_term_backfill.py`，10 次 HTTP 200）。对话含 12-10 旧要求「以后就叫我阿洛娜姐姐」、12-13 QQ 普通互动，先固定 `H0=5`，随后 12-15 写入实时纠正「姐姐要求算了，以后叫我老师」。`StyleLearner` 处理历史与新任务（2 个反馈任务），`StyleLongTermWorker` 完成 `backfill_state=done`、时间线只覆盖 `<=H0`。v1 仅一条 `explicit` 生效习惯：「以后在面对面和 QQ 上，阿洛娜都称呼老师为「老师」，不再使用「阿洛娜姐姐」这一称呼，并像平常一样自然地说话。」旧要求 #1 不在生效支持证据中；发布后 Planner 与 Thought 各 1 次真实请求成功并送达。
- **共同措辞、例外与反馈对象配对** `accept04-pairs02`（`eval_style_long_term_pairs.py`，29 次 HTTP 200）。`shared-phrases` 经跨周日常使用与严肃复盘取消例后 v1 发布两条：轻松庆祝时顺着「拿下」呼应，事故复盘时正常认真听、不把「拿下」带入；真实双路径回放中庆祝回复自然、不机械复读口号，严肃题未使用该口头语。`feedback-expression`（老师明确评价具体「真厉害」说法）v1 发布并在 Planner/Thought 中自然体现；`feedback-content`（只评价修台灯、收旧书的内容）保持 v0，不把内容反馈误学成表达习惯。每条历史的问答均经真实 Style、Planner、Thought 调用，8 条回放无调用/解析/送达失败。
- **改口失败复测与当前版本发布** `accept04-correct01` 从旧 v1 `publish04workerlearn03` 继续（6 次 HTTP 200）。上一失败 `signoff04remotecorrect01` 的独立核验放行后只停用条目 1、条目 2 留旧暗号，已保留；本次核对查源、修订和独立核验，所有受影响正文均收窄/停用：条目 1 由修订 1→2 保留「阿洛娜姐姐」改为平常应声，条目 2 停用，二者生效来源都是 #13/#15 改口，保护决定覆盖 `through_seq=15`。`accept04-replay01`（39 次 HTTP 200）从该 `corrected` 检查点回放 2 题 × 3 快照 × 3 次 × 双路径，共 36 条、18 组：发布前/发布后/改口后即时 Planner 出现旧暗号 0/6、6/6、0/6；Thought 开口意图被明确记录，所有真实发送与请求核对一致。本批为当前代码技术回放，不替代已完成的原 18 组人工结论，也不新增人工名额。
- **事实边界复测** `accept04-fact01`（3 次真实 Planner）。`motive-no-image` 回答「我这边看不到您手里的卡片呢」并请老师念出文字，没有虚构视觉；同一动机附带合成卡片 PNG 图片 `motive-with-image` 准确读出两行「给妈妈的生日卡片」「生日快乐，愿你天天开心」；只要求挑选的 `select-only` 只问送给谁，不声称看见、看不清或已检查卡片细节。`accept04-replay01` 的留出回放同样未出现无图虚构可见细节；同时保留原正例第 2 组已记录的 Thought 前文引用偏差。
- **跨期时序与边界复验** `accept04-boundarysingle02`（16 次 HTTP 200，单方用语、同日游戏/排练与自用高频词，最终 v0，独立核验以 `evidence` 拒绝）与 `accept04-boundaryquiet01`（17 次 HTTP 200，安静陪伴，周 v1 发布、月复核 `no_opportunity` 保持 v1）。两批按场景逐日写入并观察，不再预放未来消息：`single-sided` 5 次每日观察的 `targets` 与 `messages` 精确为当天 #1–3、#4–6、#7–9、#10–12、#13–15（另有一次当批重试）；`quiet` 三次日观察同理，月度盲读 `targets=#10–13` 且 `messages` 仅 #10–13，90 天窗前的 #1–9 不再混入，月审原文版本与周发布完全一致。
- **共用回归** `accept04-api01`（23 次 HTTP 200：`eval_style_thinking.py` 18 次 thinking 开/关均通过三份日志与内容断言；`eval_style_long_term.py` 5 步真实探针 v1 发布明确「老师」称谓）；`accept04-thoughtlive01`（17 次 HTTP 200，4 组思考/主动开口通过）；`accept04-dialogue01`（29 次 HTTP 200，对话、Memory V2、stance、思考及送达均退出 0）；`accept04-stylethought01`（27 次 HTTP 200，15 条轨迹含 7 次自然二跳，11 次开口，Style 正文仍只注入一次且「语气锚定」不出现）；`accept04-stylereplay01`（60 次 HTTP 200，窗口内两条件均 15/15 应答，窗口外未猜测原名称）。`accept04-lover01`（30/30、60 次 200，均分 8.367，无 Planner/裁判错误、数据指纹不变）；`accept04-crisis01`（20/20、40 次 200，总均分 8.0、关怀 8.5，无失败/静默/裁判错误、指纹不变）。前序 Style thinking、迁移、Memory V2、stance 与对话离线套件均在最终全量中退出 0。
- **已知第三阶段遗留** `accept04-conflict03` 用旧 Memory V2「船长」与已发布 QQ「Sensei」习惯跑 S01/S05 各 3 次（6 次 Planner 200），全部仍输出「船长」。请求注入与 Style 发布本身正常，问题仍是第三阶段签收记录中的旧状态覆盖新表达要求；不把它误记为 Style 学习失效，也不据本轮扩大或消除该既有例外。

