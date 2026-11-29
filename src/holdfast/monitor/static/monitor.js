"use strict";

const byId = id => document.getElementById(id);
const show = (id, value) => { byId(id).textContent = value; };
const meta = name => document.querySelector('meta[name="' + name + '"]').content;
const money = amount => "$" + Number(amount).toFixed(6);
const clock = new Intl.DateTimeFormat(undefined, {hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
const words = value => String(value || "").replace(/[_-]+/g, " ").toLowerCase();
const title = value => { const text = words(value); return text.charAt(0).toUpperCase() + text.slice(1); };
const plural = (count, singular) => count + " " + singular + (count === 1 ? "" : "s");

// Repeat each column once so the two photo strips loop without a visible seam.
for (const [id, photos] of [["reel-left", [3, 0, 4]], ["reel-right", [1, 2, 5]]]) {
  const reel = byId(id);
  for (const photo of [...photos, ...photos]) {
    reel.append(element("span", "photo photo-" + photo));
  }
}
const gallery = document.querySelector(".gallery");
const motionButton = byId("gallery-motion");
function setGalleryPaused(paused) {
  gallery.classList.toggle("paused", paused);
  motionButton.setAttribute("aria-label", paused ? "Play gallery animation" : "Pause gallery animation");
}
const motionPreference = window.matchMedia("(prefers-reduced-motion: reduce)");
setGalleryPaused(motionPreference.matches);
motionPreference.addEventListener("change", event => setGalleryPaused(event.matches));
motionButton.onclick = () => setGalleryPaused(!gallery.classList.contains("paused"));
motionButton.hidden = false;

const limit = 500;
const history = [];
const emails = new Map();
const filters = document.querySelectorAll("[data-filter]");
const bins = Array.from({length: 48}, () => byId("plot").appendChild(document.createElement("i")));
const runId = meta("run-id");
const recorded = meta("run-mode") === "recorded";
if (recorded) {
  byId("kill").hidden = true;
  document.querySelector(".environment").textContent = "Recorded scheduling run";
  document.querySelector(".control-link").textContent = "Run details";
  byId("controls").setAttribute("aria-label", "Run details");
}
const stream = new EventSource("/events/" + runId);
show("run-id", "Run " + runId.slice(0, 8));
byId("run-id").title = runId;
let latestEmail = null;
let selectedEmail = null;
let filter = "highlights";
let eventCount = 0;
let callCount = 0;
let lastSequence = 0;
const eventsPerPage = 6;
let pageAnchor = 0;
let pageLength = eventsPerPage;
let matchedEvents = [];
let firstEventIndex = 0;
let drawPending = false;
let finished = false;
let stopping = false;

const kindLabels = {
  run_start: "Run", run_end: "Run", email_start: "Email", decision: "Decision", outcome: "Outcome",
  tool_call: "Tool call", tool_result: "Result", llm_call: "Model call", verify: "Verify",
  policy_block: "Policy block", reconcile: "Reconcile", budget_stop: "Budget stop"
};
const outcomeLabels = {
  BOOKED_AND_REPLIED: "Booked and replied", BOOKED_DRAFTED: "Booked · draft saved",
  CLARIFICATION_SENT: "Clarification sent", ALTERNATIVES_PROPOSED: "Alternatives proposed",
  NOT_SCHEDULING: "No scheduling request", NEEDS_HUMAN: "Needs review", SKIPPED_DUPLICATE: "Duplicate skipped"
};
const outcomeLabel = code => outcomeLabels[code] || title(code);
const outcomeTone = code => {
  if (code === "BOOKED_AND_REPLIED") return "good";
  if (code === "NEEDS_HUMAN") return "alert";
  if (["CLARIFICATION_SENT", "ALTERNATIVES_PROPOSED", "BOOKED_DRAFTED"].includes(code)) return "amber";
  return "neutral";
};
function runStatus(status) {
  return ({ok: "Completed", killed: "Killed", budget_stop: "Budget stopped"})[status] || title(status) || "Finished";
}
function setStatus(text, tone = "neutral") {
  const status = byId("state");
  if (status.textContent !== text) status.textContent = text;
  status.dataset.tone = tone;
}
function needsAttention(e) {
  return ["policy_block", "budget_stop", "kill", "cancelled", "retry"].includes(e.kind) ||
    ["error", "failed", "mismatch", "blocked", "timeout", "cancelled", "killed", "budget_stop"].includes(e.status) ||
    e.step === "injection_suspected" || e.decision === "NEEDS_HUMAN";
}
function visible(item) {
  if (selectedEmail && selectedEmail !== item.email) return false;
  if (filter === "all") return true;
  if (filter === "attention") return item.attention;
  return item.attention || ["run_start", "run_end", "email_start", "decision", "outcome", "verify", "reconcile"].includes(item.kind);
}
function drawTimeline() {
  matchedEvents = history.filter(visible);
  const count = matchedEvents.length;
  if (byId("follow").checked && count) {
    firstEventIndex = Math.max(0, count - eventsPerPage);
    pageLength = eventsPerPage;
  } else {
    firstEventIndex = Math.max(0, matchedEvents.findIndex(item => item.seq >= pageAnchor));
  }
  const page = matchedEvents.slice(firstEventIndex, firstEventIndex + pageLength);
  byId("events").replaceChildren(...page.map(item => item.row));
  show("scope", selectedEmail || "All emails");
  show("visible-count", plural(count, "event"));
  byId("trace-pages").hidden = page.length === count;
  show("event-range", count ? (firstEventIndex + 1) + "–" + (firstEventIndex + page.length) + " of " + count : "");
  byId("event-prev").disabled = firstEventIndex === 0;
  byId("event-next").disabled = firstEventIndex + page.length >= count;
  byId("trace-empty").hidden = count > 0;
  if (!count) {
    const group = selectedEmail ? " for this email" : "";
    show("trace-empty", eventCount ? "No matching events" + group + " in this view." : "Waiting for events.");
  }
}
function turnPage(direction) {
  const afterPage = firstEventIndex + pageLength;
  const next = direction < 0
    ? matchedEvents.slice(Math.max(0, firstEventIndex - eventsPerPage), firstEventIndex)
    : matchedEvents.slice(afterPage, afterPage + eventsPerPage);
  if (!next.length) return;
  byId("follow").checked = false;
  pageAnchor = next[0].seq;
  pageLength = next.length;
  drawTimeline();
}
byId("event-prev").onclick = () => turnPage(-1);
byId("event-next").onclick = () => turnPage(1);
function selectEmail(id) {
  if (selectedEmail) emails.get(selectedEmail).button.setAttribute("aria-pressed", "false");
  selectedEmail = id;
  if (id) emails.get(id).button.setAttribute("aria-pressed", "true");
  byId("all-emails").setAttribute("aria-pressed", String(!id));
  pageAnchor = 0;
  pageLength = eventsPerPage;
  drawTimeline();
  if (location.hash !== "#timeline") location.hash = "timeline";
  byId("timeline-title").focus({preventScroll: true});
  byId("timeline").scrollIntoView({block: "start"});
}
byId("all-emails").onclick = () => selectEmail(null);
for (const button of filters) {
  button.onclick = () => {
    filter = button.dataset.filter;
    for (const option of filters) option.setAttribute("aria-pressed", String(option === button));
    pageAnchor = 0;
    pageLength = eventsPerPage;
    drawTimeline();
  };
}
byId("follow").onchange = () => {
  pageAnchor = matchedEvents[firstEventIndex]?.seq || 0;
  drawTimeline();
};

function element(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  if (text != null) node.textContent = text;
  return node;
}
const rail = byId("emails");
function updateMailArrows() {
  byId("mail-prev").disabled = rail.scrollLeft <= 1;
  byId("mail-next").disabled = rail.scrollLeft + rail.clientWidth >= rail.scrollWidth - 1;
}
function scrollMail(direction) {
  const first = rail.firstElementChild;
  if (!first) return;
  const stride = first.offsetWidth + parseFloat(getComputedStyle(rail).columnGap);
  const distance = Math.max(1, Math.floor(rail.clientWidth / stride)) * stride;
  rail.scrollBy({left: direction * distance, behavior: motionPreference.matches ? "instant" : "smooth"});
}
byId("mail-prev").onclick = () => scrollMail(-1);
byId("mail-next").onclick = () => scrollMail(1);
rail.addEventListener("scroll", updateMailArrows, {passive: true});
new ResizeObserver(updateMailArrows).observe(rail);

const calendarDate = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "short", weekday: "short", timeZone: "UTC"});
function showBookingDate(mail, start) {
  const date = new Date(start);
  if (typeof start !== "string" || !Number.isFinite(date.getTime())) return;
  const parts = Object.fromEntries(calendarDate.formatToParts(date).map(part => [part.type, part.value]));
  mail.preview.classList.add("dated");
  mail.preview.replaceChildren(element("span", "date-month", parts.month), element("span", "date-day", parts.day),
    element("span", "date-weekday", parts.weekday + " UTC"));
  mail.preview.setAttribute("aria-label", "Verified hold " + calendarDate.format(date) + " UTC");
  mail.preview.setAttribute("role", "img");
  mail.preview.removeAttribute("aria-hidden");
}
function startEmail(id, thread) {
  latestEmail = id;
  show("email", id);
  let mail = emails.get(id);
  if (!mail) {
    const button = element("button", "mail-button");
    button.type = "button";
    button.title = id;
    button.setAttribute("aria-pressed", "false");
    button.onclick = () => selectEmail(id);
    button.setAttribute("aria-controls", "feed");
    const art = element("span", "mail-art");
    const preview = element("span", "mail-preview");
    preview.setAttribute("aria-hidden", "true");
    art.append(preview);
    const state = element("span", "mail-state");
    const caption = element("span", "mail-caption");
    const arrow = element("span", "chevron", "↗");
    arrow.setAttribute("aria-hidden", "true");
    caption.append(element("span", "mail-name", id.split("@")[0] || id), arrow);
    button.append(art, caption, state);
    const row = document.createElement("li");
    row.append(button);
    byId("emails").append(row);
    mail = {button, state, preview, thread, outcome: null};
    emails.set(id, mail);
  }
  mail.thread = thread;
  if (!mail.outcome) mail.state.textContent = "Processing";
  byId("mail-empty").hidden = true;
  show("inbox-count", plural(emails.size, "email"));
  updateMailArrows();
}
function recordOutcome(mail, code) {
  // A delivery can be observed again after its original outcome.
  if (code === "SKIPPED_DUPLICATE" && mail.outcome) return;
  mail.outcome = code;
  mail.state.textContent = outcomeLabel(code);
  mail.button.dataset.tone = outcomeTone(code);
}
function rowFor(e, attention) {
  const row = element("li", "event");
  const time = document.createElement("time");
  time.dateTime = e.ts;
  time.textContent = clock.format(new Date(e.ts));
  time.append(element("span", "event-number", "#" + e.seq));
  const tag = element("span", "tag", kindLabels[e.kind] || title(e.kind));
  if (attention) tag.dataset.tone = "alert";
  else if (e.kind === "outcome") tag.dataset.tone = outcomeTone(e.decision);
  else if (e.kind === "verify" || e.kind === "run_end") tag.dataset.tone = "good";
  else if (e.kind === "decision") tag.dataset.tone = "amber";
  else if (e.kind === "llm_call" || e.kind === "email_start") tag.dataset.tone = "ink";
  const main = document.createElement("div");
  let headline = e.tool || e.decision || e.step || title(e.kind);
  if (e.kind === "run_end") headline = "Run " + runStatus(e.status).toLowerCase();
  else if (e.kind === "outcome") headline = outcomeLabel(e.decision);
  else if (e.kind === "run_start") headline = "Run started";
  else if (e.kind === "email_start") headline = e.input?.message_id || "Email received";
  else if (e.status) headline += " · " + e.status;
  main.append(element("strong", "", headline));
  const output = e.output_summary;
  const interval = output?.start && output?.end ? output.start + " → " + output.end : null;
  const recovered = e.kind === "reconcile" && e.tool === "calendar.create_hold" && Number.isInteger(output?.count)
    ? plural(output.count, "existing hold") + " found by booking key" : null;
  const detail = [typeof e.step === "string" && e.step !== headline && e.step, e.reason,
    output?.signals?.join(", "), interval, recovered].filter(Boolean).join(" · ");
  if (detail) main.append(element("span", "detail", detail));
  row.append(time, tag, main);
  return row;
}
function draw() {
  drawPending = false;
  const start = history[0].ts;
  const end = history[history.length - 1].ts;
  const counts = Array(bins.length).fill(0);
  for (const item of history) {
    const position = (item.ts - start) / Math.max(end - start, 1);
    counts[Math.max(0, Math.min(bins.length - 1, Math.floor(position * bins.length)))]++;
  }
  const peak = Math.max(...counts);
  bins.forEach((bin, i) => {
    bin.style.setProperty("--level", (counts[i] / peak * 100) + "%");
    bin.title = clock.format(start + (end - start) * i / bins.length) + " · " + plural(counts[i], "event");
  });
  show("plot-start", clock.format(start));
  show("plot-end", clock.format(end));
  show("event-count", eventCount > limit ? "Latest " + limit + " of " + eventCount : plural(eventCount, "event"));
  let handled = 0, booked = 0;
  for (const mail of emails.values()) {
    if (mail.outcome) handled++;
    if (mail.outcome === "BOOKED_AND_REPLIED") booked++;
  }
  show("handled", handled);
  show("bookings", booked);
  show("seen", plural(emails.size, "email") + " seen");
  drawTimeline();
}

