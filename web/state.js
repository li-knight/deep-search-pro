const STORAGE_KEY = "deep-search-pro.console.v1";

export const ROLE_DEFINITIONS = {
  main: {
    label: "Main Agent",
    purpose: "Orchestrates research and produces the final response.",
  },
  network: {
    label: "Network Search",
    purpose: "Finds current public information through Tavily.",
  },
  database: {
    label: "Database Query",
    purpose: "Inspects MySQL tables and executes database queries.",
  },
  knowledge: {
    label: "Knowledge Base",
    purpose: "Queries configured RAGFlow knowledge assistants.",
  },
  weather: {
    label: "Weather Query",
    purpose: "Queries real-time weather for Chinese cities via QWeather.",
  },
  files: {
    label: "Report / Files",
    purpose: "Generates Markdown, PDF, and other task artifacts.",
  },
};

const TERMINAL_EVENTS = new Set(["run_completed", "run_failed"]);
const ACTIVE_EVENTS = new Set([
  "agent_started",
  "tool_started",
  "model_started",
  "retrieval_started",
  "report_started",
  "plan_updated",
]);
const COMPLETED_EVENTS = new Set([
  "agent_completed",
  "tool_completed",
  "model_completed",
  "retrieval_completed",
  "report_completed",
]);
const FAILED_EVENTS = new Set([
  "agent_failed",
  "tool_failed",
  "model_failed",
  "retrieval_failed",
  "report_failed",
]);
const START_EVENT_FOR_TERMINAL_EVENT = {
  run_completed: "run_started",
  run_failed: "run_started",
  agent_completed: "agent_started",
  agent_failed: "agent_started",
  model_completed: "model_started",
  model_failed: "model_started",
  tool_completed: "tool_started",
  tool_failed: "tool_started",
  retrieval_completed: "retrieval_started",
  retrieval_failed: "retrieval_started",
  report_completed: "report_started",
  report_failed: "report_started",
};

function createRoles() {
  return Object.fromEntries(Object.keys(ROLE_DEFINITIONS).map((id) => [
    id,
    {
      id,
      status: "idle",
      lastEvent: null,
      count: 0,
      observed: false,
    },
  ]));
}

function readPersisted() {
  try {
    const value = JSON.parse(localStorage.getItem(STORAGE_KEY));
    return value && typeof value === "object" ? value : {};
  } catch {
    return {};
  }
}

function persistable(snapshot) {
  return {
    threadId: snapshot.threadId,
    runId: snapshot.runId,
    outputPath: snapshot.outputPath,
    lastSequence: snapshot.lastSequence,
  };
}

function eventKey(event) {
  return event.event_id
    || `${event.run_id || "run"}:${event.sequence || 0}:${event.event || event.type}`;
}

function lifecycleId(event) {
  return event.tool_call_id || event.entity_id || null;
}

function replaceLifecycleStart(events, event) {
  const startEvent = START_EVENT_FOR_TERMINAL_EVENT[event.event];
  const id = lifecycleId(event);
  if (!startEvent || !id) return false;

  for (let index = events.length - 1; index >= 0; index -= 1) {
    const candidate = events[index];
    if (
      candidate.event === startEvent
      && candidate.run_id === event.run_id
      && lifecycleId(candidate) === id
    ) {
      events.splice(index, 1, {
        ...event,
        input: event.input ?? candidate.input ?? null,
        started_at: event.started_at ?? candidate.started_at ?? candidate.timestamp,
      });
      return true;
    }
  }
  return false;
}

function containsAny(value, terms) {
  const text = String(value || "").toLocaleLowerCase();
  return terms.some((term) => text.includes(term));
}

export function roleForEvent(event) {
  const name = event.name || event.data?.assistant_name || event.data?.tool_name || "";
  const nodeType = event.node_type;

  if (event.event === "run_started" || TERMINAL_EVENTS.has(event.event)) {
    return "main";
  }
  if (event.event === "plan_updated") {
    return "main";                        // 计划是主智能体自己的行为
  }
  if (event.event?.startsWith("report_")) {
    return "files";
  }
  if (nodeType === "agent") {
    if (containsAny(name, ["网络", "network", "tavily"])) return "network";
    if (containsAny(name, ["数据库", "database", "mysql", "sql"])) return "database";
    if (containsAny(name, ["ragflow", "知识", "knowledge"])) return "knowledge";
    if (containsAny(name, ["天气", "weather"])) return "weather";
  }
  if (nodeType === "tool") {
    if (containsAny(name, ["markdown", "pdf", "文档生成", "转pdf"])) return "files";
    if (containsAny(name, ["网络", "internet", "tavily"])) return "network";
    if (containsAny(name, ["数据库", "mysql", "sql", "table"])) return "database";
    if (containsAny(name, ["ragflow", "知识", "retriev"])) return "knowledge";
    if (containsAny(name, ["天气", "weather"])) return "weather";
  }
  return null;
}

function eventStatus(event) {
  if (FAILED_EVENTS.has(event.event) || event.event === "run_failed") {
    return "failed";
  }
  if (COMPLETED_EVENTS.has(event.event) || event.event === "run_completed") {
    return "completed";
  }
  if (ACTIVE_EVENTS.has(event.event) || event.event === "run_started") {
    return "active";
  }
  return event.status === "running" ? "active" : event.status || "unknown";
}

function outputPathFrom(event) {
  if (event.event !== "session_created") return null;
  return event.output?.path || event.data?.path || null;
}

