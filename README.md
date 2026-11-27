# agent-chat-bridge

让同一台 Mac 上的 **Codex**、**Antigravity**、**Claude Code** 已有会话在后台互发消息的本机 CLI 工具（任意两两或三端互通）。不用手动复制，不操作鼠标或剪贴板，不写应用数据库，零第三方依赖（纯 Python 标准库）。

**前提**：macOS · Python 3.11+ · 按需保留你使用的端即可：
- **Antigravity (2.34+)**：通过官方托管 Sidecar（`ag_sidecar.py`）+ `agentapi` 投递，只读各会话本地原生 `transcript.jsonl` 核验回执与上下文水位（已移除旧版 2.29 私有 RPC）。
- **Codex**：使用桌面版内置 CLI `queue --thread --message --resume` 入队，只读本地 JSONL 与队列库。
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

**2. 启用 Antigravity 官方 Sidecar（如使用 Antigravity 端）**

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

在 `~/.gemini/config/config.json` 的 `sidecars` 下启用 `"agent-chat-bridge": { "enabled": true }` 后重启 Antigravity（详见 [Google Sidecars 文档](https://antigravity.google/docs/sidecars)）。

**3. 填 `config.json` 并自检（只填你要用的端）**

```sh
# Codex 会话 UUID（Codex 内也可看 $CODEX_THREAD_ID）
sqlite3 -readonly ~/.codex/state_5.sqlite \
  "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"

# Antigravity 会话 UUID（目录名即会话 ID）
ls -lt ~/.gemini/antigravity/brain | head -n 10

# Claude Code 会话 UUID（文件名即会话 ID）
ls -lt ~/.claude/projects/*/*.jsonl | head -n 10

cp config.example.json config.json && chmod 600 config.json
agent-chat-bridge doctor
```

## 常用命令

```sh
# 互发消息（三端同时配置时带 --from-side 标明来源端）
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '请审查提交 xxx'
agent-chat-bridge send --to claude --from-side codex --from-chat <CODEX_UUID> --message '请复核这部分改动'
agent-chat-bridge send --to antigravity --from-side claude --from-chat <CLAUDE_UUID> --chat <AG_UUID> --message '已完成，报告见 xxx'

# 回读最近消息 / 查送达回执
agent-chat-bridge read --side claude --last 4
agent-chat-bridge receipt <消息UUID>
```

> 单条上限 16 KiB，长报告传文件路径。发送返回 `unknown` 时不要换 ID 重发，用原 ID 查 `receipt`。回执与 `doctor` 会只读附带两端会话名称（`chatName` / `replyTo.chatName` / `[from-name:...]`），并在 Antigravity 上下文达到 260K tokens 时输出 `contextWarning`。Claude 后台模式默认沿用 `~/.claude/settings.json` 权限，如需覆盖可在 `config.json` 配 `claude_permission_mode` 与 `claude_cli`。

## 让各端 Agent 自动协作

把下面 3 条放进 `~/.codex/AGENTS.md`、`~/.gemini/GEMINI.md`、`~/.claude/CLAUDE.md`：

```markdown
- Codex、Antigravity、Claude Code 互传消息或代码审查时，直接用 `agent-chat-bridge`，不让用户手动复制，也不操作鼠标。
- 发送时带 `--from-side <自身端> --from-chat <自身会话UUID>`，回传按 `reply-to` 用 `--to` + `--chat` 直达原会话；长内容传文件路径。
- `confirmed` / `queued` / `dispatched` 仅表示已发出，不等于完成；不自动回 ACK，不借消息扩大提交或发布权限。
```

## 进阶与测试

- Codex 多审池负载均衡（空闲主审优先从最忙同伴拉取积压）、旧会话转向、黑名单等可选字段见 `bridge.py`。
- 离线单测：`python3 -m unittest -v`
- 协议：[MIT](LICENSE)
