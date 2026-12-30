# 第二阶段：手写习惯的离线验收和恢复演练

2026-12-31，中国标准时间，Windows x64，后端 `arona-backend` 环境，Python 3.10.20、SQLite 3.53.2。实现基于 `1a34ee901b6f0686f5956d2b5f27645238c47d42` 上的工作区。参见[阶段要求](02-prompt-integration.md)、[维护说明](../../backend/README.md#style)与[远端结果](02-prompt-integration-remote.md)。

## 复现

从 `backend/` 使用后端 Python，每次选择未用过的编号和模式。脚本会在仓库 `.temp/style-learning/02/<编号>/<模式>/<脚本>/` 创建测试根。`baseline` 用 `git archive` 导出上述提交的 `backend/app`，当前版与基线使用同一公共表情表、合成材料和时钟。`offline` 已包含这项比较。

```powershell
python scripts/run_style_checks.py baseline --run-id final02
python scripts/run_style_checks.py offline --run-id final02
python scripts/run_style_checks.py portable --run-id final02
```

`initial/baseline` 为变更前独立导出执行的 7 个重点脚本；均成功。正式检查以模式目录的 `report.md` 为准，每个子目录有 `console.txt`。运行器继承第一阶段的离线外连审计，设置子进程临时目录、缓存、后端根与日志，不使用真实数据目录。WS、QQ 以本机接收端或内存替身捕获。配置升级单独完成；验收前后 `backend/data/`、`backend/logs/` 和真实 `config.yaml` 联合指纹一致，`final02` 为 `b6382bb916cd07c02ba4905ed6bc64537f770e6eb9905e261da629e7bc871275`。未向用户库导入样本。

## 结果

- `final02/offline` 和 `signoff02/offline`：两次全量运行，40 个脚本全部退出 0。包含第一阶段 5 个对话库专项、对话启动及共用回归、Memory V2 全组、Planner、思考、stance、生活、NapCat、交互、危机、日志、渲染关闭和 5 个 Style 专项。模拟故障测试中的读库异常、网络错误、日志告警为注入的预期分支。`guards02` 额外复跑发送、撤回、日志与思考等 8 项，均通过。
- `test_style_baseline_unit.py`：26 组空资料消息与 SQLite 基线逐字相同。包括 3 个关系阶段 × 4 种 Planner 前缀、思考首跳和第二跳的 system、两跳材料、普通输入、截图、插话、主动动机与两条本地组装路径。`prompts.diff` 可审查非空时的完整提示差异。
- `test_style_injection_unit.py`：捕获 26 个模拟 HTTP 请求，含一次失败重试和一次思考调用。带图的文字区段只注入一次，正文首尾标记和中间连续空格保留。伪造同名标题作为引用处理。首跳中编辑资料或切换关系，二跳仍见同一版本；停用后旧结果不提交。逐句模板和训练端输入一致。日志轮转、错误、响应回显、详细日志、主日志和 trace 未检出合成敏感标记。
- `test_style_store_unit.py`：候选、停用、空发布、合并、冲突、暂停、恢复、撤回、对话清理、重置代次、错库/账号与损坏文件。两页共 502 条删除，在第 500 条后关库，重启从实际 `change_id` 续做。SQLite 写事务中子进程强制退出，旧发布完整。并发写 17 个版本，另一个连接读 100 次，未读到混版；`final02` 四条习惯的读耗时 P50 0.38 ms、P95 0.82 ms，限本机小样本。
- `test_style_config_unit.py`：独立配置、开关默认值、缺配置与占位值、真实 CLI 预览/提交、在线热更新、恢复、取消确认、重置后保留对话。未对独立 Style 服务做探测，本阶段该服务调用次数为零。`test_style_delivery_unit.py` 核对发送前失效、仅表情、主动拒绝、改写为空、QQ 成功前缀与同版回落。
- `final02/portable`：Windows 打包、压缩和解压、干净 PATH 下包内 Python 的启动和维护命令通过。模板开关、空连接、脚本清单、无 GGUF 和私人库的检查通过。完成同目录/外部迁移、重启、手写资料发布、再启动、重置及文件替换。
- 对 `verifyGuard/offline` 和随后针对最终并发、失效与请求检查代码执行的 `finalGuard/offline`，各复跑 7 个重点脚本，均全部退出 0。最终 `finalGuard` 包括 Style Store、delivery、config、injection、NapCat、交互日志和提示词基线检查。`git diff --check`、新增 Style 源码及验收脚本的 Ruff `F,E9` 静态检查通过。

## 升级和失败处理

已有第一阶段库可直接启动，缺少 Style 库时不自动建库。初始化只在隔离库演练。普通编辑保留稳定排序，关闭注入可回到原提示，暂停自动发布仍可人工维护。恢复会新建版本，存在已撤回材料或后续明确纠正时拒绝。重置后保留原始最高序号，拒绝旧代次任务和单独换回的旧 Style 库。对话库与 Memory V2 的文件格式未变。旧版程序回退步骤见维护说明；未在部署机器切换运行版本。备份若同时覆盖库与外部身份文件，应用无法自行重建其后的操作，须单独保留最新重置记录。

首轮 `test_thought_unit.py` 绕过 `Orchestrator` 构造器，改为走业务构造器后通过。HTTP 模拟密钥含非 ASCII 字符导致请求在组装认证头时失败，改用合法的合成值并确认真实发送边界。重构前缀时 `baseline` 检出主动 Renderer 分支少一个空格，恢复后 26 组一致。

`verify02/renderer`、`local02/renderer` 仅记录此前已执行的本地兼容性检查，含 Renderer V2.4 和 Generator V2.0、2048 上下文与 72 输出预留。长输入 5519 token 触发显式超限，未裁剪资料。按项目要求，**本地输出不评分，不纳入回复质量结论**。人工复核已完成，结果见远端记录；第二阶段已于 2026-12-31 正式签收（附已知例外，见[签收结论与例外](02-prompt-integration-remote.md#签收结论与例外)）。
