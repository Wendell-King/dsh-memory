/**
 * dsh-memory Cordis plugin.
 *
 * - supervises the Python worker (same process owns the memory DB, bge-m3
 *   embedder, dashboard HTTP server and background job queue)
 * - captures finished turns into the local job queue (zero LLM tokens)
 * - injects a compact memory index once per turn via agent/pre-step
 *
 * The worker is started with this dsh process and stopped with it. If the
 * worker dies, it is restarted with backoff. The MCP server (mcp__memory__*)
 * proxies to the same worker via its Unix socket.
 */
import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const name = "dsh-memory";
export const inject = [];

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_DIR = path.resolve(HERE, "..");

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function realCwd(cwd) {
  if (!cwd) return null;
  try { return fs.realpathSync(cwd); } catch { try { return path.resolve(cwd); } catch { return null; } }
}

function projectScope(cwd) {
  const real = realCwd(cwd);
  if (!real) return { scope: "global", label: "global" };
  const id = crypto.createHash("sha1").update(real).digest("hex").slice(0, 12);
  return { scope: `project:${id}`, label: path.basename(real) || real };
}

function messageText(content) {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  return content
    .filter((p) => p && p.type === "text" && typeof p.text === "string")
    .map((p) => p.text)
    .join("\n")
    .trim();
}

function estimateTokens(text) {
  const s = String(text || "");
  const cjk = (s.match(/[\u3400-\u4dbf\u4e00-\u9fff]/g) || []).length;
  const rest = s.replace(/[\u3400-\u4dbf\u4e00-\u9fff]/g, " ");
  const words = (rest.match(/[A-Za-z0-9_]+/g) || []).length;
  return Math.ceil(cjk + words * 1.3 + 8);
}