function initialSnapshot(selection = {}) {
  const persisted = readPersisted();
  const explicitSelection = Boolean(selection.threadId || selection.runId);
  const threadId = selection.threadId || persisted.threadId || crypto.randomUUID();
  const runId = selection.runId || (selection.threadId ? null : persisted.runId) || null;
  const samePersistedRun = runId && runId === persisted.runId;
  return {
    threadId,
    runId,
    outputPath: samePersistedRun ? persisted.outputPath || null : null,
    lastSequence: !explicitSelection && Number.isInteger(persisted.lastSequence)
      ? persisted.lastSequence
      : 0,
    taskStatus: runId ? "restoring" : "idle",
    connection: "idle",
    query: "",
    events: [],
    rawTraceEvents: [],
    rawMessages: [],
    clientErrors: [],
    roles: createRoles(),
    startedAt: null,
    endedAt: null,
    finalOutput: null,
    files: [],
  };
}

export class ConsoleStore {
  constructor(selection = {}) {
    this.snapshot = initialSnapshot(selection);
    this.listeners = new Set();
    this.eventIds = new Set();
    this.persist();
  }

  subscribe(listener) {
    this.listeners.add(listener);
    listener(this.snapshot);
    return () => this.listeners.delete(listener);
  }

  emit() {
    this.persist();
    for (const listener of this.listeners) {
      listener(this.snapshot);
    }
  }

  persist() {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(persistable(this.snapshot)));
  }

  patch(values) {
    Object.assign(this.snapshot, values);
    this.emit();
  }

  setConnection(connection) {
    this.patch({ connection });
  }

  setTaskStatus(taskStatus) {
    this.patch({ taskStatus });
  }

  beginRun({ query, threadId, runId }) {
    this.eventIds.clear();
    this.snapshot = {
      ...this.snapshot,
      threadId,
      runId,
      lastSequence: 0,
      outputPath: null,
      taskStatus: "starting",
      query,
      events: [],
      rawTraceEvents: [],
      rawMessages: [],
      clientErrors: [],
      roles: createRoles(),
      startedAt: null,
      endedAt: null,
      finalOutput: null,
      files: [],
    };
    this.emit();
  }

  newSession() {
    this.eventIds.clear();
    this.snapshot = {
      ...initialSnapshot(),
      threadId: crypto.randomUUID(),
      runId: null,
      outputPath: null,
      lastSequence: 0,
      taskStatus: "idle",
    };
    this.emit();
  }

  prepareRestore() {
    this.eventIds.clear();
    this.snapshot.events = [];
    this.snapshot.rawTraceEvents = [];
    this.snapshot.rawMessages = [];
    this.snapshot.roles = createRoles();
    this.snapshot.startedAt = null;
    this.snapshot.endedAt = null;
    this.snapshot.finalOutput = null;
    this.snapshot.lastSequence = 0;
    this.emit();
  }

  addRawMessage(message) {
    this.snapshot.rawMessages.push({
      receivedAt: new Date().toISOString(),
      payload: message,
    });
    if (this.snapshot.rawMessages.length > 500) {
      this.snapshot.rawMessages.shift();
    }
    this.emit();
  }

  addClientError(message, source = "client") {
    this.snapshot.clientErrors.push({
      source,
      message: String(message),
      timestamp: new Date().toISOString(),
    });
    if (this.snapshot.clientErrors.length > 50) {
      this.snapshot.clientErrors.shift();
    }
    this.emit();
  }

  addEvent(event) {
    if (!event || typeof event !== "object" || !event.event) {
      return false;
    }
    const key = eventKey(event);
    if (this.eventIds.has(key)) {
      return false;
    }
    this.eventIds.add(key);
    this.snapshot.rawTraceEvents.push(event);
    this.snapshot.rawTraceEvents.sort(
      (a, b) => (a.sequence || 0) - (b.sequence || 0),
    );
    if (!replaceLifecycleStart(this.snapshot.events, event)) {
      this.snapshot.events.push(event);
    }
    this.snapshot.events.sort((a, b) => (a.sequence || 0) - (b.sequence || 0));
    this.snapshot.lastSequence = Math.max(
      this.snapshot.lastSequence,
      Number(event.sequence) || 0,
    );

    if (event.event === "run_started") {
      this.snapshot.taskStatus = "running";
      this.snapshot.startedAt = event.started_at || event.timestamp || new Date().toISOString();
      this.snapshot.query = event.input?.query || this.snapshot.query;
    }

    const path = outputPathFrom(event);
    if (path) {
      this.snapshot.outputPath = path;
    }

    const roleId = roleForEvent(event);
    if (roleId) {
      const role = this.snapshot.roles[roleId];
      const firstStart = (
        (roleId === "main" && event.event === "run_started")
        || (event.node_type === "agent" && event.event === "agent_started")
        || (roleId === "files" && event.event === "tool_started")
      );
      role.observed = true;
      role.lastEvent = event;
      role.status = eventStatus(event);
      if (firstStart) {
        role.count += 1;
      }
    }

    if (event.event === "run_completed") {
      this.snapshot.taskStatus = "completed";
      this.snapshot.endedAt = event.ended_at || event.timestamp || new Date().toISOString();
      this.snapshot.finalOutput = event.output ?? event.data?.result ?? null;
      for (const [id, role] of Object.entries(this.snapshot.roles)) {
        if (id !== "main" && role.status === "active") {
          role.status = "waiting";
        }
      }
    }

    if (event.event === "run_failed") {
      this.snapshot.taskStatus = event.status === "cancelled" ? "cancelled" : "failed";
      this.snapshot.endedAt = event.ended_at || event.timestamp || new Date().toISOString();
      for (const [id, role] of Object.entries(this.snapshot.roles)) {
        if (id !== "main" && role.status === "active") {
          role.status = "waiting";
        }
      }
    }

    this.emit();
    return true;
  }

  setFiles(files) {
    this.patch({ files: Array.isArray(files) ? files : [] });
  }
}

export function isTerminalStatus(status) {
  return ["completed", "failed", "cancelled"].includes(status);
}
