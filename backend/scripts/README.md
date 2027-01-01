# 记忆库调试脚本

长期记忆同时写在两处（另有 SQLite FTS5 全文索引）：

| 存储 | 默认路径 | 说明 |
|------|----------|------|
| SQLite | `data/memory/memory.db` 表 `memories` | 权威正文：`key`、`content`、`category`、`source` |
| FTS5 | 同库虚拟表 `memories_fts` | 分词检索 |
| Chroma | `data/memory/chroma/` collection `arona_memory` | 向量检索，id 与 `key` 相同 |

路径以 `config.yaml` 的 `memory.db_path` / `memory.chroma_path` / `memory.collection` 为准。

**所有命令都在 `backend/` 目录下执行**（需要读到 `config.yaml`）。

```powershell
cd backend
conda activate shittim-chest   # 或你的后端环境
```

---

## Style 手写习惯和第二阶段验收

本机维护入口为 `python scripts/maintain_style.py --help`，文件格式、备份、版本恢复和重置见[后端说明](../README.md#style)。首次建库和重置需停服。禁止把测试习惯导入真实数据目录。

多批次合并选择 40 组独立人工复核题可运行 `python scripts/build_style_review.py`。默认读取本阶段隔离评测结果并写入仓库 `.temp/style-learning/02/stage-review-final/`。只把 `review.md` 交给评阅者；同目录 `private/` 和 `stage-review.superseded/` 归档含来源与评分映射，留在本机。输出目录已存在时脚本会拒绝覆盖。揭盲使用 `python scripts/eval_style_blind.py --reveal <review.md>`。`python scripts/test_style_review_unit.py` 检查 40 组数量、场景覆盖和未填写评分拒绝揭盲。

从 `backend/` 运行 `python scripts/run_style_checks.py offline --run-id verify02`，`baseline` 可单独比较空资料请求，`portable` 验证解压运行。`renderer` 只记录本地兼容性，回复质量评测仅使用远端 `remote` 与 `blind`。后两者使用本机 API，会产生费用，命令和结果说明见[离线记录](../../docs/style-learning/02-prompt-integration-offline.md)与[远端记录](../../docs/style-learning/02-prompt-integration-remote.md)。产物位于仓库 `.temp/style-learning/02/`。

第 2.5 阶段命令加 `--stage 02.5`，产物改在 `.temp/style-learning/02.5/<运行编号>/`，旧命令默认仍为 `02`。离线包含新增配置、客户端、日志和注入测试；真实 Style 探针 `python scripts/run_style_checks.py remote --stage 02.5 --run-id probe025 --only eval_style_thinking.py` 仅用 `config.yaml` 的 `style` 连接，在内存切换思考，读取不含真实数据的固定正反例，并核对实际请求、返回及三份日志。该命令产生真实 API 费用。默认/显式开启思考读取超时为 240 秒，显式关闭为 60 秒。`blind` 在 02.5 仅输出模型自动评分，不生成人工评阅表。

第三阶段命令加 `--stage 03`，产物位于 `.temp/style-learning/03/<运行编号>/offline/` 与 `remote/`。离线默认包含新增的 `test_style_feedback_unit.py`、`test_style_feedback_store_unit.py`、`test_style_feedback_loop_unit.py`、`test_style_migration_unit.py`、`test_style_memory_v2_unit.py`，以及前两阶段全部与对话、Memory V2、Planner、思考的回归。真实入口为 `eval_style_feedback.py`、`eval_style_migration.py`（存在即由 remote 纳入；使用 `style` 独立配置，仅发送虚拟对话）；`--pairs-source <目录名>` 可为第三阶段 `blind` 选择配对结果来源。真实 API 条件对照运行 `python scripts/run_style_checks.py remote --stage 03 --run-id compare03d --only eval_style_feedback_compare.py`，固定使用配置的 `deepseek-flash`，在隔离目录生成提取正确性、A/C/B/D/E 表达对照、五时点、自动裁判及 40 组人工盲评表（不是模型横评）。正式迁移工具为 `python scripts/migrate_style_preferences.py --help`：只读预览、授权远端预览、导入备份、核验、单独确认清理和恢复分别执行，默认不联网不写库；第三步起需停服。详见 [后端说明](../README.md#style)、[第三阶段离线记录](../../docs/style-learning/03-explicit-feedback-offline.md)、[真实 API 对照评估](../../docs/style-learning/03-real-api-comparison.md)和[人工盲评说明](../../docs/style-learning/03-human-blind-review.md)。

`python scripts/eval_style_tone.py --run-id tone04` 是单独的 30 个恋人 Planner 语气对照（A 原提示词 / B 新提示词加无关习惯 / C 新提示词加对应习惯；无 Renderer、独立思考循环、记忆和知识库；开启 Planner 自身 thinking 并保留响应中的 `reasoning_content`）。需要先设置 `ARONA_CHECK_DIR` 指向本阶段隔离根目录；使用本机 `planner` 配置，不写真实日志，结果位于 `.temp/style-learning/02/tone-test/<编号>/results.json`；30 条完整对照与 reasoning 见[表达风格 ABC 对照](../../docs/style-learning/02-prompt-integration-tone-comparison.md)。

第四阶段命令使用 `--stage 04`，产物位于 `.temp/style-learning/04/<运行编号>/offline/` 与 `remote/`。真实学习探针为 `eval_style_long_term.py`，默认回填短历史为 `eval_style_long_term_backfill.py`，共同措辞和反馈对象跨周配对为 `eval_style_long_term_pairs.py`，双路径回放为 `eval_style_long_term_compare.py`；这些脚本只把隔离合成材料送到配置好的远端服务。本地 Renderer/Generator 只做协议检查。第四阶段默认回填已有可用历史，若只学习新消息，应在首次运行前关闭 `style.backfill_enabled`。

真实自动发布正例使用 `eval_style_long_term_publish.py`，按 `learn`（空库至自动发布）、`correct`（追加改口并复核）、`replay`（三个保留快照双路径回放）分次运行。设置 `ARONA_LT_PUBLISH_STEP` 选择步骤，后两步用 `ARONA_LT_PUBLISH_SOURCE_RUN` 指定上一步成功的运行编号；每次使用新的 `--run-id`。命令、证据和人工对照位置见[第四阶段真实自动发布正例](../../docs/style-learning/04-long-term-learning-remote.md#真实自动发布正例)。

长期学习的写盘失败、发布/撤回、永久删除和 2,048 条完整回填在 `offline --stage 04` 下执行，使用合成旧记录、SQLite 限页、可控交错和停服维护子进程。复跑命令和判定边界见[故障与数据清理演练](../../docs/style-learning/04-long-term-learning-offline.md#故障与数据清理演练)。

完整回放可设置 `ARONA_LT_COMPARE_CASE_START` 与 `ARONA_LT_COMPARE_CASE_COUNT` 按题目分片，只重跑生成时可用 `ARONA_LT_COMPARE_LEARNING_RUN` 复用已通过的学习分片。分片完成后运行 `python scripts/merge_style_long_term_compare.py --stage 04 --output-run <合并编号> --source-runs <分片编号...>`，核对 20 题、240 条结果及两条路径的同题同条件对应关系。各分片开始生成时采集本机当地时间，同题各条件共用；合并和评阅沿用题面的原始时间。跨日学习与周期调度按各自的合成历史推进。

新一轮 Style 对照无需设置时间。只有在复核未记录时间的旧版配对归档时，才可根据当时报告将 `ARONA_STYLE_LEGACY_NOW` 设为原始本地 ISO 时间（`YYYY-MM-DDTHH:MM:SS`），复核后清除。该变量不影响新生成的请求，也不能覆盖已有的时间或解决时间冲突。详见[评测时间约定](../../docs/style-learning/testing.md#评测时间)。

人工对照运行 `python scripts/build_style_path_review.py --source-run-id <合并编号>`，离线导出 `.temp/style-learning/04/<合并编号>/review/review.md`。A 固定为 Planner 的 `draft` 文本，B 固定为 Thought 的 `thought` 和 `speak`，并列出各自的来讯时间和送达状态。Thought 的已回复前文按场景编写，同题的各 Style 条件共用。默认每题每种 Style 条件各展示首次回放，共 40 组；`--all-repeats` 展示全部回放，`--output` 可指定新文件。第四阶段直接填写评语，不走盲评入口。

## Style 第六阶段：长期运行评测

运行入口与范围见[第六阶段](../../docs/style-learning/06-evaluation.md#第六阶段执行入口)。本轮只使用 `offline --stage 06 --only test_style_evaluation_repairs_unit.py` 和隔离副本的定向复验。以下是原评测入口和已有产物的复算方式。远端 `history` 使用固定台词，`interactive` 仅学习真实送达；可用 `--timeline <名称>` 或 `--shard i/n` 选择独立轨迹。续跑保存父批次，要求同套件、同选择和 `--resume-from <父编号>`。报告时独立列出合成日历和回复生成的本地时间。

`--suite compare --learning-runs <批次...>` 读冻结检查点；`--holdout` 使用独立题库，`--calibration` 只比较实际输入用量。截断轨迹的初始与首周检查点经核对后，可用 `--calibration --calibration-prefix interactive/growth-new-0` 单独量测。该诊断不进入正式收敛。`--case-id` 运行单题诊断；主评和留出按完整题为单位分片。`blind --stage 06 --run-id <评分编号> --source-run-id <生成编号>` 生成三种裁判的独立结果。运行产物均在 `.temp/style-learning/06/<运行编号>/`，每次用新编号。

```powershell
python scripts/build_style_evaluation_review.py --source-runs main06:judge06,holdout06:judgeholdout06 --run-id review06
python scripts/build_style_evaluation_review.py --verify-review ../.temp/style-learning/06/review06/remote/review.md
python scripts/build_style_evaluation_review.py --reveal-review ../.temp/style-learning/06/review06/remote/review.md
python scripts/summarize_style_evaluation.py --run-id report06 --offline-runs offline06 --remote-runs history06 interactive06 main06 judge06 holdout06 judgeholdout06 --review-run-id review06
```

`--source-runs` 登记本轮所有可比批次；至少有 40 组有效独立样本后才选出评阅表。只把 `review.md` 交给评阅者，来源、映射和自动评分保存在 `private/`。复算需登记所有学习、生成、裁判和续跑父批次；没有人工结果时可省略 `--review-run-id`。恢复、阶段版本、关键异常和未覆盖项按第六阶段记录核对。

## memory_db.py

查看、改写 SQLite 记忆；其中 `upsert` / `delete` / `retrieve` 会走 `MemoryStore`，从而连同 FTS 和 Chroma 一起更新。

### 查看

```powershell
python scripts/memory_db.py list
python scripts/memory_db.py get favorite_drink
python scripts/memory_db.py count
python scripts/memory_db.py -c "SELECT key, content, category FROM memories;"
python scripts/memory_db.py -c "SELECT key, content FROM memories WHERE content LIKE '%草莓牛奶%';"
```

不带子命令则进入 SQL REPL，语句以 `;` 结尾：

```text
sql> .help
sql> .tables
sql> .schema
sql> SELECT * FROM memories;
sql> .quit
```

REPL 与 `-c` **只操作 SQLite**。在这里 `INSERT` / `UPDATE` / `DELETE` 不会更新 Chroma；改完 `memories` 后脚本只会提示 `.sync_fts`（重建 FTS，仍然不动向量库）。

### 同步写入

```powershell
python scripts/memory_db.py upsert favorite_drink "老师喜欢草莓牛奶" --category preference
```

可选 `--source`（默认 `debug`）。这会同时更新 SQLite、FTS、Chroma。

### 混合检索（会加载 BGE）

```powershell
python scripts/memory_db.py retrieve "老师喜欢喝什么" --top-k 5
```

这是线上同款 FTS + 向量检索，带 `min_score` 过滤，不是把向量库全部倒出来。

### 指定库文件

```powershell
python scripts/memory_db.py --db data/memory/memory.db list
```

`--db` **只覆盖 SQLite 路径**。`upsert` / `delete` / `retrieve` 用的 Chroma 仍来自配置，不要拿它去操作另一份临时库却指望向量写到别处。

---

## check_memory_sync.py

比对 SQLite `memories` 与 Chroma 是否一致。只读，不加载 embedding 模型。

```powershell
python scripts/check_memory_sync.py
python scripts/check_memory_sync.py --json
python scripts/check_memory_sync.py --ignore-meta
python scripts/check_memory_sync.py --db data/memory/memory.db --chroma data/memory/chroma
```

报告字段：

| 字段 | 含义 |
|------|------|
| `sql_only` | 只在 SQLite |
| `chroma_only` | 只在 Chroma |
| `content_mismatch` | 同一 `key` 正文不同 |
| `metadata_mismatch` | `category` / `source` 不同（SQL 的 `NULL` 视为空字符串） |
| `missing_embedding` | Chroma 有记录但没有向量 |

退出码：`0` 一致，`1` 有差异，`2` 读库失败。

末行示例：

```text
OK  sql=5  chroma=5  matched=5
INCONSISTENT  mismatches=2
```

---

## 同步删除

不要用 SQL 直接删，否则 Chroma（以及未手动 `.sync_fts` 时的 FTS）会留下脏数据。

正确做法：先查出 `key`，再用 `delete` 子命令。`MemoryStore.delete` 会同时删 SQLite、FTS、Chroma。

```powershell
python scripts/memory_db.py -c "SELECT key, content FROM memories WHERE content = '老师今天下午4点睡到晚上7点';"
```

精确匹配不到时：

```powershell
python scripts/memory_db.py -c "SELECT key, content FROM memories WHERE content LIKE '%下午4点%';"
```

或 `python scripts/memory_db.py list`。

假设查到 `key` 为 `afternoon_nap`：

```powershell
python scripts/memory_db.py delete afternoon_nap
```

多条命中就对每个 `key` 各执行一次。

### 核对

```powershell
python scripts/memory_db.py get afternoon_nap
python scripts/check_memory_sync.py
```

`get` 应提示没有该 key；同步检查应为 `OK`。需要确认检索不再命中时（会加载 BGE）：

```powershell
python scripts/memory_db.py retrieve "老师今天下午4点睡到晚上7点"
```

### 已经误用 SQL 删除时

只要还记得 `key`，再跑一次 `delete <key>` 即可：SQLite 已空也没关系，仍会删 FTS 和 Chroma。

`key` 也丢了的话，用 `check_memory_sync.py` 看 `chroma_only`，再对那些 key 执行 `delete`。没有按正文直接同步删除的命令。

### 不要这样做

```sql
DELETE FROM memories WHERE content = '...';
```

这只改 SQLite。`.sync_fts` 只能重建 FTS，不能补齐或清理 Chroma。
