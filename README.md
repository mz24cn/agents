# 💎 玲珑 Linglong Agent Service

极简、零第三方运行时依赖的 Agent Service，基于 Python 标准库构建：可基于项目上下文自举编码 Agent，运行时动态连接大模型、工具、提示词模板与 Subagent，并内置 Web UI 管理控制台、群聊与完整的 HTTP API。

<img src="resources/screenshot_chat_compact.jpg" alt="Linglong Agent Service 紧凑对话界面" width="100%">

**开源地址：** <https://github.com/mz24cn/agents>

[📚 中文文档](README_zh.md) · [🌐 English](README_en.md) · [License](LICENSE)

---

## 📰 更新动态（News）

### 2026-12-10

- **模型池：一个标签挂多个端点，坏了一个自动换** — 同一个标签下挂多行端点即成池（不同 key、上游、机器都行），请求自动落在闲置端点上，失败的进冷却（默认 12 小时）。
  - 端点回 429 余额不足 / 5xx，或重试全部用完仍拨不通 / 没有响应（拨不通每次只等连接超时，不陪它跑满整个请求超时），该轮就在兄弟端点重放：拒绝类一直换到问过池里每一个端点；超时类每问一次都要再等一轮超时，次数仍受 `MODEL_CLUSTER_FAILOVER` 限制——真要停下来，报错会写清还有谁没被问过、为什么。中途断流也换人，但已吐出过 token 的超时只冷却不换人。指定具体端点的请求不换。
  - tool 循环里每次调模型前重新选一次端点（`MODEL_CLUSTER_PER_ROUND`，默认开），长会话不再从头钉到尾。
  - Setup 模型新增「上次使用」列：成功、失败都记时间，仍在冷却的标成棕色。

### 2026-11-21

- **会话分类森林：几百个会话按主题组织起来** — 每个会话按标题向量嵌入自动聚类、LLM 命名归类，长尾攒够自动开新类、命名时顺手合并相近建议；末级容量用动态门槛 `max(2, ⌊5·log₂N⌋)`，会话越少分类越浅，运行期新增/改名/删除只增量维护、零 LLM 成本。侧栏五个视角同一片森林：主题树、工作区目录（目录内是只含本目录会话的分类副本，小树自动收拢，不必穿过整棵层级）、标签（一个会话可挂多个标签，标签节点可一键聚合各会话概要记忆并据此开新会话）、本地终端、会话历史月份。[读全文](docs/introduce-session-category-forest.md)

- **终端/子终端双击直达** — 执行环境下自动生成本机 `exec_cli` 持久化终端树：标记探测沿会话里真实执行过的 cd 链还原目录，嵌套子终端（`exec_cli new_subterminal` 开的下一层）按会话内容自动发现、可多层嵌套；双击主题分类、工作区目录、终端环境或任一子终端层，直接带着还原的工作目录与终端链进入新会话，远程环境同样可在母端一键恢复。[读全文](docs/introduce-exec_cli-tool.md)

### 2026-11-03

- **客户端工具调用（Client Side Tool Calls）** — 工具多了第四种类型 `client_side`：服务端只保留注册 JSON 并把它交给模型，自己永不执行。模型一旦调用，推理循环正常收尾，未应答的调用交回调用方；调用方本地执行后，用同一个 `session_id` 把结果送回，服务端把会话历史与结果合并后继续推理。工具可在 Setup / `POST /v1/tools` 里预注册再按 `tool_ids` 选用，也可在推理请求里即时下发 `client_tools`（只在本次会话可见）。同一轮并行调用可以横跨两侧：服务端工具在服务端跑完，客户端工具才交回。产品自带两个客户端工具——`AskUser` 让模型遇到只有用户能拍板的事就直接提问（浏览器弹窗 / TUI 选择器，2–8 个选项，可选超时与超时默认项），它像 `write_file` 那类内置工具一样在服务启动时自动注册、带内置标记、不写进 tools.json，开箱就能用；`local_shell` 让远程 agent 在客户端机器上执行命令，仅在 TUI 用 `--local-shell` 显式开启。示例见 [`examples/example_client_side_tools.py`](examples/example_client_side_tools.py)，全文见 [客户端工具调用](docs/introduce-client-side-tools.md)。

