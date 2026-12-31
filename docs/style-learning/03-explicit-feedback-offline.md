# 第三阶段离线验收记录：明确反馈的自动学习

2026-12-31，中国标准时间，Windows x64，`arona-backend` 环境，Python 3.13.12，SQLite 3.51.1。代码基线为第 2.5 阶段签收提交 `b766dd7b1e803723ef6ba53edf2f386a790e2c3f` 加本次实施工作区。参见[阶段要求](03-explicit-feedback.md)、阶段实现计划（保存于本机计划目录 `arona-style-learning-03-explicit-feedback.md`）和[共用测试规范](testing.md)。

**状态：离线实现与回归通过，已随第三阶段正式签收。** 所有运行产物位于仓库 `.temp/style-learning/03/`，全部使用隔离目录和合成材料；真实 `backend/data/`、`backend/logs/` 和 `backend/config.yaml` 未被测试改写。

## 实施范围

- `app/style/schema.py` 升至 v2，新增明确反馈进度、输入、任务、规范化来源、证据链接、决定、候选和迁移批次；`StyleStore` 对完整 v1 先一致性备份再事务升级，未知或损坏版本拒绝自动修复。原始对话库和 Memory V2 表结构不变。
- `app/style/prompts.py` 统一构造 Style 材料：模型直接读取「老师/阿洛娜」和「面对面/QQ」，不传递内部 `role/method/direction`；包含提议、核验、拆分、原话匹配及迁移限定提示词。Style 正文必须从阿洛娜一侧写她如何称呼、说话、回应或相处，迁移和核验提示词明确拒绝只复述「老师喜欢……/希望被……」的旧状态陈述；明确反馈提议及迁移拆分、匹配、提议任务输出预算提高到 16384。
- `app/style/feedback.py`、`loop.py`、`service.py`：提交后唤醒独立后台任务，按原始 `seq/revision` 取材，严格校验伪造 ID、错版本、错角色、错分段、无依据扩展和旧决定绕过；语义核验通过后在单个事务内发布、记录来源和更新进度，合法空操作/候选/拒绝均留记录。正常聊天不等待后台。失败、缺配置、暂停和重启保留缺口；关闭 Style 时的显式区间不补学。
- `app/style/migration.py` 与 `scripts/migrate_style_preferences.py`：纯本地只读预览、显式远端授权、两库一致性备份、分步导入、单独确认清理、核验、续做和定向恢复。混合状态仅移除已核验且被已有或新习惯接管的片段，生活事实保留。远端预览先将选中状态拆成全部片段，再按对话页一次批量匹配；已有生效习惯的接管判断每个片段只请求一次（不再逐条已有习惯循环核验），且命令行不刷 `httpx` 逐请求日志。远端预览结果保存到 `style-migration-previews/<预览号>.json`，导入消费同一份记录并校验包含对话变更计数在内的数据摘要，不再重调模型；清理只合并删除边界处的分隔符，不改写其他原文；恢复按状态键去重，支持同一状态多个片段。
- Memory V2 状态/事件/承诺按 `style_managed` 切换职责提示，Planner 与思考提示区分「Style 已启用」和「当前是否有生效正文」；旧调用默认行为保持，`test_style_baseline_unit.py` 与新提示测试通过。
- `pack-backend.ps1` 加入迁移脚本并随便携包交付。`maintain_style.py` 的 `status` 增加反馈进度、失败、候选和最老等待，`show --evidence` 增加来源链接；初始化在已有库时核对不覆盖。

## 离线结果

```powershell
python scripts/run_style_checks.py offline --stage 03 --run-id final03
python scripts/run_style_checks.py portable --stage 03 --run-id pack03b
```

