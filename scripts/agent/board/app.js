"use strict";

const API = "/board/api";
const REFRESH = 5000;
const LOG_REFRESH = 3500;
const STEPS = ["setup", "build", "checks", "review", "publish"];
const TITLES = { inbox: "Inbox", live: "Live", review: "Review", infra: "Infra", capture: "Capture", card: "Card" };
const STATUS_NAMES = { triage: "In triage", todo: "To do", scheduled: "Scheduled", ready: "Ready", running: "Being built", done: "Done" };
const PHASE_NAMES = { queued: "Queued", setup: "Setting up", build: "Building", checks: "Checking", review: "In review", fix: "Fixing findings", publish: "Publishing" };
const ENDED = { done: ["good", "Built"], blocked: ["wait", "Blocked"], failed: ["bad", "Failed"], stopped: ["plain", "Stopped"] };

let state = null;
let signedOut = false;
let trouble = "";
let loading = false;
let timer = 0;
let token = "";
const drafts = new Map();
const logs = new Map();

const byId = (id) => document.getElementById(id);

// Every text goes in as text; nothing here parses HTML.
function el(name, options = {}, ...children) {
  const node = document.createElement(name);
  for (const [key, value] of Object.entries(options)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

// Numbers and times

const money = (value) => (value === null || value === undefined ? "–" : `$${value.toFixed(2)}`);
const roughly = (value) => (value === null ? "–" : value.toFixed(value < 10 ? 1 : 0));

function span(seconds) {
  if (seconds === null || seconds === undefined) return "–";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 1) return `${Math.floor(seconds)} s`;
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 6) return `${hours} h ${String(minutes % 60).padStart(2, "0")}`;
  return hours < 48 ? `${hours} h` : `${Math.floor(hours / 24)} days`;
}

function ago(at) {
  const node = el("time", { class: "ago" });
  if (at) node.dataset.at = at;
  tell(node);
  return node;
}

function tell(node) {
  const at = Number(node.dataset.at);
  if (at) node.textContent = `${span(Math.max(0, (state ? state.now : Date.now() / 1000) - at))} ago`;
}

function outside(url, text, kind = "") {
  if (!/^https?:\/\//.test(url)) return el("span", { text });
  return el("a", { href: url, target: "_blank", rel: "noopener noreferrer", class: kind, text });
}

// Talking to the server

async function call(path, content) {
  const options = { headers: {}, cache: "no-store", credentials: "same-origin", signal: AbortSignal.timeout(content ? 100000 : 20000) };
  if (content) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json", "X-Board": "1" };
    options.body = JSON.stringify(content);
  }
  let response;
  try {
    response = await fetch(API + path, options);
  } catch {
    throw new Error(navigator.onLine ? "The board does not answer. Is the VPN on?" : "This phone is offline.");
  }
  const answer = await response.json().catch(() => ({}));
  if (response.status === 401) {
    signedOut = true;
    render();
  }
  if (!response.ok) throw new Error(answer.error || `The board answered ${response.status}.`);
  return answer;
}

async function refresh() {
  clearTimeout(timer);
  if (document.hidden || loading) return;
  loading = true;
  try {
    state = await call("/state");
    signedOut = false;
    trouble = "";
  } catch (error) {
    trouble = error.message;
  }
  loading = false;
  render();
  if (!document.hidden) timer = setTimeout(refresh, REFRESH);
}

let quiet = 0;
function say(text, bad = false) {
  const said = byId("said");
  said.textContent = text;
  said.className = bad ? "bad shown" : "shown";
  clearTimeout(quiet);
  quiet = setTimeout(() => { said.className = ""; }, bad ? 8000 : 4000);
}

async function act(button, path, content, done) {
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  try {
    const answer = await call(path, content);
    say(typeof done === "function" ? done(answer) : done);
    document.activeElement?.blur();
    await refresh();
  } catch (error) {
    say(error.message, true);
  }
  button.disabled = false;
  button.removeAttribute("aria-busy");
}

