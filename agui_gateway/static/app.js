// Minimal AG-UI client for the Ghost X2 gateway. No dependencies.
// A run is one POST of an AG-UI RunAgentInput to /agui/{agent}; the response is a stream of
// AG-UI events (SSE "data:" lines), rendered here as chat, a state panel and a raw event log.
// All text from the server is inserted with textContent, never as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
const els = {
  agent: $("agent"), token: $("token"), views: $("views"), transcript: $("transcript"),
  composer: $("composer"), message: $("message"), send: $("send"), state: $("state"),
  log: $("log"), clearLog: $("clear-log"), dot: document.querySelector(".dot"),
  tokenField: $("token-field"), who: $("who"), whoName: $("who-name"), signout: $("signout"),
};

// Signed-in session (password login) or nothing; the token field is for local/script use.
let session = { login_enabled: false, user: "" };

const store = {
  get(key) { try { return sessionStorage.getItem(key) || ""; } catch { return ""; } },
  set(key, value) { try { sessionStorage.setItem(key, value); } catch { /* private mode */ } },
};
const uid = (p) => `${p}_${(crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2))}`;

const threads = {};   // agent -> { threadId, messages: [{id, role, content}] }
function thread(agent) {
  if (!threads[agent]) threads[agent] = { threadId: uid("thread"), messages: [] };
  return threads[agent];
}

let busy = false;

// ---- rendering -------------------------------------------------------------

function bubble(kind, text, meta) {
  const note = els.transcript.querySelector(".empty-note");
  if (note) note.remove();
  const li = document.createElement("li");
  li.className = `msg ${kind}`;
  if (meta) {
    const m = document.createElement("span");
    m.className = "meta";
    m.textContent = meta;
    li.appendChild(m);
  }
  const body = document.createElement("span");
  body.textContent = text;
  li.appendChild(body);
  els.transcript.appendChild(li);
  els.transcript.scrollTop = els.transcript.scrollHeight;
  return body;
}

function emptyNote() {
  els.transcript.replaceChildren();
  const li = document.createElement("li");
  li.className = "empty-note";
  li.textContent = els.agent.value === "finance"
    ? "Pick a view above, or ask a question about the books in plain English."
    : els.agent.value === "crm"
      ? "Pick a view above, or type one, e.g. contacts brand=kegeldoc stage=trialing, contact email=someone@example.com, or audience brand=routinelab stages=checkout_started,lead for a retargeting file."
      : "Pick a view above, or type one, e.g. funnel_health day=yesterday.";
  els.transcript.appendChild(li);
}

function logEvent(evt) {
  const li = document.createElement("li");
  const t = document.createElement("span");
  t.className = "t" + (evt.type === "RUN_ERROR" ? " err" : "");
  t.textContent = evt.type;
  const d = document.createElement("span");
  d.className = "d";
  const { type, ...rest } = evt;
  d.textContent = JSON.stringify(rest);
  d.title = d.textContent;
  li.append(t, d);
  els.log.appendChild(li);
  els.log.scrollTop = els.log.scrollHeight;
}

function renderValue(td, value) {
  if (typeof value === "boolean") {
    td.textContent = String(value);
    td.className = value ? "true" : "false";
  } else if (value !== null && typeof value === "object") {
    td.textContent = JSON.stringify(value, null, 1);
  } else {
    td.textContent = value === null || value === "" ? "—" : String(value);
  }
}

function renderState(snapshot) {
  els.state.classList.remove("empty");
  const data = snapshot && snapshot.data;
  const table = document.createElement("table");
  const rows = [["agent", snapshot.agent], ["view", snapshot.view], ["read_only", snapshot.read_only]];
  if (data && typeof data === "object" && !Array.isArray(data)) {
    for (const [k, v] of Object.entries(data)) rows.push([k, v]);
  } else {
    rows.push(["data", data]);
  }
  for (const [k, v] of rows) {
    const tr = document.createElement("tr");
    const a = document.createElement("td");
    const b = document.createElement("td");
    a.textContent = k;
    renderValue(b, v);
    tr.append(a, b);
    table.appendChild(tr);
  }
  els.state.replaceChildren(table);
}

function renderViews(views) {
  els.views.replaceChildren();
  for (const v of views) {
    if (v.name === "chat") continue;  // chat is free text, not a button
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = v.name.replace(/_/g, " ");
    b.title = v.description + (v.params.length ? ` (params: ${v.params.join(", ")})` : "");
    b.addEventListener("click", () => run({ view: v.name, label: `▸ ${v.name}` }));
    els.views.appendChild(b);
  }
}

function viewsHint(text) {
  const s = document.createElement("span");
  s.className = "hint";
  s.textContent = text;
  els.views.replaceChildren(s);
}