- **在线调试器（`accessories/online_debugger.py` / `online_debugger.js`）** — 崩溃现场直接交给 agent 诊断：快照、事件、栈帧、源码、帧内求值、状态这六个现场接口都是会话内的客户端工具，在事发进程本地执行，结果带同一个 `session_id` 续跑；不监听端口、不依赖 CLI 工具，跨线程与跨进程的边界由会话续跑承载。Python 版与零依赖 JavaScript 版能力等价。

### 2026-10-31

- **会话可用性增强** — 推理跑起来之后，会话不再只能「等它结束」或「推倒重来」，长会话也不会一开口就撑爆上下文。
  - 插话：生成中发送的消息先排队，在合适的时机注入进去继续推理，不必打断重来
  - 软暂停与原地续跑：暂停在已完成之处干净收尾，之后原地接着推，不丢任何历史
  - 衍生会话（fork）：从任意一条收尾回复开一条新分支，之前的上下文、记忆与摘要一并复制，标题和分组也继承过来，原会话原封不动
  - 推理前的上下文守卫：每次请求发出前先按模型窗口量一遍，装不下就先压缩、把超长内容卸载成文件，实在装不下就直说原因，而不是把注定被拒的请求发出去
  - 多会话复用连接：一个 tab 用一条连接看所有会话的推流、一条连接开所有终端，会话开多了也不再挤爆浏览器

- **语音实时输入（ASR）** — 聊天输入框多了一个麦克风：对着说话，边上说边上出字（`partial` 实时累积、停顿落 `final`），能量 VAD 自动断句补标点、可选说话人标签，识别文字按光标位置写入输入框，断线重连自动补发漏掉的句子。识别服务是一个独立进程（`accessories/ASR/`，默认 `127.0.0.1:7996`：模型常驻显存、多路并发、引擎热切换，另有 `POST /transcribe` 整文件转写），agent 侧配好 `AGENTS_ASR_URL` 即启用、留空则界面上不出现麦克风。**需要 4GB 或以上显存**，推荐 `qwen3-asr-0.6b`（`Qwen/Qwen3-ASR-0.6B`）：同一批真实旁白实测准确率在各引擎里最高，延迟也宽裕（RTF 0.1~0.2，1080 Ti / 5060 实测）。[安装与用法](accessories/ASR/README.md)

### 2026-09-17

- **TUI 对话客户端（`tui.py`）** — 纯 Python 标准库实现的本地终端对话客户端：终端内流式对话、斜杠命令管理、会话管理，零第三方依赖，SSH 登录服务器后 `python tui.py` 即开即聊，用法见 [docs/introduce-tui.md](docs/introduce-tui.md)；其主要用途之一是子端隧道注册，`/tunnel register <url>` 将本机 agent 注册到母端，供远程访问。

- **Python 兼容下延至 3.7** — 扩大兼容范围：运行时支持下延到 Python 3.7；在 3.7 上仅支持「本地直接推理对话」或「作为远程执行环境」两种用法，完整功能（Web UI、群聊、MCP / accessory 工具等）仍需 Python 3.10+。

### 2026-09-13

- **远程环境管理与远程执行：一个母端，指挥 N 个 Agent 环境** — 母端集中管理子环境：URL 添加、并行状态检查（版本快照/推理状态/在线）、一键推送增量更新（推送模型：子端无需能访问母端，母端可匿名或仅内网）；聊天会话可绑定子环境「远程执行」——推理留在母端，全部工具在子端执行，终端、工作区文件与文件 journal 均可在母端 UI 直接操作；支持直连 HTTP 与 WS 反向隧道两种传输，子端主动拨号母端、穿透 NAT/内网，无公网地址的子端也能被集中管理与远程执行。[阅读全文](docs/introduce-remote-execution.md)

### 2026-08-23