function ask(title, text, yes) {
  const dialog = byId("ask");
  byId("ask-title").textContent = title;
  byId("ask-text").textContent = text;
  byId("ask-yes").textContent = yes;
  dialog.returnValue = "no";
  dialog.showModal();
  return new Promise((resolve) => dialog.addEventListener("close", () => resolve(dialog.returnValue === "yes"), { once: true }));
}

function copyButton(text, what) {
  return el("button", {
    class: "small", text: "Copy", "aria-label": `Copy ${what}`,
    onclick: async (event) => {
      const button = event.currentTarget;
      try {
        await navigator.clipboard.writeText(text);
        button.textContent = "Copied";
        setTimeout(() => { button.textContent = "Copy"; }, 2000);
      } catch {
        say("Copying was refused. Hold the text to select it.", true);
      }
    },
  });
}

// Parts of cards

const knownRepos = () => (state ? [...new Set([...(state.repos || []), ...state.cards.map((card) => card.repo).filter(Boolean)])].sort() : []);

const lamp = (kind, text) => el("span", { class: `lamp ${kind}`, text });
const heading = (text, count) => el("h2", { class: "group" }, text, count === undefined ? null : el("span", { text: count }));
const empty = (text, more) => el("div", { class: "empty" }, el("p", { text }), more ? el("p", { class: "quiet", text: more }) : null);

const cardMarks = (card, ...marks) => el("div", { class: "marks" }, ...marks, card.repo ? el("code", { text: card.repo }) : null, ago(card.created_at));
const cardHead = (card, ...marks) => [cardMarks(card, ...marks), el("h3", {}, el("a", { href: `#/card/${card.id}`, text: card.title }))];

// The line that only chooses the repository is shown as a mark instead.
const bodyOf = (card) => card.body.replace(/^\W*Repo\W*:[^\n]*\n*/i, "").trim();

function long(text, limit) {
  if (text.length <= limit) return el("p", { class: "words", text });
  return el("details", { class: "long" }, el("summary", {}, el("span", { class: "words", text: `${text.slice(0, limit).trimEnd()}…` }), el("span", { class: "more", text: "Show all" })),
    el("p", { class: "words", text }));
}

function startButton(card) {
  return el("button", {
    class: "go", text: "Start Build",
    onclick: (event) => act(event.currentTarget, `/cards/${card.id}/start`, {}, `Handed to the builder: ${card.title}`),
  });
}

function waitNote(card) {
  const text = { repo: `Waiting: ${card.repo} is busy with another build`, slots: "Waiting: all build slots are taken" }[card.waits_for];
  return text ? el("p", { class: "lamp run note", text }) : null;
}

function inboxCard(card) {
  const body = bodyOf(card).replace(/\s+/g, " ");
  return el("article", {}, cardHead(card, card.suggestion ? lamp("run", "Text suggested") : card.for_person ? lamp("wait", "Needs you") : null), waitNote(card), body ? el("p", { class: "brief", text: body }) : null,
    card.can_start && !card.queued ? startButton(card) : null);
}

// The text is a model's, so it shows as a proposal with the choice that only a person makes.
function suggestionPanel(card) {
  const text = card.suggestion;
  if (!text) return null;
  const chosen = el("select", { id: `repo-${card.id}` }, el("option", { value: "", text: "Decide later" }),
    [...new Set([...knownRepos(), text.repo].filter(Boolean))].sort().map((name) => el("option", { value: name, text: name, selected: name === text.repo })));
  return el("section", { class: "opinion" },
    el("div", { class: "marks" }, el("strong", { text: "Suggested text" })),
    el("h3", { text: text.title }), el("p", { class: "words", text: text.body }),
    card.repo ? null : el("div", { class: "field" }, el("label", { for: chosen.id, text: "Repository" }), chosen),
    el("button", { text: "Use this text", onclick: (event) => act(event.currentTarget, `/cards/${card.id}/use-text`, { repo: card.repo || chosen.value }, "The card has the new text. Start the build when it says what you want.") }));
}