// A retargeting preview carries a same-site download path; anything else is ignored.
function audienceLink(li, snap) {
  const data = snap && snap.view === "audience" ? snap.data : null;
  if (!li || !data || typeof data.download !== "string" || !data.download.startsWith("/export.csv?")) return;
  if (data.warning) {
    const w = document.createElement("span");
    w.className = "warning";
    w.textContent = `⚠ ${data.warning}`;
    li.appendChild(w);
  }
  const a = document.createElement("a");
  a.className = "download";
  a.href = data.download;
  a.download = data.filename || "";
  a.textContent = `Download CSV (${data.rows} hashed emails)`;
  li.appendChild(a);
}

// ---- AG-UI run -------------------------------------------------------------

async function* sse(response) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const frame = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const data = frame.split("\n").filter((l) => l.startsWith("data:"))
        .map((l) => l.slice(5).trimStart()).join("\n");
      if (data) yield JSON.parse(data);
    }
  }
}

async function run({ text = "", view = "", label = "", silent = false } = {}) {
  const token = els.token.value.trim();
  const agent = els.agent.value;
  if (!token && !session.user) {
    if (!silent) bubble("error", "Enter the gateway token (AGUI_GATEWAY_TOKEN) first.", "not sent");
    viewsHint("Enter the gateway token to load this agent's views.");
    return;
  }
  if (busy && !silent) return;
  const t = thread(agent);
  const input = { threadId: t.threadId, runId: uid("run"), state: {}, tools: [], context: [],
                  messages: [...t.messages], forwardedProps: view ? { view } : {} };
  if (text) {
    const msg = { id: uid("msg"), role: "user", content: text };
    input.messages.push(msg);
    if (!silent) t.messages.push(msg);
  }
  if (!silent) {
    bubble("user", label || text);
    busy = true;
    els.send.disabled = true;
  }

  let reply = null;
  let replyText = "";
  let snapshot = null;
  try {
    const response = await fetch(`/agui/${encodeURIComponent(agent)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "text/event-stream",
                 ...(token ? { "Authorization": `Bearer ${token}` } : {}) },
      body: JSON.stringify(input),
    });
    if (response.status === 401 && session.login_enabled && !token) {
      location.assign("/login?e=expired");
      return;
    }
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(`HTTP ${response.status}: ${detail.detail || response.statusText}`);
    }
    els.dot.classList.add("live");
    for await (const evt of sse(response)) {
      if (!silent) logEvent(evt);
      switch (evt.type) {
        case "STATE_SNAPSHOT":
          if (evt.snapshot && evt.snapshot.view === "help") {
            renderViews((evt.snapshot.data && evt.snapshot.data.views) || []);
            if (silent) return;
          }
          if (!silent) renderState(evt.snapshot);
          snapshot = evt.snapshot;
          break;
        case "TEXT_MESSAGE_START":
          if (!silent) reply = bubble("assistant", "", agent);
          break;
        case "TEXT_MESSAGE_CONTENT":
          replyText += evt.delta || "";
          if (reply) reply.textContent = replyText;
          break;
        case "TEXT_MESSAGE_END":
          if (!silent && replyText) {
            t.messages.push({ id: evt.messageId || uid("msg"), role: "assistant", content: replyText });
          }
          if (!silent && reply) audienceLink(reply.parentElement, snapshot);
          break;
        case "RUN_ERROR":
          if (!silent) bubble("error", evt.message || "run failed", `RUN_ERROR ${evt.code || ""}`.trim());
          break;
        default:
          break;
      }
    }
  } catch (err) {
    els.dot.classList.remove("live");
    if (silent) viewsHint(String(err.message || err));
    else bubble("error", String(err.message || err), "request failed");
  } finally {
    if (!silent) {
      busy = false;
      els.send.disabled = false;
      els.message.focus();
    }
  }
}

// ---- wiring ----------------------------------------------------------------

let tokenTimer = 0;
function loadViews() { run({ view: "help", silent: true }); }

els.token.value = store.get("agui_token");
els.agent.value = store.get("agui_agent") || "marketing";
els.token.addEventListener("input", () => {
  store.set("agui_token", els.token.value.trim());
  clearTimeout(tokenTimer);
  tokenTimer = setTimeout(loadViews, 400);
});
els.agent.addEventListener("change", () => {
  store.set("agui_agent", els.agent.value);
  emptyNote();
  els.state.classList.add("empty");
  els.state.textContent = "No run yet.";
  loadViews();
});
els.composer.addEventListener("submit", (e) => {
  e.preventDefault();
  const text = els.message.value.trim();
  if (!text) return;
  els.message.value = "";
  run({ text });
});
els.clearLog.addEventListener("click", () => els.log.replaceChildren());

els.signout.addEventListener("click", async () => {
  await fetch("/logout", { method: "POST" }).catch(() => {});
  location.assign("/login?e=out");
});

async function loadSession() {
  try {
    const r = await fetch("/session", { headers: { "Accept": "application/json" } });
    if (r.ok) session = await r.json();
  } catch { /* offline: stay in token mode */ }
  const signedIn = Boolean(session.user);
  els.who.hidden = !signedIn;
  els.tokenField.hidden = signedIn;
  els.whoName.textContent = signedIn ? `Signed in as ${session.user}` : "";
}

emptyNote();
loadSession().then(loadViews);
