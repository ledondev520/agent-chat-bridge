<p align="left">
  <img src="assets/logo.png" width="64" height="64" alt="agent-chat-bridge" />
</p>

# agent-chat-bridge

[简体中文](README.md) · **English**

A local macOS bridge connecting **Antigravity**, **Codex**, **Claude Code**, and **Google Gemini Web (`gemini.google.com`)** in the background.

- **Use separate quotas together**: Gemini Web and Antigravity have independent quotas; the bundled `gemini-mcp/` brings Gemini Web into your local repo and links all four sides bidirectionally.
- **Recommended split**: **Antigravity** for primary coding · **Gemini Web (Neon recommended)** for research, Markdown, and secondary coding · **Codex** for independent code review.
- **Auto-update & safe compliance**: Git-cloned installs silently check upstream every 6 hours and fast-forward safely (`git pull --ff-only`, skipping dirty/diverged checkouts without touching configs), auto-rebuild `gemini-mcp/`, and gracefully hot-reload `gemini-web serve` once idle (manual `agent-chat-bridge update [--check]`, opt-out via `"auto_update": false`). Uses only official extension points & CLIs (Google Custom Connectors OAuth 2.1, Antigravity [Sidecars](https://antigravity.google/docs/sidecars), Codex/Claude CLIs). **No browser automation, no UI/mouse scripting, no private DB writes** (follow each platform's ToS).

## Quick Start (Let Your Agent Set It Up)

Paste this prompt directly into **Codex / Antigravity / Claude Code**:

```text
Clone https://github.com/ledondev520/agent-chat-bridge and follow the "Agent Setup Playbook" in README.en.md to install and configure agent-chat-bridge on this Mac (wire only the tools I have installed and verify with doctor; if I want Gemini Web too, set up the HTTPS tunnel + gemini-web and list the manual web approval steps for me).
```

> **Manual step required only for Gemini Web**: Approve the OAuth page with your `ownerToken`, mention `@Gemini Workspace` in chat, and click Allow on first-time tool prompts (you can set `Bridge send` / `Bridge wait` to "Always allow" in connector settings).

<details>
<summary>Expand: Agent Setup Playbook · Manual Steps · Common Commands</summary>

### Agent Setup Playbook (execute in order, preserve existing user configs)

1. **Install CLI (pure Python stdlib for local 3-way bridge)**
   ```sh
   git clone https://github.com/ledondev520/agent-chat-bridge.git ~/.local/share/agent-chat-bridge
   cd ~/.local/share/agent-chat-bridge && chmod +x bridge.py
   mkdir -p ~/.local/bin && ln -sf "$PWD/bridge.py" ~/.local/bin/agent-chat-bridge
   ```
2. **Discover existing session UUIDs (read-only), write `config.json` (`chmod 600`), and verify**
   ```sh
   sqlite3 -readonly ~/.codex/state_5.sqlite "SELECT id, COALESCE(NULLIF(name, ''), title) FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 10;"
   ls -lt ~/.gemini/antigravity/brain | head -n 10          # Antigravity
   ls -lt ~/.claude/projects/*/*.jsonl | head -n 10         # Claude Code
   ```
   Include only configured sides (ask the user if multiple active chats exist); omit `antigravity` if using `--wait` only; optional `codex_review_chats` auto-starts the Codex queue daemon. Verify with `agent-chat-bridge doctor`.
3. **(Optional) Enable Antigravity Sidecar (for pushing replies back to AGY)**
   Create `~/.gemini/config/sidecars/agent-chat-bridge/sidecar.json` and merge `"sidecars": { "agent-chat-bridge": { "enabled": true } }` into `~/.gemini/config/config.json` (preserving all existing keys), then ask the user to restart Antigravity:
   ```json
   {"display_name":"Agent Chat Bridge","command":"/usr/bin/python3","args":["-B","/Users/<YOU>/.local/share/agent-chat-bridge/ag_sidecar.py"],"restart_policy":"on-failure"}
   ```
4. **(Optional) Connect Google Gemini Web (requires Node.js >= 22.19)**
   Confirm an HTTPS tunnel (`tailscale funnel --bg 7676` or `cloudflared`), then run:
   ```sh
   agent-chat-bridge gemini-web setup --public-url https://<your-host>
   agent-chat-bridge gemini-web doctor
   agent-chat-bridge gemini-web serve
   ```
   Hand off manual browser clicks to the user: open [gemini.google.com/customize/connectors](https://gemini.google.com/customize/connectors) → **+ Custom** → `https://<your-host>/mcp` (leave Client ID/Secret empty) → approve with `ownerToken` from `~/.devspace/auth.json` → mention `@Gemini Workspace` in chat and click Allow on first tool calls (or switch `Bridge send` / `Bridge wait` to "Always allow"). Use task-scoped `channel` names (e.g., `repo-taskA`) across parallel tabs so unbound windows only receive a non-destructive unread hint and never steal another tab's replies; offline replies persist in `receipts/web-inbox/` with a macOS notification.
5. **(With user approval) Append 2-line rule to `AGENTS.md` / `GEMINI.md` / `CLAUDE.md`**
   ```markdown
   - Use `agent-chat-bridge` for handoffs (`--wait` for sync `waitStatus == "replied"`, or `--from-side`/`--from-chat` for async push; in Gemini Web prefer MCP `bridge_send` / `bridge_wait` with a task-scoped `channel`).
   - Reply to `[reply-to:gemini-web:<UUID>]` via `send --to gemini-web --chat <UUID> --from-chat <YOUR_UUID>`; no auto-ACKs.
   ```

### Common Commands

```sh
agent-chat-bridge send --to codex --wait --message 'Please review commit xxx'
agent-chat-bridge send --to codex --from-side antigravity --from-chat <AG_UUID> --message '...'
agent-chat-bridge send --to gemini-web --chat <CHANNEL_UUID> --from-chat <CODEX_UUID> --message '...'
agent-chat-bridge read --side codex --last 4 && agent-chat-bridge receipt <MESSAGE_UUID>
agent-chat-bridge update --check   # Check upstream; omit --check to update now (auto-checks every 6h by default)
```

</details>

## Companion Tool

- **[MiTok](https://github.com/ledondev520/hajimi_tok)**: Local, read-only AntiGravity token & quota dashboard (zero upload, multi-account aggregation) — pairs naturally with this bridge.

---

macOS · Python 3.11+ (Node 22.19+ for `gemini-web`) · 16 KiB limit · Tests `python3 -m unittest` / `cd gemini-mcp && npm test` · [MIT](LICENSE) (`gemini-mcp/` builds on [Gemini Space](https://github.com/cunninghamcard-bit/gemini-space) / [@waishnav/devspace](https://github.com/Waishnav/devspace), see [gemini-mcp/LICENSE](gemini-mcp/LICENSE)).