function stateLamp(card) {
  if (card.queued) return lamp("run", "Waiting to start");
  if (card.handed_back) return card.status === "review" ? lamp("plain", "In review") : lamp("wait", card.status === "triage" ? "Blocked again" : "Blocked");
  return lamp({ running: "run", done: "good" }[card.status] || "plain", STATUS_NAMES[card.status] || card.status);
}

function rail(job) {
  const steps = job.phase === "fix" ? ["setup", "build", "checks", "review", "fix", "publish"] : STEPS;
  const now = steps.indexOf(job.phase);
  const bar = el("ol", { class: "rail", "aria-label": `Phase: ${PHASE_NAMES[job.phase] || job.phase}` });
  steps.forEach((step, index) => {
    const item = el("li", { class: index < now ? "past" : index === now ? "now" : "", "aria-current": index === now ? "step" : null }, el("i"), el("span", { text: step }));
    if (step === "build" && index === now && job.max_turns) item.style.setProperty("--part", Math.min(1, job.turn / job.max_turns));
    bar.append(item);
  });
  return bar;
}

function figure(name, value) {
  return el("div", {}, el("dt", { text: name }), el("dd", { text: value }));
}

function jobPanel(job, card) {
  const turns = job.turn === null ? "–" : `${job.turn}${job.max_turns ? ` / ${job.max_turns}` : ""}`;
  return el("article", { class: "job" },
    el("div", { class: "marks" }, lamp(...(ENDED[job.phase] || ["run", PHASE_NAMES[job.phase] || job.phase])), job.repo ? el("code", { text: job.repo }) : null,
      job.lane ? el("span", { text: `${job.lane} lane` }) : null, job.updated_at ? ago(job.updated_at) : null),
    el("h3", {}, card ? el("a", { href: `#/card/${card.id}`, text: card.title }) : job.job),
    ENDED[job.phase] ? null : rail(job),
    el("dl", { class: "figures" }, figure("Turn", turns), figure("Elapsed", span(job.elapsed_s)), figure("Cost", money(job.cost_usd)), figure("Commits", job.commits ?? "–")),
    job.last_note ? el("blockquote", { text: job.last_note }) : null,
    job.recent_actions.length ? el("ol", { class: "actions", "aria-label": "Recent actions, newest first" }, [...job.recent_actions].reverse().slice(0, 6).map((action) =>
      el("li", {}, el("b", { text: action.tool }), el("code", { text: action.what })))) : null);
}

function jobTail(job) {
  const lines = el("pre", { tabindex: "0", role: "region", "aria-label": "Log" , text: "Reading the log…" });
  // A build that ends while its log is open leaves it open.
  const box = el("details", { class: "log", open: logs.get(job.job)?.box.open }, el("summary", { text: "Log" }), lines);
  const ended = Boolean(ENDED[job.phase]);
  const log = { box, lines, busy: false, ended, endedAt: job.updated_at || 0, read: false };
  logs.set(job.job, log);
  box.addEventListener("toggle", () => readLog(job.job));
  const stop = ended ? null : el("button", {
    class: "small danger", text: "Stop build",
    onclick: async (event) => {
      const button = event.currentTarget;
      if (await ask("Stop this build?", "The builder ends the job, and the card comes back to you.", "Stop build")) {
        act(button, `/jobs/${job.job}/stop`, {}, (answer) => answer.summary || "The build is stopping.");
      }
    },
  });
  return el("div", { class: "tail" }, box, stop);
}

async function readLog(job) {
  const log = logs.get(job);
  if (!log || log.busy || log.read || !log.box.open || !log.box.isConnected || document.hidden || signedOut) return;
  log.busy = true;
  try {
    const answer = await call(`/jobs/${job}/log`);
    if (!answer.waiting) {
      // The log of an ended job does not change, but the server may still give the answer from before the end.
      log.read = log.ended && !answer.error && answer.updated_at > log.endedAt;
      const atEnd = log.lines.scrollHeight - log.lines.scrollTop - log.lines.clientHeight < 40;
      const text = answer.error || answer.lines.join("\n") || "The log is empty.";
      if (text !== log.lines.textContent) {
        log.lines.textContent = text;
        if (atEnd) log.lines.scrollTop = log.lines.scrollHeight;
      }
    }
  } catch (error) {
    log.lines.textContent = error.message;
  }
  log.busy = false;
  clearTimeout(log.timer);
  if (log.read) return;
  log.timer = setTimeout(readLog, LOG_REFRESH, job);
}

