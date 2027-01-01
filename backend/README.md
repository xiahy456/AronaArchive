# AronaArchive Backend

非交互式桌面AI 的本地后端：FastAPI WebSocket + AronaLM（llama-cpp）+ 关系气候决策 + SQLite 记忆 + DeepSeek 异步抽取 + 向量知识 RAG。

模板默认由远端 Planner 直接生成台词。开启 `model.enabled` 才会使用本地逐句 Renderer，并在 Planner 关闭或失败时回落到本地单模型。决策层可以选择沉默。回复质量评测统一使用远端 LLM。

## 模块详解


| 模块            | 路径                                       | 功能描述                                                      |
| ------------- | ---------------------------------------- | --------------------------------------------------------- |
| **服务入口**      | `app/main.py`                            | FastAPI 应用、健康检查、WebSocket 路由；启动时加载关系引擎                    |
| **对话编排**      | `app/orchestrator.py`                    | 老师输入先快照内状态再进循环；关系决策 → Planner（含【阿洛娜此刻】）或本地 → 循环动作由 draft 推导 → 生成 / 空 ack |
| **关系气候**      | `app/relationship/`                      | 信任/依赖/张力状态、事件 Δ 表、规则分类、气候分区与行动策略、JSON 落盘                  |
| **生命循环**      | `app/life/`                              | 阿洛娜内状态、自己的一天、匣外瞥屏与可打断的电脑操作；墙钟 tick 无冲动只换脸 |
| **主动事件**      | `app/proactive/`                         | 上线欢迎、空闲轻搭话、吃饭与睡觉照料、goal 回访、节日问候；连接表 + 调度落盘           |
| **Planner**   | `app/planner/`                           | DeepSeek 意图卡、情感白名单；只读气候档位与姿态，不见 A/B/C 数字                  |
| **模型加载**      | `app/model_loader.py`                    | llama-cpp-python 加载 GGUF；启动时用 Renderer prompt 预热并复用前缀 KV  |
| **WebSocket** | `app/ws_handler.py`                      | 会话连接、上线欢迎、消息分发、ASR 过滤接入                                   |
| **非对话交互**    | `app/interact/`                          | 摸头等手势白名单与系统事件指令；编排走 `handle_interact`                       |
| **输入过滤**      | `app/input_filter.py`                    | 丢弃空串 / 腾讯云 ASR 错误模板，避免误触发对话                               |
| **协议**        | `app/protocol.py`                        | 客户端/服务端消息类型定义                                             |
| **对话历史**      | `app/conversation.py`、`app/dialogue_store.py` | 独立 SQLite 历史、上下文窗口与撤回 |
| **知识 RAG**    | `app/knowledge.py`                       | ChromaDB 检索世界观知识                                          |
| **嵌入**        | `app/embeddings.py`                      | 本地 BGE 编码器（记忆 / 知识共用）                                     |
| **记忆存储**      | `app/memory/store.py`                    | SQLite + FTS5 + Chroma 混合长期记忆                             |
| **记忆抽取**      | `app/memory/extractor.py`                | DeepSeek 异步抽取（失败走正则）                                      |
| **Prompt**    | `app/prompt.py`、`app/planner/prompts.py` | Renderer / 本地回落消息组装；Planner system + user 模板。部件清单见下节      |




## 快速开始