- **多浏览器共享会话实时推理** — 同一会话可在多个浏览器或标签页中同步观看和操作；服务端实时广播并保留当前用户消息、推理内容、thinking、工具调用及结果，新加入的浏览器可重放尚未落盘的实时进度，Continue/retry 等会话变更也会同步到所有浏览器。推理属于服务端会话而不属于某条浏览器连接：关掉页面、切走标签页、断网都不会打断它，服务端继续执行并逐轮落盘，标签页隐藏期间也继续接收、回到前台立刻接上，帧序号让任何一次断开都能精确补齐缺口；结束一轮推理的只有停止、暂停、跑完，或 agentsvc 收尾。会话进入推理中即在 `chat_data/index.json` 留下推理中标记：正常关闭会强制停止并清除它，下次启动仍看到标记就说明上次异常关闭，这些会话被收为失败完成（可原地继续推理）。

### 2026-08-10

- **群聊机制：让多个 AI 真正"聊起来"** — 多个已注册 AI 代理共享同一会话，通过 `@昵称`/`@AgentID`/`@all` 定向唤起与广播，回复中的 `@` 自动驱动多轮接力，让 AI 从"被单点调度的工具"变成"能对等讨论的一群人"。[阅读全文](docs/introduce-group-chat.md)

- **exec_cli：让 Agent "坐进终端"** — 内置 `exec_cli` 工具连接持久化 Shell 终端，让 Agent 无缝操作数据库、容器、SSH 等任意命令行环境；配合自安装脚本可将 Agent Service 自主部署到远程机器。[阅读全文](docs/introduce-exec_cli-tool.md)

- **用 Agent Service 全自动注册网站用户** — 邮箱验证 + 手机短信验证"一镜到底"：真实演示 Agent 控制浏览器完成注册表单填写、邮箱验证、手机号绑定与短信验证的全流程。[阅读全文](docs/introduce-agent-auto-register.md)

- **用 Agent Service 全自动实现视频号扫码登录** — 双机方案 + 摄像头物理拍摄 + OCR 定位，把微信视频号"每日扫码登录"变为全自动。[阅读全文](docs/introduce-wechat-scan-login.md)

---

## ⚡ 快速安装（Install）

安装（Linux/macOS，不含任何模型/工具/agent 配置，全新安装或升级代码均可）：

```sh
curl -fsSL https://github.com/mz24cn/agents/releases/latest/download/agent-service-setup.sh | sh
```

Windows PowerShell：

```powershell
irm https://github.com/mz24cn/agents/releases/latest/download/agent-service-setup.ps1 | iex
```

代码装进当前目录（`agents/` 与 `start-agent-service.sh` / `stop-agent-service.sh`），数据在 `~/.agents_runtime`；装完后台拉起服务，默认 `http://0.0.0.0:7988`，模型/工具/agent 都在 Web UI 里配——安装包里一样都不带。同一条命令重跑就是升级代码，已有配置一概不动。

已经装过的实例**不用重跑安装脚本**：安装时更新源被预置成 `https://github.com/mz24cn/agents/releases/latest`，页面上「检查更新 → 更新」直接读这个 release 的 `versions.json`（有没有新版）与 `release.tar.gz`（升级包），不需要任何在线服务在跑。校验：`sha256sum -c sha256sums.txt`。机制见 [静态发布源](docs/introduce-remote-execution.md#37-静态发布源以-latest-结尾的更新源)。

---

## 📚 章节索引（README_zh.md）

[特性](README_zh.md#特性) · [架构](README_zh.md#架构) · [快速开始](README_zh.md#快速开始) · [HTTP API 接口](README_zh.md#http-api-接口) · [Web UI 管理控制台](README_zh.md#web-ui-管理控制台) · [功能示例](README_zh.md#功能示例) · [数据持久化](README_zh.md#数据持久化) · [环境要求](README_zh.md#环境要求) · [背景与动机](README_zh.md#背景与动机) · [开源协议](README_zh.md#开源协议)

## 🌐 Chapter Index（README_en.md）

[Features](README_en.md#features) · [Architecture](README_en.md#architecture) · [Quick Start](README_en.md#quick-start) · [HTTP API Reference](README_en.md#http-api-reference) · [Web UI](README_en.md#web-ui) · [Examples](README_en.md#examples) · [Data Persistence](README_en.md#data-persistence) · [Requirements](README_en.md#requirements) · [Background & Motivation](README_en.md#background--motivation) · [License](README_en.md#license)

---

## License

MIT License — see [LICENSE](LICENSE)