const CI = { pending: ["run", "CI running"], green: ["good", "CI green"], red: ["bad", "CI red"] };
const DEPLOY = { waiting: ["wait", "Deploy waits"], running: ["run", "Deploying"], done: ["good", "Deployed"], failed: ["bad", "Deploy failed"], "by hand": ["wait", "Deploy by hand"] };
const PULL = { open: ["plain", "Open"], merged: ["good", "Merged"], closed: ["bad", "Closed"] };
const RISK = { low: ["good", "Low risk"], medium: ["wait", "Medium risk"], high: ["bad", "High risk"] };

function pullPanel(card) {
  const pull = card.pull;
  if (!pull) return [];
  const ci = CI[pull.ci] && lamp(...CI[pull.ci]);
  return [
    el("div", { class: "pull" }, outside(pull.url, "Open pull request", "button"),
      el("div", { class: "marks" }, PULL[pull.state] && lamp(...PULL[pull.state]), ci && pull.ci_url ? outsideAround(pull.ci_url, ci) : ci, DEPLOY[pull.deploy] && lamp(...DEPLOY[pull.deploy]))),
    pull.deploy_note ? el("p", { class: "quiet", text: pull.deploy_note }) : null,
    pull.ci === "red" && pull.ci_excerpt ? el("details", { class: "log" }, el("summary", { text: "What failed in CI" }), el("pre", { tabindex: "0", role: "region", "aria-label": "CI log", text: pull.ci_excerpt })) : null,
    pull.ci === "red" && pull.state === "open" && card.can_resume ? el("button", {
      text: "Send CI failure back",
      onclick: (event) => act(event.currentTarget, `/cards/${card.id}/retry-ci`, {}, "The failure is on the card, and the builder goes on."),
    }) : null,
    reviewPanel(pull.review),
    pull.pictures.map(compare),
  ].flat();
}

function outsideAround(url, node) {
  const around = outside(url, "");
  around.append(node);
  return around;
}

function reviewPanel(review) {
  if (!review) return null;
  return el("section", { class: "opinion" },
    el("div", { class: "marks" }, el("strong", { text: "Review" }), RISK[review.risk] ? lamp(...RISK[review.risk]) : lamp("plain", "Not reviewed")),
    review.summary ? el("p", { class: "words", text: review.summary }) : null,
    review.findings.length ? el("ul", { class: "findings" }, review.findings.map((finding) => el("li", {},
      el("b", { class: finding.priority.toLowerCase() || "p3", text: finding.priority || "–" }),
      el("div", {}, el("p", { class: "words", text: finding.text }),
        el("p", { class: "quiet" }, finding.kind, finding.file ? [" in ", el("code", { text: finding.line ? `${finding.file}:${finding.line}` : finding.file })] : null))))) : null);
}

function compare(picture) {
  const image = (src, text, kind) => el("img", {
    src, alt: `${picture.name}, ${text}`, class: kind, loading: "lazy", decoding: "async", referrerpolicy: "no-referrer",
    onerror: (event) => event.currentTarget.closest("figure").classList.add("missing"),
  });
  const caption = el("figcaption", {}, el("span", { text: picture.name }));
  const box = el("figure", { class: "compare" }, el("div", { class: "pair" }, image(picture.after, "after", "after"), picture.before ? image(picture.before, "before", "before") : null),
    el("p", { class: "quiet lost", text: "The pictures cannot be loaded." }));
  if (picture.before) {
    const slider = el("input", { type: "range", min: "0", max: "100", value: "50", "aria-label": `How much of ${picture.name} shows the state before` });
    const set = (value) => { slider.value = value; box.style.setProperty("--cut", `${value}%`); };
    slider.addEventListener("input", () => set(slider.value));
    box.append(el("div", { class: "slide" }, el("button", { class: "small", text: "Before", onclick: () => set(100) }), slider, el("button", { class: "small", text: "After", onclick: () => set(0) })));
    set(50);
  }
  box.prepend(caption);
  return box;
}

