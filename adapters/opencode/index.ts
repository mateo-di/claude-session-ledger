import { spawn } from "node:child_process"
import { fileURLToPath } from "node:url"
import { Plugin } from "@opencode/plugin"

const script = fileURLToPath(new URL("../../bin/pm-hook", import.meta.url))
type Result = { decision?: string; reason?: string; context?: string; route?: string; launch_id?: string; enforcing?: boolean }
type Session = { parentID?: string; fork?: object; location?: { directory?: string } }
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
    type SessionID = Parameters<typeof ctx.session.get>[0]["sessionID"]
    const lastPrompt = new Map<string, string>()
    const active = new Set<string>()
    const parents = new Map<string, string | null | false>()
    const locations = new Map<string, string>()

    function recordParent(id: string, parent: string | null) {
      const known = parents.get(id)
      if (known !== undefined && known !== parent) {
        parents.set(id, false)
        return false
      }
      parents.set(id, parent)
      return true
    }

    async function eventIdentity(sessionID: SessionID) {
      let session: Session | null = null
      try {
        session = (await ctx.session.get({ sessionID })) as Session
        if (session.location?.directory) locations.set(String(sessionID), session.location.directory)
        const parentID = session.fork ? null : session.parentID ?? null
        let root = String(sessionID)
        if (!recordParent(root, parentID)) throw new Error("Conflicting session parent")
        const seen = new Set([root])
        let ancestor = parentID
        while (ancestor) {
          if (seen.has(ancestor) || seen.size >= 32) throw new Error("Invalid parent chain")
          seen.add(ancestor)
          root = ancestor
          const parent = (await ctx.session.get({ sessionID: ancestor as SessionID })) as Session
          ancestor = parent.fork ? null : parent.parentID ?? null
          if (!recordParent(root, ancestor)) throw new Error("Conflicting session parent")
        }
        return {
          session,
          identity: {
            session_id: root,
            cwd: session.location?.directory,
            ...(parentID ? { agent_id: String(sessionID), parent_agent_id: parentID } : {}),
          },
        }
      } catch {
        return {
          session,
          identity: { session_id: String(sessionID), cwd: session?.location?.directory ?? locations.get(String(sessionID)), parent_unknown: true },
        }
      }
    }

    await ctx.tool.transform((editor) => {
      editor.update("subagent", (tool) => {
        const execute = tool.execute
        tool.execute = async (input, context) => {
          if (input && typeof input === "object" && "sessionID" in input && input.sessionID) {
            return execute(input, context)
          }
          const { identity } = await eventIdentity(context.sessionID)
          const prepared = await evaluate({ ...identity, hook_event_name: "PrepareWorker" }, enforce)
          if (prepared.decision === "blocked"
              || (enforce && (prepared.decision !== "observe" || !prepared.route || prepared.route === "unavailable"))) {
            throw new Error(prepared.reason ?? "PM Flow could not verify the delegation context.")
          }
          if (!prepared.launch_id) return execute(input, context)
          let linked = false
          const forwarded = Object.defineProperties({}, {
            ...Object.getOwnPropertyDescriptors(context),
            progress: {
              enumerable: true,
              value: async (metadata: Record<string, unknown>) => {
                if (!linked && metadata.status === "running" && typeof metadata.sessionID === "string") {
                  const { identity: child } = await eventIdentity(metadata.sessionID as SessionID)
                  if (child.parent_agent_id === String(context.sessionID)) {
                    const result = await evaluate({
                      ...child, hook_event_name: "SubagentStart", launch_id: prepared.launch_id,
                    }, enforce)
                    linked = result.route === "worker_launch"
                  }
                  if (!linked && prepared.enforcing) throw new Error("PM Flow could not preserve the worker's original task.")
                }
                await context.progress(metadata)
              },
            },
          }) as typeof context
          try {
            return await execute(input, forwarded)
          } finally {
            if (!linked) await evaluate({ ...identity, hook_event_name: "CancelWorker", launch_id: prepared.launch_id }, enforce)
          }
        }
      })
    })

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
    async function checkpoint(sessionID: SessionID, event: unknown) {
      const { session, identity } = await eventIdentity(sessionID)
      await evaluate({
        ...identity, hook_event_name: "Stop",
        ...captureNative("event", event, session),
      }, enforce)
    }

    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          if (event.type === "session.created") {
            const { sessionID, parentID, location } = event.data
            recordParent(String(sessionID), parentID ? String(parentID) : null)
            if (location.directory) locations.set(String(sessionID), location.directory)
          } else if (event.type === "session.forked") {
            recordParent(String(event.data.sessionID), null)
          } else if (event.type === "session.deleted") {
            const id = String(event.data.sessionID)
            parents.delete(id)
            locations.delete(id)
            active.delete(id)
            lastPrompt.delete(id)
          } else if (event.type === "session.moved") {
            const id = String(event.data.sessionID)
            if (event.data.location.directory) locations.set(id, event.data.location.directory)
            else locations.delete(id)
          } else if (event.type === "session.execution.succeeded" || event.type === "session.execution.failed"
              || event.type === "session.execution.interrupted" || event.type === "session.idle") {
            if (!active.delete(event.data.sessionID)) continue
            void checkpoint(event.data.sessionID, event).catch(() => {
              console.error("PM Task checkpoint could not be recorded.")
            })
          }
        }
      } catch {
        if (!controller.signal.aborted) console.error("PM Task checkpoint subscription stopped.")
      }
    })()
    return () => controller.abort()
  },
})
