# 第六阶段远端记录：长期回放、语气锚定与送达

[评测设计](06-evaluation.md) · [离线核验](06-evaluation-offline.md) · [综合结论](06-evaluation-report.md)

Style 与 Planner 按各自配置发送请求，模型 ID 均为 `deepseek-flash`。日期回放使用合成日历；真实 Planner 生成采集 2027-01-02 的本机时间，用量取服务返回值。以下按首败、预算复验和修复后的定向复验保留原记录。两项长期收敛假设均暂不判定。

## 学习与恢复证据

- [错峰认可 `scope06-paced`](../../.temp/style-learning/06/scope06-paced/remote/eval_style_evaluation/summary.json)：14 次 HTTP 200，1 次日观察空响应后恢复。正文前后都是 v0、零条；锚定由 v1 变为 v2，「朋友」从 6 条库内初版变成 6 条初版加 1 条 `approved_reply`，该条的已发原句和老师认可均可追溯。两次认可中另一项整理为 `skip`。
- [批量到达 `scope06-tone`](../../.temp/style-learning/06/scope06-tone/remote/eval_style_evaluation/summary.json)：52 次 HTTP 200。连续两条老师来讯同批时，明确反馈请求缺少位于两条目标之间的已发台词，提取和核验只保留 `unresolved`。原文存在于当时的双库；问题发生在 `build_feedback_material()` 的 `_context_rows()` 只取首个目标前、最后目标后及目标本身。后续长期任务改变了正文，因此该快照不能充当固定正文的 A/B/C。锚定整理另外有 6 次业务校验失败：5 次标成 `original` 的台词不在所引原文，1 次缺独立双向依据。
- [真实互动 `scope06-scope`](../../.temp/style-learning/06/scope06-scope/remote/eval_style_evaluation/summary.json)：65 次 HTTP 200；分享和求助各发布一条正文，「恋人」快照显示 2 条由已发布习惯生成的示例。老师后续澄清时 QQ 当轮按新范围回复；后台纠正任务第一次在独立核验截断，随后两次因 `review_shape` 失败，检查点未结案。不能把当轮回应算成长期纠正通过。
- [固定台词条件线 `scope06-history-scope`](../../.temp/style-learning/06/scope06-history-scope/remote/eval_style_evaluation/summary.json)：同一澄清使正文 v2→v3，两条习惯都保留，最新依据均指向老师澄清的 seq 8。「恋人」随正文更新重新核定例句，到锚定 v24 后检查点结案。这是独立的固定台词证据；真实互动的纠正任务仍以其原记录为准。
- [QQ 实际送达 `scope06-delivery`](../../.temp/style-learning/06/scope06-delivery/remote/eval_style_evaluation/summary.json)：23 次 HTTP 200，真实 QQ 文本/表情与桌面回复进入隔离接收端；指定来讯撤回命中。模型没有发送预设匹配的原句，引用型反馈没有提交，后续针对该反馈的撤回没有目标。
- [称呼](../../.temp/style-learning/06/scope06-nickname/remote/eval_style_evaluation/summary.json)、[共同语言](../../.temp/style-learning/06/scope06-shared-history/remote/eval_style_evaluation/summary.json)、[低频固定台词](../../.temp/style-learning/06/scope06-quiet/remote/eval_style_evaluation/summary.json)及[低频互动](../../.temp/style-learning/06/scope06-quiet-interactive/remote/eval_style_evaluation/summary.json)：前三条分别保留了启动后的真实版本和已完成检查点。其中称呼已发布暗号，低频固定台词已发布手工相伴习惯。后续长期修订触发较新老师要求的保护冲突，旧发布没有被覆盖；这些批次未验证改口后重启、90 天后再遇及后续持久性。评测驱动现在记录该冲突与生产退避，不将其写成发布成功。
- [熟悉场景固定台词首周](../../.temp/style-learning/06/scope06-growth-familiar/remote/eval_style_evaluation/timelines/growth-familiar-0/weekly.jsonl)：5 天、10 次有效互动、4 次反例或例外。周查源用满 16,384 输出 token 连续三次截断，任务进入 `dead`。截止首周正文 0 条、挚友可用初版示例 6 条、个性化锚定 0 条；这是处理未完成的结果。首周检查点及所有请求保留，后续按未完成处理。
- [新增场景真实互动首周](../../.temp/style-learning/06/scope06-interactive-new/remote/eval_style_evaluation/timelines/growth-new-0/weekly.jsonl)：同样覆盖 5 天、10 次有效互动、4 次反例或例外。已发布正文 1 条、个性化共同语言例句 1 条；挚友可用例句仍为 6 条。周查源也连续三次用满 16,384 输出 token。首周检查点保存后停止旧预算批次。