function answerForm(card) {
  const field = el("textarea", { id: `answer-${card.id}`, rows: "3", maxlength: "4000", placeholder: card.status === "review" ? "What should change?" : "Your answer" });
  field.value = drafts.get(card.id) || "";
  const button = el("button", { class: "go", type: "submit", text: "Resume", disabled: !field.value.trim() });
  field.addEventListener("input", () => { drafts.set(card.id, field.value); button.disabled = !field.value.trim(); });
  return el("form", {
    class: "answer",
    onsubmit: (event) => {
      event.preventDefault();
      act(button, `/cards/${card.id}/resume`, { text: field.value }, () => {
        drafts.delete(card.id);
        field.value = "";
        return "Your answer is on the card, and the builder goes on.";
      });
    },
  }, el("label", { for: field.id, text: card.status === "review" ? "Ask for a change" : "Answer the builder" }), field, button);
}

function reviewCard(card, page = false) {
  const mark = card.status === "review" ? null : lamp("wait", card.status === "triage" ? "Blocked again" : "Blocked");
  const question = card.pull ? card.question.replace(card.pull.url, "").trim() : card.question;
  return el("article", { class: "review" }, page ? el("h2", { text: card.status === "review" ? "What the builder did" : "What the builder asks" }) : cardHead(card, mark),
    question ? long(question, 420) : null, pullPanel(card), card.can_resume ? answerForm(card) : null);
}

function diff(text) {
  const box = el("pre", { class: "diff", tabindex: "0", role: "region", "aria-label": "Differences" });
  for (const line of text.split("\n")) {
    const kind = /^(\+\+\+|---|@@)/.test(line) ? "place" : line.startsWith("+") ? "more" : line.startsWith("-") ? "less" : "";
    box.append(el("span", { class: kind, text: `${line}\n` }));
  }
  return box;
}

const RUN = { pending: ["wait", "Waits for you"], "by hand": ["wait", "By hand"], failed: ["bad", "Dry run failed"] };

function infraPanel(entry) {
  const block = (name, text) => (text ? el("div", { class: "copyable" }, el("div", {}, el("strong", { text: name }), copyButton(text, name.toLowerCase())), el("pre", { tabindex: "0", role: "region", "aria-label": name, text })) : null);
  return el("article", {},
    el("div", { class: "marks" }, lamp(...(RUN[entry.state] || RUN.failed)), entry.commit ? el("code", { text: entry.commit.slice(0, 8) }) : null),
    el("h3", { text: entry.tags || "Everything" }), entry.limit ? el("p", { class: "quiet", text: `On ${entry.limit}` }) : null,
    entry.diff ? diff(entry.diff) : null, block("Command", entry.command), block("Prompt", entry.prompt));
}

function captureForm() {
  const field = el("textarea", { id: "idea", rows: "7", maxlength: "7500", placeholder: "What should be different, and how you will know it works" });
  field.value = drafts.get("capture") || "";
  const repos = knownRepos();
  const repo = el("select", { id: "repo" }, el("option", { value: "", text: "Decide later" }), repos.map((name) => el("option", { value: name, text: name })));
  const button = el("button", { class: "go", type: "submit", text: "Save to Inbox", disabled: !field.value.trim() });
  field.addEventListener("input", () => { drafts.set("capture", field.value); button.disabled = !field.value.trim(); });
  return el("form", {
    class: "capture",
    onsubmit: (event) => {
      event.preventDefault();
      act(button, "/capture", { text: field.value, repo: repo.value }, () => {
        drafts.delete("capture");
        field.value = "";
        return "Saved to the Inbox. Nothing starts until you tap Start Build.";
      });
    },
  }, el("label", { for: "idea", text: "New idea" }), field,
  repos.length ? el("div", { class: "field" }, el("label", { for: "repo", text: "Repository" }), repo) : null, button);
}

