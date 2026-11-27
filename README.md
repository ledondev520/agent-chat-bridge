# agent-chat-bridge

让同一台 Mac 上的 **Codex**、**Antigravity**、**Claude Code** 已有会话在后台互发消息的本机 CLI 工具（任意两两或三端互通）。不用手动复制，不操作鼠标或剪贴板，不写应用数据库，零第三方依赖（纯 Python 标准库）。

## 两种回流模式（按需选择）

同一套命令和 `config.json` 支持两种工作流，按单次调用是否带 `--wait` 自由切换：

| 模式 | 用法 | 需要 Antigravity Sidecar？ | 适用场景 |
| --- | --- | --- | --- |
| **轻量 Shell 唤醒（`--wait`）** | 在 AGY / Claude Code / `magent` 中后台跑 `send --to codex --wait` | **不需要**（只配目标端 `config.json` 即可复用 Codex 桌面常驻会话） | 发起端主动派单并等结果回流；对方回合结束时 CLI 打印结果并退出，由宿主自带的后台 Shell 完成通知自动唤醒原会话 |
| **Sidecar 异步推送（默认）** | 不带 `--wait`，带 `--from-chat` 留回信地址 | 需要（仅反向推回 Antigravity 时） | 多窗口双向随时互推、Codex 主动回调 AGY、长耗时/跨重启容错、多审池空闲接力 |

**前提**：macOS · Python 3.11+ · 按需保留你使用的端即可：
- **Codex**：使用桌面版内置 CLI `queue --thread --message --resume` 入队，只读本地 JSONL 与队列库。
- **Antigravity (2.34+)**：如仅从 AGY 发起并 `--wait` 等结果，**无需配 Antigravity Sidecar，也不要在 `config.json` 中填写 `antigravity` 键**；如需反向推送进已有 AGY 会话，再启用官方托管 Sidecar（`ag_sidecar.py`）+ `agentapi` 投递。
- **Claude Code**：走官方 `claude --resume -p` 后台唤醒，**不要对终端正开着的同一个 Claude 会话并发发消息**。

## 3 步上手

**1. 克隆并建软链**

```sh
git clone https://github.com/ledondev520/agent-chat-bridge.git
cd agent-chat-bridge
chmod +x bridge.py
mkdir -p ~/.local/bin
ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge
```

**2. 填 `config.json` 并自检（只填你要用的端）**

如仅用 **AGY → Codex 轻量 `--wait` 模式**，`config.json` 只需两行（不要留空的 `antigravity` 键，否则 `doctor` 会校验尚未启用的 Sidecar）：

```json
{
  "codex": "<你的 Codex 会话 UUID>",
  "codex_cli": "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
}
```

查询各端已有会话 UUID 并自检：

```sh
# Codex 会话 UUID（Codex 内也可看 $CODEX_THREAD_ID）
sqlite3 -readonly ~/.codex/state_5.sqlite \
  "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"

# Antigravity 会话 UUID（目录名即会话 ID，仅反向推送到 AGY 时需要）
ls -lt ~/.gemini/antigravity/brain | head -n 10

# Claude Code 会话 UUID（文件名即会话 ID）
ls -lt ~/.claude/projects/*/*.jsonl | head -n 10

chmod 600 config.json
agent-chat-bridge doctor
```

**3.（可选）启用 Antigravity 官方 Sidecar（仅当需要其他端主动推回 Antigravity 时）**

创建 `~/.gemini/config/sidecars/agent-chat-bridge/sidecar.json`（路径替换为你的实际克隆目录）：

```json
{
  "display_name": "Agent Chat Bridge",
  "description": "将本机已登记的桥消息送入指定的现有 Antigravity 会话。",
  "command": "/usr/bin/python3",
  "args": ["-B", "/path/to/agent-chat-bridge/ag_sidecar.py"],
  "restart_policy": "on-failure"
}
```

