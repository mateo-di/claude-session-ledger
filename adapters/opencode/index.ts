import { spawn } from "node:child_process"
import { fileURLToPath } from "node:url"
import { Plugin } from "@opencode/plugin"

const script = fileURLToPath(new URL("../../bin/pm-hook", import.meta.url))
type Result = { decision?: string; reason?: string; context?: string }
type Session = { parentID?: string; location?: { directory?: string } }
type Hook = "context" | "execute.before" | "event"

function captureNative(hook: Hook, event: unknown, session: Session | null): { native?: unknown } {
  if (!process.env.PM_HOOK_CAPTURE_DIR) return {}
  let payload: unknown = { hook, event, session }
  try {
    JSON.stringify(payload)
  } catch {
    payload = "<unserializable>"
  }
  return { native: payload }
}

function evaluate(payload: object, enforce: boolean): Promise<Result> {
  return new Promise((resolve) => {
    const args = ["-IS", script, "--client", "opencode"]
    if (enforce) args.push("--enforce")
    const child = spawn("python3", args, { stdio: ["pipe", "pipe", "ignore"], timeout: 4000 })
    let output = ""
    child.stdout.setEncoding("utf8")
    child.stdout.on("data", (text: string) => {
      output += text
      if (output.length > 16384) child.kill()
    })
    child.stdin.on("error", () => {})
    child.on("error", () => resolve({}))
    child.on("close", (code) => {
      if (code !== 0 || !output) return resolve({})
      try {
        resolve(JSON.parse(output) as Result)
      } catch {
        resolve({})
      }
    })
    child.stdin.end(JSON.stringify(payload))
  })
}

export default Plugin.define({
  id: "pm-task-tracking",
  async setup(ctx) {
    const controller = new AbortController()
    const enforce = ctx.options.enforce === true
    type SessionInput = Parameters<typeof ctx.session.get>[0]
    const lastPrompt = new Map<string, string>()
    const children = new Map<string, Promise<Result>>()
    const active = new Set<string>()
    async function eventIdentity(sessionID: SessionInput["sessionID"]) {
      try {
        const session = (await ctx.session.get({ sessionID })) as Session
        const seen = new Set<string>([sessionID])
        let root: string = sessionID
        let parent = session.parentID
        while (parent) {
          if (seen.has(parent) || seen.size >= 32) throw new Error("Invalid parent chain")
          seen.add(parent)
          root = parent
          parent = (await ctx.session.get({ sessionID: parent as SessionInput["sessionID"] })).parentID
        }
        const identity = {
          session_id: root,
          cwd: session.location?.directory,
          agent_id: session.parentID ? sessionID : undefined,
          parent_agent_id: session.parentID,
        }
        if (session.parentID) {
          if (!children.has(sessionID)) {
            children.set(sessionID, evaluate({ ...identity, hook_event_name: "SubagentStart" }, enforce))
          }
          await children.get(sessionID)
        }
        return { session, identity }
      } catch {
        return {
          session: null,
          identity: { session_id: String(sessionID), parent_unknown: true },
        }
      }
    }

    await ctx.session.hook("context", async (event) => {
      const prompt = event.messages.findLast(message => message.role === "user")
      if (!prompt?.id || lastPrompt.get(event.sessionID) === prompt.id) return
      lastPrompt.set(event.sessionID, prompt.id)
      active.add(event.sessionID)
      const { session, identity } = await eventIdentity(event.sessionID)
      const result = await evaluate({
        ...identity,
        hook_event_name: "UserPromptSubmit",
        prompt_id: prompt.id,
        ...captureNative("context", event, session),
      }, enforce)
      if (result.context) event.system.push({ type: "text", text: result.context })
    })
    await ctx.tool.hook("execute.before", async (event) => {
      const { session, identity } = await eventIdentity(event.sessionID)
      const result = await evaluate({
        ...identity,
        hook_event_name: "PreToolUse",
        tool_name: event.tool, tool_input: event.input,
        ...captureNative("execute.before", event, session),
      }, enforce)
      if (result.decision === "blocked" && enforce) {
        throw new Error(result.reason ?? "PM Task registration is required before this edit.")
      }
    })
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          if (event.type === "session.deleted") {
            lastPrompt.delete(event.data.sessionID)
            children.delete(event.data.sessionID)
            active.delete(event.data.sessionID)
            continue
          }
          if (event.type !== "session.execution.succeeded" && event.type !== "session.execution.failed"
              && event.type !== "session.execution.interrupted" && event.type !== "session.idle") continue
          const id = event.data.sessionID
          if (!active.delete(id)) continue
          const { session, identity } = await eventIdentity(id)
          await evaluate({
            ...identity,
            hook_event_name: "Stop",
            ...captureNative("event", event, session),
          }, enforce)
        }
      } catch {
        if (!controller.signal.aborted) console.error("PM Task checkpoint subscription stopped.")
      }
    })()
    return () => controller.abort()
  },
})
