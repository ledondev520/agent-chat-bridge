import { execFile, spawn, type ChildProcess } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import {
  chmodSync,
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readdirSync,
  readFileSync,
  readSync,
  realpathSync,
  renameSync,
  statSync,
  watch,
  writeFileSync,
  type FSWatcher,
} from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import type { BridgeToolCallResult, ExposedMcpTool } from "./agy-bridge.js";
import { openDatabase, transaction, type DatabaseHandle } from "./db/client.js";
import { cleanGeminiToolSchema } from "./schema-clean.js";

const UUID_RE = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const CHANNEL_NAMESPACE = Buffer.from("3d7b8c109e4a4b2f8c1d5a6e7f8091a2", "hex");
const VALID_TARGET_SIDES = new Set(["codex", "antigravity", "claude"]);
const MAX_READ_CHUNK_BYTES = 512 * 1024;
const MAX_PIGGYBACK_MESSAGES = 5;
const MAX_PIGGYBACK_CHARS = 8_000;
const MAX_TRACKED_SESSIONS = 128;
const IDLE_NOTIFY_DELAY_MS = 1_500;
const WAIT_POLL_INTERVAL_MS = 500;
const SEND_TIMEOUT_MS = 30_000;

export const BRIDGE_TOOL_NAMES = ["bridge_send", "bridge_wait"] as const;

export interface BridgeInboxMessage {
  id: string;
  ts: number;
  channel: string;
  channelUuid: string;
  fromSide?: string;
  fromChat?: string;
  fromName?: string;
  text: string;
}

export interface BridgeInboxOptions {
  stateDir: string;
  holdMs: number;
  bridgeBin?: string;
  inboxDir?: string;
  notifyEnabled?: boolean;
}

interface ResolvedChannel {
  name: string;
  uuid: string;
  label?: string;
}

interface CursorRow {
  fileIno: number;
  byteOffset: number;
}

interface ReadChunkResult {
  ino: number;
  fileSize: number;
  startOffset: number;
  nextOffset: number;
  messages: BridgeInboxMessage[];
  hasMore: boolean;
}

/** Deterministic RFC 4122 UUIDv5 mapping so a logical channel name maps to one stable bridge UUID across turns and restarts. */
export function channelNameToUuid(rawChannel: string | undefined): ResolvedChannel {
  const trimmed = (rawChannel ?? "").trim() || "default";
  const lower = trimmed.toLowerCase();
  if (UUID_RE.test(lower)) {
    return { name: lower, uuid: lower };
  }
  const clean = trimmed.replace(/[\r\n\t[\]]/g, " ").replace(/\s+/g, " ").trim().slice(0, 64) || "default";
  const hash = createHash("sha1")
    .update(CHANNEL_NAMESPACE)
    .update(`gemini-web:${clean.toLowerCase()}`, "utf8")
    .digest();
  hash[6] = (hash[6]! & 0x0f) | 0x50;
  hash[8] = (hash[8]! & 0x3f) | 0x80;
  const hex = hash.subarray(0, 16).toString("hex");
  const uuid = `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20, 32)}`;
  return { name: clean, uuid, label: `Gemini Web (${clean})` };
}

function makeBridgePaths(candidate: string): { bridgeBin: string; inboxDir: string; rootDir: string } {
  let realPath = candidate;
  try {
    realPath = realpathSync(candidate);
  } catch {
    // Keep original candidate path if realpath fails.
  }
  const rootDir = dirname(realPath);
  return {
    bridgeBin: candidate,
    inboxDir: join(rootDir, "receipts", "web-inbox"),
    rootDir,
  };
}

export function resolveDefaultBridgePaths(): { bridgeBin: string; inboxDir: string } | undefined {
  const envBin = process.env.AGENT_CHAT_BRIDGE_BIN?.trim();
  if (envBin && existsSync(envBin)) {
    const { bridgeBin, inboxDir } = makeBridgePaths(envBin);
    return { bridgeBin, inboxDir };
  }

  const repoBridge = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "bridge.py");
  const candidates = [
    repoBridge,
    join(homedir(), ".local/bin/agent-chat-bridge"),
    join(homedir(), ".codex/bridges/agent-chat-bridge/bridge.py"),
  ].filter((p) => existsSync(p));
  if (candidates.length === 0) return undefined;

  // Prefer a bridge directory that already has config.json so symlinked installs share one inbox.
  for (const candidate of candidates) {
    const resolved = makeBridgePaths(candidate);
    if (existsSync(join(resolved.rootDir, "config.json"))) {
      return { bridgeBin: resolved.bridgeBin, inboxDir: resolved.inboxDir };
    }
  }
  const fallback = makeBridgePaths(candidates[0]!);
  return { bridgeBin: fallback.bridgeBin, inboxDir: fallback.inboxDir };
}

