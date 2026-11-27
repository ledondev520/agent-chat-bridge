# agent-chat-bridge

让同一台 Mac 上的 **Codex**、**Antigravity**、**Claude Code** 已有会话在后台互通消息的本机 CLI（纯 Python 标准库，无 UI 自动化，不写应用数据库）。

## 两种模式（按需选择）

| 模式 | 命令 | 适用场景 |
| --- | --- | --- |
| **Shell 唤醒（`--wait`）** | `send --to codex --wait` | **免配 Antigravity Sidecar**；后台执行，对方回合结束打印结果并退出，由宿主完成通知唤醒原会话 |
| **异步推送（默认）** | `send --to <端> --from-chat <UUID>` | 多窗口双向随时互推、多审池接力；仅推回 Antigravity 时需启用 Sidecar |

## 3 步上手

**1. 安装**

```sh
git clone https://github.com/ledondev520/agent-chat-bridge.git
cd agent-chat-bridge && chmod +x bridge.py
mkdir -p ~/.local/bin && ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge
```

**2. 配 `config.json` 并自检（只填用到的端）**

仅用 AGY → Codex `--wait` 模式只需两行（未启用 Sidecar 不要填 `antigravity`）：

```json
{
  "codex": "<Codex 会话 UUID>",
  "codex_cli": "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
}
```

```sh
# 查各端已有会话 UUID
sqlite3 -readonly ~/.codex/state_5.sqlite "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"
ls -lt ~/.gemini/antigravity/brain | head -n 10          # Antigravity
ls -lt ~/.claude/projects/*/*.jsonl | head -n 10         # Claude Code

chmod 600 config.json && agent-chat-bridge doctor
```

**3.（可选）启用 Antigravity Sidecar（仅需反向推回 AGY 时）**

创建 `~/.gemini/config/sidecars/agent-chat-bridge/sidecar.json`（替换实际路径），并在 `~/.gemini/config/config.json` 的 `sidecars` 下设 `"agent-chat-bridge": { "enabled": true }` 后重启 Antigravity（[官方文档](https://antigravity.google/docs/sidecars)）：

```json
{
  "display_name": "Agent Chat Bridge",
  "command": "/usr/bin/python3",
  "args": ["-B", "/path/to/agent-chat-bridge/ag_sidecar.py"],
  "restart_policy": "on-failure"
}
```

## 常用命令

```sh
# Shell 唤醒（等待前 stderr 打印消息 ID，超时/中断可凭原 ID 续等）
agent-chat-bridge send --to codex --wait --message '请审查提交 xxx'
agent-chat-bridge wait <消息UUID>

# 异步互发（三端同时配置时加 --from-side）
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '请审查提交 xxx'
agent-chat-bridge send --to antigravity --from-side claude --from-chat <CLAUDE_UUID> --chat <AG_UUID> --message '已完成，报告见 xxx'

# 回读 / 查回执
agent-chat-bridge read --side codex --last 4
agent-chat-bridge receipt <消息UUID>
```

## Agent 自动协作规则

放进 `~/.codex/AGENTS.md`、`~/.gemini/GEMINI.md`、`~/.claude/CLAUDE.md`：

```markdown
- 跨端互发或审查用 `agent-chat-bridge`，不手动复制、不操作鼠标。
- 单向派单后台跑 `send --to <端> --wait` 并核对 `waitStatus == "replied"`；双向互推不带 `--wait` 并附 `--from-side`/`--from-chat`。
- `queued`/`confirmed`/`dispatched` 仅表示已发，不等于完成；不自动回 ACK。
```

## 说明

- macOS · Python 3.11+（Sidecar 兼容系统 Python 3.9）；单条上限 16 KiB，长内容与敏感正文请传文件路径（`agentapi send-message` 走命令行参数）。
- 勿对终端正开着的同一 Claude 会话并发发消息；`send` 返回 `unknown` 时用原 ID 查 `receipt`，勿换 ID 重发；`--wait` 始终输出结构化 JSON，按 `waitStatus` 判断终态。
- 可选配置（`codex_review_chats`、`review_assignment`、`claude_permission_mode`、`blocked_antigravity_chats` 等）见 `bridge.py`；测试：`python3 -m unittest` · 协议：[MIT](LICENSE)