stream.onmessage = ({data}) => {
  const e = JSON.parse(data);
  if (e.seq <= lastSequence) return;
  lastSequence = e.seq;
  eventCount++;
  if (e.kind === "run_start" && e.input?.scenario) {
    show("scenario", title(e.input.scenario));
  }
  if (e.kind === "email_start" && e.input?.message_id) startEmail(e.input.message_id, e.thread_id);
  const mail = emails.get(latestEmail);
  const scopedEmail = mail && e.thread_id && e.thread_id === mail.thread ? latestEmail : null;
  if (scopedEmail && e.kind === "verify" && e.status === "ok" && e.output_summary?.start) {
    showBookingDate(mail, e.output_summary.start);
  }
  if (e.kind === "outcome" && scopedEmail) recordOutcome(mail, e.decision);
  if (e.kind === "llm_call") show("calls", ++callCount);
  show("step", e.tool || e.decision || (typeof e.step === "string" && e.step) || title(e.kind));
  if (e.cost_usd_total != null) show("cost", money(e.cost_usd_total));
  if (e.budget) {
    show("remaining", money(e.budget.usd_left) + " left");
    show("calls-left", e.budget.calls_left + " calls left");
    show("steps", e.budget.steps_left + " left for this email");
  }
  const attention = needsAttention(e);
  const row = rowFor(e, attention);
  history.push({seq: e.seq, ts: Date.parse(e.ts), kind: e.kind, email: scopedEmail, attention, row});
  if (history.length > limit) history.shift();
  if (e.kind === "run_end") {
    if (drawPending) cancelAnimationFrame(drawPending);
    draw();
  } else if (!drawPending) {
    drawPending = requestAnimationFrame(draw);
  }
  if (e.kind === "run_end") {
    finished = true;
    stream.close();
    byId("kill").disabled = true;
    setStatus(runStatus(e.status), e.status === "ok" ? "good" : "alert");
    show("email-label", "Last email");
    if (mail && !mail.outcome) mail.state.textContent = "No recorded outcome";
  } else if (!stopping && !recorded) {
    setStatus("Live", "good");
    byId("kill").disabled = false;
  }
};
stream.onerror = () => {
  if (!finished) {
    setStatus("Reconnecting", "alert");
    byId("kill").disabled = true;
  }
};
byId("kill").onclick = async () => {
  stopping = true;
  byId("kill").disabled = true;
  setStatus("Stopping", "alert");
  try {
    const result = await fetch("/kill", {method: "POST", headers: {"X-Run-Token": meta("run-token")}});
    if (!result.ok) throw new Error();
  } catch {
    stopping = false;
    if (!finished) {
      setStatus("Stop request failed", "alert");
      byId("kill").disabled = stream.readyState !== EventSource.OPEN;
    }
  }
};