export function bridgeToolDefinitions(holdMs: number): ExposedMcpTool[] {
  const holdSec = Math.round(holdMs / 1000);
  return [
    {
      name: "bridge_send",
      description: [
        "Send a message to a local agent session (codex, antigravity, or claude) via agent-chat-bridge with an automatic `gemini-web` return address so the peer can reply back to you.",
        `By default (wait: true), holds up to ${holdSec}s waiting for a reply (either via inbound gemini-web inbox or direct turn completion) and returns immediately when a reply arrives.`,
        "If it returns status `waiting`, call `bridge_wait` with the returned `channel` and `message_id` to continue waiting.",
      ].join(" "),
      inputSchema: cleanGeminiToolSchema({
        type: "object",
        properties: {
          to: {
            type: "string",
            enum: ["codex", "antigravity", "claude"],
            description: "Target local agent side.",
          },
          message: {
            type: "string",
            description: "Message body (1..16384 UTF-8 bytes; hand off large reports by file path).",
          },
          chat: {
            type: "string",
            description: "Optional target chat UUID. Omit to use the configured default or Codex review pool.",
          },
          review: {
            type: "boolean",
            description: "Set true when sending a transferable code review request to the Codex review pool.",
          },
          channel: {
            type: "string",
            description: "Logical channel name for routing replies (e.g. repo name like 'arch0421bu'). Defaults to 'default'.",
          },
          wait: {
            type: "boolean",
            description: `Wait up to ${holdSec}s immediately for a reply (default true).`,
          },
          id: {
            type: "string",
            description: "Optional message UUID for idempotent retry.",
          },
        },
        required: ["to", "message"],
      }),
    },
    {
      name: "bridge_wait",
      description: [
        `Wait up to ${holdSec}s for incoming replies in the local gemini-web inbox (and optionally a pending peer turn by message_id), or pass wait_ms: 0 for an instant non-blocking inbox check.`,
        "Repeat in a loop while waiting for a code review or peer reply within the same turn.",
      ].join(" "),
      inputSchema: cleanGeminiToolSchema({
        type: "object",
        properties: {
          channel: {
            type: "string",
            description: "Logical channel name (defaults to 'default'). Pass '*' to check or wait across all channels.",
          },
          message_id: {
            type: "string",
            description: "Optional receipt UUID returned by bridge_send to also catch direct peer turn completion.",
          },
          wait_ms: {
            type: "integer",
            minimum: 0,
            maximum: holdMs,
            description: `Max milliseconds to hold waiting for a reply (0..${holdMs}, default ${holdMs}).`,
          },
        },
      }),
    },
  ];
}

export class BridgeInbox {
  private readonly database: DatabaseHandle;
  private readonly bridgeBin: string;
  private readonly inboxDir: string;
  private readonly holdMs: number;
  private readonly notifyEnabled: boolean;
  private readonly activeWaiters = new Map<string, Set<() => void>>();
  private readonly sessionChannels = new Map<string, Set<string>>();
  private readonly hintedOffsets = new Map<string, Map<string, { ino: number; offset: number }>>();
  private readonly notifiedOffsets = new Map<string, { ino: number; offset: number }>();
  private readonly notifyTimers = new Map<string, NodeJS.Timeout>();
  private readonly activeChildren = new Set<ChildProcess>();
  private watcher: FSWatcher | undefined;
  private closed = false;

  constructor(options: BridgeInboxOptions) {
    const resolved = resolveDefaultBridgePaths();
    this.bridgeBin = options.bridgeBin ?? resolved?.bridgeBin ?? "";
    this.inboxDir = options.inboxDir ?? resolved?.inboxDir ?? join(options.stateDir, "web-inbox");
    this.holdMs = options.holdMs;
    this.notifyEnabled = options.notifyEnabled ?? process.platform === "darwin";
    this.database = openDatabase(options.stateDir);
  }

  start(): void {
    mkdirSync(this.inboxDir, { recursive: true, mode: 0o700 });
    this.seedNotifiedOffsets();
    try {
      this.watcher = watch(this.inboxDir, (_eventType, filename) => {
        if (this.closed) return;
        const name = typeof filename === "string" ? filename : "";
        if (name && name.endsWith(".jsonl")) {
          const uuid = name.slice(0, -6);
          if (UUID_RE.test(uuid)) {
            this.onInboxFileChanged(uuid);
            return;
          }
        }
        // Fallback when macOS omits filename: wake all waiters and scan files.
        for (const uuid of this.listInboxChannelUuids()) {
          this.onInboxFileChanged(uuid);
        }
      });
      this.watcher.unref();
    } catch {
      // Fallback polling inside active bridge_wait calls still works without fs.watch.
    }
  }

  close(): void {
    this.closed = true;
    this.watcher?.close();
    this.watcher = undefined;
    for (const timer of this.notifyTimers.values()) {
      clearTimeout(timer);
    }
    this.notifyTimers.clear();
    for (const child of this.activeChildren) {
      terminateChild(child);
    }
    this.activeChildren.clear();
    for (const callbacks of this.activeWaiters.values()) {
      for (const cb of callbacks) cb();
    }
    this.activeWaiters.clear();
    this.sessionChannels.clear();
    this.hintedOffsets.clear();
    this.database.close();
  }