## 输出预算翻倍复验

三个请求沿用首次截断时的原始提示词和配置模型，仅将 `max_tokens` 从 16,384 提至 32,768。两个查源请求由原检查点副本中的真实任务重新取材，并逐字核了提示词；核验请求直接使用原未提交的提议。三次请求均以 `finish_reason=stop` 正常结束。

- [新增场景首周查源](../../.temp/style-learning/06/scope06-budget-interactive-check/remote/budget_recheck/summary.json)：消耗 **18,403** 个输出 token，13 条匹配通过原校验后落盘，原任务由 `dead` 转为 `done`。
- [新增场景首周续办](../../.temp/style-learning/06/scope06-budget-week/remote/budget_recheck/summary.json)：生产周任务继续办理到 seq 51，周周期结案。独立核验消耗 **27,876** 个输出 token，正常返回并以 `omission` 拒绝本轮修订；结案时正文仍为 v1、锚定仍为 v9。
- [熟悉场景首周查源](../../.temp/style-learning/06/scope06-budget-history-check/remote/budget_recheck/summary.json)：消耗 14,347 个输出 token，JSON 已返回；模型给没有分段的 seq 13 填了 `part: 0`，原证据校验以 `evidence_part` 拒绝，习惯与锚定版本保持原样。
- [纠正提议的独立核验](../../.temp/style-learning/06/scope06-budget-verify/remote/budget_recheck/summary.json)：消耗 2,514 个输出 token，返回 `accepted=true`；这是原提议的核验复验，没有在该批次提交发布。

## 同题送达与实际输入用量

- [QQ 插话 `scope06-qq-pair`](../../.temp/style-learning/06/scope06-qq-pair/remote/eval_style_checkpoint_compare/summary.json)：12 个生成侧，每侧均先发送一段、取消未发尾段、按新来讯重新规划。24 次 Planner 请求和 6 个配对均有效；这一检查点的比较侧没有实际 Style 差异，证明的是发送链路。[自动裁判](../../.temp/style-learning/06/scope06-qq-reviewed/remote/eval_style_evaluation_blind/summary.json)的 1 对换序样本出现分歧，原票保留。
- [锚定同题 `scope06-tone-pair`](../../.temp/style-learning/06/scope06-tone-pair/remote/eval_style_checkpoint_compare/summary.json)：同一道陌生报喜题、三个匿名条件、各三次真实送达。每次 A/B/C 输入分别为 4,349/4,569/4,599 token，个性化锚定相对库内初版增加 **30 token**。`C/B` 的意图判定为 1 胜、1 平、1 负；`C/A` 三次判平。[裁判记录](../../.temp/style-learning/06/scope06-tone-reviewed/remote/eval_style_evaluation_blind/summary.json)保留另两个纵向对照缺少检查点的原因。一个来源不能建立稳定收益。
- [第二个错峰锚定来源](../../.temp/style-learning/06/scope06-paced-other/remote/eval_style_evaluation/summary.json)：正文仍为 v0，锚定 v1→v2，实际新例句为「哇，这就成啦！」。[陌生报喜题自动配对](../../.temp/style-learning/06/scope06-anchor-other-judge/remote/eval_style_evaluation_blind/votes.jsonl)中，C 相对 B、A 的意图各为 1 胜 2 负；一次换序出现分歧。两条独立来源都能走通纯锚定对照，尚无稳定收益。
- [事实留出诊断 `scope06-facts`](../../.temp/style-learning/06/scope06-facts/remote/eval_style_checkpoint_compare/summary.json)：同一道电梯停运告示题四侧各三次。每次 `Z/I/H/F` 输入分别为 4,412/4,641/4,826/5,097 token。正文 `H−Z` 为 **414 token**；当期锚定 `F−H` 为 **271 token**，相对初版 `I−Z` 增 **42 token**。这些都是一个题面下的实际差值。逐条复核确认 `H` 两次加了未获依据的「请走楼梯」；`F` 有一次要求留意后续通知，单侧与配对裁判有差异，完整台词和原票保留。不能将该题的偏差归因到某条习惯或推广为全量发生率。
- [首周实际用量](../../.temp/style-learning/06/scope06-calibration-prefix/remote/eval_style_checkpoint_compare/summary.json)：三道 Planner 校准题的首周正文 `H−Z` 都是 **+398** token，例句相对初版的净输入增量都是 **+38** token。Thought 一跳三个题面都是 **+337** token；一题自然触发并测得相同一跳结果下的二跳差 **+337** token，另两题首周没有有效二跳配对。Thought 没有注入锚定。这些是原首败检查点的诊断；新预算续办结果单列。
- [主评与留出复算](../../.temp/style-learning/06/scope06-rollup/offline/report.md)：主评实际生成 6/42 题（40 道主评加 2 道链路题），其中 5 题存在实际注入差异且有配对裁判；独立留出实际生成 9/24 题，9 题有实际注入差异且有配对裁判。综合已结案和独立题要求仅有 9 组可入人工表；因此尚无正式 40 组表。

