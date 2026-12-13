import { beforeEach, expect, mock, test } from "bun:test"
import { EventEmitter } from "node:events"
import { PassThrough } from "node:stream"
import { fileURLToPath } from "node:url"

const dispatcher = fileURLToPath(new URL("../bin/pm-hook", import.meta.url))
const commands = []
const requests = []
beforeEach(() => { commands.length = requests.length = 0 })

function expectCommands(client, enforce = true) {
  const expected = ["python3", "-IS", dispatcher, "--client", client]
  if (enforce) expected.push("--enforce")
  expect(commands.length).toBeGreaterThan(0)
  for (const command of commands.splice(0)) expect(command).toEqual(expected)
}

function respond(executable, args, input) {
  commands.push([executable, ...args])
  const payload = JSON.parse(input)
  requests.push({ ...payload, client: args[3] })
  if (payload.hook_event_name === "UserPromptSubmit") return JSON.stringify({ context: "Bound task" })
  if (payload.hook_event_name === "PreToolUse" && args.includes("--enforce")) {
    return JSON.stringify({ decision: "blocked", reason: "Bind a task" })
  }
  return "{}"
}

mock.module("@opencode/plugin", () => ({ Plugin: { define: plugin => plugin } }))
mock.module("node:child_process", () => ({
  spawnSync: (executable, args, { input }) => ({ status: 0, stdout: respond(executable, args, input) }),
  spawn(executable, args) {
    const child = new EventEmitter()
    child.stdout = new PassThrough()
    child.stdin = new EventEmitter()
    child.stdin.end = input => {
      child.stdout.end(respond(executable, args, input))
      child.emit("close", 0)
    }
    return child
  },
}))

const { default: plugin } = await import("../adapters/opencode/index.ts")
const { registerTaskTracking } = await import("../adapters/omp/task-tracking.ts")
const kinds = () => requests.map(request => request.hook_event_name)

async function openCode(enforce = true) {
  const hooks = {}
  const hook = (name, handler) => { hooks[name] = handler }
  const sessions = { root: {}, child: { parentID: "root" }, nested: { parentID: "child" }, lost: { parentID: "gone" } }
  let send
  const close = await plugin.setup({
    options: { enforce },
    session: {
      hook,
      get({ sessionID }) {
        if (!sessions[sessionID]) throw new Error("Unknown session")
        return { ...sessions[sessionID], location: { directory: "/workspace" } }
      },
    },
    tool: { hook, transform: callback => callback({ update: name => expect(name).toBe("subagent") }) },
    event: {
      async *subscribe({ signal }) {
        while (!signal.aborted) {
          const { event, done } = await new Promise(resolve => { send = resolve })
          yield event
          setImmediate(done)
        }
      },
    },
  })
  const emit = (type, sessionID) => new Promise(done => send({ event: { type, data: { sessionID } }, done }))
  return { hooks, emit, close }
}

test("OpenCode emits one context and one checkpoint per user prompt, even when idle follows", async () => {
  const { hooks, emit, close } = await openCode()
  for (const terminal of [
    "session.execution.succeeded", "session.execution.failed", "session.execution.interrupted", "session.idle",
  ]) {
    const event = { sessionID: "root", messages: [{ role: "user", id: terminal }, { role: "assistant" }], system: [] }
    await hooks.context(event)
    await hooks.context(event)
    expect(event.system).toEqual([{ type: "text", text: "Bound task" }])
    expect(kinds()).toEqual(["UserPromptSubmit"])
    expect(requests[0]).toMatchObject({ client: "opencode", session_id: "root", prompt_id: terminal })
    await emit(terminal, "root")
    expect(kinds()).toEqual(["UserPromptSubmit", "Stop"])
    await emit("session.idle", "root")
    expect(kinds()).toEqual(["UserPromptSubmit", "Stop"])
    requests.length = 0
  }
  close()
  expectCommands("opencode")
})