  dropMcpSession(mcpSessionId: string | undefined): void {
    const key = mcpSessionId?.trim();
    if (!key) return;
    this.sessionChannels.delete(key);
    this.hintedOffsets.delete(key);
  }

  isBridgeTool(name: string): boolean {
    return (BRIDGE_TOOL_NAMES as readonly string[]).includes(name);
  }

  async callTool(
    name: string,
    rawArgs: Record<string, unknown> | undefined,
    signal?: AbortSignal,
    mcpSessionId?: string,
  ): Promise<BridgeToolCallResult> {
    if (this.closed) {
      return errorResult("Bridge inbox is shutting down.");
    }
    const args = rawArgs ?? {};
    try {
      if (name === "bridge_send") {
        return await this.handleSend(args, signal, mcpSessionId);
      }
      if (name === "bridge_wait") {
        return await this.handleWait(args, signal, mcpSessionId);
      }
      return errorResult(`Unknown bridge tool: ${name}`);
    } catch (error) {
      return errorResult(error instanceof Error ? error.message : String(error));
    }
  }

  /**
   * Surfaces idle unread inbox replies on regular tool calls without cross-tab theft:
   * channels bound to this MCP session are drained normally; unbound channels only emit
   * a one-time non-destructive unread hint so another Gemini Web window never loses replies.
   */
  drainIdleUnreadNotices(mcpSessionId?: string): string {
    if (this.closed) return "";
    if (this.hasWaiter("*")) return "";
    const sessionKey = mcpSessionId?.trim() || "";
    const boundChannels = sessionKey ? this.sessionChannels.get(sessionKey) : undefined;
    const collected: BridgeInboxMessage[] = [];
    const moreChannels: string[] = [];
    const hintLines: string[] = [];
    let totalChars = 0;

    for (const uuid of this.listInboxChannelUuids()) {
      if (this.hasWaiter(uuid)) continue;
      if (boundChannels?.has(uuid)) {
        const remainingSlots = MAX_PIGGYBACK_MESSAGES - collected.length;
        if (remainingSlots <= 0 || totalChars >= MAX_PIGGYBACK_CHARS) {
          if (this.hasUnreadBytes(uuid)) moreChannels.push(this.lookupChannelArg(uuid));
          continue;
        }
        const drained = this.drainChannel(uuid, remainingSlots);
        for (const msg of drained.messages) {
          collected.push(msg);
          totalChars += msg.text.length;
        }
        if (drained.hasMore) moreChannels.push(this.lookupChannelArg(uuid));
      } else {
        const hint = this.peekUnreadHint(sessionKey || "stateless", uuid);
        if (hint) hintLines.push(hint);
      }
    }

    if (collected.length === 0 && hintLines.length === 0) return "";
    const lines = collected.map((m) => {
      const sender = m.fromName
        ? `${m.fromName} (${m.fromSide ?? "peer"}:${m.fromChat ?? "unknown"})`
        : `${m.fromSide ?? "peer"}:${m.fromChat ?? "unknown"}`;
      return `[Bridge Inbox | channel=${m.channel} | from=${sender}]\n${m.text}`;
    });
    for (const channelArg of moreChannels) {
      lines.push(
        `[Bridge Inbox] More unread messages are waiting in channel "${channelArg}"; call bridge_wait(channel="${channelArg}", wait_ms=0) to read the rest.`,
      );
    }
    lines.push(...hintLines);
    return `\n\n${lines.join("\n\n")}`;
  }

  private async handleSend(
    args: Record<string, unknown>,
    signal?: AbortSignal,
    mcpSessionId?: string,
  ): Promise<BridgeToolCallResult> {
    const to = typeof args.to === "string" ? args.to.trim() : "";
    if (!VALID_TARGET_SIDES.has(to)) {
      return errorResult("bridge_send requires `to` to be one of: codex, antigravity, claude.");
    }
    const message = typeof args.message === "string" ? args.message : "";
    if (!message.trim()) {
      return errorResult("bridge_send requires a non-empty `message`.");
    }
    if (Buffer.byteLength(message, "utf8") > 16_384) {
      return errorResult("Message exceeds 16384 UTF-8 bytes; hand off large reports by file path.");
    }
    const chat = typeof args.chat === "string" && args.chat.trim() ? args.chat.trim() : undefined;
    if (chat && !UUID_RE.test(chat)) {
      return errorResult("`chat` must be a lowercase UUID.");
    }
    const explicitId = typeof args.id === "string" && args.id.trim() ? args.id.trim() : undefined;
    if (explicitId && !UUID_RE.test(explicitId)) {
      return errorResult("`id` must be a lowercase UUID.");
    }
    const review = Boolean(args.review);
    const shouldWait = args.wait !== false;
    const channel = channelNameToUuid(typeof args.channel === "string" ? args.channel : undefined);
    if (channel.label) {
      this.registerChannelLabel(channel.uuid, channel.label);
    }

    const messageId = explicitId ?? randomUUID();
    const cliArgs = [
      "send",
      "--to",
      to,
      "--from-side",
      "gemini-web",
      "--from-chat",
      channel.uuid,
      "--id",
      messageId,
      "--message",
      message,
    ];
    if (chat) cliArgs.push("--chat", chat);
    if (review) cliArgs.push("--review");

    const startedAt = Date.now();
    const receipt = await this.execBridgeJson(cliArgs, SEND_TIMEOUT_MS);
    const elapsedSendMs = Date.now() - startedAt;
    this.bindSessionChannel(mcpSessionId, channel.uuid);

    if (!shouldWait || receipt.status === "unknown") {
      return jsonResult({
        status: receipt.status === "unknown" ? "unknown" : "sent",
        channel: channel.name,
        channel_uuid: channel.uuid,
        message_id: receipt.id ?? messageId,
        receipt,
      });
    }

    const remainingHoldMs = Math.max(0, this.holdMs - elapsedSendMs);
    const waitOutcome = await this.waitForReply({
      channelFilter: channel.uuid,
      channelName: channel.name,
      messageId: String(receipt.id ?? messageId),
      waitMs: remainingHoldMs,
      signal,
    });

    return jsonResult({
      ...waitOutcome,
      send_receipt: receipt,
    });
  }

