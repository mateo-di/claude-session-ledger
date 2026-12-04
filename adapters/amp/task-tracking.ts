import { spawnSync } from "node:child_process"
import { homedir } from "node:os"
import { join } from "node:path"
import type { PluginAPI } from "@ampcode/plugin"

const hook = join(homedir(), ".local/share/dotfiles-plugins/claude-session-ledger-pilot/hooks/task-tracking.py")
const edits = new Set(["apply_patch", "edit_file", "create_file", "write_file", "undo_edit"])
type Result = { decision?: string; context?: string; reason?: string }

export default function pmTaskTracking(amp: PluginAPI) {
  const root = amp.system.workspaceRoot
  if (!root || amp.system.executor.kind === "remote") return
  const cwd = amp.helpers.filePathFromURI(root)
  if (!cwd) return

  function evaluate(kind: string, id: string, tool?: object): Result {
    const result = spawnSync("python3", ["-I", hook, "--client", "amp", "--enforce"], {
      input: JSON.stringify({ hook_event_name: kind, session_id: id, cwd, ...tool }),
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

  amp.on("session.start", (event) => {
    evaluate("SessionStart", event.thread.id)
  })
  amp.on("agent.start", (_event, ctx) => {
    if (!ctx.thread) return
    const { context } = evaluate("UserPromptSubmit", ctx.thread.id)
    if (context) return { message: { content: context, display: false } }
  })
  amp.on("tool.call", (event) => {
    const files = amp.helpers.filesModifiedByToolCall(event)
    if (!files?.length && !edits.has(event.tool)) return { action: "allow" }
    const paths = files?.map((file) => amp.helpers.filePathFromURI(file)) ?? []
    const result = evaluate("PreToolUse", event.thread.id, {
      tool_name: "native_edit",
      tool_input: { paths },
    })
    if (result.decision === "blocked") {
      return { action: "reject-and-continue", message: result.reason ?? "PM task required before editing." }
    }
    return { action: "allow" }
  })
  amp.on("agent.end", (_event, ctx) => {
    if (ctx.thread) evaluate("Stop", ctx.thread.id)
  })
}
