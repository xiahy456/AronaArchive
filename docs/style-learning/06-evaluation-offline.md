# 第六阶段离线核验：长期评测与恢复

[评测设计](06-evaluation.md) · [远端记录](06-evaluation-remote.md) · [综合结论](06-evaluation-report.md)

**结果：第六阶段六个离线专项均已通过。** 生产基线为 `8b742899372a24c239c92b3d5ffcc24526ed14dc` 上已签收的 Style v6 工作区。本次只运行第六阶段的脚本。第一至第五阶段的原结论见[阶段总览](README.md#分阶段阅读与交付)。

## 执行与覆盖

- [`scope06-offline`](../../.temp/style-learning/06/scope06-offline/offline/report.md)：六个脚本退出码均为 0。覆盖隔离目录、网络审计、分片、真实协议路径的确定性配对、两跳请求关联、学习与回复隔离、周度指标、裁判契约和 40 组选样器。
- [`scope06-withdrawal`](../../.temp/style-learning/06/scope06-withdrawal/offline/report.md)：用固定远端响应模拟核验尚未返回时撤回来讯。迟到的修订未提交；重启后在生产退避到期点领取原任务，以 `source_changed` 结案，原习惯与修订不变。首跑 [`scope06-updated-offline`](../../.temp/style-learning/06/scope06-updated-offline/offline/report.md) 在退避尚未到期时要求队列已结案，断言失败；保留首败，复测给领取调用传入到期时刻。
- [`scope06-final-confirm`](../../.temp/style-learning/06/scope06-final-confirm/offline/report.md)：路径、独立收敛统计及匿名选样的定向检查通过。其中同一学习来源在多个主题中只计一簇；正文队列完成、锚定任务未结案时分别判定。
- [`scope06-budget-offline`](../../.temp/style-learning/06/scope06-budget-offline/offline/report.md)：用量、两跳和盲评有效暴露的专项通过。[离线复算](../../.temp/style-learning/06/scope06-rollup/offline/report.md)列出首批主评、留出和首周用量，保留未结案状态及全部缺测。
- [`scope06-budget-replay`](../../.temp/style-learning/06/scope06-budget-replay/offline/report.md)：翻倍后，第六阶段合成回放、纠正撤回和重启续办检查通过；所有被调用的长期 Style 任务均断言实际传入 32,768 输出 token。

## 故障和保留

- [真实子进程退出记录](../../.temp/style-learning/06/scope06-offline/offline/test_style_evaluation_faults_unit/crash-results.json)：习惯事务中退出保留旧版；提交后退出保留完整新版；锚定清空已提交、绑定文件尚未同步时重启补同步，没有重导初版；对话换库后拒绝使用原 Style 绑定。两库的完整性及高水位通过检查。
- [成套恢复与独立回退保护](../../.temp/style-learning/06/scope06-restore-guard/offline/test_style_evaluation_faults_unit/crash-results.json)：合成双库与绑定一起恢复，新输入顺序连续；已明确停用的例句不能借回退复活，习惯版本保持不变。[首跑](../../.temp/style-learning/06/scope06-restore/offline/report.md)把这次拒绝当成失败，随后按回退契约修正了预期。
- 回放验证默认永久、关闭永久后的默认 500 天、14 天和 60 天；清空上下文、删除原文、重置及再启动分别核版本/代次。已迁入短历史分支核回填前、后迁入表达偏好和不迁入三种起点，范围固定为启动前高水位，完成后可核对新进度。
- 本地固定响应仅证明时序、故障和存储行为。自然时间故障、实际启用后的备份换入与运营观察未验证。

上述通过批次的生产数据、日志和配置的前后指纹一致。示例命令及输出约定见[脚本说明](../../backend/scripts/README.md#style-第六阶段长期运行评测)。

## 修复后定向回归

[`scope06-repairs-final-offline03`](../../.temp/style-learning/06/scope06-repairs-final-offline03/offline/report.md) 只执行 `test_style_evaluation_repairs_unit.py`，退出码 0。实际 SQLite 取材覆盖批中已发片段、同 epoch、排除区间与事后台词；查源覆盖无分段、真实 QQ 分段、旧整行引用兼容、非法编号、说话人及先后。修订覆盖未知引用、旧输入和换编号保护、明确新纠正的落库、核验期间撤回及 `omission`。锚定核验逐字来源与独立互动；评分覆盖部分及全部维度的换序冲突。另核对长期提示词契约。

[`scope06-repair-facts-vote`](../../.temp/style-learning/06/scope06-repair-facts-vote/offline/recount/recount.json) 读取原始匿名票和反序票重算：五个比较维度均受顺序影响，胜负计数为空；独立的单侧判断及原始关键标记保留。本次不重叫裁判，不把原未结案题纳入正式分母。

[`scope06-repair-periods`](../../.temp/style-learning/06/scope06-repair-periods/offline/periods/summary.json) 在五个修订结果的副本中各启动一次生产调度，周进度落盘并核对正文和锚定版本。没有重新请求模型，也未继续下一周期。