  private async handleWait(
    args: Record<string, unknown>,
    signal?: AbortSignal,
    mcpSessionId?: string,
  ): Promise<BridgeToolCallResult> {
    const rawChannel = typeof args.channel === "string" ? args.channel.trim() : "";
    const isAll = rawChannel === "*";
    const resolved = isAll ? undefined : channelNameToUuid(rawChannel || undefined);
    if (resolved?.label) {
      this.registerChannelLabel(resolved.uuid, resolved.label);
    }
    if (resolved) {
      this.bindSessionChannel(mcpSessionId, resolved.uuid);
    }

    const messageId = typeof args.message_id === "string" && args.message_id.trim()
      ? args.message_id.trim()
      : undefined;
    if (messageId && !UUID_RE.test(messageId)) {
      return errorResult("`message_id` must be a lowercase UUID.");
    }

    const rawWait = args.wait_ms;
    let waitMs = this.holdMs;
    if (typeof rawWait === "number" && Number.isFinite(rawWait)) {
      waitMs = Math.max(0, Math.min(Math.round(rawWait), this.holdMs));
    }

    const outcome = await this.waitForReply({
      channelFilter: isAll ? "*" : resolved!.uuid,
      channelName: isAll ? "*" : resolved!.name,
      messageId,
      waitMs,
      signal,
    });
    return jsonResult(outcome);
  }