export function apply(ctx, config = {}) {
  const cfg = {
    httpHost: "0.0.0.0",
    httpPort: 3847,
    injectEnabled: true,
    captureEnabled: true,
    budgetTokens: 0,
    python: process.env.DSH_MEMORY_PYTHON || "python3",
    projectDir: PROJECT_DIR,
    ...config,
  };
  const home = process.env.DSH_MEMORY_HOME || path.join(os.homedir(), ".dsh", "memory");
  const socketPath = path.join(home, "worker.sock");
  const logsDir = path.join(home, "logs");
  try { fs.mkdirSync(logsDir, { recursive: true }); } catch {}
  const logPath = path.join(logsDir, "worker.log");
  const log = (...args) => ctx.logger?.info?.("[dsh-memory] " + args.join(" "));
  const warn = (...args) => ctx.logger?.warn?.("[dsh-memory] " + args.join(" "));

  let child = null;
  let disposed = false;
  let restartTimer = null;
  let restartDelay = 1000;
  let monitorTimer = null;
  let logFd = null;
  let workerReadyLogged = false;

  // ------------------------------------------------------------ RPC client
  function rpc(method, params = {}, timeout = 5000) {
    return new Promise((resolve, reject) => {
      const sock = net.createConnection(socketPath);
      let buf = "";
      let done = false;
      const finish = (err, result) => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        try { sock.destroy(); } catch {}
        if (err) reject(err); else resolve(result);
      };
      const timer = setTimeout(() => finish(new Error(`worker rpc timeout (${method})`)), timeout);
      sock.on("connect", () => {
        try { sock.write(JSON.stringify({ method, params }) + "\n"); }
        catch (e) { finish(e); }
      });
      sock.on("data", (chunk) => {
        buf += chunk.toString("utf8");
        const i = buf.indexOf("\n");
        if (i < 0) return;
        try {
          const resp = JSON.parse(buf.slice(0, i));
          if (resp.ok) finish(null, resp.result);
          else finish(new Error(resp.error || "worker error"));
        } catch (e) { finish(e); }
      });
      sock.on("error", (e) => finish(e));
      sock.on("close", () => { if (!done) finish(new Error("worker connection closed")); });
    });
  }

  async function pingWorker(timeout = 1500) {
    try { return await rpc("ping", {}, timeout); } catch { return null; }
  }

  // ------------------------------------------------------------ worker supervision
  function openLog() {
    if (logFd !== null) return logFd;
    try { logFd = fs.openSync(logPath, "a"); } catch { logFd = "ignore"; }
    return logFd;
  }

  function spawnWorker() {
    if (disposed) return;
    if (child && child.exitCode === null) return;
    const fd = openLog();
    const env = {
      ...process.env,
      PYTHONUNBUFFERED: "1",
      DSH_MEMORY_HOME: home,
      PYTHONPATH: cfg.projectDir + (process.env.PYTHONPATH ? ":" + process.env.PYTHONPATH : ""),
    };
    const args = [
      "-m", "dsh_memory", "worker",
      "--http-host", String(cfg.httpHost),
      "--http-port", String(cfg.httpPort),
    ];
    try {
      child = spawn(cfg.python, args, { env, stdio: ["ignore", fd, fd] });
    } catch (e) {
      warn("spawn failed:", e.message);
      scheduleRestart();
      return;
    }
    child.on("error", (e) => { warn("worker process error:", e.message); });
    child.on("exit", (code, sig) => {
      log(`worker exited code=${code} signal=${sig}`);
      child = null;
      if (!disposed) scheduleRestart();
    });
    log(`worker spawned pid=${child.pid}`);
  }

  function scheduleRestart() {
    if (disposed || restartTimer) return;
    const delay = restartDelay;
    restartDelay = Math.min(30000, restartDelay * 2);
    restartTimer = setTimeout(async () => {
      restartTimer = null;
      if (disposed) return;
      const pong = await pingWorker(1000);
      if (!pong) spawnWorker();
      else restartDelay = 1000;
    }, delay);
  }

  async function ensureWorker() {
    if (disposed) return;
    const pong = await pingWorker(1500);
    if (pong) {
      if (!workerReadyLogged) {
        workerReadyLogged = true;
        restartDelay = 1000;
        log(`worker ready pid=${pong.pid} embed=${pong.embed_model} dashboard=http://${cfg.httpHost}:${pong.http_port}`);
      }
      return;
    }
    if (!child) spawnWorker();
  }

  function cleanup() {
    disposed = true;
    if (restartTimer) clearTimeout(restartTimer);
    if (monitorTimer) clearInterval(monitorTimer);
    const c = child;
    child = null;
    // The worker may have been started by the MCP proxy before this plugin;
    // ask whichever instance is alive to stop with this dsh process.
    rpc("shutdown", {}, 500).catch(() => {});
    if (c && c.exitCode === null) {
      setTimeout(() => { try { c.kill("SIGTERM"); } catch {} }, 400);
      setTimeout(() => { try { if (c.exitCode === null) c.kill("SIGKILL"); } catch {} }, 2000).unref?.();
    }
    if (logFd !== null && logFd !== "ignore") { try { fs.closeSync(logFd); } catch {} }
    logFd = null;
  }

  // ------------------------------------------------------------ turn buffers
  const buffers = new Map(); // sessionId -> { turn, user: [], assistant: [], captured: Set, injectedTurn: -1, injectedIds: [] }
  const timers = new Set();

  function sessionIdOf(session) {
    return String(session?.id ?? session?.sessionId ?? "unknown");
  }
  function bufferFor(sessionId) {
    let b = buffers.get(sessionId);
    if (!b) {
      b = { turn: 0, user: [], assistant: [], captured: new Set(), injectedTurn: -1, contextChars: 0, injectedIds: new Set() };
      buffers.set(sessionId, b);
    }
    return b;
  }
  function cwdFor(session) {
    try {
      const wd = ctx.get?.("workingDirectory");
      const cwd = wd?.get?.(session);
      if (cwd) return cwd;
    } catch {}
    return session?.cwd ?? null;
  }

  function flushTurn(session, turn) {
    if (!cfg.captureEnabled) return;
    const sid = sessionIdOf(session);
    const b = buffers.get(sid);
    if (!b) return;
    const key = `${sid}:${turn}`;
    const idx = b.user.findIndex(() => true);
    // Use the latest turn's accumulated text (turn/end arrives after assistant/message).
    const userText = b.user.join("\n\n").trim();
    const assistantText = b.assistant.join("\n\n").trim();
    if (!userText && !assistantText) return;
    if (b.captured.has(key)) return;
    b.captured.add(key);
    const cwd = cwdFor(session);
    const t = setTimeout(() => {
      timers.delete(t);
      rpc("capture_turn", {
        session_id: sid, turn: Number(turn) || b.turn || 1,
        user_text: userText, assistant_text: assistantText, cwd, time: Date.now(),
      }, 4000).catch((e) => warn("capture failed:", e.message));
    }, 350);
    timers.add(t);
  }

  ctx.on("session/event", (session, event) => {
    try {
      const sid = sessionIdOf(session);
      const b = bufferFor(sid);
      if (!b.injectedIds) b.injectedIds = new Set();
      const data = event?.data || {};
      if (event.type === "turn/start") {
        b.turn = Number(data.turn ?? b.turn + 1);
        b.user = [];
        b.assistant = [];
        return;
      }
      if (event.type === "user/message") {
        const kind = data.source?.kind;
        if (kind !== "user") return; // skip injected reminders / memory blocks
        const text = messageText(data.content);
        if (text.endsWith("</memory-index>")) return;
        if (text) {
          b.user.push(text);
          b.contextChars = Math.min(200000, (b.contextChars || 0) + text.length);
        }
        return;
      }
      if (event.type === "assistant/message") {
        const msg = data.message || {};
        const text = messageText(msg.content);
        if (text) {
          b.assistant.push(text);
          b.contextChars = Math.min(200000, (b.contextChars || 0) + text.length);
        }
        return;
      }
      if (event.type === "turn/end") {
        const turn = Number(data.turn ?? b.turn) || b.turn;
        flushTurn(session, turn);
      }
    } catch (e) {
      warn("session/event handler failed:", e.message);
    }
  });

  ctx.on("agent/turn-stopping", ({ agent, turn }) => {
    try {
      if (agent?.session) flushTurn(agent.session, turn);
    } catch (e) { warn("turn-stopping failed:", e.message); }
  });

  ctx.on("session/disposed", (session) => {
    const sid = sessionIdOf(session);
    const t = setTimeout(() => {
      timers.delete(t);
      rpc("session_end", { session_id: sid, cwd: cwdFor(session) }, 3000).catch(() => {});
      buffers.delete(sid);
    }, 800);
    timers.add(t);
  });

  // ------------------------------------------------------------ pre-step recall
  ctx.on("agent/pre-step", async ({ agent, turn, step, signal }, next) => {
    const decision = await next();
    if (!cfg.injectEnabled || decision?.kind === "reject" || signal?.aborted) return decision;
    try {
      const session = agent?.session;
      if (!session) return decision;
      const sid = sessionIdOf(session);
      const b = bufferFor(sid);
      const turnNo = Number(turn) || b.turn || 1;
      if (b.injectedTurn === turnNo) return decision;
      if (b.user.length === 0) {
        // Some flows propose user content only in decision.messages.
        const proposedMsgs = (decision.messages || []).filter(
          (m) => m && m.role === "user" && m.source?.kind === "user"
        );
        const proposed = (proposedMsgs.length ? proposedMsgs : (decision.messages || []).slice(-2))
          .map((m) => messageText(m.content)).join("\n");
        if (proposed) b.user.push(proposed);
      }
      const query = b.user.join("\n\n").slice(-3000).trim();
      if (query.length < 2) return decision;
      if (/^(继续|好的?|嗯+|行|可以|开始|收到|ok|yes)[。.!！]*$/i.test(query.trim())) {
        b.injectedTurn = turnNo;
        return decision;
      }
      const cwd = cwdFor(session);
      const { scope } = projectScope(cwd);
      const proposedChars = (decision.messages || []).reduce((n, m) => n + messageText(m.content).length, 0);
      const contextChars = (b.contextChars || 0) + proposedChars;
      const res = await rpc("retrieve", {
        query, session_id: sid, turn: turnNo, step: Number(step) || 1,
        ...(Number(cfg.budgetTokens) > 0 ? { budget_tokens: Number(cfg.budgetTokens) } : {}),
        exclude_ids: Array.from(b.injectedIds || []),
        current_scope: scope,
        context_tokens: Math.max(200, Math.round(contextChars / 3.2)),
      }, 4000);
      if (!res || !res.text) {
        b.injectedTurn = turnNo;
        return decision;
      }
      b.injectedTurn = turnNo;
      if (!b.injectedIds) b.injectedIds = new Set();
      for (const id of res.ids || []) b.injectedIds.add(Number(id));
      const msg = {
        id: crypto.randomUUID(),
        role: "user",
        content: [{ type: "text", text: res.text }],
        source: {
          kind: name,
          form: "snapshot",
          sections: [{ name, text: res.text }],
        },
      };
      return { ...decision, messages: [...(decision.messages || []), msg] };
    } catch (e) {
      warn("pre-step recall skipped:", e.message);
      return decision;
    }
  });

  // ------------------------------------------------------------ dsh-go native entry
  ctx.inject(["dshGo"], (ctx) => {
    const isZh = (locale) => !String(locale || "").startsWith("en");

    async function readStats() {
      let port = Number(cfg.httpPort) || 3847;
      try {
        const info = JSON.parse(fs.readFileSync(path.join(home, "worker.json"), "utf8"));
        if (info && Number(info.http_port) > 0) port = Number(info.http_port);
      } catch {}
      let token = "";
      try {
        token = fs.readFileSync(path.join(home, "dashboard-token"), "utf8").trim();
      } catch {}
      const res = await fetch(`http://127.0.0.1:${port}/api/stats`, {
        headers: token ? { "X-Memory-Token": token } : {},
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return await res.json();
    }

    ctx.dshGo.panel("memory", {
      view: (scope, caps) => {
        const zh = isZh(caps.locale);
        return {
          type: "stack",
          title: zh ? "记忆库" : "Memory",
          children: [
            { type: "row", children: [
              { type: "metric", label: zh ? "记忆" : "Memories", value: { $: "data.total" }, caption: zh ? "条" : "items" },
              { type: "metric", label: zh ? "活跃" : "Active", value: { $: "data.active" } },
              { type: "metric", label: zh ? "注入 token" : "Injected tokens", value: { $: "data.inject_tokens" } },
            ] },
            { type: "keyValue", items: [
              [zh ? "嵌入模型" : "Embedding", { $: "data.embed_model" }],
              [zh ? "会话" : "Sessions", { $: "data.sessions" }],
              [zh ? "任务" : "Jobs", { $: "data.jobs" }],
            ] },
            { type: "actions", items: [
              { label: zh ? "复制看板链接" : "Copy dashboard link", action: "copy-link", icon: "copy", style: "primary" },
              { label: zh ? "刷新" : "Refresh", action: "refresh", icon: "refresh" },
            ] },
            { type: "text", text: zh ? "看板是独立网页，复制链接后在浏览器打开。" : "The dashboard is a separate web page. Copy the link and open it in a browser.", tone: "muted" },
          ],
        };
      },
      data: async (scope, emit) => {
        try {
          const s = await readStats();
          emit({
            total: s.total ?? "—",
            active: s.active ?? "—",
            inject_tokens: s.inject_tokens ?? "—",
            embed_model: s.embed_model || "—",
            sessions: s.sessions ?? "—",
            jobs: Object.entries(s.jobs || {}).map(([k, v]) => `${k} ${v}`).join(" · ") || "—",
          });
        } catch {
          emit({ total: "—", active: "—", inject_tokens: "—", embed_model: "未连接", sessions: "—", jobs: "—" });
        }
        return () => {};
      },
      actions: {
        "copy-link": async (scope, event) => {
          const zh = isZh(event.locale);
          try {
            const s = await readStats();
            if (!s.lan_url) return { toast: zh ? "看板还没启动" : "Dashboard is not running" };
            return { copy: s.lan_url, toast: zh ? "已复制看板链接" : "Dashboard link copied" };
          } catch {
            return { toast: zh ? "看板还没启动" : "Dashboard is not running" };
          }
        },
        refresh: () => ({ refresh: true }),
      },
    });
  });

  // ------------------------------------------------------------ start
  ctx.effect(() => {
    ensureWorker();
    monitorTimer = setInterval(() => { if (!disposed) ensureWorker(); }, 10000);
    return cleanup;
  }, "dsh-memory.worker");

  ctx.on("dispose", () => {}, { global: true });
}