function tokenPanel() {
  const address = state ? state.capture_url : "";
  return el("section", { class: "token" }, el("h2", { text: "Capture from other apps" }),
    el("p", { class: "quiet", text: "A Shortcut can send text or a link here with a token of its own. The token can add cards to the Inbox and nothing else." }),
    token ? el("div", { class: "copyable" }, el("div", {}, el("strong", { text: "Token, shown once" }), copyButton(token, "token")), el("pre", { tabindex: "0", text: token }),
      el("div", {}, el("strong", { text: "Address" }), copyButton(address, "address")), el("pre", { tabindex: "0", text: address }),
      el("p", { class: "quiet", text: "In the Shortcut, use Get Contents of URL with POST, a header Authorization with the value Bearer and the token, and a JSON body with text and url." })) : null,
    el("button", {
      text: "Create new token",
      onclick: async (event) => {
        const button = event.currentTarget;
        if (!await ask("Create a new token?", "The token that your Shortcut uses now stops working at once.", "Create token")) return;
        await act(button, "/capture-token", {}, (answer) => { token = answer.token; return "Token created. An older one has stopped working."; });
        document.querySelector(".token")?.scrollIntoView();
      },
    }));
}

// Views: lists of [key, what it depends on, how to build it]

const running = () => state.jobs.filter((job) => PHASE_NAMES[job.phase]);
const lastEnded = (card) => state.jobs.filter((job) => job.card === card && ENDED[job.phase]).sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0))[0];
const waiting = () => state.cards.filter((card) => ["triage", "todo", "ready"].includes(card.status) && !card.handed_back);
const handedBack = () => state.cards.filter((card) => card.handed_back);
const pending = () => state.infra.filter((entry) => entry.state !== "clean");
const newest = (cards) => [...cards].sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
const cardParts = (cards, build) => cards.map((card) => [`card:${card.id}`, card, () => build(card)]);
const group = (text, cards, build) => (cards.length ? [[`group:${text}`, cards.length, () => heading(text, cards.length)], ...cardParts(newest(cards), build)] : []);

function jobParts(job) {
  const card = state.cards.find((one) => one.id === job.card);
  return [[`job:${job.job}`, [job, card && card.title], () => jobPanel(job, card)], [`tail:${job.job}`, Boolean(ENDED[job.phase]), () => jobTail(job)]];
}