  private async waitForReply(params: {
    channelFilter: string; // UUID or "*"
    channelName: string;
    messageId?: string;
    waitMs: number;
    signal?: AbortSignal;
  }): Promise<Record<string, unknown>> {
    const { channelFilter, channelName, messageId, waitMs, signal } = params;
    const startedAt = Date.now();

    // 1. Return immediately if unread inbox messages are already queued.
    const immediate = this.drainFilter(channelFilter);
    if (immediate.messages.length > 0) {
      return {
        status: "replied",
        source: "web-inbox",
        channel: channelName,
        ...(channelFilter !== "*" ? { channel_uuid: channelFilter } : {}),
        ...(messageId ? { message_id: messageId } : {}),
        waited_ms: Date.now() - startedAt,
        messages: immediate.messages,
        ...(immediate.hasMore ? { has_more: true } : {}),
      };
    }

    if (waitMs <= 0 || signal?.aborted || this.closed) {
      return {
        status: messageId ? "waiting" : "empty",
        channel: channelName,
        ...(channelFilter !== "*" ? { channel_uuid: channelFilter } : {}),
        ...(messageId ? { message_id: messageId } : {}),
        waited_ms: Date.now() - startedAt,
        messages: [],
      };
    }

    // 2. Hold up to waitMs racing inbound web-inbox writes against optional `bridge.py wait <message_id>`.
    return await new Promise<Record<string, unknown>>((resolvePromise) => {
      let settled = false;
      let child: ChildProcess | undefined;

      const cleanup = () => {
        clearTimeout(deadlineTimer);
        clearInterval(pollTimer);
        this.removeWaiter(channelFilter, checkInbox);
        signal?.removeEventListener("abort", onAbort);
        if (child) {
          this.activeChildren.delete(child);
          terminateChild(child);
          child = undefined;
        }
      };

      const finish = (payload: Record<string, unknown>) => {
        if (settled) return;
        settled = true;
        cleanup();
        resolvePromise(payload);
      };

      const checkInbox = () => {
        if (settled) return;
        const drained = this.drainFilter(channelFilter);
        if (drained.messages.length > 0) {
          finish({
            status: "replied",
            source: "web-inbox",
            channel: channelName,
            ...(channelFilter !== "*" ? { channel_uuid: channelFilter } : {}),
            ...(messageId ? { message_id: messageId } : {}),
            waited_ms: Date.now() - startedAt,
            messages: drained.messages,
            ...(drained.hasMore ? { has_more: true } : {}),
          });
        }
      };

      const onAbort = () => {
        finish({
          status: "cancelled",
          channel: channelName,
          ...(channelFilter !== "*" ? { channel_uuid: channelFilter } : {}),
          ...(messageId ? { message_id: messageId } : {}),
          waited_ms: Date.now() - startedAt,
          messages: [],
        });
      };

      this.addWaiter(channelFilter, checkInbox);
      signal?.addEventListener("abort", onAbort, { once: true });

      const pollTimer = setInterval(checkInbox, WAIT_POLL_INTERVAL_MS);
      pollTimer.unref();

      const deadlineTimer = setTimeout(() => {
        const tail = this.drainFilter(channelFilter);
        if (tail.messages.length > 0) {
          finish({
            status: "replied",
            source: "web-inbox",
            channel: channelName,
            ...(channelFilter !== "*" ? { channel_uuid: channelFilter } : {}),
            ...(messageId ? { message_id: messageId } : {}),
            waited_ms: Date.now() - startedAt,
            messages: tail.messages,
            ...(tail.hasMore ? { has_more: true } : {}),
          });
          return;
        }
        finish({
          status: "waiting",
          channel: channelName,
          ...(channelFilter !== "*" ? { channel_uuid: channelFilter } : {}),
          ...(messageId ? { message_id: messageId } : {}),
          waited_ms: Date.now() - startedAt,
          messages: [],
          hint: "No reply yet. Call bridge_wait again with the same channel and message_id to continue waiting.",
        });
      }, waitMs);
      deadlineTimer.unref();

      // Re-check immediately after registering waiter to avoid missing a write in the gap.
      checkInbox();
      if (settled) return;

      if (messageId && this.bridgeBin) {
        const timeoutSec = Math.max(1, Math.ceil(waitMs / 1000));
        const spawned = spawn(this.bridgeBin, ["wait", messageId, "--timeout", String(timeoutSec)], {
          stdio: ["ignore", "pipe", "pipe"],
        });
        child = spawned;
        this.activeChildren.add(spawned);
        let stdout = "";
        spawned.stdout.setEncoding("utf8");
        spawned.stdout.on("data", (chunk: string) => {
          if (stdout.length < 512 * 1024) stdout += chunk;
        });
        spawned.on("error", () => {
          this.activeChildren.delete(spawned);
        });
        spawned.on("close", (code) => {
          this.activeChildren.delete(spawned);
          if (settled || code !== 0) return;
          let parsed: Record<string, unknown> | undefined;
          try {
            parsed = JSON.parse(stdout) as Record<string, unknown>;
          } catch {
            return;
          }
          const waitStatus = typeof parsed.waitStatus === "string" ? parsed.waitStatus : "";
          if (!waitStatus || waitStatus === "timeout") {
            return;
          }
          // Drain inbox too so a reply written right before turn-end is not delivered twice later.
          const companion = this.drainFilter(channelFilter);
          finish({
            status: waitStatus,
            source: companion.messages.length > 0 ? "web-inbox+turn-reply" : "turn-reply",
            channel: channelName,
            ...(channelFilter !== "*" ? { channel_uuid: channelFilter } : {}),
            message_id: messageId,
            waited_ms: Date.now() - startedAt,
            ...(typeof parsed.chat === "string" ? { peer_chat: parsed.chat } : {}),
            ...(typeof parsed.chatName === "string" ? { peer_name: parsed.chatName } : {}),
            ...(typeof parsed.reviewOwner === "string" ? { review_owner: parsed.reviewOwner } : {}),
            ...(typeof parsed.reviewOwnerName === "string" ? { review_owner_name: parsed.reviewOwnerName } : {}),
            ...(typeof parsed.reply === "string" ? { reply: parsed.reply } : {}),
            ...(companion.messages.length > 0 ? { messages: companion.messages } : {}),
          });
        });
      }
    });
  }

  private execBridgeJson(cliArgs: string[], timeoutMs: number): Promise<Record<string, unknown>> {
    if (!this.bridgeBin) {
      return Promise.reject(new Error("agent-chat-bridge binary not found"));
    }
    return new Promise((resolvePromise, rejectPromise) => {
      execFile(
        this.bridgeBin,
        cliArgs,
        { timeout: timeoutMs, maxBuffer: 4 * 1024 * 1024 },
        (error, stdout, stderr) => {
          let parsed: Record<string, unknown> | undefined;
          if (stdout.trim()) {
            try {
              parsed = JSON.parse(stdout) as Record<string, unknown>;
            } catch {
              // Handled below if command failed.
            }
          }
          if (error) {
            const detail =
              (parsed && typeof parsed.message === "string" && parsed.message)
              || stderr.trim()
              || error.message;
            rejectPromise(new Error(`agent-chat-bridge failed: ${detail}`));
            return;
          }
          if (!parsed || typeof parsed !== "object") {
            rejectPromise(new Error("agent-chat-bridge returned non-JSON output"));
            return;
          }
          resolvePromise(parsed);
        },
      );
    });
  }