- `final03/offline`（以及更早的 `verify03/offline`）：**47 个脚本全部退出码 0**，运行前后真实配置文件摘要一致。包括 `test_dialogue_*`、`test_memory_v2_*`、`test_planner_unit.py`、`test_thought_unit.py`、`test_stance_unit.py`、`test_napcat_unit.py`、`test_style_store_unit.py`、`test_style_injection_unit.py`、`test_style_delivery_unit.py`、`test_style_client_unit.py`、`test_llm_logging_unit.py` 以及本阶段新增脚本。
- 新增专项：
  - `test_style_feedback_unit.py`：真实捕获完整提议/核验消息，核对发言字段仅为 `seq/revision/epoch/time/speaker/channel/turn/part_no/order_known/text/parts`，无内层 `role/method/direction`；正例自动发布，合法空操作零发布单次调用，纯认可只留候选，假来源校验失败保留原版且不推进连续完成进度，语义核验拒绝保留原版并结案。
  - `test_style_feedback_store_unit.py`：v1 备份与升级、队列发现/领取、失败缺口保留但不阻断后续独立批次、重试后连续进度推进、同证据换新 ID 被明确决定保护拒绝、撤销后整版恢复被拒绝。
  - `test_style_feedback_loop_unit.py`：提交/轮次完成通知唤醒、后台 HTTP 阻塞期间前台仍可读快照和提交下一轮、释放后自动发布；缺配置自动建库仍记录起点和待处理且不发布、不报失败任务。
  - `test_style_migration_unit.py`：本地预览零写盘（业务文件字节不变）、远端合成核验导入、备份清单、导入后可核验、单独清理只删已接管片段并保留 `老师喜欢蓝色，不喜欢喝咖啡`、重复清理幂等、定向恢复原始三字段和旧状态；两个片段同一页只发一次批量匹配，两个已有习惯只发一次接管判断且按片段分别返回目标编号。
  - `test_style_migration_contract_unit.py`：迁移模块专项契约与回归：拆分/匹配/接管/核验校验器、Style 抽取 16384 预算、阿洛娜侧正文与 `wording` 提示词、多页批请求与进度、合法附带候选忽略、校验失败降级候选与接管回退、传输错误中止、无证据/不确定/拒绝/纯候选/非法提议路径、状态筛选与 `from_seq`、已有习惯复用导入清理恢复、纯表达停用、备份篡改、预览后状态变化、后续写入拒绝覆盖、预览记录篡改/过期/对话撤回、导入中断同批次续做、重复导入幂等，以及同状态多个片段恢复去重和清理边界标点保护。
  - `test_style_memory_v2_unit.py`：Style 职责下状态槽位、混合状态保留、事件/承诺边界，Planner 与思考有无正文提示，关闭 Style 的旧调用提示回退。
- 便携包：`pack03b/offline/portable/check_dialogue_portable.py` 退出码 0，验证无全局 Python 启动、首次自动建库、`maintain_style.py init --apply` 幂等核对、v2 重置、随包交付 `migrate_style_preferences.py` 及文件清单。

## 边界和未完成项

- 离线记录不包含真实 API 行为结论。真实 API 已执行小规模探针、固定 `deepseek-flash` 的提取/条件/五时点对照、自动裁判及 40 组人工盲评，见[远端探针](03-explicit-feedback-remote.md)、[真实 API 对照评估](03-real-api-comparison.md)和[人工盲评说明](03-human-blind-review.md)。完整 120 场景多重复矩阵、全量历史回放和百万级性能基准未纳入本轮，记录为未覆盖范围；E 条件旧状态冲突消解列为后续待办，不作为签收阻塞。
- 完整撤回使某修订失效时当前实现保守停用受影响习惯并失效链接，未自动基于幸存证据重新提议发布；部分撤回会保留剩余原文的新修订待处理。已发布概括、人工停用保护和原始证据保留不变。该自动复核属于后续补完整项，不能把当前状态表述为已完成。
- 迁移工具的恢复采用备份目录定向恢复 Memory V2 旧状态并记录批次状态，不回拨 Style 库或对话库；已有后续写入会拒绝覆盖。旧习惯正文的人工清理仍通过 `maintain_style.py` 执行。