const VIEWS = {
  inbox() {
    const cards = waiting();
    const parts = [
      ...group("Ready to start", cards.filter((card) => !card.for_person && !card.queued), inboxCard),
      ...group("Waiting to start", cards.filter((card) => card.queued), inboxCard),
      ...group("Not for the builder", cards.filter((card) => card.for_person), inboxCard),
    ];
    return parts.length ? parts : [["empty", 0, () => empty("The Inbox is empty.", "Write an idea down under Capture.")]];
  },
  live() {
    const parts = running().flatMap(jobParts);
    const known = new Set(running().map((job) => job.card));
    const silent = state.cards.filter((card) => card.status === "running" && !known.has(card.id));
    parts.push(...group("No report yet", silent, inboxCard), ...group("Waiting to start", waiting().filter((card) => card.queued), inboxCard));
    return parts.length ? parts : [["empty", 0, () => empty("Nothing is being built.", "Start a card from the Inbox.")]];
  },
  review() {
    const cards = handedBack();
    const parts = [...group("Needs an answer", cards.filter((card) => card.status !== "review"), (card) => reviewCard(card)), ...group("Ready for you", cards.filter((card) => card.status === "review"), (card) => reviewCard(card))];
    return parts.length ? parts : [["empty", 0, () => empty("Nothing waits for your review.")]];
  },
  infra() {
    const open = pending();
    const parts = open.map((entry, index) => [`infra:${entry.commit}:${entry.tags}:${entry.limit}:${index}`, entry, () => infraPanel(entry)]);
    const clean = state.infra.length - open.length;
    if (!parts.length) parts.push(["empty", clean, () => empty("Nothing waits to be applied.", clean ? "The last dry runs found no difference." : "")]);
    return parts;
  },
  capture() {
    return [["capture", knownRepos(), captureForm], ["token", [token, state.capture_url], tokenPanel]];
  },
  card(id) {
    const card = state.cards.find((one) => one.id === id);
    if (!card) return [["empty", id, () => empty("This card is not on the board.", "It may be archived, or finished long ago.")]];
    const job = running().find((one) => one.card === id);
    const ended = job ? null : lastEnded(id);
    return [
      [`page:${id}`, [card, card.suggestion && knownRepos()], () => el("article", { class: "page" }, cardMarks(card, card.waits_for ? null : stateLamp(card)), waitNote(card),
        bodyOf(card) ? el("p", { class: "words", text: bodyOf(card) }) : null, card.can_start && !card.queued ? startButton(card) : null,
        card.for_person ? el("p", { class: "quiet", text: "Needs you: it names no repository for the builder, so nothing here can start it." }) : null,
        suggestionPanel(card), card.handed_back ? null : pullPanel(card))],
      ...(job ? jobParts(job) : []),
      ...(card.handed_back ? [[`card:${id}`, card, () => reviewCard(card, true)]] : []),
      ...(ended ? jobParts(ended) : []),
      ...(card.comments.length ? [[`comments:${id}`, card.comments, () => el("section", { class: "comments" }, heading("Comments", card.comments.length),
        [...card.comments].reverse().map((comment) => el("div", {}, el("div", { class: "marks" }, el("strong", { text: comment.author }), ago(comment.at)), long(comment.text, 500))))]] : []),
    ];
  },
};