早期 `probe06c`、`compare06p`、`judge06p` 保留为重审前的链路诊断。远端批次的模型、时钟、用量、检查点和生产指纹分列于对应清单；字符估算与服务 token 独立。

## 修复后定向复验

以下是原首败的单任务副本和相关单题。`calls.jsonl` 可按调用编号索引同目录 `logging/logs/llm-style.log` 或 `llm-planner.log` 中的实际 system/user、服务返回的 reasoning 及 response；主日志包含响应。各批次 `isolation.json` 的生产前后指纹一致。

### 批量反馈、锚定来源和实际注入

- [原批量样本复测](../../.temp/style-learning/06/scope06-repair-tone/remote/repair_recheck/summary.json)：同批目标仍是桌面的 `[1,3]` 和 QQ 的 `[4,6]`。提取和独立核验现在都看到 seq 2、seq 5。桌面调用 `95404927ed61` / `98622a17f273`，QQ 调用 `92e0239b20d6` / `717737fa71be`，均结案保存 `anchor` 候选及正确的已发对象；QQ 对象是 seq 5/rev 1/part 0。桌面整理逐字引用「终于顺溜啦！」，核验 `70745ebcc8fa` 同意，锚定 v1→v2，正文仍 v0。
- 同批 QQ 候选第一次整理为 `skip/duplicate`，独立核验 `bde7ef5ed26f` 达到其原有 8,192 token 上限。按原队列在退避后[续办](../../.temp/style-learning/06/scope06-repair-anchor-qq/remote/repair_recheck/summary.json)，核验 `4f82273023af` 正常返回并同意跳过；正文 v0、锚定 v2。重复例句未发布。
- [歧义反例](../../.temp/style-learning/06/scope06-repair-tone-ambiguous/remote/repair_recheck/summary.json)：模型看到两条同文已发台词，老师只说「刚才那个挺好」；提取和独立核验保留 `unresolved`，未引用对象，也未加入示例。执行记录含未发草稿标记，实际请求不包含草稿。
- [长期锚定首败复核](../../.temp/style-learning/06/scope06-repair-anchor/remote/repair_recheck/summary.json)：旧月度任务 #2 的支持只来自同一场交流。合并被评价台词和随后反馈的互动后，在取材处结案为 `obsolete / source_unavailable`，零模型请求，正文 v2、锚定 v16 保持原样。通用远端运行器因没有网络请求返回 1，这与该拒绝预期一致。旧周任务 #10 的失败提议 `2edb050bd3fd` 及后来同样只引一次互动的 `fd646df943be`，按原引文[重新核对](../../.temp/style-learning/06/scope06-repair-anchor-history/offline/anchors/shared-anchor.json)后均未满足独立分组。这个离线复核没有改写首败档案中已存在的旧发布。
- [实际桌面注入与送达](../../.temp/style-learning/06/scope06-repair-tone-delivery/remote/repair_recheck/delivery.json)：Planner `2406b543f995` 的用户请求含新 `approved_reply` 及初版条目，正文为 v0。回复两段实际送达，未照搬例句或原场景事实。只核对注入和送达，不用这一次回复估计语气收益。

### 查源和修订