在 `~/.gemini/config/config.json` 的 `sidecars` 下启用 `"agent-chat-bridge": { "enabled": true }` 后重启 Antigravity（详见 [Google Sidecars 文档](https://antigravity.google/docs/sidecars)），然后在 `config.json` 补上 `"antigravity": "<UUID>"`。

## 常用命令

```sh
# 模式 A：轻量 Shell 唤醒（在支持后台命令完成通知的宿主中后台执行）
agent-chat-bridge send --to codex --wait --message '请审查提交 xxx'
agent-chat-bridge send --to claude --wait --wait-timeout 900 --message '请复核这部分改动'

# 进入等待前会把已登记消息 ID 打印到 stderr；若中断或超时，可凭原 ID 续等（不重发）
agent-chat-bridge wait <消息UUID>

# 模式 B：异步互发（三端同时配置时带 --from-side 标明来源端，由对方按 reply-to 主动回推）
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '请审查提交 xxx'
agent-chat-bridge send --to claude --from-side codex --from-chat <CODEX_UUID> --message '请复核这部分改动'
agent-chat-bridge send --to antigravity --from-side claude --from-chat <CLAUDE_UUID> --chat <AG_UUID> --message '已完成，报告见 xxx'

# 回读最近消息 / 查送达回执
agent-chat-bridge read --side claude --last 4
agent-chat-bridge receipt <消息UUID>
```

> **边界与隐私说明**：
> - 单条上限 16 KiB，长报告传文件路径；发送返回 `unknown` 时不要换 ID 重发，用原 ID 查 `receipt`。
> - `--wait` 的自动唤醒依赖宿主提供“后台 Shell 完成通知”；调用方应检查返回 JSON 中的 `waitStatus`（`replied` / `completed` / `aborted` / `failed` / `superseded` / `exited_without_reply` / `timeout` / `skipped`），非 `replied` 终态同样以结构化 JSON 正常退出 `0` 以便拿到消息 ID 与状态。`reply` 正文仅输出到 stdout，绝不落盘到 `receipts/`。
> - 回执与 `doctor` 会只读附带两端会话名称（`chatName` / `replyTo.chatName` / `[from-name:...]`），并在 Antigravity 上下文达到 260K tokens 时输出 `contextWarning`。
> - Antigravity 官方 `agentapi send-message` 当前仅支持通过位置参数传正文（不支持 stdin），同机有进程参数读取权限的本地进程在投递瞬间可能短暂可见；敏感长内容请通过本地 `0600` 文件路径交接。
> - Claude 后台模式默认沿用 `~/.claude/settings.json` 权限，如需覆盖可在 `config.json` 配 `claude_permission_mode` 与 `claude_cli`。

## 让各端 Agent 自动协作

把下面几条放进 `~/.codex/AGENTS.md`、`~/.gemini/GEMINI.md`、`~/.claude/CLAUDE.md`：

```markdown
- Codex、Antigravity、Claude Code 互传消息或代码审查时，直接用 `agent-chat-bridge`，不让用户手动复制，也不操作鼠标。
- 单向派单并等待结果时，直接后台运行 `agent-chat-bridge send --to <目标端> --wait --message '...'`，等命令退出自动唤醒并核对 `waitStatus == "replied"`；需要双向随时互推时，不带 `--wait` 并附 `--from-side <自身端> --from-chat <自身会话UUID>`，回传按 `reply-to` 直达原会话。
- `confirmed` / `queued` / `dispatched` 仅表示已发出，不等于完成；不自动回 ACK，不借消息扩大提交或发布权限。
```

## 进阶与测试

- Codex 多审池负载均衡（空闲主审优先从最忙同伴拉取积压；`--wait` 锁内复核归属并自动跟随 `reviewOwner` 转移）、可选主审分工横幅（`review_assignment`）、旧会话转向、黑名单等可选字段见 `bridge.py`。
- 离线单测：`python3 -m unittest -v`
- 协议：[MIT](LICENSE)
