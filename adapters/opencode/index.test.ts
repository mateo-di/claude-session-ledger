import { EventEmitter } from "node:events"
import { expect, mock, test } from "bun:test"

type Payload = { hook_event_name: string; session_id: string; agent_id?: string; parent_agent_id?: string; parent_unknown?: boolean; cwd?: string; launch_id?: string }
const payloads: Payload[] = []
const bound = new Map([["root", "PM-1"]])
const launches = new Map<string, string>()

mock.module("@opencode/plugin", () => ({ Plugin: { define: (plugin: unknown) => plugin } }))
mock.module("node:child_process", () => ({
  spawn() {
    const child = new EventEmitter()
    const stdout = Object.assign(new EventEmitter(), { setEncoding() {} })
    return Object.assign(child, {
      stdout,
      stdin: Object.assign(new EventEmitter(), {
        end(raw: string) {
          const payload: Payload = JSON.parse(raw)
          payloads.push(payload)
          const actor = payload.agent_id ?? payload.session_id
          let result = {}
          if (payload.hook_event_name === "PrepareWorker" && bound.has(actor)) {
            const launch_id = `launch-${payloads.length}`
            launches.set(launch_id, bound.get(actor)!)
            result = { decision: "observe", route: "worker_prepared", launch_id, enforcing: true }
          } else if (payload.hook_event_name === "PrepareWorker") {
            result = { decision: "blocked", reason: "Bind the parent task first" }
          } else if (payload.hook_event_name === "SubagentStart" && payload.launch_id && launches.has(payload.launch_id)) {
            bound.set(actor, launches.get(payload.launch_id)!)
            launches.delete(payload.launch_id)
            result = { route: "worker_launch" }
          } else if (payload.hook_event_name === "CancelWorker" && payload.launch_id) {
            launches.delete(payload.launch_id)
          } else if (payload.hook_event_name === "PreToolUse" && payload.parent_unknown && payload.cwd) {
            result = { decision: "blocked", reason: "Unverified ancestor" }
          }
          queueMicrotask(() => {
            stdout.emit("data", JSON.stringify(result))
            child.emit("close", 0)
          })
        },
      }),
    })
  },
}))

test("native tool handoff links the exact worker to the original task and preserves verified ancestry", async () => {
  const { default: plugin } = await import("./index")
  type Session = { parentID?: string; fork?: object; location: { directory: string } }
  const location = { directory: "/fixture" }
  const sessions = new Map<string, Session>([
    ["root", { location }],
    ["worker", { parentID: "root", location }],
    ["sibling", { parentID: "root", location }],
    ["nested", { parentID: "worker", location }],
    ["fork", { fork: {}, location }],
    ["unbound", { location }],
  ])
  let emit!: (event: unknown) => void
  let end!: () => void
  const stream = new ReadableStream({
    start(controller) {
      emit = (event) => controller.enqueue(event)
      end = () => controller.close()
    },
  })
  const tool = {
    async execute(
      input: { child: string; switchGoal?: boolean; sessionID?: string },
      context: { sessionID: string; progress: (metadata: object) => Promise<void> },
    ) {
      const native = { ...context }
      if (input.switchGoal) bound.set(native.sessionID, "PM-2")
      await native.progress({ sessionID: input.child, status: "running" })
      return { content: "Native handoff completed" }
    },
  }
  let beforeEdit!: (event: { sessionID: string; tool: string; input: object }) => Promise<void>
  const dispose = await plugin.setup({
    options: { enforce: true },
    session: {
      get: async ({ sessionID }: { sessionID: string }) => {
        const session = sessions.get(sessionID)
        if (!session) throw new Error("Session unavailable")
        return session
      },
      hook: async () => {},
    },
    tool: {
      hook: async (_name: string, callback: typeof beforeEdit) => { beforeEdit = callback },
      transform: async (callback: (editor: { update: (id: string, transform: (info: typeof tool) => void) => void }) => void) => {
        callback({ update: (id, transform) => {
          expect(id).toBe("subagent")
          transform(tool)
        } })
      },
    },
    event: { subscribe: () => stream },
  } as never)
  const edit = (sessionID: string) => beforeEdit({ sessionID, tool: "write", input: { filePath: "check.txt" } })
  try {
    const progress = mock(async () => {})
    await expect(tool.execute({ child: "worker" }, { sessionID: "unbound", progress }))
      .rejects.toThrow("Bind the parent task first")
    expect(progress).not.toHaveBeenCalled()
    await tool.execute({ child: "worker", switchGoal: true }, { sessionID: "root", progress })
    expect(progress).toHaveBeenCalledTimes(1)
    expect(bound.get("root")).toBe("PM-2")
    expect(bound.get("worker")).toBe("PM-1")
    expect(bound.has("sibling")).toBe(false)

    await tool.execute({ child: "sibling", sessionID: "sibling" }, { sessionID: "root", progress })
    expect(bound.has("sibling")).toBe(false)
    await tool.execute({ child: "nested" }, { sessionID: "worker", progress })
    expect(bound.get("nested")).toBe("PM-1")
    expect(payloads.at(-1)).toMatchObject({
      hook_event_name: "SubagentStart", session_id: "root", agent_id: "nested", parent_agent_id: "worker",
    })

    await edit("worker")
    expect(payloads.at(-1)).toMatchObject({ session_id: "root", agent_id: "worker" })
    sessions.delete("worker")
    await expect(edit("worker")).rejects.toThrow("Unverified ancestor")
    expect(payloads.at(-1)).toMatchObject({ parent_unknown: true, cwd: location.directory })

    emit({ type: "session.created", data: { sessionID: "sibling", parentID: "unrelated", location } })
    emit({ type: "session.forked", data: { sessionID: "fork", parentID: "root" } })
    await new Promise((resolve) => setImmediate(resolve))
    await expect(edit("sibling")).rejects.toThrow("Unverified ancestor")
    await edit("fork")
    expect(payloads.at(-1)).toMatchObject({ hook_event_name: "PreToolUse", session_id: "fork" })
    expect(payloads.at(-1)?.agent_id).toBeUndefined()
  } finally {
    end()
    dispose?.()
  }
})