test("OpenCode verifies edit ancestry without inventing worker launches", async () => {
  const { hooks, close } = await openCode()
  for (const sessionID of ["child", "nested", "nested", "lost"]) {
    const call = hooks["execute.before"]({ sessionID, tool: "write", input: { path: "sample.txt" } })
    await expect(call).rejects.toThrow("Bind a task")
  }
  expect(kinds()).toEqual(["PreToolUse", "PreToolUse", "PreToolUse", "PreToolUse"])
  expect(requests[0]).toMatchObject({ session_id: "root", agent_id: "child", parent_agent_id: "root" })
  for (const request of requests.slice(1, 3)) {
    expect(request).toMatchObject({ session_id: "root", agent_id: "nested", parent_agent_id: "child" })
  }
  expect(requests.at(-1)).toMatchObject({ session_id: "lost", parent_unknown: true, cwd: "/workspace" })
  expect(requests.at(-1).agent_id).toBeUndefined()
  close()
  expectCommands("opencode")

  const observer = await openCode(false)
  await observer.hooks["execute.before"]({ sessionID: "root", tool: "write", input: { path: "sample.txt" } })
  observer.close()
  expectCommands("opencode", false)
})

function extension(client, enforce = true) {
  const hooks = {}
  registerTaskTracking({ on(name, handler) { hooks[name] = handler } }, enforce, client)
  return hooks
}

function context(id, parentId, parentSession) {
  return {
    cwd: "/workspace",
    agent: { id, parentId, kind: parentId ? "sub" : "main" },
    sessionManager: {
      getSessionId: () => id + "-session",
      getSessionFile: () => id + ".jsonl",
      getHeader: () => ({ forkTrigger: "task", parentSession }),
    },
  }
}

for (const [client, terminal] of [["pi", "agent_settled"], ["omp", "session_stop"]]) {
  test(client + " sends separate turn and session checkpoints", () => {
    const hooks = extension(client)
    const ctx = context("main")
    expect(hooks.agent_end).toBeUndefined()
    expect(hooks[client === "pi" ? "session_stop" : "agent_settled"]).toBeUndefined()
    hooks.session_start({}, ctx)
    expect(hooks.before_agent_start({}, ctx).message.content).toBe("Bound task")
    expect(hooks.tool_call({ toolName: "edit", input: { path: "sample.txt" } }, ctx))
      .toEqual({ block: true, reason: "Bind a task" })
    hooks[terminal]({}, ctx)
    hooks.session_shutdown({}, ctx)
    expect(kinds()).toEqual(["SessionStart", "UserPromptSubmit", "PreToolUse", "Stop", "SessionEnd"])
    expect(requests.every(request => request.client === client && request.session_id === "main-session")).toBe(true)
    expectCommands(client)

    const observer = extension(client, false)
    expect(observer.tool_call({ toolName: "edit", input: { path: "sample.txt" } }, ctx)).toBeUndefined()
    expectCommands(client, false)
  })
}

test("omp only inherits from a live agent with matching parent session metadata", () => {
  const root = context("root")
  const child = context("child", "root", "root.jsonl")
  const nested = context("nested", "child", "child.jsonl")
  for (const ctx of [root, child, nested]) extension("omp").session_start({}, ctx)
  expect(kinds()).toEqual(["SessionStart", "SubagentStart", "SessionStart", "SubagentStart", "SessionStart"])
  expect(requests[1]).toMatchObject({ session_id: "root-session", agent_id: "child", parent_agent_id: "root-session" })
  expect(requests[3]).toMatchObject({ session_id: "root-session", agent_id: "nested", parent_agent_id: "child" })
  extension("omp").session_shutdown({}, nested)
  expect(requests.at(-1)).toMatchObject({ hook_event_name: "SessionEnd", session_id: "root-session", agent_id: "nested" })
  for (const ctx of [
    context("unknown", "root", "wrong.jsonl"),
    context("late", "nested", "nested.jsonl"),
    context("child", "root"),
  ]) {
    requests.length = 0
    extension("omp").session_start({}, ctx)
    expect(kinds()).toEqual(["SessionStart"])
    expect(requests[0]).toMatchObject({ session_id: ctx.sessionManager.getSessionId(), parent_unknown: true })
  }
  for (const ctx of [child, root]) extension("omp").session_shutdown({}, ctx)
  expectCommands("omp")
})
