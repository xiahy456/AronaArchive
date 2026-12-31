# AGENTS.md

本仓库是「阿洛娜档案」：以《蔚蓝档案》角色阿洛娜为原型的桌面自循环 AI。用户（老师）是进入她世界的事件，不是每一轮都必须得到回复的聊天对象。

## 约定

- 本项目不支持使用过于冗杂的死逻辑来追求轻量、快速但不成熟、勉强的实现。例如：请勿为减少项目大小而引入过多的功能耦合；请勿使用正则来应对一切问题而不考虑 LLM 调用；

- 严禁针对某种特殊情况做“打补丁”式的修改，而应从源头解决问题；

- 请勿为了改动更小而选择不够优秀的策略。只要实现效果足够理想，较大改动甚至模块重构都是允许的。

- 后端的 `proactive` 模块以及其包含的 `welcome`、`relationship`、`idle`、`care`、`goal`、`continue`、`festival` 模块已经从系统中断开连接，开发时不要与它们耦合，更不要将它们作为参考。

- 后端的 `memory` 模块已被 `memory_v2` 取代，开发时以 `memory_v2` 中的内容作为现状。

- 修改 config 时，要同时更新实例配置与本地真实配置，如 `config.example.yaml`、`config.yaml`、`config.json` 和 `config.py` 等。

- 当前后端的 Renderer 和 Generator 模型都处于开发阶段，存在非常大的问题。做关于回复质量的测试时只能使用远端 LLM 而不能使用本地的 Renderer 和 Generator 模型。

- 在设计提示词时，需检查这次模型调用中，模型能接收到的内容（拼接进提示词中的内容）都是什么。与本次模型调用无关的内容不需要在提示词中提及，以防止误导模型。

- 所有模型调用都需要配合相关的日志存储：后端日志中写入返回的 response，LLM 调用日志中写入提示词、reasoning 与 resonse。

## 不要碰

- 不要提交 `backend/config.yaml`、客户端 `Config/config.json`、API Key、腾讯云密钥、`server.token`。模板是 `config.example.yaml` 与 `config.example.json`。
- 不要提交 `models/` 权重、`backend/data/`、`backend/logs/`、`backend/dist/`、训练输出和 `__pycache__`。
- 不要把令牌写进 WebSocket URL。`server.public: true` 或非本机 `host` 时，空令牌和占位符 `YOUR_ACCESS_TOKEN` 必须拒绝启动。
- `tts/gpt-sovits/` 与 minimal 上游源码不在版本库里。只改本仓库跟踪的启动脚本、`launch_api.py`、`voices.json` 和文档。
- 打包脚本（`pack-*.ps1`）打出来的目录不含真实 Key，也不含 GGUF。不要为了方便把本机密钥打进发布包。

## 代码规范

新的 Python 文件沿用仓库现有的 GPL-3.0-or-later 文件头和 `from __future__ import annotations`。第三方代码许可证与 GPLv3 不同，见 [`NOTICE.md`](NOTICE.md)，不要把那些目录改成项目许可证头。

配置从 `backend/app/config.py` 读取，新增字段同时写入 `config.example.yaml` 和 `backend/README.md`。路径相对 `backend/` 解析。

测试是 `backend/scripts/test_*_unit.py` 里的普通脚本，不是 pytest 套件。脚本把 `backend/` 插入 `sys.path`，用临时目录代替 `data/memory/`。

客户端是 Qt 6.5.3（`msvc2019_64`）加 v143 平台工具集。协议和资源路径保持与现有 `config.example.json` 一致。