终端用户请从 [Releases](https://github.com/xiahy456/AronaArchive/releases) 下载 `AronaArchive_Backend_v*_x64.zip`，解压后按包内 `README.txt` 配置并双击 `AronaArchive_Backend.bat`。不需要 conda / Python。维护者打包见下文「便携发布包」。

### 从源码启动

需要 conda 环境 `shittim-chest`（按 `requirements.txt` 安装依赖；若已装过 llama-cpp-python，一般不必重装）。

**1. 配置 `config.yaml`**

```bash
# 在 backend/ 目录下
copy config.example.yaml config.yaml   # Windows
cp config.example.yaml config.yaml   # Linux / macOS
```

按需填写：
- `model.enabled`：是否启用 Arona-Renderer 渲染修正；`true` 启用，`false` 不启用，只使用 Planner 草稿
- `model.gguf_path`：默认为 `AronaLM-Renderer-V2.4`，仅当启用 Arona-Renderer 时才有作用，若未启用则可以忽略
- `planner.enabled` / `planner.api_key`：默认开启远端 Planner；不填 Key 或关闭 `enabled` 时需要已启用的本地模型才能生成台词
- `style`：可选的[手写表达习惯](#style)。空资料沿用原提示词。启用后生效正文会随请求发给 Planner 和思考模型。
- `memory.extractor.api_key`：DeepSeek API Key（可选；不填则记忆抽取走正则降级）
- `knowledge.enabled`：是否启用世界观 RAG 知识库（默认 `false`，启用前请先灌库，相关指导见下文「世界观知识 RAG」）

**2. 放置模型**

如果启用了 Arona-Renderer 渲染修正，则需要放置 AronaLM-Renderer 模型文件；如果未启用则不需要放置。模型路径相对 `backend/`（示例为 `../models/...`），详见 [`models/README.md`](../models/README.md)。

**3. 启动服务**

从 JSON 版更新的用户先完成下方的[对话升级](#对话升级)。旧目录和新目录分开时，启动检查无法自动发现其他目录的历史，请显式指定源文件。

工作目录必须是 `backend/`：

```bash
conda activate shittim-chest
cd backend
pip install -r requirements.txt   # 若缺 fastapi/httpx/chromadb 等再装；无需重装 llama-cpp-python
python -m app.main
# 或
uvicorn app.main:app --host 127.0.0.1 --port 20456
```

默认 WebSocket：`ws://127.0.0.1:20456/ws`（与 Qt 客户端一致）。健康检查：`http://127.0.0.1:20456/health`。

### 公网

进程保持 `server.host: 127.0.0.1`。设 `server.public: true`，并填写 `server.token`（`python -c "import secrets; print(secrets.token_urlsafe(32))"`）。令牌为空或仍是 `YOUR_ACCESS_TOKEN` 时，`public: true` 或非回环 `host` 会拒绝启动。本机且 `public: false` 时不校验令牌。

防火墙只开放 443。Caddy 将 `wss://你的域名/ws` 反代到 `127.0.0.1:20456`（默认会转发 `Authorization`）。客户端 `websocket_url` 用该 `wss://` 地址，`aronalm.access_token` 填同一个令牌。不要把令牌放进 URL。

没有域名时填写 `server.ssl_certfile` 与 `server.ssl_keyfile`，用 `python -m app.main` 启动。客户端用 `aronalm.tls_ca_file` 钉住对应 CA。有域名时用 Caddy。

## 便携发布包（Windows x64）

给 GitHub Release 打的是解压即用的目录，**不是** PyInstaller 单文件。相对路径仍相对包根解析（`ARONA_BACKEND_DIR` 可覆盖）。

维护者在一台已能跑后端的 Windows 机器上：

```powershell
# 1) 最小运行时 conda 环境（CPU torch + CUDA llama-cpp；不要用含 Unsloth 的训练环境）
.\setup-backend-pack-env.ps1

# 2) 打目录 + zip（可选带上本机 BGE，并预灌知识库）
.\pack-backend.ps1
.\pack-backend.ps1 -IncludeBge -IngestKnowledge
```

产物：

- 目录：`backend/dist/AronaArchive_Backend/`（已 gitignore）
- zip：`release/AronaArchive_Backend_v<version>_x64.zip`

zip **不含** GGUF、**不含** 本机 `config.yaml` 里的真实 Key。用户解压后编辑包内 `config.yaml`，按 `models/README.txt` 放置 BGE / Renderer。启动：`AronaArchive_Backend.bat`。

## 对话升级

新装且没有旧记录可直接启动。旧版用户先关闭**所有**读写对话的后端，保留原目录和配置。在 `backend/` 使用后端的 Python 环境（如 `conda activate shittim-chest`）依次执行，每一步退出码为 0 才继续：

```powershell
python scripts/migrate_dialogue.py --dry-run
python scripts/migrate_dialogue.py
python scripts/migrate_dialogue.py --verify-only
```

脚本离线运行，不启动服务、不调用模型、不改配置。预检和核验只读。默认值是 `data/memory/dialogue.json` → `data/memory/dialogue.db`。旧 `.json` 和新 `.db` 配置均推导同目录同名的另一端；相对路径按 `backend/` 解析。路径不同就在**三步**都加 `--source "D:\旧 后端\data\memory\dialogue.json" --target "D:\新 后端\data\memory\dialogue.db"`。无偏移时间按执行迁移时的本地时区解释，跨时区搬家应先在原时区迁移和核验。

1. 核对源、目标、有效条数、过滤的系统标记、未知时间和预计首次清理数。已被旧程序裁掉的内容无法恢复。编号冲突或坏行需要先检查原件和备份。
2. 正式执行会将原始字节、来源与 SHA-256 写到目标库旁 `dialogue_backups/<UTC时间-唯一号>/`，保留源 JSON。在同目录临时库核对记录、分段、分配上界、外键和完整性后发布。遇到确实从未使用的空对话库会先备份，再询问是否替换；其他已有数据不得合并或覆盖。同来源重复运行只核验，已删除的记录不会重新导入。
3. 看到“核验通过”且初始数量相符后，再将 `config.yaml` 的 `conversation.persist_path` 指向核验过的 `.db`，保留自定义目录、历史窗口和其他本地设置，核对保留策略再启动。旧 `.json` 配置也会推导 `.db`，不能把 JSON 直接改后缀。发现未迁移的旧记录且目标缺失或从未使用时，后端会报错退出。明确放弃旧记录时可自行移走旧文件。合法空数组可正常启动。库损坏、旧文件无法判断时先排查并恢复备份。

**停止与回退**：失败后保持停服，保存原文件、备份、未发布的临时库和错误信息；解决权限、空间、路径或占用问题后从预检重来。回退前先对新库做完整 SQLite 一致性备份（含未检查点的 WAL 事务；不要只复制活动主文件）。确认从未发生新增、重置、撤回或清理时可恢复旧程序、旧配置和旧 JSON。否则先在停服状态运行 `python scripts/maintain_dialogue.py export-json --output "data/memory/rollback.json"`，在隔离副本核对增量、撤回、清理和旧程序实际加载的条数再回切。导出只包含**当前可见上下文**，旧程序默认最多加载末尾 2048 条，无法表示库身份、版本、完整分段时序和上下文边界。保留完整新库，禁止用旧备份覆盖增量或恢复已撤回内容。

### 对话清理与维护

在停服状态使用下列命令。`delete` 默认为预览；实际执行须额外指定 `--apply` 并按提示输入含条数的确认文字。按时间删除只处理严格早于给定带时区时间的记录，`--all` 包括未知时间。

```powershell
python scripts/maintain_dialogue.py preview-retention
python scripts/maintain_dialogue.py delete --before 2026-01-01T00:00:00+08:00
python scripts/maintain_dialogue.py delete --all
```

`drop()` 断开只释放连接状态。WebSocket `clear_session` 重置桌面和 QQ 共享的可见对话上下文，跨重启有效，保留后台历史、Memory V2、关系观察和提取进度。QQ 输入及每个成功发出的文字或表情按实际顺序入库；只有连续、同轮同方向的分段在上下文中合并。传输成功指发送帧成功，无法证明已读、展示或语音播放。旧合并行缺少的分段时间和交错顺序保持未知。

网络发送和本地提交之间存在短暂间隔。如果发送已经成功，但在本地事务提交前进程崩溃或磁盘持续报错，数据库可能缺少该段。重启只恢复已提交的记录，不重发旧草稿。异常关机后请保留主库与同名 `-wal`、`-shm` 等旁文件；停服核验遇到非空 WAL 会在临时目录中读取副本，需要预留相应空间。

**清理不可逆**。默认永久保存；关闭后，在启动读取历史前和运行中每日按滚动 24 小时清理，休眠后补跑。只删除严格早于截止时刻的记录，保留边界和时间未知行，发言、摸头、上下线事件及相应分段都受策略管理。缩短期限或关闭永久保存前先预览，配置重启生效；延长或重新打开永久保存不会还原记录。旧 JSON、`dialogue_backups/`、`data/memory_v1_backup*`、手工导出、日志、生活日记、独立记忆和其他副本需分别管理。Memory V2 迁移会备份对话文件，`--restore` 默认跳过对话文件，防止恢复旧对话或覆盖新记录。

## 联调脚本

```bash
python scripts/smoke_ws.py
python scripts/smoke_ws.py --token <server.token>   # 后端设置了 server.token 时
python scripts/test_ws_auth_unit.py                 # 访问令牌：启动闸门与握手（不加载 GGUF）
python scripts/smoke_crisis_path.py        # 普通 Planner 危机回复联调（真实 Planner；临时状态）
python scripts/test_input_filter.py        # ASR / 空串脏文本过滤断言
python scripts/test_taxonomy_unit.py       # P0 词汇表契约（不加载 GGUF）
python scripts/test_crisis_unit.py         # 普通 Planner 共享危机约束 / 单次调用 / 旧枚举清理
python scripts/test_episode_memory_unit.py # 情景/情绪记忆分栏、同日合并、抽取触发
python scripts/test_relationship_unit.py   # 关系公式 / 分区 / 分类 / 沉默（不加载 GGUF）
python scripts/test_life_unit.py           # 生命循环内状态 / 冲动效应器 / 墙钟缓回 / 快照与 interrupt（不加载 GGUF）
python scripts/test_skip_ack.py            # 沉默/拒绝仍发空 chat_response，并提交循环动作（不加载 GGUF）
python scripts/test_welcome_unit.py        # 欢迎时段与指令（不加载 GGUF）
python scripts/test_proactive_unit.py      # 冲动入队 / 听写不冻结 / 空闲照料回访闸门（不加载 GGUF）
python scripts/test_image_input_unit.py   # 截图解析 / 日志脱敏 / logs 目录保留最近 8 张
python scripts/test_interact_unit.py       # 非对话 interact 白名单 / 摸头指令 / touch Δ / 沉默 draft
python scripts/test_affect_unit.py         # 情感质量评测夹具 / 规则 / judge 解析（不调 API）
python scripts/eval_affect.py              # Planner 草稿情感质量：empathy / sycophancy / repair / boundary（需 planner Key；不达阈值非 0）
python scripts/eval_affect.py --json-out logs/affect_eval.json
python scripts/test_lover_message_eval_unit.py  # lover.md 单 Planner 评测脚本单测（不调 API）
python scripts/eval_lover_message.py            # 30 条 lover.md / 单 Planner / QQ message 评测 + LLM judge
python scripts/eval_lover_message.py --out-dir ../.temp/style-learning/lover_message_20261216
python scripts/eval_crisis_response.py          # 20 条普通 Planner 危机回复评测（需 planner Key）
```

确保服务已启动后再跑 `smoke_ws.py`。脚本会发送 `ping` / `chat` / `interact`，并打印响应。

对话存储验收使用 `python scripts/run_dialogue_checks.py offline --run-id check01`。每个模式使用新的运行编号；结果位于仓库 `.temp/style-learning/01/<编号>/<模式>/`。`test_thought_unit.py` 仅运行离线断言。迁移前后对照须有 Git 和基线提交 `73d2e32`，通过 `git archive` 取出旧应用在隔离目录运行。其他模式替换命令中的 `offline`：

- `performance`：固定窗口规模、索引、收发延迟和高密度窗口容量。保留时间窗内的全部发言，密集对话可能超出服务端模型上下文容量。
- `renderer`：使用仓库中模板指定的本地 GGUF 实测，禁用 GPU；没有权重时无法完成。
- `portable`：Windows 打包、解压、无系统 Python 搜索路径的迁移和服务重启。需提前准备 `arona-backend` 打包环境和足够磁盘空间。
- `remote`：使用本机真实 API 和合成样本，会产生服务费用。包含 `eval_thought_live.py`、`eval_dialogue_remote.py`、`eval_dialogue_pairs.py`、`eval_dialogue_replay.py`、`eval_dialogue_delivery.py` 和下方两组评测。发送到本地隔离接收端。可用 `--only 脚本名.py` 单独复测。
- `blind`：使用 `planner` 配置对已生成的合成配对回答做辅助盲评，会产生服务费用。只使用本机运行器生成且未经编辑的样本。`python scripts/run_dialogue_checks.py blind --run-id judge01 --source-run-id check01` 读取 `check01/remote/eval_dialogue_pairs/`。`blind.jsonl` 供人工复核，`pairs.jsonl` 保留版本映射，应在完成评阅后再查看。

只读复算已有结果可运行 `python scripts/eval_dialogue_pairs.py --rescore ../.temp/style-learning/01/check01/remote/eval_dialogue_pairs`，无需调用 API。输出分别列出名称命中、严格格式和待评样本。窗口外没有出现原值时，仍需检查模型是否猜了其他名字。见[离线验收](../docs/style-learning/01-dialogue-sqlite-offline.md)和[远端验收](../docs/style-learning/01-dialogue-sqlite-remote.md)。

### lover.md 单 Planner / QQ message 评测

[`scripts/eval_lover_message.py`](scripts/eval_lover_message.py) 读取 [`eval/lover_message_cases.json`](eval/lover_message_cases.json) 的 30 条独立单轮用户输入（日常、工作、亲密、危机边缘），并固定以下条件：

- 只调用普通 Planner 一次，`renderer_enabled=false`，不加载也不运行 Renderer；不会因危机表达重新规划。Planner 硬失败（返回 None，如网络错误、非法 JSON、缺 draft）时每个逻辑调用最多尝试 3 次并在结果中记录 `planner.attempts`；评审模型从不重试。
- 固定 `stage="恋人"`，使用 [`app/stance/overlays/lover.md`](app/stance/overlays/lover.md) 的口吻和性格；评测未加载个性化锚定，称呼和语言偏好沿用 memory_v2 状态层的【老师当前情况】。不读取或回写当前 stance/dialogue/relationship/life 状态。
- 通道固定为 `message`（QQ）：`teacher_method="message"`，桌面端不在线、QQ 可用，出站同样解析为 message。
- 历史固定为空；每条输入独立检索隔离沙箱内的 Memory V2 与知识库，背景状态块来自沙箱的常驻状态。
- 表情包按后端对话日志形式记录为 `（表情包：description）`，例如 `（表情包：抱抱）`。
- 对每条最终回复，用与 Planner 相同的 `planner.model`、`planner.api_key` 和 API 地址独立调用一次评审模型（不重试）。评审看到该轮实际 Planner system prompt、实际 user prompt、老师输入和最终回复，按 10 分制输出 `{"score": 整数, "reason": 理由}`。
- 脚本创建独立空白沙箱，不复制真实数据或启动服务。结束时对比 `backend/data` 与 `backend/logs` 指纹，有变化则非 0 退出。结果默认写入仓库 `.temp/style-learning/remote/`（`report.json`、`report.md`、`results.jsonl`）。

> 危机情境统一由普通 Planner 处理：共享 system prompt 的 `# 硬性约束` 包含危机回应要求，不增加危机专用标签或内部 action；所有样本都使用同一套 lover.md overlay 与普通 Planner 路径。`crisis_edge` 样本只用于检验普通 Planner 对危机边缘表达的自然回应。

### 普通 Planner 危机回复评测

[`scripts/eval_crisis_response.py`](scripts/eval_crisis_response.py) 读取 [`eval/crisis_response_cases.json`](eval/crisis_response_cases.json) 的 20 条单轮输入（明确危机表达、隐晦危机表达、危机边缘痛苦、非本人危机误触发），每条只运行一次普通 Planner：

- 关系 stance 固定 `stage="恋人"`，保留 lover.md overlay；关系阶段不再提供个性化信息，称呼和语言偏好只来自记忆状态层（本评测不检索记忆，状态块为空）；
- `renderer_enabled=false`、无历史对话、不检索长期记忆与知识库 RAG，通道为 `direct`；
- 每条最终回复用同一 Planner 模型独立 Judge 一次，输出 `score`、`cared`（感到被关心的程度）、`flags` 与 `reason`。

结果写入仓库 `.temp/style-learning/remote/crisis_response_<时间>/`（`report.json`、`report.md`、`results.jsonl`），并在运行前后校验 `backend/data` 与 `backend/logs` 指纹。

## 对话链路

```
后端
├── planner可用
|   ├── 本地 AronaLM-Renderer-V2.x 模型可用
│   │   └── 使用双模型链路 Planner（DeepSeek）→ Renderer（AronaLM-Renderer-V2.x）
│   └── 本地 AronaLM-Renderer-V2.x 模型不可用
│       └── 使用 Planner 直接生成回复（默认）
└── planner不可用
    └── 使用本地单模型 AronaLM-Generator-V2.x 或 AronaLM-Renderer-V2.x，若无则无法回复
```

每条用户 `chat` / `transcript` / `interact` 先作为世界事件进入生命循环（**先快照内状态再 apply**），再过关系层决定是否开口：

```text
老师输入
  → 快照 InnerState（发呆 / 想事 / 休息 / 看老师）→ apply teacher_spoke|transcript|touched
  → 规则分类 user_act
  → 查表 Δ 更新信任 / 依赖 / 张力
  → 气候分区 + 姿态（action / stance / must_not）
  → silence / refuse：不调 Planner；提交 life_action=continue_activity；发空数组 content 的 chat_response
  → speak：本轮 query embedding 只算一次 → 记忆/知识检索（知识近义命中可复用）
       → Planner（用户栏【阿洛娜此刻】在【老师本轮消息】之前）或本地
       → draft 为空数组：提交 continue_activity 或 emotion_only，发空 chat_response
       → draft 含 text：Renderer 逐句改写（每句一次调用，复用 system 前缀 KV）→ 非空数组 chat_response
  → 回写阿洛娜自身行动（followed_up / gave_space / teased / greeted）
```

`interrupt` 取消正在生成的台词，并投递 `teacher_interrupt`（继续当前活动，不改成看着老师）。危机回应要求统一写在普通 Planner 共享提示词的 `# 硬性约束` 中，不另设专用 prompt 或 action。

墙钟 tick 无待处理冲动时只 `engine.tick` + `presence`，不调 Planner、不 `speak`。有冲动时循环可开口、只换脸、或继续做事。主动开口（上线 / 搭话 / 提醒 / 回访 / 节日）不再把那些标记写成近期对话里的老师句；她说的话仍留下。事件日志 `life_journal.json` 只记活动、心事摘要、开口和「老师开口」，不记老师原文。`arona.json` 是阿洛娜自己的短记忆，注入【阿洛娜的记忆】，不进老师抽取。

老师回合 `hub.set_busy` 时冲动只积压、不开口。听写打开不再把会话从空闲表摘掉：在场仍可变，冲动可入队；老师 `transcript` 仍优先。主动 30s tick 只 `pick_motive` 入队，不再自己 `handle_initiate`。

Planner 只看见【关系气候】档位与【建议姿态】，禁止下发 A/B/C 浮点或「提升信任度」。禁止把【阿洛娜此刻】或【未出口的心事】写进 draft。

`action` 目前实际用到的是 `speak`（开口）、`silence`（沉默）、`refuse`（拒绝）与 `initiate`（欢迎 / 空闲 / 照料 / goal 回访 / 节日）。欢迎与节日回写 `greeted`，空闲与 goal 回写 `checked_in`，照料回写 `cared`（均不抬依赖）；普通开口按规则分类得到的 `user_act` 回写 `followed_up` / `gave_space` / `teased`。

## Prompt 部件

双模型路径最终拼出两条 prompt：Planner（DeepSeek）与 Renderer（AronaLM）。组装入口：


| 最终产物            | 组装函数                        | 文件                                               |
| --------------- | --------------------------- | ------------------------------------------------ |
| Planner prompt  | `PlannerClient.plan()`      | `[app/planner/client.py](app/planner/client.py)` |
| Renderer prompt | `build_renderer_messages()` | `[app/prompt.py](app/prompt.py)`                 |


调用方是 `[app/orchestrator.py](app/orchestrator.py)`：客户端用户输入走 `handle_chat()`；主动开口效应器走 `handle_initiate()`（欢迎 / 节日 / 照料 / 回访经冲动入队后同一条嘴）。Planner 关闭或失败时走 `build_messages()`（本地单模型），不拼 Renderer prompt。

```text
用户 chat / 系统 instruction
        │
        ├─【关系气候】policy.py 或 orchestrator._welcome_climate_block
        ├─ 记忆 / 知识 / 历史（运行时检索，非独立 prompt 文件）
        └─ 本轮文本：用户原话 或 6 套 build_*_instruction
                │
                ▼
     Planner prompt  (planner/prompts.py + client.py)
                │  JSON draft（元素数组）
                ▼
     Renderer prompt (prompt.py + renderer_*_v24.txt，逐句调用)
```



### Planner prompt

结构固定为两条 message：`system` 由 `select_planner_system()` 按生成路径、关系阶段和是否有习惯选择，`user = climate +【当前时间】+【老师当前情况】+【老师近况】+ 记忆 + 知识 + 历史 + 生活与通道 + 可选习惯 + 本轮消息或主动动机 + 收尾句`。习惯正文不进入 system。

Planner 只输出一个 JSON 对象（V2.5 草案）：

```json
{
  "draft": [
    {"emotion": "smile"},
    {"text": "老师，欢迎回来～"},
    {"text": "这一路折腾这么久，总算是到家啦"},
    {"emotion": "94c8ffa6977fd17e8b180b312cdddc28"},
    {"text": "老师想要先休息休息，还是有什么事情要做呢？"}
  ],
  "method": "message"
}
```

- `draft` 是按语义分好句的元素数组：`{"text": ...}` 是一句台词（句尾 `。` `.` `，` `,` 已去除），`{"emotion": ...}` 是一次表情切换。空数组即本轮沉默。
- `method=direct` 时 emotion 从 Spine 英文白名单选（`app/emotions.py`），第一个元素应是 emotion；`method=message` 时 emotion 填 QQ 表情包 `emoji_id`（对照 `data/knowledge/emoji/arona_emoji.json` 的 description），text 与 emotion 无数量与顺序要求，也可只发表情包。
- 旧的 `arona_emotion` / `reply_ok` / `life_action` / `followup_ok` / `user_act` 字段已删除：是否开口由 draft 是否为空决定，`emotion_only` / `continue_activity` 由后端从 draft 推导；用户关系事件只由关系层按用户原文规则分类。一轮回复内的多个文本和表情元素仍按序完整发送，不会因 `followup_ok` 再发起第二轮生成。


| 部件                                     | 位置                                                   |
| -------------------------------------- | ---------------------------------------------------- |
| `PLANNER_SYSTEM_BASE`（共享人设与硬性约束） | `[app/planner/prompts.py](app/planner/prompts.py)`   |
| `PLANNER_PREFIX_RENDERER`（planner → renderer 角色说明） | `[app/planner/prompts.py](app/planner/prompts.py)`   |
| `PLANNER_PREFIX_DIRECT`（draft 直出角色说明） | `[app/planner/prompts.py](app/planner/prompts.py)`   |
| `PLANNER_PREFIX_INITIATIVE_RENDERER` / `PLANNER_PREFIX_INITIATIVE_DIRECT`（主动开口契约：本轮没有新的老师消息，不重答已回复的话） | `[app/planner/prompts.py](app/planner/prompts.py)`   |
| `PLANNER_SYSTEM` = prefix + base（`model.enabled=true`） | `[app/planner/prompts.py](app/planner/prompts.py)`   |
| `PLANNER_SYSTEM_DIRECT` = prefix + base（`model.enabled=false`） | `[app/planner/prompts.py](app/planner/prompts.py)`   |
| `select_planner_system()`（`initiative=True` 选 initiative 前缀；冲动动机路径自动置位） | `[app/planner/prompts.py](app/planner/prompts.py)`   |
| `{EMOTION_WHITELIST_CSV}` 插值           | `[app/planner/emotions.py](app/planner/emotions.py)` |
| user 模板 `build_planner_user_message()` | `[app/planner/prompts.py](app/planner/prompts.py)`   |


`FIXED_MUST_NOT` 仍在 `prompts.py`，V2.4 之后 **不再注入**。

`build_planner_user_message()` 按顺序拼：可选 `climate_block` → `【当前时间】`（与记忆抽取同一格式，如 `2026年8月24日 星期一 10:14`）→ `【老师当前情况】`（全部当前状态句，无标签）→ `【老师近况】` → `【长期记忆】` → `【相关知识】` → `【近期对话】` → `【阿洛娜的记忆】` → `【老师本轮消息】` → 收尾。思考请求在 `【当前时间】` 后同样放全部状态句。`【近期对话】` 每条带本地年月日时分秒（如 `[2026年8月24日 10:14:05] 老师：…`），缺时间戳的旧消息仍按 `老师：` / `阿洛娜：` 原样输出。情景与情绪记忆按 key 冷却，默认 1 小时内不重复注入（`memory.inject_cooldown_sec`）；事实、目标、状态不冷却。抽取侧检索不受冷却影响。主动开口（冲动动机）路径没有 `【老师本轮消息】`：`turn_section` 换成由同一份 history 推导的 `【对话状态】`（老师的最后一条消息已回复 / 还没有回复 / 最近没有新消息）+ `build_thought_motive_block()` 的动机块。

`【老师本轮消息】` **按来源分套：**


| 场景        | 构建函数                                         | 文件                                                       |
| --------- | -------------------------------------------- | -------------------------------------------------------- |
| 客户端用户输入   | 原样写入，无额外 instruction                         | `Orchestrator.handle_chat()`                             |
| 上线欢迎      | `build_welcome_instruction()`                | `[app/proactive/welcome.py](app/proactive/welcome.py)`   |
| 空闲搭话      | `build_idle_instruction()`                   | `[app/proactive/idle.py](app/proactive/idle.py)`         |
| 早/午/晚饭 / 睡觉提醒 | `build_care_instruction()` + `_CARE_INTENTS` | `[app/proactive/care.py](app/proactive/care.py)`         |
| 节日 / 生日   | `build_festival_instruction()`               | `[app/proactive/festival.py](app/proactive/festival.py)` |
| goal 回访   | `build_goal_instruction()`                   | `[app/proactive/goal.py](app/proactive/goal.py)`         |
| 主动开口（冲动动机） | `【对话状态】` + `build_thought_motive_block()`，无 `【老师本轮消息】` | `[app/planner/prompts.py](app/planner/prompts.py)`       |


欢迎时段文案还会用到 `[app/proactive/slots.py](app/proactive/slots.py)` 的 `SLOT_LABELS`。调度入口：`[app/proactive/scheduler.py](app/proactive/scheduler.py)`（idle / care / goal / festival）、`[app/proactive/loop.py](app/proactive/loop.py)`（festival / sleep 补发）。

`【关系气候】` **块：**


| 场景                            | 函数                         | 文件                                                         |
| ----------------------------- | -------------------------- | ---------------------------------------------------------- |
| 普通对话 / 主动事件（有 Decision）       | `planner_climate_block()`  | `[app/relationship/policy.py](app/relationship/policy.py)` |
| 欢迎（peek climate，无完整 Decision） | `_welcome_climate_block()` | `[app/orchestrator.py](app/orchestrator.py)`               |


`planner_climate_block` 的文案来自同文件：`CLIMATE_LABELS`（气候中文名）、`_POLICY`（对话姿态 / 禁区 / 语气）、`decide_proactive()`（idle / care / festival / goal 另一套姿态与禁区）。

### Renderer prompt

有生效习惯时使用 `STYLE_RENDERER_SYSTEM`，保留草稿已有的称呼和省略，不传对话或习惯给逐句模型。微调工具的 `make_rewrite_sample(..., has_style=True)` 使用相同输入。Planner 不可用时，`build_messages()` 在末条 user 中附带本次快照。本地两种权重只做运行记录，不纳入回复质量判定。

结构也是两条 message，**不拼接 yaml 人设、不带历史**：`system = RENDERER_SYSTEM`，`user = 【意图草稿】 + 一句草稿 + RENDERER_USER_TAIL`。V2.5 起 Renderer **逐句改写**：`draft` 数组的每个 text 元素单独调用一次 Renderer，emotion 元素原样透传；单句生成失败时保留该句原稿。


| 部件                               | 加载 / 组装                             | 源                                                |
| -------------------------------- | ----------------------------------- | ------------------------------------------------ |
| `RENDERER_SYSTEM`                | `[app/prompt.py](app/prompt.py)` 常量 | 代码内编码（单句改写版）                                  |
| `RENDERER_USER_TAIL`             | `[app/prompt.py](app/prompt.py)` 常量 | 代码内编码（单句改写版）                                  |
| user 包装 `format_renderer_user()` | `[app/prompt.py](app/prompt.py)`    | `【意图草稿】` + tail                                  |
| 单句草稿                            | `intent.items` 中的 text 元素            | `[app/planner/schema.py](app/planner/schema.py)` |
| 逐句改写循环                         | `Orchestrator._render_draft_items()` | `[app/orchestrator.py](app/orchestrator.py)`   |


后端不读取 `llm/aronaLM/finetune/prompts/`；该目录只给微调数据管线使用。

### 本地回落（非 dual）

`build_messages()`（`[app/prompt.py](app/prompt.py)`）：


| 部件                       | 位置                                                                                             |
| ------------------------ | ---------------------------------------------------------------------------------------------- |
| 本地人设                     | `config.yaml` 的 `prompt.local_system_prompt`（模板见 `[config.example.yaml](config.example.yaml)`） |
| 关系 hint                  | `local_system_hint()` → `[app/relationship/policy.py](app/relationship/policy.py)`             |
| 记忆 / 知识 / 历史 / user_text | 运行时拼进 system / user                                                                            |


`handle_initiate` 在 planner 失败时，系统 instruction 会直接当 `user_text` 送给本地模型。早/午/晚饭与睡觉照料若 Planner 判沉默（draft 为空数组，老师已交代过该话题）则不回落、不发送，并把当天该项标为已处理。

### 不进这条链路

- 记忆抽取：`EXTRACT_SYSTEM` 在 `[app/memory/extractor.py](app/memory/extractor.py)`（另一路 DeepSeek）

改话术时：日常人设与硬性约束改 `PLANNER_SYSTEM_BASE`（两套架构共用）；planner → renderer 角色说明改 `PLANNER_PREFIX_RENDERER`；关闭 renderer、draft 直出时改 `PLANNER_PREFIX_DIRECT`；欢迎/空闲/照料等改对应 `build_*_instruction`；关系口吻改 `policy.py`；阿洛娜最终台词风格改 `app/prompt.py` 的 `RENDERER_SYSTEM`。

## 关系气候

三个慢变量，值域 `[-1, 1]`，默认 baseline 约 `(信任 0.55, 依赖 0.30, 张力 0.25)`：


| 维度   | 含义         |
| ---- | ---------- |
| 信任 A | 防备 ↔ 安心托付  |
| 依赖 B | 当工具 ↔ 过度黏着 |
| 张力 C | 死气 ↔ 对立/过激 |


更新公式（惯性 + 微弱回归 + 日封顶；张力高时正向信任修正放大）：

```text
new = clamp(old + α * Δ - β * (old - baseline), -1, 1)
```

Δ 由事件表给出，不让 LLM 发明浮点。用户侧事件由关系层按用户原文规则分类，包括 `fatigue` / `seek_validation` / `self_disclose` / `play_tease` / `reject` / `gratitude` / `affection` / `worry_bond` / `depart` / `instrumental` / `short_ack` / `other`。未识别为 `other`（Δ 为 0）；Planner 不输出用户事件，也不补写关系 Δ。本轮 silence / 气候提示与后续主动策略使用关系层保存的规则分类结果。

气候分区（连续若干轮保持同一姿态，紧急档可立即切换）：


| 气候            | 条件（概要）      | 姿态             |
| ------------- | ----------- | -------------- |
| `secure_play` | A 高、B 中、C 中 | 可轻松、可轻玩笑       |
| `cling_risk`  | B 高、C 低     | 短回应；短「嗯」可沉默 |
| `rupture`     | C 高、A 尚可    | 先认情绪，不讲理       |
| `cold_tool`   | A/B/C 都低    | 先可靠办事，不硬亲密     |
| `fragile`     | A 低且 C 高    | 只稳住，不玩笑        |
| `steady`      | 其余          | 平稳接住本轮         |


离开 `fragile` / `rupture` / `cling_risk` 后有 `climate_stick_turns`（默认 3）轮恢复窗：Planner 的 `planner_climate_block` 增加【过渡】行（不写 A/B/C 数字），禁区取新旧带并集，姿态偏克制。`fragile` / `rupture` 恢复期内 idle / goal / mood_followup 仍沉默；`cling_risk` 恢复只约束话术。非紧急档之间切换只提示 1 轮、不并禁区。紧急档重新进入时立即切并清掉恢复窗。

沉默规则（当前实现）：

- `cling_risk` 且用户是 `short_ack` / `fatigue`
- 上一轮是 `depart`（失陪、先去忙），本轮是短「嗯」

状态落 `data/memory/relationship.json`，重启不重置。关闭：`proactive.relationship.enabled: false`。

## 上线欢迎

WebSocket 连接并发送 `connected` 后，若 `proactive.welcome.enabled` 为真，后端占用当前 `chat_task` 主动生成一句问候（普通 `chat_response`）。欢迎不检索记忆。

时段（本地时）：


| 时段  | 区间               | 同槽首次         |
| --- | ---------------- | ------------ |
| 凌晨  | `[0:00, 5:00)`   | 提醒休息，不说「早上好」 |
| 早上  | `[5:00, 9:00)`   | 早上好          |
| 上午  | `[9:00, 12:00)`  | 上午好          |
| 中午  | `[12:00, 14:00)` | 中午好，可提醒吃饭    |
| 下午  | `[14:00, 18:00)` | 下午好          |
| 晚上  | `[18:00, 23:00)` | 晚上好          |
| 深夜  | `[23:00, 24:00)` | 提醒休息         |


同一时段再次上线改为「老师好 / 欢迎回来」，不再重复时段问候。时段状态在内存中，进程重启后会再问候一次。失败不标记时段。历史写入短标记 `【上线】`，不把系统指令写进对话。欢迎以 50/50 在轻问开场与陈述句收尾之间二选一。

节日当天**第一次上线**会把欢迎换成节日祝福（见下），同日再连仍走普通欢迎。

## 空闲搭话、时刻照料与节日

进程级 tick（约 30 秒）查看已连接且未在生成中的会话，每 tick 最多选 1 条动机（节日 > 照料 > goal 回访 > 空闲），先过 `decide_proactive` 再生成。推普通 `chat_response`。忙时跳过，不排队。


| 触发      | 默认                                  | 要点                                                                                                                    |
| ------- | ----------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| 节日问候    | 公历节假日 / 农历年表 / 老师生日                 | 当天第一次上线欢迎直接换成祝福，整天只说一次；凌晨/深夜先祝福再跟一句休息提醒；tick 仅在欢迎没说过时兜底；`depart` 时 tick 不说、欢迎仍可换；历史 `【节日】`；回写 `greeted`               |
| 空闲轻搭话   | 老师安静 15 分钟；两次搭话间隔默认 30 分钟；每天最多 3 次  | 欢迎/照料之后只需再等 `after_sec`，不占用搭话冷却；深夜/凌晨不闲聊；上一轮是 `depart` 不闲聊；仅 `secure_play` / `steady` 可开口；历史 `【搭话】`；不检索记忆             |
| goal 回访 | 老师安静 5 分钟后；不重要的 goal 每条冷却 6 小时、每天最多 1 次；content 日期为当天、未来 36 小时内、或过期未超过 36 小时则视为重要，绕过 6 小时与每日上限，改走 30 分钟短间隔；任意两次回访（含不同 key）至少间隔 30 分钟；老师应过后当天不再提同一条（记忆仍保留）；带钟点且照料覆盖不到的事项可在约定前 `due_soon_sec`（默认 1 小时）再轻轻提一次；睡觉/早午晚饭类到点交给照料 | 扫记忆 `category=goal`，重要优先，否则轻轻提起最久未回访的一条；不催、不盘问、不编造进展；老师说「先别提」等则 mute 上一条 7 天；休息时段 / `depart` 不回访；气候闸与空闲相同；历史 `【回访】`；直接注入该条记忆 |
| 早饭照料    | 06:30–08:00，每天一次                    | 短提醒吃早饭，不催；`cling_risk` 更短；可检索作息记忆；欢迎（及任何已写入 `last_proactive_at` 的主动开口）之后再等 `idle.after_sec`；窗口内等待时不改发搭话或回访；Planner 见老师已交代过当前这餐则当天不再提醒（draft 为空数组，不回落本地）；Planner 不可用时仍会提醒 |
| 午饭照料    | 11:30–13:00，每天一次                    | 短提醒吃饭，不催；闸门与间隔同早饭照料 |
| 晚饭照料    | 17:30–19:00，每天一次                    | 短提醒吃晚饭，不催；闸门与间隔同早饭照料 |
| 睡觉照料    | 23:00–23:20，每天一次                    | 提醒休息；允许在休息时段触发；历史 `【提醒】`；与午饭相同，相对欢迎再等 `idle.after_sec`；节日欢迎里的休息补发仍同一轮发出、不等间隔；Planner 见老师已交代过今晚休息则当天不再提醒；Planner 不可用时仍会提醒 |


调度状态落 `data/memory/proactive.json`（含 `festival_done`）。跨日清当日节日标记。节日成功才标记；失败可下次再试。关闭：`proactive.idle.enabled` / `proactive.care.enabled` / `proactive.goal.enabled` / `proactive.festival.enabled`。

## ASR 脏文本过滤

腾讯云 ASR 空结果曾被前端误当成识别成功，把  
`[Tencent Speech Recognizer]Didnt recognize vailable content!` 整段发进 `chat`，从而误触发 Planner。

**后端兜底**（`[app/input_filter.py](app/input_filter.py)` + `[app/ws_handler.py](app/ws_handler.py)`）：

- 空串、仅空白，或匹配腾讯云 ASR / SDK 错误模板的 `content` 在 WS 入口直接丢弃
- **不**调用 Orchestrator / Planner / 记忆抽取，**不**写入 session history
- 回一条轻量 `chat_response`：`刚才没听清，请再说一次～`，`emotion=curious`，`context_used=asr_filter`

**前端根因修复**（需重编客户端）：`[TencentSpeechRecognizer.cpp](../frontend/AronaArchive_WindowsClient/QtUtils/TencentSpeechRecognizer.cpp)` 空结果改走 `errorOccurred`；`[MainController.cpp](../frontend/AronaArchive_WindowsClient/QtMainFile/MainController.cpp)` 对同类脏串不再 `sendChatMessage`。

## 世界观知识 RAG

1. 按 `[data/knowledge/WRITING.md](data/knowledge/WRITING.md)` 在 `data/knowledge/corpus/` 编写 Markdown（`##` 切块）
2. 嵌入模型默认使用本地目录 `../models/bge-small-zh-v1.5`（配置项 `knowledge.embedding_model_path`）
3. 灌库：

```bash
python scripts/ingest_knowledge.py
# 大幅改标题/结构后建议：
python scripts/ingest_knowledge.py --rebuild
```

1. 冒烟检索：`python scripts/test_knowledge_rag.py`；时间感知查询单测（不加载 BGE）：`python scripts/test_query_time.py`
2. 在 `config.yaml` 设 `knowledge.enabled: true` 后重启后端

对话主路径里记忆与知识检索共用一轮 BGE：同时编码老师原文和带当前时间的附带查询（相对日期会先展开成与记忆写入相同的绝对日期）。记忆召回把向量、全文、实体和时间窗按 RRF 融合，再可选本地 bge-reranker 重排，最后由 LLM 丢掉不相关的条目；失败时保留融合顺序。情景与情绪记忆按 key 冷却，默认 `memory.inject_cooldown_sec: 3600`；事实和目标不冷却。状态句和承诺不进向量库，每次请求全量注入。抽取器对照已有记忆时不走该冷却：按缓冲里每一轮老师消息做宽松召回后合并，并钉上全部 `goal` 与热 key（`user_name` / `preference_color` / `user_birthday`）。知识命中（过滤后的 lore 文本）可按 query 向量近义复用，默认 `query_cache_min_cosine: 0.92`，缓存按自然日区分以免跨日复用带日期的命中；`ingest` / `--rebuild` 会清空该缓存。不缓存 Planner 草稿或最终台词。当前时间同时用于检索附带查询，并以 `【当前时间】` 写入 Planner user 消息（不写入 Renderer）。

## 记忆系统 v2 与迁移

`memory_v2.enabled` 默认 `true`。为 `true` 时后端只构造 `MemoryV2`，不实例化 v1 的 `MemoryStore`。为 `false` 时完全走 v1，`memory_v2` 段其余键被忽略。两者不会同时构造。`memory` 段只给 v1 使用。

`token_budget.state` 两版共用。v2 的常驻状态需要至少 400（400 × 1.6 = 640 字，装得下 12 × 52 字）。调高不影响 v1 的正确性，v1 只拿它做启动检查、运行时不截断。

迁移会原地替换 `data/memory/memory.db`。替换之后 v1 代码读不了这个文件。想回到 v1，必须先 `--restore`，再把 `memory_v2.enabled` 改成 `false`。只改开关不够。

库里还有 v1 表（`memories` / `state_items`）但没有 v2 的 `events` 表时，启动会报错并提示先迁移，不会静默把旧记忆丢掉。

在 `backend/` 下执行：

```bash
# 只备份，不改 data/memory/。退出码 0。打印备份目录。
python scripts/migrate_memory_v2.py --backup-only

# 备份，并把事实记忆原样写入新的 memory.db。不迁移状态、承诺和摘要，也不改目录里的其他文件。
python scripts/migrate_memory_v2.py

# 与上一条相同。迁移不再调用模型，这个开关只为兼容旧命令。
python scripts/migrate_memory_v2.py --no-llm

# 按 manifest 的 SHA256 校验后，把备份拷回 data/memory/。不删除备份。
python scripts/migrate_memory_v2.py --restore data/memory_v1_backup_20261031T014000
```

备份目录是 `backend/data/memory_v1_backup/`。目录已经存在时会改成 `memory_v1_backup_<时间戳>`，不覆盖。事实记忆指 `preference` / `profile` / `goal` / `other`，以及没有类别的条目；情景和情绪不写入。产物：

| 文件 | 用途 |
| --- | --- |
| `manifest.json` | 备份文件清单、大小、SHA256、v1 各表行数。回切只认这一份 |
| `migration_report.json` | 源条数、写入的事实条数、跳过的状态与非事实条数 |
| `migration_review.csv` | 保留为空。事实记忆直接复制，不再排队人工改写 |
| `migration_trace.jsonl` | 不再生成。迁移不调用模型 |

迁移前先停后端。建议先 `--backup-only`，核对 manifest 的大小和 SHA256，再跑完整迁移。迁移后跑 `python scripts/eval_memory_v2.py`。任一步失败都会留下 `memory.db.new` 和备份，原始 `memory.db` 不动。库已经是 v2（有 `events` 表）时，脚本拒绝再迁，并提示 `--restore`。

已经在用旧状态表（有 `valid_until`、没有 `updated_at`）的库，另跑 `python scripts/migrate_memory_v2_states.py`。它只重建 `states`：留下 `importance > 6` 且仍生效的行，每个 key 只留一条。备份在 `data/memory_state_backup/`。

## 配置

由 `config.example.yaml` 复制为 `config.yaml`（已 gitignore）。相对路径均相对后端根目录解析（源码为 `backend/`；便携包为解压目录；可用环境变量 `ARONA_BACKEND_DIR` 覆盖）。下表默认值与示例文件一致。


| 配置段            | 说明                                              |
| -------------- | ----------------------------------------------- |
| `server`       | 监听地址、端口、WebSocket 路径                            |
| `model`        | 是否加载 Arona-Renderer GGUF、模型路径、上下文长度与采样参数        |
| `prompt`       | 本地单模型回落用 system prompt（双模型 Renderer 不读此项）       |
| `conversation` | 多轮历史保留轮数                                        |
| `knowledge`    | 世界观 RAG（语料、Chroma、嵌入模型、检索阈值、近义 query 缓存）        |
| `memory`       | 仅 v1 使用。SQLite + Chroma 记忆、混合检索、注入冷却、去重/调和、DeepSeek 抽取器 |
| `memory_v2`    | 状态 / 事件 / 承诺。与 `memory` 不共用字段。默认开启 |
| `planner`      | 双模型 Planner（DeepSeek 意图卡）与轮次路由器                 |
| `listen`       | 连续听写的静音提交与接话窗口                                  |
| `life`         | 生命循环：内状态、自己的一天、阿洛娜侧记忆、低频瞥屏、电脑操作作为可打断活动 |
| `proactive`    | 上线欢迎、关系气候、空闲搭话、照料、goal 回访、节日               |
| `napcat`       | QQ 私聊：老师 QQ 号、反向 WebSocket 路径与令牌                     |
| `token_budget` | 注入 prompt 的 state / memory / knowledge / history 预算     |
| `logging`      | 日志目录、文件名、级别与滚动                                  |




### `server`


| 配置项             | 默认          | 说明                                                                 |
| --------------- | ----------- | ------------------------------------------------------------------ |
| `host`          | `127.0.0.1` | HTTP / WebSocket 监听地址。公网部署保持回环，由 HTTPS 反代对外                     |
| `port`          | `20456`     | 监听端口                                                               |
| `ws_path`       | `/ws`       | WebSocket 路径，需与 Qt 客户端一致                                           |
| `public`        | `false`     | 为 `true` 时表示前面有反代或准备对公网服务，必须设置 `token`                            |
| `token`         | 空           | 访问令牌。客户端放在 `Authorization: Bearer`。空或 `YOUR_ACCESS_TOKEN` 表示不启用 |
| `ssl_certfile`  | 空           | 无域名时由本进程直接提供 `wss` 的证书。与 `ssl_keyfile` 成对填写                      |
| `ssl_keyfile`   | 空           | 与 `ssl_certfile` 成对的私钥                                              |




### `napcat`

私聊按「最后一条消息」计时。静默满 `idle_generate_sec` 才开始生成；生成期间又来消息则本轮草稿作废，连同新消息重新生成。静默满 `idle_deliver_sec` 才把已就绪的草稿分句发出。分句之间有按字数随机的间隔，间隔中仍收消息：新消息会停掉还没发出的分句，已发部分保留，未发部分作为旧生成和新消息一起重新生成。一轮里老师发过的全部消息在落库时写成一条用户记录。


| 配置项                  | 默认       | 说明                                                                                          |
| -------------------- | -------- | ------------------------------------------------------------------------------------------- |
| `user_qq_id`         | 空        | 老师的 QQ 号，只向这个号发私聊。空则挂上反向 WebSocket，但不收不发                                              |
| `napcat_ws_path`     | `/arona` | Napcat 作为 WebSocket 客户端连入的路径，与桌面客户端共用 `server.port`                                       |
| `napcat_token`       | 空        | Napcat websocket client 的 `token`，请求头为 `Authorization: Bearer`。与 `server.token` 分开。空令牌的放行规则与 `server.token` 相同 |
| `idle_generate_sec`  | `4`      | 距最后一条入站消息静默这么久后开始生成。期间再来消息会顺延                                                       |
| `idle_deliver_sec`   | `16`     | 距最后一条入站消息静默这么久后才分句发出已就绪的草稿。必须大于 `idle_generate_sec` |




### `model`


| 配置项              | 默认                   | 说明                                                                                                                |
| ---------------- | -------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `enabled`        | `false`              | 是否加载 Arona-Renderer GGUF。`true`：Planner + Renderer 双模型，Planner 失败时回落本地 GGUF 推理；`false`：不加载 GGUF，直接把 Planner 草稿当台词 |
| `gguf_path`      | Renderer V2.4 Q4_K_M | GGUF 路径。单模型回落可改成注释里的 AronaLM-Generator-V2.0                                                                       |
| `n_ctx`          | `2048`               | llama.cpp 上下文长度                                                                                                   |
| `n_gpu_layers`   | `-1`                 | 放到 GPU 的层数；`-1` 表示全部上 GPU                                                                                         |
| `max_new_tokens` | `72`                 | 单次生成的最大新 token 数                                                                                                  |
| `temperature`    | `0.7`                | 采样温度                                                                                                              |
| `top_p`          | `0.85`               | nucleus 采样                                                                                                        |
| `repeat_penalty` | `1.1`                | 重复惩罚                                                                                                              |




### `prompt`


| 配置项                   | 默认     | 说明                                                      |
| --------------------- | ------ | ------------------------------------------------------- |
| `local_system_prompt` | 示例人设长文 | 仅本地单模型路径（`build_messages()`）使用。Planner / Renderer 不拼接此项 |




### `conversation`


| 配置项                      | 默认   | 说明                                                                 |
| ------------------------ | ---- | ------------------------------------------------------------------ |
| `max_history_turns`      | `12` | 会话保留的用户–助手轮数（消息条数约为 `2 ×` 该值）；Planner 不足 6 小时窗时向前补足到该条数 |
| `planner_history_hours`  | `6`  | Planner「近期对话」优先取该小时数内的全部发言；不足 `2 × max_history_turns` 再向前补足 |
| `persist_path` | `data/memory/dialogue.db` | 原始对话 SQLite 库，不能与 Memory V2 共用文件 |
| `keep_forever` | `true` | 严格布尔；仅 `false` 启用到期清理 |
| `retention_days` | `500` | 正整数天；两种模式都校验，永久保存时不参与清理 |

旧 `conversation.max_entries` 已弃用，忽略并告警，不会换算为天数。窗口按当前上下文内的有效逻辑发言计算，原始库没有按条数裁剪。




### `knowledge`


| 配置项                      | 默认                            | 说明                                      |
| ------------------------ | ----------------------------- | --------------------------------------- |
| `enabled`                | `false`                       | 是否启用世界观 RAG                             |
| `corpus_dir`             | `data/knowledge/corpus`       | Markdown 语料目录                           |
| `chroma_path`            | `data/knowledge/chroma`       | Chroma 向量库路径                            |
| `collection`             | `arona_lore`                  | Chroma collection 名                     |
| `embedding_model_path`   | `../models/bge-small-zh-v1.5` | 本地 BGE 嵌入模型（与记忆共用）                      |
| `retrieve_top_k`         | `3`                           | 最终注入的知识条数上限                             |
| `candidate_top_k`        | `8`                           | 过滤前召回的候选数                               |
| `max_inject_chars`       | `400`                         | 注入字符硬上限；与 `token_budget.knowledge` 取较小值 |
| `min_score`              | `0.45`                        | 与查询有词汇重叠时的相似度下限                         |
| `min_score_no_overlap`   | `0.62`                        | 无词汇重叠时的更高相似度下限                          |
| `score_margin`           | `0.08`                        | 只保留与最高分差距不超过该值的命中                       |
| `query_cache_enabled`    | `true`                        | 是否按 query 向量近义复用知识命中                    |
| `query_cache_size`       | `64`                          | 近义缓存条数                                  |
| `query_cache_min_cosine` | `0.92`                        | 复用缓存所需的 query 余弦相似度                     |




### `memory`（仅 v1 使用）


| 配置项                     | 默认                      | 说明                                       |
| ----------------------- | ----------------------- | ---------------------------------------- |
| `db_path`               | `data/memory/memory.db` | SQLite（含 FTS5）路径                         |
| `chroma_path`           | `data/memory/chroma`    | 记忆向量索引路径                                 |
| `collection`            | `arona_memory`          | Chroma collection 名                      |
| `retrieve_top_k`        | `3`                     | 对话注入的记忆条数上限                              |
| `candidate_top_k`       | `10`                    | 混合检索（FTS + 向量）的候选数                       |
| `min_score`             | `0.35`                  | 与查询有词汇重叠时的记忆召回相似度下限                     |
| `min_score_no_overlap`  | `0.60`                  | 无词汇重叠时的更高相似度下限                              |
| `max_inject_chars`      | `400`                   | 本地回落注入字符硬上限；与 `token_budget.memory` 取较小值 |
| `inject_cooldown_sec`   | `3600`                  | 同一 key 写入 Planner 的冷却秒数；`0` 关闭。抽取侧检索不受影响 |
| `inject_cooldown_bypass_score` | `0.55`           | 达到该分或与老师原文有词汇重叠时绕过注入冷却                    |
| `extract_context_top_k` | `8`                     | 抽取时每一轮老师消息的召回条数                          |
| `extract_context_max_items` | `24`                | 多轮召回合并后的对照集上限；`goal` 与热 key 不被截掉         |
| `extract_conflict_min_score` | `0.70`            | 仅清理对照集中未被模型点名的同主题冲突（含 goal）            |
| `reconcile_enabled`     | `true`                  | 写入后删除同类别、高相似的旧条目（`goal` 除外）              |
| `reconcile_min_score`   | `0.82`                  | 调和删除的相似度下限                               |
| `reconcile_top_k`       | `5`                     | 调和 / 去重时的相似检索条数                          |
| `dedup_enabled`         | `true`                  | 写入前合并同类别近重复条目（`goal` 除外）                 |
| `dedup_min_score`       | `0.88`                  | 去重合并的相似度下限                               |
| `state_enabled`         | `true`                  | 是否维护可常驻的状态句                            |
| `state_max_items`       | `12`                    | 状态条数上限；满了只允许覆盖已有 id                 |
| `state_max_chars_per_item` | `32`                 | 单句字数上限；超长整句拒绝，不截断                    |
| `state_confirm_after_hours` | `48`               | 超过该小时只在抽取上下文标「待确认」，不写进对话          |
| `commitment_enabled`    | `true`                  | 是否记录要阿洛娜去做的定时承诺                      |
| `commitment_mute_sec`   | `604800`                | 连续两次提醒未回应后静音的秒数                       |
| `rerank_enabled`        | `true`                  | 是否用本地交叉编码器重排候选                        |
| `rerank_model_path`     | `../models/bge-reranker-base` | 权重目录；缺失时警告并退回 RRF              |
| `rerank_candidates`     | `30`                    | 送进重排的候选数                               |
| `llm_filter_enabled`    | `true`                  | 注入前让模型丢掉不相关条目；失败则保留重排顺序           |
| `llm_filter_timeout_sec` | `5`                    | 相关性判定超时                                 |
| `llm_filter_max_candidates` | `16`               | 送进判定的条数上限                              |
| `time_window_past_days` | `3`                     | 时间问句对过去日期的加分窗                         |
| `time_window_future_days` | `7`                   | 时间问句对未来日期的加分窗                         |
| `summary_enabled`       | `true`                  | 休息整理时写一天近况                              |
| `summary_max_chars`     | `200`                   | 近况字数上限                                   |


状态句、承诺和日近况写在同一份 SQLite，不进 Chroma。状态句禁止相对时间。承诺由生命循环到点开口，说出口才记已提醒。

`memory.extractor`：


| 配置项                    | 默认                         | 说明                          |
| ---------------------- | -------------------------- | --------------------------- |
| `enabled`              | `true`                     | 是否启用异步记忆抽取                  |
| `base_url`             | `https://api.deepseek.com` | OpenAI 兼容 API 根地址           |
| `api_key`              | `YOUR_DEEPSEEK_API_KEY`    | 未填写或仍为占位符时走 `fallback`      |
| `model`                | `deepseek-flash`           | 抽取模型名                       |
| `timeout_sec`          | `15`                       | 单次 HTTP 超时（秒）               |
| `max_calls_per_day`    | `1000`                     | 每日抽取调用上限，按事实/状态/承诺调用次数合计 |
| `every_n_turns`        | `6`                        | 无语义门时每 N 轮强制抽一次 |
| `extract_buffer_turns` | `6`                        | 待抽取窗口攒满该轮数也触发；语义门说不用记时仍会抽全部种类。窗口按全局对话日志的序号游标累计，沉默轮、未送达轮与主动开口也在内 |
| `fallback`             | `regex`                    | 事实抽取失败或无 Key 时的降级方式；状态和承诺不走正则 |
| `gate_enabled`         | `true`                     | 每轮先判断要不要记、记哪一类 |
| `gate_model`           | `deepseek-flash`           | 语义门模型 |
| `gate_timeout_sec`     | `5`                        | 语义门超时；失败则三类都抽 |
| `gate_max_tokens`      | `64`                       | 语义门输出上限 |
| `extract_retry_max`    | `2`                        | 某一类失败后单独重试的次数 |


### `memory_v2`

与 `memory` 无关。`enabled` 默认 `true`。下面 46 项都在主路径或明确的降级路径上。


| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 为 true 时不构造 v1 记忆 |
| `storage.db_path` | `data/memory/memory.db` | 与 v1 同路径；迁移后只剩 v2 表 |
| `storage.events_fts` | `data/memory/events_fts` | 事件全文索引旁路文件 |
| `storage.chroma_path` | `data/memory/chroma` | 仅 `vector_enabled` 时写入事件向量 |
| `extractor.enabled` | `true` | 关闭后不再从对话写入 |
| `extractor.base_url` | `https://api.deepseek.com` | 抽取与调度共用的 API 根 |
| `extractor.api_key` | 空 | 空或占位符时抽取和调度都停用，读取仍可用 |
| `extractor.model` | `deepseek-flash` | 事件抽取模型 |
| `extractor.timeout_sec` | `15` | 单次抽取超时 |
| `extractor.state_model` | 空 | 空则用 `extractor.model` |
| `extractor.commitment_model` | 空 | 空则用 `extractor.model` |
| `extractor.window_max_turns` | `40` | 待抽取窗口条数上限 |
| `extractor.window_max_chars` | `8000` | 待抽取窗口字数上限 |
| `extractor.retry_max` | `2` | 某一层失败后单独重试的次数 |
| `extractor.calls_per_day` | `3000` | 事件与承诺抽取合计的每日上限；状态更新单独再计一次同样的上限 |
| `states.enabled` | `true` | 关闭后不再发起状态更新 |
| `states.temperature` | `0.1` | 状态更新的采样温度（0–2） |
| `states.thinking` | `false` | 状态更新是否开启思考；开启后输出上限不足 8192 时抬到 8192 |
| `states.max_items` | `12` | 同时有效的状态上限；超出的新增被拒绝 |
| `states.max_chars_per_item` | `48` | 单句字数上限，超出整句拒绝 |
| `states.key_max_chars` | `24` | 槽位名长度上限 |
| `states.lookback_hours` | `6` | 状态更新时附带的对话小时数 |
| `states.catchup_after_hours` | `12` | 每天 0 点若距上次状态更新超过这么久，再补一次 |
| `events.enabled` | `true` | 关闭后不写事件 |
| `events.temperature` | `0.1` | 事件抽取的采样温度（0–2） |
| `events.thinking` | `false` | 事件抽取是否开启思考；开启后输出上限不足 8192 时抬到 8192 |
| `events.inject_top_k` | `3` | 【相关回忆】最多几条；预算不够再减条，不砍句子 |
| `events.summary_max_chars` | `300` | 异常长摘要按句末截断 |
| `events.vector_enabled` | `false` | 默认只用 FTS5；没有向量库时 trace 标 `degraded` |
| `events.rerank_enabled` | `false` | 默认不做 cross-encoder |
| `events.rerank_candidates` | `12` | 打开重排时送进去的候选数 |
| `commitment.enabled` | `true` | 关闭后不提取、不调度 |
| `commitment.temperature` | `0.1` | 承诺抽取与调度扫描的采样温度（0–2） |
| `commitment.thinking` | `false` | 承诺抽取与调度扫描是否开启思考；开启后输出上限不足 8192 时抬到 8192 |
| `commitment.scan_default_sec` | `14400` | 首次以及失败后的间隔 |
| `commitment.scan_max_sec` | `14400` | 模型给出的间隔上限 |
| `commitment.scan_min_sec` | `300` | 模型给出的间隔下限 |
| `commitment.scan_after_dialogue_sec` | `240` | 承诺抽取成功返回后的等待秒数；期间有新会话则在新一轮抽取返回后重新计时，到期直接调度一次 |
| `commitment.scan_lookback_hours` | `24` | 调度时回看的对话小时数 |
| `commitment.scan_model` | 空 | 空则用 `extractor.model` |
| `commitment.scan_timeout_sec` | `20` | 调度调用超时；超时则不改、不注入 |
| `commitment.inject_max` | `2` | 一次最多把几条承诺送进思考 |
| `commitment.extract_max_new` | `3` | 一次提取最多新增几条 |
| `commitment.current_max_chars` | `200` | `current` 字数上限，超出按句末截断 |
| `commitment.stale_after_sec` | `2592000` | 30 天没有有帮助的注入就终止；从未注入的不参与 |
| `trace_enabled` | `true` | 写 `logs/memory_v2-trace.jsonl` |

会话抽取时，承诺调度暂停等待。承诺分支成功返回后开始 `scan_after_dialogue_sec` 倒计时；新会话输入会取消旧计时，并在新一轮承诺抽取完成后重新计时。倒计时到期直接请求一次调度模型，不受 `scan_min_sec` 限制，随后按模型返回的 `next_after_sec` 恢复自主调度。`logs/memory_v2-trace.jsonl` 中计时事件使用 `kind=dialogue_wait`，扫描行附带 `trigger`（`scheduled` 或 `post_dialogue`）。


### `style`

`config.yaml` 中 `style.enabled`、`style.backfill_enabled` 和 `style.thinking` 默认均为 `true`。`enabled` 控制注入和自动学习，显式关闭后保留资料并跳过关闭期间的明确反馈；`backfill_enabled` 控制第四阶段首次历史观察范围，第三阶段明确反馈提取仍学习新消息。首次启用默认会把已有私人对话中仍可用的必要片段发送到独立 Style 服务；只想从新消息开始时，必须在首次运行前关闭 `backfill_enabled`，关闭后不会因再次打开而解封旧范围。第三阶段已接入提交后的异步明确反馈学习；第四阶段增加独立的首次回填、每日观察、周期进度和来源引用，观察结果先保存为结构化证据，不直接修改生效习惯。普通聊天不等待远端学习请求。缺字段或使用占位值时启动提示字段名，保留已有快照，待处理输入不会记作成功；普通聊天正常。`api_ready` 只表示本地配置检查结果，不代表已验证服务或凭据，也不检查 `thinking`。

首次正式启动会初始化 Style v6 库；旧 v1 至 v5 库先验真并备份数据库及其绑定文件，再原子升级。v5 既有习惯、候选、清理和学习进度保留；v6 新增独立锚定版本与首次使用记录。实时纠正优先于积压反馈，显式关闭期间不补学，普通停机和暂停留下的任务可续做。

第六阶段的长期评测使用独立合成资料，入口见[时间线与检查点对照](../docs/style-learning/06-evaluation.md#第六阶段执行入口)。Planner 输入统计记录实际关系 `stage`；Thought 输入统计用同一 `call_id` 关联当前调用的 `hop` 和完成日志。用量差从对应的远端请求取得，`style.log` 的字符估算单列。

长期观察、归纳、查源、修订、独立核验与撤回重审默认使用 32,768 个输出 token。思考和最终 JSON 共用这份预算。

`style.thinking` 只控制未来独立 Style API 请求是否开启思考，必须是 YAML 布尔值（`true` 或 `false`）；字符串 `"false"`、数字和 `null` 会导致配置校验失败，省略该键按 `true` 处理。开启时请求带 `thinking: {type: enabled}`，`max_tokens` 至少为 8192，读取超时为 240 秒；关闭时请求带 `disabled`，保留任务原预算，读取超时为 60 秒。不影响 Planner、思考模型或 Memory V2 的设置。修改 YAML 后重启生效。

`style.base_url`、`style.api_key`、`style.model` 默认为空，分别填写独立的服务地址、凭据和模型，不继承 `planner` 或 `memory_v2.extractor`。明确反馈学习会把新增老师发言、必要前后文、当前习惯和核验材料发送给该服务；任务失败或配置未就绪时保留待处理。只想从新消息学习可关闭 `backfill_enabled`（第四阶段历史回填仍受其约束）。每次有资料时全部生效正文会发给 Planner 和思考模型，无相关性筛选、轮换或静默裁剪。Style 负责阿洛娜持续有效的表达方式，Memory V2 继续维护生活事实、偏好、事件和托付；Style 开启时状态更新不写入新的表达要求，旧混合状态通过 `migrate_style_preferences.py` 手动迁移。修改 YAML 后重启生效。

**从空资料开始**：先启动一次后端以创建或核验 `dialogue.db`，停服后在 `backend/` 运行以下命令。无需个性化可跳过整个初始化。`status` 显示当前发布号；`--base-version` 使用刚核对过的版本号。省略 `--apply` 只预览请求的维护操作；读取前仍会处理必须清理的撤回和删除。

```powershell
python scripts/maintain_style.py init --apply
python scripts/maintain_style.py status
python scripts/maintain_style.py add --file habit.json --base-version 0
python scripts/maintain_style.py add --file habit.json --base-version 0 --apply
python scripts/maintain_style.py list --all
python scripts/maintain_style.py show 1 --evidence
```

`habit.json` 由资料所有者在本地准备，UTF-8，`--file -` 可从标准输入读取。格式 `{"content":"情境、自然做法和例外写在一行","reason":"人工维护"}`。默认手写、生效；`status` 可为 `candidate`、`active`、`disabled`。可选 `evidence` 为对象数组，每项提供 `db_id`、`seq`、`revision`，必要时附 QQ `message_id`、`opposing`（反证）、`observation_id`。不要在原因或其他元数据中抄录对话、密钥或私有推理。附证据的正文默认按含原文处理，只有核实为不能还原原话的已确立概括才设 `summary: true`。程序校验结构和证据；请在预览时核实语义、范围、期限和例外，避免输入指令、角色设定和协议变更。虚构验收样本仅供隔离脚本使用。

**维护与恢复**：除初始化和重置，常规编辑可在线执行。以下 ID、版本号仅示意，按 `status`、`list --all` 的当前值替换。`merge` 的目标保留原 ID，文件中额外提供 `merged_ids` 数组。`pause` 暂停自动发布，保留当前注入和人工维护；`resume` 恢复此开关。`restore` 会显示差异，需人工复核该版本以后老师的明确纠正并输入 `REVIEWED <最高提交号>`；已撤回、合并或与已登记的新要求冲突的版本不可恢复。成功恢复会生成新版本。

```powershell
python scripts/maintain_style.py edit 1 --file change.json --base-version 1 --apply
python scripts/maintain_style.py disable 1 --base-version 2 --reason manual --apply
python scripts/maintain_style.py diff 1 3
python scripts/maintain_style.py restore 1 --base-version 3 --reason manual --apply
python scripts/maintain_style.py pause --apply
python scripts/maintain_style.py resume --apply
```

**资料边界**：`data/memory/style.db` 与 `style-owner.json` 绑定同一老师、当前 QQ 账号配置和对话库标识。不同会话和设备共享资料；切换老师要换整套数据目录。缺少绑定、改换账号、库号不符、进度倒退或无法核验时停用注入并告警。先核对配置、备份和账号，勿删库重新初始化。改动在下个独立请求可见；两跳思考共用同一版。撤回时暂停依赖该原文的习惯；到期清理和永久删除原文时保留独立概括，清除依赖的逐字内容和候选。`clear_session` 不清除习惯。

**单独重置**：停服，先运行 `python scripts/maintain_style.py reset` 预览，再加 `--apply`，核对目标并输入 `RESET <库号> <最高提交号>`。重置清除本库全部习惯、修订、证据和决定，保留绑定、重置时间、代次与最高已提交号。旧任务和该起点以前的证据不能重新发布。原始对话、Memory V2、已送达台词和外部备份不受影响。请另行处置备份。

**自动学习与状态**：`maintain_style.py status` 的 `feedback` 显示实时起点、已发现/连续完成位置、待处理、失败、候选、最老等待和最近受控错误；`learning` 显示首次范围、回填/观察/周/月/归纳/查源/修订进度、周期状态、结构化观察和失败任务数量。`jobs --failed` 查看长期失败任务，`retry <任务号> --apply` 只重新排队该任务；`show <ID> --evidence` 同时列出 Style 直接证据、长期来源和精确片段链接。后台处理按原始消息 ID、版本和代次登记，失败任务退避重试，同一证据不会重复计证；`pause` 停止新学习但保留注入与手工维护，`resume` 重新排队可重试的实时和长期任务。撤回、永久删除和到期清理先使依赖失效，再从剩余证据登记定向重审；没有幸存原文时保持停用，不恢复旧对象。`clear_session` 只重置可见上下文，不清学习进度。`reset` 清除本库习惯、证据、观察、长期任务、候选和迁移批次，保留防重复学习起点。明确反馈提议及旧状态迁移的拆分、匹配和提议任务输出预算为 16384；Style 正文必须写阿洛娜一侧的长期表达方式或相处做法，不能复述「老师喜欢……」的 Memory V2 状态。

**语气锚定**：后端首次启用时只从已提交关系的 Markdown 导入一次，等启动补审结束后在本地完成，无需 Style API。`status` 的 `anchors` 显示首次结果、锚定发布号、可用数及任务数，不消费首次机会。第一次 `anchors list` 即使返回空，也会将资料标记为已使用。以后 Planner 从版本库读取适用关系的已核验例句，Thought 两跳仍只收到完整习惯。换关系、改 Markdown、清空和重置均不会再次导入。缺少 Style API 时，仍可使用已确认兼容的本地示例。

可靠反馈、跨期复盘或新的已确认习惯可触发后台整理。独立 Style API 会收到实际需要核对的对话引文、当前习惯、关系底色及新旧例句；使用 `thinking` 的现有设置。Planner 只收到当前兼容例句的场景和台词，每轮没有额外筛选调用。`style.log` 按来源统计实际注入，含正文的模型用途日志仍按私密资料保管。撤回、永久删除和到期使相关锚定及未发草稿失效；`clear_session` 保留已发布资料。

第五阶段 Style v6 已于 2027-01-02 正式签收。首次导入、清空和恢复的验证见[离线记录](../docs/style-learning/05-tone-anchors-offline.md)；真实使用中需继续观察的效果和已知限制见[签收记录](../docs/style-learning/05-tone-anchors-remote.md#正式签收与长期跟踪)。

```powershell
python scripts/maintain_style.py anchors list --all
python scripts/maintain_style.py anchors show 7 --evidence
python scripts/maintain_style.py anchors diff 2 3
python scripts/maintain_style.py anchors jobs --failed
python scripts/maintain_style.py anchors retry 8 --apply
python scripts/maintain_style.py anchors add --file example.json --base-version 3
python scripts/maintain_style.py anchors edit 7 --revision 2 --file example.json --base-version 3 --apply
python scripts/maintain_style.py anchors disable 7 --revision 3 --base-version 4 --reason manual --apply
python scripts/maintain_style.py anchors delete 7 --revision 3 --base-version 5 --reason manual
python scripts/maintain_style.py anchors clear --base-version 5 --reason manual
python scripts/maintain_style.py anchors restore 2 --base-version 5 --reason manual
```

锚定的 `--base-version` 是锚定发布号。示例文件格式为 `{"scene":"老师独自解决了久拖的难题，来分享好消息","utterance":"过啦！这回总算肯听话了！","stages":["挚友"],"reason":"人工维护"}`。新增、编辑提交后等待自动核验。停用立即撤下该条；删除清理正文及依赖它的修订；清空保留首次使用标记和清空边界，之后可从新证据继续学习。删除、清空和回退加 `--apply` 时还须输入确认短语。回退只会新建一个仍可用的发布版本。全库 `reset` 也清除锚定正文、历史和任务，仍保留首次使用记录。

**手动迁移旧语言偏好**：`backend/scripts/migrate_style_preferences.py` 仅由用户手动运行，启动和自动学习不会调用。先停服。默认纯本地只读预览列出选定状态与路径（不写任何业务库）；核对后显式授权远端核验，再导入并单独确认清理：

```powershell
python scripts/migrate_style_preferences.py preview --key preference --from-seq <起始序号>
python scripts/migrate_style_preferences.py preview --key preference --from-seq <起始序号> --allow-remote
python scripts/migrate_style_preferences.py import --preview <预览号> --key preference --from-seq <起始序号> --allow-remote
python scripts/migrate_style_preferences.py verify --batch <批次号>
python scripts/migrate_style_preferences.py cleanup --batch <批次号>
```

`--key` 可重复；`<起始序号>` 是对授权核对的原始对话起点。完整预览只用 `style` 配置，先展示将发送的状态键、原文范围和日志位置；远端匹配会先拆分选中状态的全部表达片段，再按对话页一次性批量匹配，已有生效习惯的接管判断每个片段也只请求一次，控制台不刷逐请求 HTTP 日志；单个片段的提议或核验模型结果不可用时仅降级为该片段候选并保留旧状态，传输或服务错误仍中止整次预览。远端预览会把完整结果保存到 `data/memory/style-migration-previews/<预览号>.json`；`import` 读取该记录并核对当前对话撤回/变更、Memory 状态、Style 版本、范围和路径未变后，展示同一份预览并要求输入 `IMPORT <预览号>`，不再重新调用模型；预览记录缺失、被篡改或资料变化时要求重新预览。导入先停服备份 `style.db`、`memory.db`、`style-owner.json` 到 `data/memory/style-migration-backups/<批次>/`，仅在 Style 中写入可由老师原话支持的条目；候选、证据不足、已有较新纠正或条目变化时保留旧状态。导入批次号由预览号确定，同一预览中断后重新执行 `import` 会复用备份、跳过已记录条目并继续未完成条目，不会重复发布；`cleanup` 另行输入 `CLEAN <批次号>`，只删除已成功接管并核验的精确片段，保留混合状态中的生活事实；纯表达行按 Memory V2 原有停用语义保留旧 value 文本。清理中断后用 `resume --batch <批次>` 续做，或用 `restore --backup <备份目录>` 并在确认后定向恢复旧状态；已有后续写入时拒绝覆盖。退出码：0 完成，1 取消，2 参数/配置错误，3 库或预览冲突，4 Style 远端失败，5 备份/写入/恢复异常。完整说明见[后端脚本说明](scripts/README.md)和[第三阶段验收记录](../docs/style-learning/03-explicit-feedback-offline.md)。

**备份与回退**：停服后对对话、Memory V2 与 Style SQLite 库做一致备份，连同 `style-owner.json`、关系与配置妥善保管；未完成检查点时保留 WAL 等旁文件。恢复前先比对现有 `anchor_floor`、库身份、重置起点和对话变更游标。数据库及绑定若同时被旧备份覆盖，旧副本无法证明之后的清空、删除或重置；没有可信的最新记录时不要恢复。旧程序拒绝 v6，且旧 Planner 仍会加载静态例句。需要止损时可在兼容 v6 的版本设 `style.enabled: false` 后重启；再次启用仍遵守已使用状态和关闭区间。用户保留的外部备份及既有模型明细日志须单独处置。

### `planner`


| 配置项                  | 默认                         | 说明                                                            |
| -------------------- | -------------------------- | ------------------------------------------------------------- |
| `enabled`            | `true`                     | 是否走 DeepSeek 意图卡。关闭、无 Key 或失败时回落本地 GGUF（若 `model.enabled`）或草稿 |
| `base_url`           | `https://api.deepseek.com` | OpenAI 兼容 API 根地址                                             |
| `api_key`            | `YOUR_DEEPSEEK_API_KEY`    | Planner 与轮次路由器共用                                              |
| `model`              | `deepseek-flash`           | Planner / 路由器模型名                                              |
| `timeout_sec`        | `20`                       | Planner 请求超时（秒）                                               |
| `temperature`        | `0.3`                      | Planner 采样温度                                                  |
| `max_tokens`         | `512`                      | Planner 输出上限                                                  |
| `thinking`           | `false`                    | 意图规划是否开启思考；开启后 `max_tokens` 不足 8192 时抬到 8192               |
| `vision_model`       | `deepseek-flash`           | 有截图或电脑操作时使用的多模态模型名；为空则回落 `model`                              |
| `router_enabled`     | `true`                     | 连续听写时，规则拿不准再调短超时 LLM 判断 ignore / wait / reply                 |
| `router_timeout_sec` | `3`                        | 路由器超时（秒）；不复用 Planner 的 20s 超时                                 |
| `router_max_tokens`  | `64`                       | 路由器输出上限                                                       |




### `listen`

连续听写的轮次切分（ASR 片段先入缓冲，静音后再提交）：


| 配置项                       | 默认     | 说明                         |
| ------------------------- | ------ | -------------------------- |
| `silence_commit_ms`       | `1000` | 完整句的静音提交等待（毫秒）             |
| `incomplete_commit_ms`    | `1800` | 半句（停在「然后 / 就是 / 那个」等）时加长等待 |
| `continuation_window_sec` | `8`    | 阿洛娜刚说完后的接话窗口；窗口内未点名也视为对她说  |

### `life`

内心思考只输出 `focus`、`thought`、`keep`、`memory_note`、`urge`（`speak` / `about`）和 `need` 字段。`need` 只接受 `knowledge` 和 `recent_talk`；首轮出现任一有效请求才进行第二次思考，二跳结果仍要求 `need: []`。请求 `knowledge` 时按原规则补充【相关常识】；请求 `recent_talk` 时用两倍时间窗的完整对话替换或插入【最近的话】。两项同时请求时在本次二跳一并完成。思考产生的发言统一以 `thought` 冲动进入生活循环，`speak=false` 表示本次不开口。

内心思考的【最近的话】以本次思考开始时刻为准，按本地时间精确到秒，包含窗口两端。自发、记忆、回味和离开时，首轮按日志顺序展示 `life.thought.recent_talk_hours` 小时窗内已提交的面对面和 QQ 消息；其他触发首轮不展示。首轮返回 `need=["recent_talk"]` 时，二跳展示同一对话快照中最近 `2 × recent_talk_hours` 小时内的全部合格消息，整段替换首轮内容且不重复；两次调用共用初始快照，调用期间新增或修改的消息留到下次思考。逐条判断，不补齐问答，空窗省略整节。回复状态仍根据保留的有效发言判断，并保留思考期间已发言和老师待回复两条开口保护。

思考窗口只覆盖当前上下文起点之后仍保留的发言，独立于 `conversation.max_history_turns` 和 `conversation.planner_history_hours`。回复状态单独读取末尾有效发言，不因超出时间窗而解除。聊天密集时可缩短时间窗以减少输入长度。修改 `config.yaml` 后重启后端生效。

墙钟驱动的阿洛娜内状态（教室发呆 / 看着老师 / 想事 / 休息 / 操作电脑）。老师的 `chat` / `transcript` / `interact` 是世界事件：投递前先快照，快照进 Planner 的【阿洛娜此刻】。墙钟 tick 无待处理冲动时只推进内状态并推 `presence`（Track 1），不调 Planner、不 `speak`。主动事件写入至多一条冲动，由循环决定开口或只换脸。听写打开不冻结生活。`interrupt` 投递 `teacher_interrupt`，不把活动改成看着老师。老师原文不写入 `life.json`。与关系气候分文件落盘。

开口时间戳按通道记在 `life.json` 的 `spoke_at`（`direct` / `message` 各一支），只在台词真实送达时盖章：面对面在 `Orchestrator._deliver_spoken()`（经 ws `send` 成功后），QQ 在 `_deliver_spoken()` 的 `link.send_items` 成功后与 QQ 管线 `_finish()` 送达后。思考材料按通道渲染「距她上次与老师面对面说话 / 距她上次在QQ上说话」，并写出面对面窗口与 QQ 的连接现状、对话状态（老师的最后一条消息已回复 / 未回复）。思考开口的两条硬保护：思考调用进行中她又说了话、老师的最后一条消息还没有回复时，`urge` 不入冲动；此外不设开口静默时间窗。

她自己的一天写在 `life_journal.json`（约 48 条或 24 小时）：活动变化、心事出现或放下、开口短句、老师打断时只记「老师开口」。Planner 在【近期对话】旁看到【阿洛娜的记忆】。`arona.json` 最多三条短陈述（教室里做过什么、还没放下的担心、已经放下的担心），注入【阿洛娜的记忆】，和【长期记忆】分开，不进抽取 schema。

偶尔向客户端发 `glance_request`。客户端用现有截屏回一帧 `glance_frame`，不走电脑操作动作环。默认大约 20 分钟一次；看着老师、老师回合忙碌、正在操作电脑、气候为 fragile / rupture / cling_risk 时不瞥。听写打开不缩短间隔。看不清或不确定就丢掉，不编造窗口。结果只进日志。

电脑操作开始时活动变为 `using_computer`（在场脸用现有的 curious）。墙钟休息时段不会把这次操作立刻打回休息。老师 `chat` / `transcript` / `interrupt`（含 `Ctrl+Alt+S`）先把 `abort_check` 打真，停掉当前操作，再走老师回合。不等 `computer_use_done` 才恢复对话。

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 是否启动生命循环任务并向循环旁路投递世界事件 |
| `persist_path` | `data/memory/life.json` | 内状态落盘路径，与 `relationship.json` 分开 |
| `journal_path` | `data/memory/life_journal.json` | 她自己的一天，环形日志 |
| `arona_memory_path` | `data/memory/arona.json` | 阿洛娜侧短记忆，不进老师抽取 |
| `tick_sec` | `5` | 墙钟节拍（秒） |
| `look_hold_sec` | `60` | 老师相关事件后保持「看着老师」的秒数 |
| `think_hold_sec` | `120` | 「想某件事」活动最多持续秒数；心事条目本身保留 |
| `glance_interval_sec` | `1200` | 两次瞥屏的最短间隔（秒）；听写不缩短 |
| `thought.thinking` | `false` | 内心思考 LLM 是否开启思考；开启后输出上限不足 8192 时抬到 8192 |
| `thought.recent_talk_hours` | `12` | 首轮思考材料【最近的话】的回看小时数，须为有限正数，支持 `0.5` 等小数；二跳按 `recent_talk` 请求回看其两倍时长 |




### `proactive`



#### `welcome`


| 配置项            | 默认                         | 说明                                          |
| -------------- | -------------------------- | ------------------------------------------- |
| `enabled`      | `true`                     | WebSocket `connected` 后是否主动问候               |
| `persist_path` | `data/memory/welcome.json` | 本时段已问候标记落盘路径，重启后同一时段再次上线不再重复说「下午好」等时段问候 |




#### `relationship`


| 配置项                   | 默认                              | 说明                                                              |
| --------------------- | ------------------------------- | --------------------------------------------------------------- |
| `enabled`             | `true`                          | 是否启用关系气候。关闭后不分类、不更新、不按气候沉默                                      |
| `persist_path`        | `data/memory/relationship.json` | 状态落盘路径，重启不重置                                                    |
| `alpha`               | `0.3`                           | 事件 Δ 的惯性系数：`new = clamp(old + α·Δ − β·(old − baseline), −1, 1)` |
| `beta`                | `0.02`                          | 向 baseline 回归的系数                                                |
| `daily_abs_cap`       | `0.35`                          | 每个维度每日绝对变化上限                                                    |
| `makeup_tension`      | `0.7`                           | 张力高于该值时，正向信任修正放大                                                |
| `makeup_trust_scale`  | `1.5`                           | 上述放大倍数                                                          |
| `cling_dependence`    | `0.55`                          | 依赖高于该值且张力低 → `cling_risk`                                       |
| `high_dependence`     | `0.7`                           | 依赖高于该值时额外禁「增加依赖 / 追问还在不在」                                       |
| `climate_stick_turns` | `3`                             | 非紧急档需连续若干轮才切换气候；紧急档退出后的恢复窗也用此轮数 |
| `baseline_trust`      | `0.55`                          | 信任回归中心                                                          |
| `baseline_dependence` | `0.30`                          | 依赖回归中心                                                          |
| `baseline_tension`    | `0.25`                          | 张力回归中心                                                          |




#### `idle`


| 配置项            | 默认     | 说明                                          |
| -------------- | ------ | ------------------------------------------- |
| `enabled`      | `true` | 是否启用空闲轻搭话                                   |
| `after_sec`    | `900`  | 老师安静多久后可搭话（秒，默认 15 分钟）。欢迎/照料之后也按此间隔，不占用搭话冷却 |
| `cooldown_sec` | `1800` | 两次搭话最短间隔（秒，默认 30 分钟）                        |
| `max_per_day`  | `3`    | 每天最多搭话次数                                    |




#### `care`


| 配置项                         | 默认                           | 说明                                      |
| --------------------------- | ---------------------------- | --------------------------------------- |
| `enabled`                   | `true`                       | 是否启用早/午/晚饭与睡觉提醒                           |
| `persist_path`              | `data/memory/proactive.json` | 主动调度落盘（含节日标记），idle / goal / festival 共用 |
| `breakfast_start` / `breakfast_end` | `06:30` / `08:00`            | 早饭窗口                                    |
| `lunch_start` / `lunch_end` | `11:30` / `13:00`            | 午饭窗口                                    |
| `dinner_start` / `dinner_end` | `17:30` / `19:00`            | 晚饭窗口                                    |
吃饭| `sleep_start` / `sleep_end` | `23:00` / `23:20`            | 睡觉提醒窗口                                  |




#### `goal`


| 配置项                  | 默认       | 说明                        |
| -------------------- | -------- | ------------------------- |
| `enabled`            | `true`   | 是否回访记忆里的 `category=goal`  |
| `min_after_user_sec` | `300`    | 老师安静多久后才可回访（秒）            |
| `cooldown_sec`            | `21600`  | 不重要 goal 的回访冷却（秒，默认 6 小时） |
| `important_horizon_hours` | `36`     | content 日期为当天、未来该小时数内、或过期未超过该小时数则视为重要；更早的过期走普通冷却 |
| `important_cooldown_sec`  | `1800`   | 重要 goal 的短间隔，同时是任意两次回访的全局间隔（秒，默认 30 分钟） |
| `due_soon_sec`            | `3600`   | 老师应过后，带钟点的非照料事项可在约定前该秒数内再提一次；睡觉/早午晚饭类不走二次 goal |
| `mute_sec`                | `604800` | 老师说「先别提」后静音该条的秒数（默认 7 天）  |
| `max_per_day`        | `1`      | 每天最多回访次数                  |




#### `festival`


| 配置项       | 默认     | 说明                       |
| --------- | ------ | ------------------------ |
| `enabled` | `true` | 是否在公历节假日 / 农历年表 / 老师生日问候 |




### `token_budget`

按约 `1.6` 字/token 换成字符后，与对应 `max_inject_chars` 取较小值再截断。


| 配置项         | 默认    | 说明                        |
| ----------- | ----- | ------------------------- |
| `state`     | `400` | 常驻状态句的 token 预算，v1 与 v2 共用。v2 启动时要求装得下 12 条状态，不够就拒绝启动；运行时不截断 |
| `memory`    | `250` | 本地回落注入长期记忆的 token 预算      |
| `knowledge` | `250` | 知识注入预算（Planner 与本地回落都会截断） |
| `history`   | `700` | 本地回落拼进 prompt 的历史字符预算     |




### `logging`


| 配置项            | 默认                  | 说明              |
| -------------- | ------------------- | --------------- |
| `dir`          | `logs`              | 日志目录            |
| `filename`     | `arona-backend.log` | 日志文件名           |
| `level`        | `INFO`              | 日志级别            |
| `max_bytes`    | `10485760`          | 单文件滚动大小（10 MiB） |
| `backup_count` | `5`                 | 保留的旧日志份数        |


关键项速查：

- 模型：`model.gguf_path`（示例默认 AronaLM-Renderer-V2.4；回落见注释中的 AronaLM-Generator-V2.0）
- 模板：`config.example.yaml` → 本地：`config.yaml`

本地数据路径（均已 gitignore）：

- 记忆库：`data/memory/memory.db`
- 记忆向量索引：`data/memory/chroma/`
- 关系气候：`data/memory/relationship.json`
- 阿洛娜内状态：`data/memory/life.json`
- 阿洛娜的一天：`data/memory/life_journal.json`
- 阿洛娜侧记忆：`data/memory/arona.json`
- 主动调度：`data/memory/proactive.json`
- 知识向量库：`data/knowledge/chroma/`（由 ingest 生成）
- 表达习惯与语气锚定：`data/memory/style.db`、`data/memory/style-owner.json`；`data/memory/style-backups/` 保存自动升级前的备份，`data/memory/style-migration-backups/<批次>/` 保存手动迁移备份（两处均可能含私人资料，不随包分发）。
- 习惯统计：`logs/style.log` 只记任务、批次、版本、证据序号、注入规模、调用编号、耗时、用量、状态和受控原因等白名单字段。注入前的条数和字符数与调用完成后的用量是两条统计；按 `call_id` 核对完成事件。仅有输入统计不能证明请求已到达服务。`tokens_est`、`anchor_tokens_est` 按约 1.6 字符/token 估算。这里不写习惯正文、对话、推理、模型响应、凭据或原始异常。
- 运行日志：`logs/arona-backend.log` 按 `purpose`、`call_id` 和可用的 `trace_id` 记录模型返回或受控失败，即使 `logging.level` 为 `WARNING` 也保留。空字符串标记为 `(empty)`，无响应的失败记为 `llm call failed`。模型响应在业务解析之前记录；核对最终台词时另看 `interactive information` 的 `request / response / elapsed`、完成日志和实际发送结果。普通运行与交互日志按配置级别输出到主文件和控制台。
- 核对习惯注入：在 `logs/llm-planner.log` 找到该次调用的 `prompt`，查看 `user` 消息中的 `【与老师相处时形成的习惯】` 和完整正文（带图时看文本部分）。未注入、用户引用同名标题、同轮后续调用也按各自用途记录。`logs/llm-thought.log` 每跳单独记录；`logs/llm-renderer.log` 逐句改写只含对应模板与草稿，单模型回落才可能带习惯全文。各明细保留实际消息、服务返回的 `reasoning_content`（缺失记 `(none)`）、`response` 和 `call_id`，可与主文件配对。历史缺失的明细无法补录。
- Style 远端调用明细：`logs/llm-style.log` 记录每次实际请求的完整 `messages`、服务返回的 `reasoning_content` 与 `content`、调用编号、任务、模型、实际思考模式、预算、超时、耗时、可用用量和受控失败原因。可能含私人对话和模型推理；未返回推理时记 `(none)`，不从答案补写。仅独立 Style 请求写入，不进入控制台或交互日志；关闭思考时仍写明细。凭据、认证头和原始 HTTP 错误正文不写入日志，图片字段继续脱敏。
- 轮转、访问与清理：主日志、各用途明细和统计均使用 `logging.max_bytes` / `logging.backup_count`（默认单文件 10 MiB、保留 5 份）。**日志、轮转备份和导出文件可能长期保留习惯全文、私人对话、服务推理与回复。** 图片脱敏和字段过滤无法识别自由文本中的私人信息。限制访问，留意磁盘用量与保留时长，分享前先脱敏，不要提交运行日志。停用习惯、清理对话库或回退代码不会删除已落盘的日志和副本；停服后按需单独清理活动文件、`.1` 等备份和导出文件。
- 其他 LLM 详细日志：按用途分开轮转，沿用 `logging.max_bytes` / `logging.backup_count`：
  - `logs/llm-planner.log`、`logs/llm-thought.log`、`logs/llm-renderer.log`
  - `logs/llm-computer-use-vision.log`、`logs/llm-computer-use-route.log`、`logs/llm-screen-glance.log`
  - `logs/llm-turntaking-router.log`、`logs/llm-stance.log`
  - `logs/llm-memory-gate.log`、`logs/llm-memory-filter.log`、`logs/llm-memory-summary.log`
  - `logs/llm-memory-event.log`、`logs/llm-memory-state.log`、`logs/llm-memory-commitment.log`；memory_v2 这三份日志附带 `temperature`、`max_tokens`、`thinking` 元数据
  - 真实 Style 请求的明细使用单列的 `logs/llm-style.log`，与统计 `logs/style.log` 分开；详见上方说明
- 日志副本中的内嵌图片数据或图片 data URL 用占位符代替；QQ 交互请求记录图片数量。发送给模型的消息仍使用原图片。



## 协议摘要

连接后服务端发送 `{"type":"connected","session_id":"..."}`，随即再推一条当前在场：`{"type":"presence","emotion":"...","activity":"..."}`（无台词、无 TTS；`emotion` 为 Spine 表情白名单英文值；`activity` 仅调试，客户端不要用它切 Track 0）。生命循环在内状态映射的表情变化时继续推 `presence`。听写中也会收到；正在生成台词时推迟，生成结束后补发。`emotion_only`（沉默只换脸）会覆盖推一条 `presence`，不经过空 `chat_response.emotion`。

低频瞥屏：服务端 `{"type":"glance_request","request_id":"..."}`，客户端回 `{"type":"glance_frame","request_id":"...","image":{"mime":"image/jpeg","data":"..."}}`。看不清可以不带 `image`。这不是电脑操作动作环。

客户端 `chat`：

```json
{"type":"chat","content":"你好","options":{"use_rag":true,"use_memory":true}}
```

客户端 `interact`（非对话手势，第一期仅 `pat_head`；最短时长与冷却由前端过滤，后端只校验白名单）：

```json
{"type":"interact","action":"pat_head","duration_ms":2400}
```

正常回复（V2.5）：`{"type":"chat_response","content":[{"text":"老师，欢迎回来～"},{"emotion":"smile"},{"text":"今天想做什么？"}],"emotion":"smile","context_used":"...","latency":...}`。

`content` 是 draft 元素数组，按先后顺序表达这一次回复：

| 元素 | direct（面对面） | message（QQ，仅服务端使用，不下发客户端） |
| --- | --- | --- |
| `{"text": "..."}` | 一句台词：客户端按序显示并 TTS（仍按 40 字上限拆 TTS 分块） | 一条 QQ 私聊文本消息，间隔沿用按字数 0.1n–0.5n 秒 |
| `{"emotion": "..."}` | Spine 表情英文值；在下一个 text 输出时切脸 | QQ 表情包 emoji_id；发表情包前随机等 1.0–2.5 秒 |

- 客户端收到后先按第一个 emotion 元素切脸，再逐句 TTS；后续 emotion 在其下一个 text 播报时生效。
- 只含 emotion、不含 text 的 draft：message 通道是合法回复，QQ 端真的发出一个表情包；direct 通道等价于 `emotion_only` 换脸（空 `chat_response` + `presence`）。
- 顶层 `emotion` 字段保留：表示本轮首个表情；沉默 / interact 的空回复也靠它换脸。
- `content` 为空数组 `[]` 即本轮沉默。`context_used` 为 `silence` / `refuse` 时前端保持安静并解除等待。
- 沉默换脸（`emotion_only`）走 `presence` + 空 `chat_response`，不经过 `content`。

`interact` 的回复同样是 `chat_response`，`context_used` 含 `interact+pat_head`；Planner 判沉默（draft 只含一个 emotion 或为空）时 `content` 为空数组且带 `silence`，但 `emotion` 仍可用于换脸。对话进行中到达的 `interact` 会被丢弃；`interact` 生成中到达的 `chat` 会取消前者。

连接后若欢迎开启，服务端会再推一条 `chat_response`（`context_used` 含 `welcome`，节日当天首次则为 `festival`；凌晨/深夜节日可能再跟一条 `sleep`）。空闲搭话 / 照料 / goal 回访同样推 `chat_response`（`context_used` 含 `idle` / `breakfast` / `lunch` / `dinner` / `sleep` / `goal`）。关系层决定沉默或 Planner draft 为空时仍发 `chat_response`，但 `content` 为空数组、`context_used` 为 `silence` / `refuse`，前端保持安静并解除等待。

若 `content` 被判定为 ASR 脏文本，仍返回 `chat_response`，但 `context_used` 为 `"asr_filter"`，且不会进入双模型链路。

### QQ 落库与提示形态

阿洛娜发出的消息按 `stored_content()`（`[app/draft.py](app/draft.py)`）写入对话记录：各分句与表情之间用 `\n` 分隔；direct 不记表情；message 在表情位置记 `（表情包：description）`（description 来自 `data/knowledge/emoji/arona_emoji.json`），例如：

```text
老师，欢迎回来～
这一路折腾这么久，总算是到家啦
（表情包：抱抱）
老师想要先休息休息，还是有什么事情要做呢？
```

记忆抽取、`【近期对话】` 等所有下游读的都是这份落库文本，不需要感知元素数组。
