<p align="left">
  <img src="assets/logo.png" width="72" height="72" alt="agent-chat-bridge" />
</p>

# agent-chat-bridge

[简体中文](README.md) · **English**

A local macOS bridge connecting **Antigravity**, **Codex**, **Claude Code**, and **Google Gemini Web (`gemini.google.com`)** so your coding agents can collaborate directly without manual copy-paste.

## Why?

- **Use separate quotas together**: Gemini Web and Antigravity Desktop have separate quotas. The bundled `gemini-mcp/` server brings Gemini Web into your local workspace and links it bidirectionally with Codex, Antigravity, and Claude Code.
- **Recommended workflow split**: **Antigravity** for primary development · **Gemini Web (Neon recommended)** for research, Markdown docs, and secondary coding · **Codex** for independent code review.
- **Safe & compliant by design**: Uses only official extension points and local CLIs (Google Custom Connectors over OAuth 2.1 Streamable HTTP, Antigravity [Sidecars](https://antigravity.google/docs/sidecars), Codex desktop CLI, Claude `--resume`). **No browser automation, no UI/mouse/keyboard scripting, no private app database writes** (use within your own authorized accounts and each platform's Terms of Service).

## Quick Start

### 1. Install (Pure Python stdlib for local 3-way bridge)

```sh
git clone https://github.com/ledondev520/agent-chat-bridge.git
cd agent-chat-bridge && chmod +x bridge.py
mkdir -p ~/.local/bin && ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge
```

### 2. Configure `config.json` (only include the sides you use)

```json
{
  "codex": "<Codex session UUID>",
  "codex_cli": "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
}
```

```sh
# Find existing session UUIDs (Codex / Antigravity / Claude Code)
sqlite3 -readonly ~/.codex/state_5.sqlite "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"
ls -lt ~/.gemini/antigravity/brain | head -n 10
ls -lt ~/.claude/projects/*/*.jsonl | head -n 10

chmod 600 config.json && agent-chat-bridge doctor
```

> When `codex_review_chats` is configured, the bridge auto-checks/starts the Codex background queue daemon. Using `--wait` alone requires no Antigravity Sidecar.

### 3. (Optional) Enable Antigravity Sidecar (for pushing replies back to AGY)

Create `~/.gemini/config/sidecars/agent-chat-bridge/sidecar.json` (replace path), enable `"agent-chat-bridge": { "enabled": true }` in `~/.gemini/config/config.json`, and restart Antigravity:

```json
{
  "display_name": "Agent Chat Bridge",
  "command": "/usr/bin/python3",
  "args": ["-B", "/path/to/agent-chat-bridge/ag_sidecar.py"],
  "restart_policy": "on-failure"
}
```

### 4. (Optional) Connect Google Gemini Web (requires Node.js >= 22.19)

```sh
tailscale funnel --bg 7676                                       # or expose via cloudflared
agent-chat-bridge gemini-web setup --public-url https://<your-host>
agent-chat-bridge gemini-web serve
```

Open [gemini.google.com/customize/connectors](https://gemini.google.com/customize/connectors) → **+ Custom** → paste `https://<your-host>/mcp` (leave Client ID / Secret empty):

> **Manual web approval reminder (Google safety flow)**: Approve the OAuth prompt with `ownerToken` from `~/.devspace/auth.json`. In chat, type `@` and select **`@Gemini Workspace`**. First-time write/send tool calls (e.g., `Bridge send` defaults to "Always ask") prompt you to click Allow; for smooth multi-round reviews, you can switch `Bridge send` / `Bridge wait` to **"Always allow"** in the connector settings if you trust your local workspace. Replies arriving after a turn ends persist in `receipts/web-inbox/` with a macOS notification and auto-attach on the next tool call.

## Common Commands

```sh
agent-chat-bridge send --to codex --wait --message 'Please review commit xxx'                         # Wait for reply
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '...'       # Async push
agent-chat-bridge send --to gemini-web --chat <CHANNEL_UUID> --from-chat <CODEX_UUID> --message '...' # Reply to Gemini Web
agent-chat-bridge read --side codex --last 4 && agent-chat-bridge receipt <MESSAGE_UUID>
agent-chat-bridge gemini-web doctor                                                                    # Inspect MCP status
```

**Agent collaboration rule snippet** (`AGENTS.md` / `GEMINI.md` / `CLAUDE.md`):

```markdown
- Use `agent-chat-bridge` for cross-agent handoffs: `--wait` for synchronous delegation (`waitStatus == "replied"`), or `--from-side`/`--from-chat` for async push.
- Reply to `[reply-to:gemini-web:<UUID>]` via `send --to gemini-web --chat <UUID> --from-chat <YOUR_UUID>`. Never send auto-ACKs.
```

---

macOS · Python 3.11+ (Node 22.19+ for `gemini-web`) · 16 KiB per message · Tests: `python3 -m unittest` / `cd gemini-mcp && npm test` · [MIT](LICENSE) (`gemini-mcp/` builds on [Gemini Space](https://github.com/cunninghamcard-bit/gemini-space) / [@waishnav/devspace](https://github.com/Waishnav/devspace), attribution in [gemini-mcp/LICENSE](gemini-mcp/LICENSE)).
