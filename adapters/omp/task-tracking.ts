import { spawnSync } from "node:child_process"
import { fileURLToPath } from "node:url"

const script = fileURLToPath(new URL("../../bin/pm-hook", import.meta.url))

type Context = {
  cwd: string
  agent?: { kind?: string; id?: string; parentId?: string }
  sessionManager?: {
    getSessionId(): string
    getSessionFile?(): string | undefined
    getHeader?(): { forkTrigger?: string; parentSession?: string } | undefined
  }
}

type Event = { reason?: string; toolName?: string; input?: Record<string, unknown> }
type Result = { context?: string; decision?: string; reason?: string }
type Extension = { on(event: string, handler: (event: Event, context: Context) => unknown): void }

type Binding = { session_id: string; agent_id?: string; parent_agent_id?: string; file?: string }
// omp rebinds the extension for each child. Its parentId names an agent, not a session.
const liveAgents = new Map<string, Map<string, Binding>>()

function captureNative(native: unknown, ctx: Context): { native?: unknown } {
  if (!process.env.PM_HOOK_CAPTURE_DIR) return {}
  let payload: unknown = { event: native, agent: ctx.agent }
  try {
    JSON.stringify(payload)
  } catch {
    payload = "<unserializable>"
  }
  return { native: payload }
}

export function registerTaskTracking(pi: Extension, enforce: boolean, client: "omp" | "pi" = "omp"): void {
  function evaluate(kind: string, ctx: Context, event?: Event, native?: unknown): Result {
    const args = ["-IS", script, "--client", client]
    const session = ctx.sessionManager?.getSessionId()
    const child = ctx.agent?.kind === "sub"
    const binding = session && ctx.agent?.id ? liveAgents.get(ctx.agent.id)?.get(session) : undefined
    if (enforce) args.push("--enforce")
    const result = spawnSync("python3", args, {
      input: JSON.stringify({
        hook_event_name: kind,
        cwd: ctx.cwd,
        session_id: binding?.session_id ?? session,
        is_subagent: child,
        agent_id: child ? ctx.agent?.id : undefined,
        parent_agent_id: binding?.parent_agent_id,
        parent_unknown: child && !binding,
        tool_name: event?.toolName,
        tool_input: event?.input,
        ...captureNative(native, ctx),
      }),
      encoding: "utf8",
      timeout: kind === "SessionEnd" ? 1500 : 4000,
      maxBuffer: 16384,
    })
    if (result.status !== 0 || !result.stdout) return {}
    try {
      return JSON.parse(result.stdout) as Result
    } catch {
      return {}
    }
  }

  pi.on("session_start", (event, ctx) => {
    const session = ctx.sessionManager?.getSessionId()
    const agent = ctx.agent
    if (client === "omp" && agent?.id && session) {
      const file = ctx.sessionManager?.getSessionFile?.()
      const header = ctx.sessionManager?.getHeader?.()
      const bindings = liveAgents.get(agent.id) ?? new Map<string, Binding>()
      bindings.delete(session)
      const parents = agent.parentId ? liveAgents.get(agent.parentId) : undefined
      const matches = parents && header?.forkTrigger === "task" && header.parentSession
        ? [...parents.values()].filter(binding => binding.file === header.parentSession) : []
      const parent = matches.length === 1 ? matches[0] : undefined
      if (agent.kind === "main") {
        bindings.set(session, { session_id: session, file })
      } else if (agent.kind === "sub" && parent) {
        bindings.set(session, {
          session_id: parent.session_id,
          file,
          agent_id: agent.id,
          parent_agent_id: parent.agent_id ?? parent.session_id,
        })
      }
      if (bindings.size) liveAgents.set(agent.id, bindings)
      else liveAgents.delete(agent.id)
      if (bindings.has(session) && agent.kind === "sub") evaluate("SubagentStart", ctx)
    }
    evaluate("SessionStart", ctx, undefined, event)
  })
  pi.on("before_agent_start", (event, ctx) => {
    const { context } = evaluate("UserPromptSubmit", ctx, undefined, event)
    if (context) return { message: { customType: "pm-task-tracking", content: context, display: false } }
  })
  pi.on("tool_call", (event, ctx) => {
    if (event.toolName !== "edit" && event.toolName !== "write" && event.toolName !== "ast_edit") return
    const result = evaluate("PreToolUse", ctx, event, event)
    if (result.decision === "blocked") return { block: true, reason: result.reason }
  })
  pi.on(client === "pi" ? "agent_settled" : "session_stop", (event, ctx) => {
    evaluate("Stop", ctx, undefined, event)
  })
  pi.on("session_shutdown", (event, ctx) => {
    evaluate("SessionEnd", ctx, undefined, event)
    const session = ctx.sessionManager?.getSessionId()
    if (client === "omp" && ctx.agent?.id && session) {
      const bindings = liveAgents.get(ctx.agent.id)
      bindings?.delete(session)
      if (!bindings?.size) liveAgents.delete(ctx.agent.id)
    }
  })
}
