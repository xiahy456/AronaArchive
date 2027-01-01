# 第五阶段离线验收：个性化语气锚定

[阶段正文](05-tone-anchors.md) · [远端验收](05-tone-anchors-remote.md) · [共用规范](testing.md)

2027-01-02，中国标准时间，Windows x64，`arona-backend` 环境，Python 3.10.20，SQLite 3.53.2。基线为 `8b742899372a24c239c92b3d5ffcc24526ed14dc`，受测实现为该基线之上的工作区修改。离线脚本禁止访问外网，只使用仓库 `.temp/style-learning/05/` 下的临时资料和隔离接收端。

## 执行结果

以下命令在 `backend/` 运行；报告附逐脚本命令、退出码、耗时和运行前后指纹。

```powershell
python scripts/run_style_checks.py offline --stage 05 --run-id a05offlinefinal07
python scripts/run_style_checks.py portable --stage 05 --run-id a05portable05
python scripts/run_style_checks.py renderer --stage 05 --run-id a05renderer03
```

- [全量离线 `a05offlinefinal07`](../../.temp/style-learning/05/a05offlinefinal07/offline/report.md)：60 个脚本全部退出 0。包含第五阶段专项和对话、Planner、Thought、NapCat、Style、Memory V2、日志、迁移和清理回归。后续修复了第四阶段基线入口与新提示词比较错误，分别在[第四阶段入口](../../.temp/style-learning/04/legacy-baseline-after05b/offline/baseline/report.md)与[第五阶段入口](../../.temp/style-learning/05/a05baselinefinal08/offline/baseline/report.md)复跑通过。
- [`a05final03`](../../.temp/style-learning/05/a05final03/offline/report.md) 覆盖快照简化后的 6 项定向回归；[`a05anchor08`](../../.temp/style-learning/05/a05anchor08/offline/report.md) 补验合并、部分撤回和共同用语优先于习惯生成。所有脚本退出 0。
- [`a05final04`](../../.temp/style-learning/05/a05final04/offline/report.md) 复跑升级、旧偏好迁移、长期阶段及锚定专项；[`a05anchor09`](../../.temp/style-learning/05/a05anchor09/offline/report.md) 补验从有效发布恢复并生成独立新版本。所有脚本退出 0。
- [`a05worker10`](../../.temp/style-learning/05/a05worker10/offline/report.md) 核对停机与领取重合时归还任务；[`a05dispatch11`](../../.temp/style-learning/05/a05dispatch11/offline/report.md) 核对清空后 QQ 不会按旧稿提交沉默，重新规划只发送和记录一次。8 项定向回归全部退出 0。
- [`a05final06`](../../.temp/style-learning/05/a05final06/offline/report.md) 复跑提示词、锚定、评阅及送达等 6 项；[`a05ownersync12`](../../.temp/style-learning/05/a05ownersync12/offline/report.md) 复跑存储、升级和撤回等 4 项，验证外部绑定同步失败时习惯仍可读取，重试只补同步。另用[评阅副本](../../.temp/style-learning/05/a05reviewcheck02/offline/report.txt) 验证漏填与篡改题面会被拒绝、40 组模拟填写可正确解码。正式评阅与揭盲见[远端记录](05-tone-anchors-remote.md#40-组人工盲评)。
- [便携包 `a05portable05`](../../.temp/style-learning/05/a05portable05/offline/portable/report.md)：仅用包内 Python 运行；包内无私有数据库、绑定、令牌和模型权重。以空 Style API 配置首次启动，确认当前「挚友」的 6 条示例已本地导入且可用。通过包内 CLI 清空，再启动得到同一首次导入版本、零条。迁移和旧资料启动保护断言通过。
- [本地协议 `a05renderer03`](../../.temp/style-learning/05/a05renderer03/offline/renderer/report.md)：两个检查均退出 0。本地 Renderer 和 Generator 的输出仅用于验证改写与回落协议，不计入质量评估。

上述成功批次的 `backend/data/`、`backend/logs/`、`backend/config.yaml` 合并指纹在各次运行前后相同。早期便携检查 `a05portable02` 的测试在重启后又用维护命令读取源对话库，留下 SQLite 旁文件，随后移动主库的测试步骤因此触发保护。改用包内锚定元数据核验，`a05portable03` 的业务断言全过，但运行时外部日志发生变化，未作隔离签收；`a05portable04` 和 `a05portable05` 完整复测通过。没有切换或升级生产资料。

## 确定性验证

- **升级与恢复**：使用真实 v1 至 v5 结构的合成资料。v5 夹具带生效习惯和反馈候选，升级后保留原发布号和候选；原版备份仍为 v5。有习惯的初版 6 条完整入库，待核前无例句注入。恢复测试证明清空后的最新 `style-owner.json` 可以拒绝旧 SQLite 副本；代次不匹配或标记无法核对时也不当作新库。完整数据库与绑定文件一起被外部回滚时仍须另有可信的最新记录。
- **一次性导入**：三种关系分别核对 Markdown 的场景、台词与原始顺序。并发连接及独立进程只确认一个初版；启动补审先提交最终关系，再开始导入与学习。合法空段、首读空库、首清空和首次重置都按状态记账。写入失败整批回滚；数据库已提交但 `anchor_floor` 同步失败时，重试只补同步。移除错误残留例句或换关系均不触发重新导入。
- **学习、维护与删除**：合成响应覆盖替代表达、认可已发 QQ 分段、从多次互动复盘、从有效习惯生成、纯否定、合并与来源继承、人工新增待核、先停用后删除和版本保护。用原文标记搜索历史修订，核实整条或分段撤回后擦除依赖正文，独立初版保留。撤回撞上正在核验的任务时，迟到结果未发布；习惯修订失效会撤下依赖它的锚定。
- **请求与实际送达**：冻结基线的例句移除与相关提示词差异由 `test_style_baseline_unit.py` 逐项核对。单锚定、单习惯、两者皆有、两者皆空分别检查 Planner 文本和 QQ 图片请求，Thought 两套提示词无锚定。切阶段再切回时丢弃旧桌面草稿；QQ 发送首段后由另一数据库连接清空，旧尾段不提交传输，首段在接收端和原始库各留一次。

## 小库实测开销

[`a05measure01`](../../.temp/style-learning/05/a05measure01/offline/measurements.json) 在无生效习惯、每库六条初版的夹具上测量。24 次本地导入的 p50/p95 为 19.87/28.67 ms；每库读十次，240 次快照为 0.59/5.84 ms，送达前版本检查为 0.25/0.36 ms。检查点后的 SQLite 主文件在此夹具上仍占相同页数；这不是长期存储规模测量。超大示例库、真实多进程争用和轮转备份增长不由这组数据推断。

以上为实现与隔离验证。第五阶段的业务收益和签收状态以[远端验收记录](05-tone-anchors-remote.md)为准。
