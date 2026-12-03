import { spawn } from "node:child_process"
import { fileURLToPath } from "node:url"
import { Plugin } from "@opencode/plugin"

const script = fileURLToPath(new URL("../../hooks/task-tracking.py", import.meta.url))
type Result = { decision?: string; reason?: string; context?: string }
type Session = { parentID?: string; location?: { directory?: string } }

function evaluate(payload: object, enforce: boolean): Promise<Result> {
  return new Promise((resolve) => {
    const args = ["-I", script, "--client", "opencode"]
    if (enforce) args.push("--enforce")
    const child = spawn("python3", args, { stdio: ["pipe", "pipe", "ignore"], timeout: 3000 })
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
    async function eventIdentity(sessionID: SessionInput["sessionID"]) {
      try {
        const session = (await ctx.session.get({ sessionID })) as Session
        return {
          session_id: String(sessionID),
          cwd: session.location?.directory,
          parent_unknown: Boolean(session.parentID),
        }
      } catch {
        return { session_id: String(sessionID), parent_unknown: true }
      }
    }

    await ctx.session.hook("context", async (event) => {
      const result = await evaluate({
        ...(await eventIdentity(event.sessionID)), hook_event_name: "UserPromptSubmit",
      }, enforce)
      if (result.context) event.system.push({ type: "text", text: result.context })
    })
    await ctx.tool.hook("execute.before", async (event) => {
      const result = await evaluate({
        ...(await eventIdentity(event.sessionID)), hook_event_name: "PreToolUse",
        tool_name: event.tool, tool_input: event.input,
      }, enforce)
      if (result.decision === "blocked" && enforce) {
        throw new Error(result.reason ?? "PM Task registration is required before this edit.")
      }
    })
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          if (event.type !== "session.execution.succeeded") continue
          await evaluate({
            ...(await eventIdentity(event.data.sessionID)), hook_event_name: "Stop",
          }, enforce)
        }
      } catch {
        if (!controller.signal.aborted) console.error("PM Task checkpoint subscription stopped.")
      }
    })()
    return () => controller.abort()
  },
})
