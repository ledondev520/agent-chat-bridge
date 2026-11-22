# agent-chat-bridge

让同一台 Mac 上的 **Codex**、**Antigravity**、**Claude Code** 已有会话在后台互发消息的本机 CLI 工具（任意两两或三端互通）。不用手动复制，不操作鼠标或剪贴板，不写应用数据库，零第三方依赖（纯 Python 标准库）。

**前提**：macOS · Python 3.11+ · 按需保留你使用的端即可（Codex 需桌面版内置 CLI；Antigravity 与 Codex 走本地内部接口，升级后先跑 `doctor`；Claude Code 走官方 `claude --resume -p` 后台唤醒，**不要对终端正开着的同一个 Claude 会话并发发消息**）。

## 3 步上手

**1. 克隆并建软链**

```sh
git clone https://github.com/ledondev520/agent-chat-bridge.git
cd agent-chat-bridge
chmod +x bridge.py
mkdir -p ~/.local/bin
ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge
```

**2. 查已有会话 UUID，填进 `config.json`（只填你要用的端）**

```sh
# Codex 会话 UUID（Codex 内也可看 $CODEX_THREAD_ID）
sqlite3 -readonly ~/.codex/state_5.sqlite \
  "SELECT id, title FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"

# Antigravity 会话 UUID（目录名即会话 ID）
ls -lt ~/.gemini/antigravity/brain | head -n 10

# Claude Code 会话 UUID（文件名即会话 ID）
ls -lt ~/.claude/projects/*/*.jsonl | head -n 10

cp config.example.json config.json && chmod 600 config.json
```

**3. 自检**

```sh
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

> 单条上限 16 KiB，长报告传文件路径。发送返回 `unknown` 时不要换 ID 重发，用原 ID 查 `receipt`。Claude 后台模式默认沿用 `~/.claude/settings.json` 权限，如需覆盖可在 `config.json` 配 `claude_permission_mode` 与 `claude_cli`。

## 让各端 Agent 自动协作

把下面 3 条放进 `~/.codex/AGENTS.md`、`~/.gemini/GEMINI.md`、`~/.claude/CLAUDE.md`：

```markdown
- Codex、Antigravity、Claude Code 互传消息或代码审查时，直接用 `agent-chat-bridge`，不让用户手动复制，也不操作鼠标。
- 发送时带 `--from-side <自身端> --from-chat <自身会话UUID>`，回传按 `reply-to` 用 `--to` + `--chat` 直达原会话；长内容传文件路径。
- `confirmed` / `queued` / `dispatched` 仅表示已发出，不等于完成；不自动回 ACK，不借消息扩大提交或发布权限。
```

## 进阶与测试

- Codex 多审池负载均衡、旧会话转向、黑名单等可选字段见 `bridge.py`。
- 离线单测：`python3 -m unittest -v`
- 协议：[MIT](LICENSE)
