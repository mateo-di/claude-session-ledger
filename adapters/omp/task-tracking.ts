import { spawnSync } from "node:child_process"
import { fileURLToPath } from "node:url"

const script = fileURLToPath(new URL("../../hooks/task-tracking.py", import.meta.url))

type Context = {
  cwd: string
  agent?: { kind?: string; id?: string }
  sessionManager?: { getSessionId(): string }
}

type Event = { reason?: string; toolName?: string; input?: Record<string, unknown> }
type Result = { context?: string; decision?: string; reason?: string }
type Extension = { on(event: string, handler: (event: Event, context: Context) => unknown): void }

export function registerTaskTracking(pi: Extension, enforce: boolean, client: "omp" | "pi" = "omp"): void {
  function evaluate(kind: string, ctx: Context, event?: Event): Result {
    const args = ["-I", script, "--client", client]
    if (enforce) args.push("--enforce")
    const result = spawnSync("python3", args, {
      input: JSON.stringify({
        hook_event_name: kind,
        cwd: ctx.cwd,
        session_id: ctx.sessionManager?.getSessionId(),
        is_subagent: ctx.agent?.kind === "sub",
        agent_id: ctx.agent?.kind === "sub" ? ctx.agent.id : undefined,
        tool_name: event?.toolName,
        tool_input: event?.input,
      }),
      encoding: "utf8",
      timeout: 4000,
      maxBuffer: 16384,
    })
    if (result.status !== 0 || !result.stdout) return {}
    try {
      return JSON.parse(result.stdout) as Result
    } catch {
      return {}
    }
  }

  pi.on("session_start", (_event, ctx) => { evaluate("SessionStart", ctx) })
  pi.on("before_agent_start", (_event, ctx) => {
    const { context } = evaluate("UserPromptSubmit", ctx)
    if (context) return { message: { customType: "pm-task-tracking", content: context, display: false } }
  })
  pi.on("tool_call", (event, ctx) => {
    if (event.toolName !== "edit" && event.toolName !== "write" && event.toolName !== "ast_edit") return
    const result = evaluate("PreToolUse", ctx, event)
    if (result.decision === "blocked") return { block: true, reason: result.reason }
  })
  pi.on("agent_end", (_event, ctx) => { evaluate("Stop", ctx) })
}