function route() {
  const [, view, id] = location.hash.match(/^#\/([a-z]+)(?:\/(t_[0-9a-f]{4,32}))?$/) || [];
  if (view === "card" && id) return [view, id];
  return [view !== "card" && Object.hasOwn(VIEWS, view || "") ? view : "inbox", ""];
}

// Keeps every node whose data did not change, so that scrolling, open parts and typing survive a refresh.
function show(box, parts) {
  const kept = box.kept ||= new Map();
  const typing = document.activeElement?.tagName === "TEXTAREA" ? document.activeElement : null;
  const nodes = parts.map(([key, data, build]) => {
    const mark = JSON.stringify(data);
    const old = kept.get(key);
    if (old && (old.mark === mark || (typing && old.node.contains(typing)))) return old.node;
    const node = build();
    kept.set(key, { mark, node });
    return node;
  });
  const keys = new Set(parts.map(([key]) => key));
  for (const key of kept.keys()) if (!keys.has(key)) kept.delete(key);
  nodes.forEach((node, index) => { if (box.children[index] !== node) box.insertBefore(node, box.children[index] || null); });
  while (box.childNodes.length > nodes.length) box.lastChild.remove();
}

function fact(name, value, warn = false) {
  const node = byId(`fact-${name}`);
  node.querySelector(".value").textContent = value;
  node.classList.toggle("warn", warn);
}

function renderFacts() {
  const { login, slots, spend } = state;
  const days = login.days_left;
  fact("builds", slots.build ? `${slots.build[0]} / ${slots.build[1]}` : "–");
  fact("login", days === null ? "–" : `${Math.floor(days)} ${Math.floor(days) === 1 ? "day" : "days"}`, days !== null && days <= 7);
  fact("spend", spend.day === null ? "–" : `$ ${[spend.day, spend.week, spend.month].map(roughly).join(" · ")}`);
  fact("cache", spend.cache_hit === null ? "–" : `${Math.round(spend.cache_hit * 100)} %`);
  const kinds = Object.entries(spend.by_kind).sort((a, b) => b[1] - a[1]);
  show(byId("spend"), [["spend", spend, () => el("div", {},
    el("dl", { class: "figures" }, figure("Today", money(spend.day)), figure("This week", money(spend.week)), figure("This month", money(spend.month))),
    kinds.length ? el("dl", { class: "kinds" }, kinds.map(([kind, cost]) => figure(kind, money(cost)))) : null,
    el("p", { class: "quiet", text: "At list prices. Only chat is billed by them; the rest runs on the plan." }))]]);
}

function renderNotices() {
  const notices = [];
  if (trouble && state && !signedOut) notices.push(`${trouble} What you see is from ${new Date(state.now * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}.`);
  if (state && state.stale) notices.push(state.at ? `Builds, CI and spend are ${span(Math.abs(state.now - state.at))} old. The cards are current.` : "No news of builds, CI and spend has arrived. The cards are current.");
  if (state && state.login.days_left !== null && state.login.days_left <= 7) notices.push(state.login.days_left < 1 ? "The Claude login ends today. Renew it, or no build starts." : `The Claude login ends in ${Math.floor(state.login.days_left)} days. Renew it before then.`);
  const text = notices.join("\n");
  const box = byId("notices");
  if (box.dataset.text === text) return;
  box.dataset.text = text;
  box.replaceChildren(...notices.map((notice) => el("p", { text: notice })));
}

function count(view, value) {
  const badge = document.querySelector(`nav [data-view="${view}"] b`);
  badge.textContent = value || "";
}

function render() {
  const [view, id] = route();
  const card = view === "card" && state && !signedOut ? state.cards.find((one) => one.id === id) : null;
  byId("title").textContent = card ? card.title : TITLES[view];
  byId("title").className = card ? "card" : "";
  document.title = view === "inbox" ? "Board" : `${card ? card.title : TITLES[view]} - Board`;
  for (const tab of document.querySelectorAll("nav a")) {
    if (tab.dataset.view === view) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  renderNotices();
  const box = byId("view");
  if (signedOut) {
    show(box, [["signin", 0, () => el("div", { class: "empty" }, el("p", { text: "Sign in to see the board." }),
      el("p", { class: "quiet", text: "It uses your Hermes login and keeps none of its own." }),
      // Hermes may ignore next; the icon on the home screen leads back here, and the view is remembered.
      el("a", { class: "button go", href: "/login?next=/board/", text: "Sign in with Hermes", onclick: () => sessionStorage.setItem("board.view", location.hash) }))]]);
    return;
  }
  if (!state) {
    show(box, [["loading", trouble, () => (trouble ? empty(trouble, "It tries again every few seconds.") : empty("Reading the board…"))]]);
    return;
  }
  renderFacts();
  count("inbox", waiting().filter((card) => !card.queued).length);
  count("live", running().length);
  count("review", handedBack().length);
  count("infra", pending().length);
  show(box, VIEWS[view](id));
  document.querySelectorAll("time.ago").forEach(tell);
  for (const [job, log] of logs) if (!log.box.isConnected) logs.delete(job);
}

window.addEventListener("hashchange", () => {
  const [view] = route();
  if (view !== "capture") token = "";
  byId("said").className = "";
  byId("view").kept?.clear();
  render();
  window.scrollTo(0, 0);
  byId("title").focus({ preventScroll: true });
});

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    clearTimeout(timer);
    return;
  }
  refresh();
  for (const job of logs.keys()) readLog(job);
});

if (location.pathname !== "/board/") history.replaceState(null, "", `/board/${location.hash}`);
if (!location.hash && sessionStorage.getItem("board.view")) location.replace(sessionStorage.getItem("board.view"));
sessionStorage.removeItem("board.view");

if ("serviceWorker" in navigator) {
  const updates = Boolean(navigator.serviceWorker.controller);
  navigator.serviceWorker.register("/board/sw.js", { scope: "/board/" }).catch(() => {});
  navigator.serviceWorker.addEventListener("controllerchange", () => { if (updates) say("The board was updated. Close and open it to use the new version."); });
}

render();
refresh();
