"use strict";
const byId = id => document.getElementById(id);
const meta = name => document.querySelector('meta[name="' + name + '"]').content;
const show = (id, text) => { byId(id).textContent = text; };
const money = amount => "$" + Number(amount).toFixed(6);
const stream = new EventSource("/events/" + meta("run-id"));
let finished = false;
let stopping = false;
let last = 0;

function append(event) {
  const row = document.createElement("li");
  row.className = event.kind + (event.status === "error" ? " error" : "");
  const time = document.createElement("time");
  time.dateTime = event.ts;
  time.textContent = new Date(event.ts).toLocaleTimeString([], {hour12:false});
  const kind = document.createElement("span");
  kind.className = "kind";
  kind.textContent = event.kind;
  const main = document.createElement("div");
  main.textContent = [event.tool, typeof event.step === "string" ? event.step : "", event.decision, event.status]
    .filter(Boolean).join(" · ") || event.thread_id || event.kind;
  const detail = document.createElement("span");
  detail.className = "detail";
  const output = event.output_summary;
  const evidence = output && (output.signals?.join(", ") ||
    (output.start && output.end && output.start + " → " + output.end));
  detail.textContent = [event.reason, evidence].filter(Boolean).join(" · ");
  main.append(detail);
  row.append(time, kind, main);
  byId("events").append(row);
  if (byId("events").childElementCount > 500) byId("events").firstElementChild.remove();
  if (byId("follow").checked) byId("feed").scrollTop = byId("feed").scrollHeight;
}

stream.onmessage = ({data}) => {
  const event = JSON.parse(data);
  if (event.seq <= last) return;
  last = event.seq;
  if (event.kind === "run_start") show("scenario", event.input.scenario);
  if (event.kind === "email_start") show("email", event.input.message_id);
  show("step", event.tool || event.decision || event.step || event.kind);
  show("cost", money(event.cost_usd_total));
  if (event.budget) {
    show("remaining", money(event.budget.usd_left) + " left");
    show("calls", event.budget.calls_left + " model calls");
    show("steps", event.budget.steps_left + " steps for this email");
  }
  append(event);
  if (event.kind === "run_end") {
    finished = true;
    stream.close();
    byId("kill").disabled = true;
    show("state", "Finished · " + event.status);
  } else if (!stopping) {
    show("state", "Live");
    byId("kill").disabled = false;
  }
};
stream.onerror = () => {
  if (!finished) { show("state", "Reconnecting"); byId("kill").disabled = true; }
};
byId("kill").onclick = async () => {
  stopping = true;
  byId("kill").disabled = true;
  show("state", "Stopping");
  try {
    const result = await fetch("/kill", {method:"POST", headers:{"X-Run-Token":meta("run-token")}});
    if (!result.ok) throw new Error();
  } catch {
    stopping = false;
    if (!finished) { show("state", "Stop request failed"); byId("kill").disabled = false; }
  }
};
