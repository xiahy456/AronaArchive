# 第三阶段真实 Style API 探针记录

2026-12-31，中国标准时间，Windows x64，Python 3.13.12，SQLite 3.51.1。基线同[离线记录](03-explicit-feedback-offline.md)。本记录列已实际运行的小规模真实调用；完整条件对照与人工盲评结果见[真实 API 对照评估](03-real-api-comparison.md)和[人工盲评说明](03-human-blind-review.md)，第三阶段已于 2026-12-31 正式签收。

## 隔离和配置

全部使用仓库 `.temp/style-learning/03/<运行编号>/remote/`，只发送合成对话与合成旧状态；Style 连接只从本机 `backend/config.yaml` 的 `style` 段读取（`deepseek-flash`，默认 `style.thinking: true`），不改写真实数据与会话。运行前后真实数据/日志/配置摘要保持一致。未读取或发送任何私人对话、截图、凭据到文档或报告。

## 已执行结果

```powershell
python scripts/run_style_checks.py remote --stage 03 --run-id probe03 --only eval_style_feedback.py eval_style_migration.py
python scripts/run_style_checks.py remote --stage 03 --run-id probeThinking03 --only eval_style_thinking.py
python scripts/run_style_checks.py remote --stage 03 --run-id probeMem03 --only eval_style_memory_v2.py
```

- `probe03/remote/eval_style_feedback.py`：退出码 0，3 次真实 HTTP 请求全部 200，均为思考开启模式 `enabled`、读取预算 240 秒。合成正例「以后在 QQ 上请叫我老师吧」经提议和独立核验自动发布为习惯正文，任务 `state=done, outcome=published, result_version=1`；合成负例「今天就不用给建议了」得到合法无变更，`outcome=no_change`，没有发布任何条目。主日志响应 3 条、`llm-style.log` 明细 3 条、`style.log` 统计独立写入；未出现 `(none)` 推理缺失（服务返回了推理字段）。
- `probe03/remote/eval_style_migration.py`：退出码 0，4 次真实 HTTP 请求全部 200，均为 `enabled`、读取 240 秒。合成旧状态「老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡」经拆分、原话匹配、提议和核验得到 `import:1, reuse:0, candidate:0`；导入后核验通过，确认清理后状态变为「老师喜欢蓝色，不喜欢喝咖啡」且 `active=1`，恢复后原始值、`created_at=100.0`、`updated_at=200.0`、`active=1` 与清理前一致。
- `probeThinking03/remote/eval_style_thinking.py`：退出码 0，18 次请求全部 HTTP 200；其中 `enabled` 12 次、`disabled` 6 次，服务返回推理字段 12 次；沿用第 2.5 阶段固定正反例和日志约定，未触碰第三阶段学习库。
- `probeMem03/remote/eval_style_memory_v2.py`：退出码 0，3 次 `memory_v2.extractor` 请求全部 HTTP 200（事件、承诺、状态更新）。合成输入「我不喜欢咖啡，别每次听我说困就建议我喝咖啡」与「以后在 QQ 上叫我老师吧。明早八点提醒我带伞」在 `style_managed=true` 下得到状态「老师不喜欢咖啡。」，承诺仅「老师要阿洛娜提醒自己带伞。提起时间是早上八点，只提醒一次。」；没有把表达要求写成状态或托付。

## 真实 API 条件对照与人工盲评

固定模型 `deepseek-flash` 的业务条件对照已运行：25 个 Style 提取任务、48 个 A/C 最终表达场景（另 B/D/E 子集 36 个）、1 个自动裁判 48 组和三个主题五时点，共 241 次真实请求。结果见[真实 API 对照评估](03-real-api-comparison.md)：原始 25 个提取用例中 3 条经负责人复核（X02/X05 夹具缺少明确修改对象与可定位上下文；X22 生活背景表达可接受），复核后有效 23/23 正确；E 条件旧状态覆盖新要求列为后续待办。这里的 A/C 是业务条件，不是模型 ID；从 48 组 A↔C 中选出的 40 组人工盲评已完成并揭盲：37 组全平、3 组 C 胜，C 无自然度/角色一致性退化、无事实或 C 侧违规，详见[人工盲评说明](03-human-blind-review.md)。

## 尚未执行与阻塞边界

未执行完整真实 API 提取正确性/生成遵循率矩阵、两种思考模式下的正式提议/核验/迁移重复对照、完整回放与长期运行评测；40 组人工盲评已完成。完整撤回后的幸存证据自动重审保留为后续补完整项；E 条件旧状态冲突消解列为后续待办。项目负责人于 2026-12-31 确认第三阶段正式签收；累计未覆盖范围与待办保留在记录中，不开始第四阶段默认回填。