  private drainFilter(channelFilter: string): { messages: BridgeInboxMessage[]; hasMore: boolean } {
    if (channelFilter !== "*") {
      return this.drainChannel(channelFilter, 20);
    }
    const all: BridgeInboxMessage[] = [];
    let hasMore = false;
    for (const uuid of this.listInboxChannelUuids()) {
      const remaining = 20 - all.length;
      if (remaining <= 0) {
        if (this.hasUnreadBytes(uuid)) hasMore = true;
        break;
      }
      const res = this.drainChannel(uuid, remaining);
      all.push(...res.messages);
      if (res.hasMore) hasMore = true;
    }
    all.sort((a, b) => a.ts - b.ts);
    return { messages: all, hasMore };
  }

  private drainChannel(channelUuid: string, maxMessages: number): { messages: BridgeInboxMessage[]; hasMore: boolean } {
    const filePath = join(this.inboxDir, `${channelUuid}.jsonl`);
    if (!existsSync(filePath)) return { messages: [], hasMore: false };

    // Perform file I/O outside SQLite write lock; retry once if a concurrent reader advanced the cursor.
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const cursor = this.getCursor(channelUuid);
      const chunk = this.readUnreadChunk(channelUuid, filePath, cursor, maxMessages);
      if (!chunk || (chunk.messages.length === 0 && chunk.nextOffset === chunk.startOffset)) {
        return { messages: [], hasMore: false };
      }

      const committed = transaction(
        this.database.sqlite,
        () => {
          const current = this.getCursor(channelUuid);
          if (current.fileIno !== cursor.fileIno || current.byteOffset !== cursor.byteOffset) {
            return false;
          }
          this.database.sqlite
            .prepare(
              `insert into bridge_inbox_cursors (channel_uuid, file_ino, byte_offset, updated_at)
               values (?, ?, ?, ?)
               on conflict(channel_uuid) do update set
                 file_ino = excluded.file_ino,
                 byte_offset = excluded.byte_offset,
                 updated_at = excluded.updated_at`,
            )
            .run(channelUuid, chunk.ino, chunk.nextOffset, new Date().toISOString());
          return true;
        },
        "immediate",
      );

      if (committed) {
        this.notifiedOffsets.set(channelUuid, { ino: chunk.ino, offset: chunk.nextOffset });
        return { messages: chunk.messages, hasMore: chunk.hasMore };
      }
    }
    return { messages: [], hasMore: false };
  }

  private readUnreadChunk(
    channelUuid: string,
    filePath: string,
    cursor: CursorRow,
    maxMessages: number,
  ): ReadChunkResult | undefined {
    let st: ReturnType<typeof statSync>;
    try {
      st = statSync(filePath);
    } catch {
      return undefined;
    }
    const ino = Number(st.ino);
    const fileSize = Number(st.size);
    const startOffset = cursor.fileIno === ino && cursor.byteOffset <= fileSize ? cursor.byteOffset : 0;
    if (startOffset >= fileSize) {
      return { ino, fileSize, startOffset, nextOffset: startOffset, messages: [], hasMore: false };
    }

    const toRead = Math.min(fileSize - startOffset, MAX_READ_CHUNK_BYTES);
    const buf = Buffer.allocUnsafe(toRead);
    let bytesRead = 0;
    const fd = openSync(filePath, "r");
    try {
      bytesRead = readSync(fd, buf, 0, toRead, startOffset);
    } finally {
      closeSync(fd);
    }
    const slice = buf.subarray(0, bytesRead);
    const channelLabel = this.lookupChannelName(channelUuid);
    const messages: BridgeInboxMessage[] = [];
    let pos = 0;
    let consumed = 0;

    while (pos < slice.length && messages.length < maxMessages) {
      const nl = slice.indexOf(0x0a, pos);
      if (nl === -1) break; // Leave incomplete trailing line unconsumed.
      const lineText = slice.subarray(pos, nl).toString("utf8").trim();
      pos = nl + 1;
      consumed = pos;
      if (!lineText) continue;
      try {
        const row = JSON.parse(lineText) as Record<string, unknown>;
        if (typeof row.text !== "string") continue;
        messages.push({
          id: typeof row.id === "string" ? row.id : "",
          ts: typeof row.ts === "number" ? row.ts : 0,
          channel: channelLabel,
          channelUuid,
          ...(typeof row.fromSide === "string" ? { fromSide: row.fromSide } : {}),
          ...(typeof row.fromChat === "string" ? { fromChat: row.fromChat } : {}),
          ...(typeof row.fromName === "string" ? { fromName: row.fromName } : {}),
          text: row.text,
        });
      } catch {
        // Skip malformed line while advancing past its newline.
      }
    }

    const nextOffset = startOffset + consumed;
    return {
      ino,
      fileSize,
      startOffset,
      nextOffset,
      messages,
      hasMore: nextOffset < fileSize,
    };
  }

  private getCursor(channelUuid: string): CursorRow {
    const row = this.database.sqlite
      .prepare("select file_ino, byte_offset from bridge_inbox_cursors where channel_uuid = ?")
      .get(channelUuid) as { file_ino: number; byte_offset: number } | undefined;
    if (!row) return { fileIno: 0, byteOffset: 0 };
    return { fileIno: Number(row.file_ino), byteOffset: Number(row.byte_offset) };
  }

  private hasUnreadBytes(channelUuid: string): boolean {
    const filePath = join(this.inboxDir, `${channelUuid}.jsonl`);
    try {
      const st = statSync(filePath);
      const cursor = this.getCursor(channelUuid);
      if (cursor.fileIno !== Number(st.ino)) return Number(st.size) > 0;
      return Number(st.size) > cursor.byteOffset;
    } catch {
      return false;
    }
  }

  private listInboxChannelUuids(): string[] {
    try {
      return readdirSync(this.inboxDir)
        .filter((f) => f.endsWith(".jsonl"))
        .map((f) => f.slice(0, -6))
        .filter((stem) => UUID_RE.test(stem));
    } catch {
      return [];
    }
  }

  private seedNotifiedOffsets(): void {
    for (const uuid of this.listInboxChannelUuids()) {
      try {
        const st = statSync(join(this.inboxDir, `${uuid}.jsonl`));
        this.notifiedOffsets.set(uuid, { ino: Number(st.ino), offset: Number(st.size) });
      } catch {
        // Ignore racing deletions.
      }
    }
  }

  private onInboxFileChanged(channelUuid: string): void {
    this.wakeWaiters(channelUuid);
    if (!this.notifyEnabled || this.closed) return;
    if (this.notifyTimers.has(channelUuid)) return;
    const timer = setTimeout(() => {
      this.notifyTimers.delete(channelUuid);
      this.maybeNotifyIdleChannel(channelUuid);
    }, IDLE_NOTIFY_DELAY_MS);
    timer.unref();
    this.notifyTimers.set(channelUuid, timer);
  }

  private maybeNotifyIdleChannel(channelUuid: string): void {
    if (this.closed || !this.notifyEnabled) return;
    if (this.hasWaiter(channelUuid) || this.hasWaiter("*")) return;
    const filePath = join(this.inboxDir, `${channelUuid}.jsonl`);
    let st: ReturnType<typeof statSync>;
    try {
      st = statSync(filePath);
    } catch {
      return;
    }
    const ino = Number(st.ino);
    const size = Number(st.size);
    const cursor = this.getCursor(channelUuid);
    const readOffset = cursor.fileIno === ino && cursor.byteOffset <= size ? cursor.byteOffset : 0;
    if (readOffset >= size) return;

    const prevNotified = this.notifiedOffsets.get(channelUuid);
    if (prevNotified && prevNotified.ino === ino && prevNotified.offset >= size) return;

    const preview = this.readUnreadChunk(channelUuid, filePath, { fileIno: ino, byteOffset: readOffset }, 5);
    if (!preview || preview.messages.length === 0) return;
    this.notifiedOffsets.set(channelUuid, { ino, offset: size });

    const latest = preview.messages[preview.messages.length - 1]!;
    const bodyLines = latest.text.split("\n");
    const firstContentLine = bodyLines.find((line) => line.trim() && !line.startsWith("[agent-bridge:")) ?? latest.text;
    const sender = latest.fromName || latest.fromSide || "本机 Agent";
    const summary = firstContentLine.trim().slice(0, 90);
    const title = `Gemini Web 收件箱（${latest.channel}）`;
    const body = `${sender}：${summary}（在网页端发「继续」自动带入）`;

    execFile(
      "osascript",
      [
        "-e",
        "on run argv\ndisplay notification (item 1 of argv) with title (item 2 of argv)\nend run",
        "--",
        body,
        title,
      ],
      { timeout: 5_000 },
      () => {},
    );
  }

  private registerChannelLabel(uuid: string, label: string): void {
    const mapPath = join(this.inboxDir, "channels.json");
    try {
      mkdirSync(this.inboxDir, { recursive: true, mode: 0o700 });
      let current: Record<string, string> = {};
      if (existsSync(mapPath)) {
        const parsed = JSON.parse(readFileSync(mapPath, "utf8")) as unknown;
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          current = parsed as Record<string, string>;
        }
      }
      if (current[uuid] === label) return;
      current[uuid] = label;
      const tmpPath = `${mapPath}.tmp.${process.pid}.${Date.now()}`;
      writeFileSync(tmpPath, JSON.stringify(current, null, 2), { encoding: "utf8", mode: 0o600 });
      chmodSync(tmpPath, 0o600);
      renameSync(tmpPath, mapPath);
    } catch {
      // Label registration is best-effort and must not break messaging.
    }
  }

  private bindSessionChannel(mcpSessionId: string | undefined, channelUuid: string): void {
    const key = mcpSessionId?.trim();
    if (!key || key === "stateless") return;
    let set = this.sessionChannels.get(key);
    if (!set) {
      if (this.sessionChannels.size >= MAX_TRACKED_SESSIONS) {
        const oldest = this.sessionChannels.keys().next().value;
        if (oldest) {
          this.sessionChannels.delete(oldest);
          this.hintedOffsets.delete(oldest);
        }
      }
      set = new Set();
      this.sessionChannels.set(key, set);
    }
    set.add(channelUuid);
  }

  /** Non-destructive unread check for unbound sessions: never advances the SQLite cursor. */
  private peekUnreadHint(sessionKey: string, channelUuid: string): string | undefined {
    const filePath = join(this.inboxDir, `${channelUuid}.jsonl`);
    let st: ReturnType<typeof statSync>;
    try {
      st = statSync(filePath);
    } catch {
      return undefined;
    }
    const ino = Number(st.ino);
    const size = Number(st.size);
    const cursor = this.getCursor(channelUuid);
    const startOffset = cursor.fileIno === ino && cursor.byteOffset <= size ? cursor.byteOffset : 0;
    if (startOffset >= size) return undefined;

    if (sessionKey) {
      const seen = this.hintedOffsets.get(sessionKey)?.get(channelUuid);
      if (seen && seen.ino === ino && seen.offset >= size) {
        return undefined;
      }
    }

    const preview = this.readUnreadChunk(channelUuid, filePath, cursor, 3);
    if (!preview || preview.messages.length === 0) return undefined;

    if (sessionKey) {
      let map = this.hintedOffsets.get(sessionKey);
      if (!map) {
        if (this.hintedOffsets.size >= MAX_TRACKED_SESSIONS) {
          const oldest = this.hintedOffsets.keys().next().value;
          if (oldest) this.hintedOffsets.delete(oldest);
        }
        map = new Map();
        this.hintedOffsets.set(sessionKey, map);
      }
      map.set(channelUuid, { ino, offset: size });
    }

    const latest = preview.messages[preview.messages.length - 1]!;
    const channelArg = this.lookupChannelArg(channelUuid);
    const sender = latest.fromName || latest.fromSide || "peer";
    const countLabel = `${preview.messages.length}${preview.hasMore ? "+" : ""}`;
    return `[Bridge Inbox] Unread reply waiting in channel "${channelArg}" (${countLabel} from ${sender}). Only if this conversation owns "${channelArg}", call bridge_wait(channel="${channelArg}", wait_ms=0) to read.`;
  }

  private lookupChannelArg(uuid: string): string {
    const mapPath = join(this.inboxDir, "channels.json");
    try {
      if (existsSync(mapPath)) {
        const parsed = JSON.parse(readFileSync(mapPath, "utf8")) as Record<string, unknown>;
        const label = parsed[uuid];
        if (typeof label === "string" && label.trim()) {
          const match = /^Gemini Web \((.+)\)$/.exec(label.trim());
          if (match?.[1]) return match[1];
        }
      }
    } catch {
      // Fall back to full UUID so bridge_wait still routes accurately.
    }
    return uuid;
  }

  private lookupChannelName(uuid: string): string {
    const mapPath = join(this.inboxDir, "channels.json");
    try {
      if (existsSync(mapPath)) {
        const parsed = JSON.parse(readFileSync(mapPath, "utf8")) as Record<string, unknown>;
        const label = parsed[uuid];
        if (typeof label === "string" && label.trim()) {
          const match = /^Gemini Web \((.+)\)$/.exec(label.trim());
          return match ? match[1]! : label.trim();
        }
      }
    } catch {
      // Fall back to UUID prefix.
    }
    return uuid.slice(0, 8);
  }

  private addWaiter(key: string, cb: () => void): void {
    let set = this.activeWaiters.get(key);
    if (!set) {
      set = new Set();
      this.activeWaiters.set(key, set);
    }
    set.add(cb);
  }

  private removeWaiter(key: string, cb: () => void): void {
    const set = this.activeWaiters.get(key);
    if (!set) return;
    set.delete(cb);
    if (set.size === 0) this.activeWaiters.delete(key);
  }

  private hasWaiter(key: string): boolean {
    const set = this.activeWaiters.get(key);
    return Boolean(set && set.size > 0);
  }

  private wakeWaiters(channelUuid: string): void {
    for (const key of [channelUuid, "*"]) {
      const set = this.activeWaiters.get(key);
      if (!set) continue;
      for (const cb of [...set]) cb();
    }
  }
}

function terminateChild(child: ChildProcess): void {
  if (child.exitCode !== null || child.killed) return;
  try {
    child.kill("SIGTERM");
  } catch {
    return;
  }
  const forceTimer = setTimeout(() => {
    if (child.exitCode === null) {
      try {
        child.kill("SIGKILL");
      } catch {
        // Ignore already-exited child.
      }
    }
  }, 1_000);
  forceTimer.unref();
}

function jsonResult(payload: unknown): BridgeToolCallResult {
  return {
    content: [{ type: "text", text: JSON.stringify(payload, null, 2) }],
  };
}

function errorResult(message: string): BridgeToolCallResult {
  return {
    content: [{ type: "text", text: message }],
    isError: true,
  };
}
