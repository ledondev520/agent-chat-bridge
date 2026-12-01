<p align="left">
  <img src="assets/logo.png" width="64" height="64" alt="agent-chat-bridge" />
</p>

# agent-chat-bridge

**简体中文** · [English](README.en.md)

让同一台 Mac 上的 **Antigravity**、**Codex**、**Claude Code** 与 **网页版 Google Gemini（`gemini.google.com`）** 后台互通协作的本机桥。

- **独立额度拉满**：网页版 Gemini 与 Antigravity 额度独立，内置 `gemini-mcp/` 直接把网页额度拉进本地仓库并打通四端。
- **推荐分工**：**Antigravity** 主开发 · **Gemini Web（推荐 Neon）** 调研 / Markdown / 次开发 · **Codex** 独立 Code Review。
- **安全合规**：仅走各端官方扩展与 CLI（Google Custom Connectors OAuth 2.1、Antigravity [Sidecars](https://antigravity.google/docs/sidecars)、Codex/Claude CLI）；**无网页自动化、无模拟键鼠、不写私有库**（请在合法账号与授权范围内遵守各平台条款）。

## 快速上手

```sh
# 1. 安装（本机三端纯 Python 零依赖）
git clone https://github.com/ledondev520/agent-chat-bridge.git
cd agent-chat-bridge && chmod +x bridge.py
mkdir -p ~/.local/bin && ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge

# 2. 按需写 config.json（填 codex / antigravity / claude 会话 UUID）并自检
cp config.example.json config.json && chmod 600 config.json && agent-chat-bridge doctor
```

<details>
<summary>查会话 UUID & 可选 Antigravity Sidecar 配置（仅需反向推回 AGY 时）</summary>

```sh
sqlite3 -readonly ~/.codex/state_5.sqlite "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"
ls -lt ~/.gemini/antigravity/brain | head -n 10          # Antigravity
ls -lt ~/.claude/projects/*/*.jsonl | head -n 10         # Claude Code
```

新建 `~/.gemini/config/sidecars/agent-chat-bridge/sidecar.json`，并在 `~/.gemini/config/config.json` 开启 `"agent-chat-bridge": { "enabled": true }` 后重启 Antigravity：

```json
{"display_name":"Agent Chat Bridge","command":"/usr/bin/python3","args":["-B","/path/to/agent-chat-bridge/ag_sidecar.py"],"restart_policy":"on-failure"}
```

</details>

### 接入网页版 Google Gemini（可选，需 Node.js >= 22.19）

```sh
tailscale funnel --bg 7676                                       # 或用 cloudflared 暴露 HTTPS
agent-chat-bridge gemini-web setup --public-url https://<你的域名>
agent-chat-bridge gemini-web serve
```

在 [gemini.google.com/customize/connectors](https://gemini.google.com/customize/connectors) 点 **+ Custom** 填入 `https://<你的域名>/mcp`（Client ID/Secret 留空）。
> **网页端首次授权提醒**：需手动输入 `~/.devspace/auth.json` 的 `ownerToken` 批准；对话先 `@Gemini Workspace`，首次调用 `Bridge send` 等工具需手动点同意（可在连接器详情里按需设为「始终允许」免反复弹窗）。回合外回信落盘 `receipts/web-inbox/` 并弹 macOS 通知，下次调工具自动带入。

## 常用命令

```sh
agent-chat-bridge send --to codex --wait --message '请审查提交 xxx'                                  # 同步等待回复
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '...'     # 异步互推
agent-chat-bridge send --to gemini-web --chat <CHANNEL_UUID> --from-chat <CODEX_UUID> --message '...' # 回传网页端
agent-chat-bridge read --side codex --last 4 && agent-chat-bridge receipt <消息UUID>                 # 回读与回执
```

> **Agent 协作规则**（放入 `AGENTS.md` / `GEMINI.md` / `CLAUDE.md`）：跨端互发用 `agent-chat-bridge`（单向 `--wait` 核对 `waitStatus == "replied"`，双向附 `--from-side`/`--from-chat`）；收到 `[reply-to:gemini-web:<UUID>]` 用 `send --to gemini-web --chat <UUID>` 回传；不自动回 ACK。

## 同系列工具

- **[MiTok](https://github.com/ledondev520/hajimi_tok)**：纯本地只读的 AntiGravity Token 消耗与配额监控看板（零代理、零上传、多账号自动归并），搭配本桥掌控额度更省心。

---

macOS · Python 3.11+（`gemini-web` 需 Node 22.19+） · 单条 16 KiB 上限 · 测试 `python3 -m unittest` / `cd gemini-mcp && npm test` · [MIT](LICENSE)（内置 `gemini-mcp/` 基于 [Gemini Space](https://github.com/cunninghamcard-bit/gemini-space) / [@waishnav/devspace](https://github.com/Waishnav/devspace)，见 [gemini-mcp/LICENSE](gemini-mcp/LICENSE)）。