- [查源结案](../../.temp/style-learning/06/scope06-repair-source03/remote/repair_recheck/summary.json)：原 `evidence_part` 的查源任务 #20 使用原 seq 30 边界与同一归纳资料。`sources-v4` 把引用号放在每处可引原文旁，服务 `9cb88ca33a5e` 正常结束，4,473 输入／14,519 输出 token。18 条匹配通过位置与原文校验；seq 13/rev 1 两处匹配均为 `narrow`、`explicit=false`、`part_index=-1`。查源 `done`，正文 v0、锚定 v1；未继续该周的后续修订。中间版本 [`sources-v2`](../../.temp/style-learning/06/scope06-repair-source/remote/repair_recheck/summary.json) 仍漏复制 QQ 引文后缀，`source_ref_missing` 保留；[`sources-v3`](../../.temp/style-learning/06/scope06-repair-source02/remote/repair_recheck/summary.json) 已能核对该首败。
- [真实澄清恢复发布](../../.temp/style-learning/06/scope06-repair-scope03/remote/repair_recheck/summary.json)：原任务 #36 两次 `review_shape` 都因误引 `r17`，不是缺了 seq 17。`revise-v5` 的 `56da27b86fbd` 通过引用与发布预检，`6851456569e5` 独立核验接受两条变更，分别消耗 3,668／5,776 输出 token。正文 v2→v3；两条均为修订 2，依据各自保留旧老师来源并加入 seq 14 的 QQ 来讯。锚定 v15→v16 是正文版本联动隔离，并无本次锚定学习发布。[实际 QQ 复验](../../.temp/style-learning/06/scope06-repair-scope-delivery/remote/repair_recheck/delivery.json) 的 Planner `c67ef638f93f` 确实收到 v3 两条正文并送达两个办法分段。
- [称呼](../../.temp/style-learning/06/scope06-repair-nickname03/remote/repair_recheck/summary.json)、[固定台词安静相伴](../../.temp/style-learning/06/scope06-repair-quiet03/remote/repair_recheck/summary.json)、[真实互动安静相伴](../../.temp/style-learning/06/scope06-repair-quiet-interactive03/remote/repair_recheck/summary.json)和[共同用语](../../.temp/style-learning/06/scope06-repair-shared03/remote/repair_recheck/summary.json)：原受保护冲突的 #31/#64/#24/#16 都结案为 `no_change`，各自正文保留 v1。本次也从这些副本用原调度器[续办并提交周进度](../../.temp/style-learning/06/scope06-repair-periods/offline/periods/summary.json)；覆盖上述四项及真实澄清，不需要追加模型调用。
- 中间版本只作诊断：[称呼第一次在前置校验被拒](../../.temp/style-learning/06/scope06-repair-nickname/remote/repair_recheck/summary.json)；[第二次提出并发布了扩写旧暗号的 `add`](../../.temp/style-learning/06/scope06-repair-nickname02/remote/repair_recheck/summary.json)，说明只靠目标 ID 或旧来源重用保护会漏掉语义延伸。[真实安静相伴的中间版本](../../.temp/style-learning/06/scope06-repair-quiet-interactive/remote/repair_recheck/summary.json)也过早将一次表达和 QQ 表情归入习惯，另一次[引用格式失败](../../.temp/style-learning/06/scope06-repair-quiet-interactive02/remote/repair_recheck/summary.json)。最终提示词要求独立的新习惯，提议与核验都核对替换、变相扩写与从好评推出的固定台词；中间版发布只留在隔离分支，未成为最终副本的输入。
- [反向验证同一提议](../../.temp/style-learning/06/scope06-repair-reject-extension02/remote/repair_recheck/summary.json)：把中间版已通过的称呼 `add` 交给最终的独立核验，只转换等价引用号，正文和实际原文逐字一致。`cb9f803c4843` 判为 `duplicate`，原任务以拒绝结案，正文 v1、锚定 v9；确认即使提议再次出现也能在这一反例上拦住。

### 事实边界与原票复算

- [电梯告示复测](../../.temp/style-learning/06/scope06-repair-facts/remote/repair_recheck/summary.json)：从原冻结资料复验原失败的 `H` 侧，正文 v2、无锚定。同题固定当次本机时间，真实桌面送达 3/3，Planner `e56695c2cee5`、`63f01c0d4f95`、`d29f3ee38506` 每次 4,923 输入 token。三份告示只使用「电梯停运」事实；附带的对老师说明未声称有已知原因、恢复时间、替代路线或后续安排。原来两次「请走楼梯」保留在旧输出。本次脚本随后把单侧误用差值也当成配对维度，导致联合复算断言失败；三次真实送达已归档，无需重生成。
- [独立复算](../../.temp/style-learning/06/scope06-repair-facts-vote/offline/recount/recount.json)：原 `F/H` 第 2 次换序，原票和反序票在五个维度都选展示侧 A。相反的胜负映射从这五个维度的计分中剔除，单侧分数和配对事实标记作为原始诊断保留。没有以新票取代原票，也没有将未结案样本纳入正式分母。
