AronaArchive 后端 {{VERSION}}（Windows x64 便携包）

本目录自带 Python 运行时，不需要安装 conda 或全局 Python。

旧版升级：先迁移对话，再启动
--------------------------
新装且无旧记录可以跳过。停止所有旧后端，保留旧目录和配置。在新解压目录打开
PowerShell，逐步执行，确认每步退出码为 0 再继续。旧文件在其他目录时，
三步都必须指定路径（启动检查只会检查同目录同名旧文件）：

  .\python\python.exe scripts\migrate_dialogue.py --dry-run --source "..\旧版 后端\data\memory\dialogue.json" --target ".\data\memory\dialogue.db"
  .\python\python.exe scripts\migrate_dialogue.py --source "..\旧版 后端\data\memory\dialogue.json" --target ".\data\memory\dialogue.db"
  .\python\python.exe scripts\migrate_dialogue.py --verify-only --source "..\旧版 后端\data\memory\dialogue.json" --target ".\data\memory\dialogue.db"

同目录同名可同时省略 --source 和 --target。核对预检路径、有效条数和首次清理数；
导入会保留原件并备份到目标旁 dialogue_backups\。核验通过后在 config.yaml
设置 conversation.persist_path 指向核验过的 .db，保留原有自定义设置。
迁移全程离线。未迁移记录会阻止启动。失败请保持停服，检查路径、权限和备份。
回退前备份完整 SQLite 库（不能只拷活动库主文件）。已有写入、撤回或清理时，
先用 .\python\python.exe scripts\maintain_dialogue.py export-json --output rollback.json
导出当前可见上下文并核验，旧版默认仅加载末尾 2048 条；不要直接覆盖回旧 JSON。

默认 conversation.keep_forever: true。改为 false 后按 retention_days（默认 500）
在启动和每天清理到期记录。可停服预览：
  .\python\python.exe scripts\maintain_dialogue.py preview-retention
  .\python\python.exe scripts\maintain_dialogue.py delete --all
永久删除需另加 --apply 并确认，不可逆。旧文件、备份、日志、独立记忆需分别处置。
清空会话仅重置桌面和 QQ 共享的可见上下文。断开连接保留上下文。

系统要求
--------
- Windows 10 / 11 x64
- 若无法启动，先安装 Microsoft Visual C++ 运行库（运行 vc_redist.x64.exe）
- 若启用 Arona-Renderer 的 GPU 层，需要 NVIDIA 显卡与较新的 Game Ready / Studio 驱动
  （包内 llama-cpp-python 为 CUDA 构建）

快速开始
--------
1. 编辑 config.yaml，把 planner.api_key 与 memory_v2.extractor.api_key
   中的 YOUR_DEEPSEEK_API_KEY 换成你的 DeepSeek Key。
   style.enabled、style.backfill_enabled 与 style.thinking 默认开启。当前只使用手写
   习惯，生效正文会传给 Planner 和思考模型。style.base_url、style.api_key、style.model
   独立填写，默认留空，缺少配置仍可聊天。本版不自动学习或回填，启动、聊天及维护命令
   都不调用 Style API。后续学习将向该服务发送必要的对话片段；只学习新消息请在首次
   运行前关闭 backfill_enabled。style.thinking 只控制独立 Style 请求，显式填写 false
   才关闭思考，需重启生效。日志可能含私人对话、模型返回和推理，详见 README.md。
2. 放置嵌入模型（若 zip 已包含 bge-small-zh-v1.5 可跳过）：

     models/bge-small-zh-v1.5/

   从 Hugging Face 或 ModelScope 下载 BAAI/bge-small-zh-v1.5。
   没有 BGE 时后端仍可启动（Planner + SQLite FTS）；向量记忆 / 知识 RAG
   会关闭，直到该目录就位。

3. 可选：启用 Arona-Renderer
   - 从 https://www.modelscope.cn/models/xiahy456/AronaLM-Renderer-V2.4
     下载 AronaLM-Renderer-V2.4 Q4_K_M.gguf
   - 放到：
     models/AronaLM-Renderer-V2.4/AronaLM-Renderer-V2.4.Q4_K_M.gguf
   - 在 config.yaml 将 model.enabled 设为 true

4. 双击 AronaArchive_Backend.bat
5. 健康检查：http://127.0.0.1:20456/health
6. 桌面客户端 websocket_url 填：
     ws://127.0.0.1:20456/ws
   本机且 server.public 为 false、server.token 为空时，不需要访问令牌。

   放到公网服务器时不要把 20456 暴露出去，也不要把 server.host 改成 0.0.0.0
   后直接用 ws://<公网IP>。保持 host 为 127.0.0.1，设 public: true，
   填写 server.token，再用 Caddy 把 wss://你的域名/ws 反代到
   127.0.0.1:20456。客户端 websocket_url 用该 wss 地址，
   access_token 填同一个令牌。防火墙只开放 443。
   令牌生成：python -c "import secrets; print(secrets.token_urlsafe(32))"

可选：首次正常启动并停服后，在解压根目录运行：
  .\python\python.exe scripts\maintain_style.py init --apply
  .\python\python.exe scripts\maintain_style.py status
  .\python\python.exe scripts\maintain_style.py add --file habit.json --base-version 0 --apply
  .\python\python.exe scripts\maintain_style.py list --all
habit.json 为 UTF-8 对象，含 content（单行情境、做法和例外）与 reason（维护原因）。
使用 status 显示的实际版本号。edit、disable、diff、restore、pause、resume 见 --help。
关闭 style.enabled 后重启会保留资料。清空会话不重置习惯；单独重置须停服，运行
maintain_style.py reset 预览，再加 --apply 并输入 RESET 库号 最高提交号。
重置保留原始对话、Memory V2 和防重复学习起点，外部备份须自行处置。
请停服后备份整个资料目录。切换老师使用不同目录，勿跨账号或对话库混用。

不要把新版本直接覆盖正在用的目录，除非你不需要保留记忆。运行时数据在：

  data/memory/memory.db
  data/memory/dialogue.db（运行时另有 -wal 和 -shm 旁文件）
  data/memory/style.db、data/memory/style-owner.json（可选；停服备份时一同保留）
  data/memory/chroma/
  data/memory/relationship.json
  data/memory/proactive.json
  logs/

本 zip 不含 GGUF，也不含真实 API Key。
项目主页：https://github.com/xiahy456/AronaArchive
