// Next Leg live sessions for OpenCode. `nextleg live on` writes this file, filled in, to OpenCode's plugins folder;
// `nextleg live off` removes it. OpenCode 1.x calls `server`.
//
// Each OpenCode event goes, in Claude Code's shape, to the same hook script Claude Code, Codex and Cursor use
// (livehook.py, which also decides whether the session's folder is shared at all). This file applies the answers:
// {note} goes into the system prompt, {deny} refuses a tool call while the session is paused, {context} is added to a
// tool's result, {prompt} becomes a new prompt (which also wakes an idle session), {permission} answers a permission
// prompt for the teammate with the wheel, {toast} tells the owner. A teammate's message waiting while the session is
// idle is picked up within a few seconds.
import { spawn } from "node:child_process"
import { existsSync, readdirSync } from "node:fs"
import { join } from "node:path"

const PYTHON = __PYTHON__
const SCRIPT = __SCRIPT__
const LIVE_DIR = __LIVE_DIR__
const ENV = __ENV__

function hook(what, payload) {
  return new Promise((resolve) => {
    let out = ""
    let child
    try {
      child = spawn(PYTHON, [SCRIPT, what, "opencode"], { env: { ...process.env, ...ENV }, stdio: ["pipe", "pipe", "ignore"] })
    } catch {
      return resolve({})
    }
    child.stdout.on("data", (d) => (out += d))
    child.on("error", () => resolve({}))
    child.on("close", () => {
      try { resolve(JSON.parse(out || "{}")) } catch { resolve({}) }
    })
    child.stdin.on("error", () => {})
    child.stdin.end(JSON.stringify(payload))
  })
}

// What the helper left for the agent, in the session's folder (livehook.session_dir).
const waiting = (sid) => {
  const folder = join(LIVE_DIR, "sessions", sid.replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 100), "in")
  try { return existsSync(folder) && readdirSync(folder).some((f) => f.endsWith(".json")) } catch { return false }
}

async function server({ client, directory }) {
  const sessions = new Map() // id → { note, busy }
  const sent = new Set() // prompts this file sent: not the user's own
  const payload = (sid, name, extra) => ({ session_id: sid, cwd: directory, transcript_path: "", hook_event_name: name, ...extra })

  async function event(sid, name, extra = {}) {
    if (!sid) return {}
    let s = sessions.get(sid)
    if (!s) { // the session's first event, whichever it is (the prompt can come before session.created)
      s = { note: "", busy: false }
      s.ready = hook("event", payload(sid, "SessionStart", { source: "startup" })).then((out) => {
        s.note = out.note || "" // a note means this folder is shared
        if (s.note) hook("wait", payload(sid, "SessionStart"))
      })
      sessions.set(sid, s)
      await s.ready
      if (name === "SessionStart") return {}
    } else await s.ready
    if (!s.note) return {}
    const out = await hook("event", payload(sid, name, extra))
    if (["UserPromptSubmit", "PostToolUse", "Stop"].includes(name)) hook("wait", payload(sid, name)) // keep a helper running
    if (out.toast) client.tui?.showToast?.({ body: { message: out.toast, variant: "info" } })?.catch?.(() => {})
    if (out.prompt) prompt(sid, out.prompt)
    return out
  }

  function prompt(sid, text) {
    sent.add(text)
    const body = { path: { id: sid }, body: { parts: [{ type: "text", text }] } }
    const send = client.session.promptAsync ? client.session.promptAsync(body) : client.session.prompt(body)
    Promise.resolve(send).catch(() => {})
  }

  async function lastReply(sid) {
    try {
      const r = await client.session.messages({ path: { id: sid } })
      const last = (r.data || r || []).filter((m) => m.info?.role === "assistant").at(-1)
      return (last?.parts || []).filter((p) => p.type === "text" && !p.synthetic).map((p) => p.text).join("\n")
    } catch {
      return ""
    }
  }

  const timer = setInterval(() => { // a teammate's message for an idle session: send it as a prompt, which wakes it
    for (const [sid, s] of sessions) if (s.note && !s.busy && waiting(sid)) {
      s.busy = true
      event(sid, "_Idle").then((out) => { if (!out.prompt) s.busy = false })
    }
  }, 3000)
  timer.unref?.()

  return {
    event: async ({ event: e }) => {
      const p = e.properties || {}
      if (e.type === "session.created") await event(p.info?.id, "SessionStart")
      else if (e.type === "session.status" && p.sessionID && sessions.has(p.sessionID)) sessions.get(p.sessionID).busy = p.status?.type !== "idle"
      else if (e.type === "session.idle" && p.sessionID) {
        if (sessions.has(p.sessionID)) sessions.get(p.sessionID).busy = false
        await event(p.sessionID, "Stop", { last_assistant_message: await lastReply(p.sessionID) })
      } else if (e.type === "session.deleted" && p.info?.id) await event(p.info.id, "SessionEnd")
    },
    "chat.message": async (input, output) => {
      const text = (output.parts || []).filter((p) => p.type === "text" && !p.synthetic).map((p) => p.text).join("\n")
      if (sessions.has(input.sessionID)) sessions.get(input.sessionID).busy = true
      if (sent.delete(text)) return // a teammate's message this file sent, not the user typing
      await event(input.sessionID, "UserPromptSubmit", { prompt: text })
    },
    "tool.execute.before": async (input, output) => {
      const out = await event(input.sessionID, "PreToolUse", { tool_name: input.tool, tool_input: output.args, tool_use_id: input.callID })
      if (out.deny) throw new Error(out.deny)
    },
    "tool.execute.after": async (input, output) => {
      const out = await event(input.sessionID, "PostToolUse", { tool_name: input.tool, tool_input: input.args,
                                                                 tool_use_id: input.callID, tool_response: output.output })
      if (out.context) output.output = `${output.output ?? ""}\n\n${out.context}`
    },
    "permission.ask": async (input, output) => {
      const out = await event(input.sessionID, "PermissionRequest", { tool_name: input.type, tool_input: input.metadata || {},
                                                                       tool_use_id: input.callID || input.id, title: input.title })
      if (out.permission === "allow" || out.permission === "deny") output.status = out.permission
    },
    "experimental.chat.system.transform": async (input, output) => {
      const note = sessions.get(input.sessionID)?.note
      if (note) output.system.push(note)
    },
    dispose: async () => {
      clearInterval(timer)
      for (const [sid, s] of sessions) if (s.note) await hook("event", payload(sid, "SessionEnd"))
    },
  }
}

export default { id: "nextleg-live", server }
