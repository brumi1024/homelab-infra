"use strict";
// Runs the page's own app.js with a small stand-in for the browser. test_board_app.py starts it.

const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = fs.readFileSync(path.join(__dirname, "../../scripts/agent/board/app.js"), "utf8");
const NOW = 1_800_000_000;
const CARD = "t_a1b2c3d4";
const [OLD, NEW] = ["20260102T030405Z-000001", "20260102T031500Z-0000a2"];

class Node {
  constructor(name = "") {
    Object.assign(this, { name, childNodes: [], attributes: {}, listeners: {}, dataset: {}, style: { setProperty() {} }, own: "", parent: null, value: "", root: false });
    this.classList = { toggle() {}, add() {} };
  }

  get children() { return this.childNodes; }
  get lastChild() { return this.childNodes.at(-1); }
  get isConnected() { return this.root || Boolean(this.parent?.isConnected); }
  get textContent() { return this.own + this.childNodes.map((node) => node.textContent).join(" "); }
  set textContent(text) { this.childNodes = []; this.own = String(text); }
  get open() { return "open" in this.attributes; }
  get id() { return this.attributes.id; }

  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(name, run) { this.listeners[name] = run; }
  append(...nodes) { for (const node of nodes) this.insertBefore(node, null); }
  replaceChildren(...nodes) { this.childNodes = []; this.append(...nodes); }
  contains(node) { return this === node || this.childNodes.some((child) => child.contains(node)); }
  querySelector() { return this.inner ||= new Node(); }

  insertBefore(node, before) {
    const child = node instanceof Node ? node : Object.assign(new Node(), { own: String(node) });
    child.remove();
    child.parent = this;
    this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child);
  }

  remove() {
    if (this.parent) this.parent.childNodes = this.parent.childNodes.filter((node) => node !== this);
    this.parent = null;
  }

  all(name) { return [...(this.name === name ? [this] : []), ...this.childNodes.flatMap((node) => node.all(name))]; }
}

const card = (more) => ({ id: CARD, title: "Dusk", body: "Repo: ha-config\n\nLights.", status: "review", created_at: NOW - 900, repo: "ha-config", for_person: false,
  handed_back: false, can_start: false, can_resume: false, queued: false, waits_for: "", question: "", comments: [], suggestion: null, job: "", pull: null, ...more });
const job = (name, phase, more) => ({ job: name, card: CARD, repo: "ha-config", phase, lane: "plan", turn: 3, max_turns: 9, elapsed_s: 60, cost_usd: 0.5, commits: 1,
  updated_at: NOW - 60, recent_actions: [], last_note: "", ...more });

async function page(hash, cards, jobs, more = {}) {
  const byId = {};
  const timers = [];
  const asked = [];
  const answers = { state: { now: NOW, at: NOW, stale: false, login: { days_left: 20 }, slots: { build: [0, 2] }, spend: { day: 1, week: 1, month: 1, cache_hit: 0.5, by_kind: {} },
    infra: [], capture_url: "", repos: ["ha-config", "homelab-infra", "stacks"], cards, jobs, ...more }, log: { lines: ["one", "two"], updated_at: NOW } };
  const context = vm.createContext({
    document: { hidden: false, activeElement: null, title: "", createElement: (name) => new Node(name), addEventListener() {}, querySelectorAll: () => [],
      getElementById: (id) => (byId[id] ||= Object.assign(new Node(), { root: true })), querySelector: () => (byId.badge ||= new Node()) },
    window: { addEventListener() {}, scrollTo() {} }, navigator: { onLine: true }, location: { hash, pathname: "/board/" }, history: {}, sessionStorage: { getItem() {}, removeItem() {} },
    AbortSignal: { timeout() {} }, setTimeout: (run, wait, ...words) => timers.push({ run: () => run(...words), wait }), clearTimeout() {}, console,
    fetch: async (address) => {
      asked.push(address);
      return { ok: true, status: 200, json: async () => structuredClone(address.endsWith("/state") ? answers.state : answers.log) };
    },
  });
  vm.runInContext(SOURCE, context);
  const settle = () => new Promise((done) => setImmediate(done));
  await settle();
  const view = byId.view;
  return {
    view, answers, settle,
    logs: () => asked.filter((address) => address.endsWith("/log")),
    async again() { vm.runInContext("refresh()", context); await settle(); },
    async openLog() {
      const box = view.all("details").find((node) => node.attributes.class === "log");
      box.setAttribute("open", "");
      box.listeners.toggle();
      await settle();
      return box;
    },
    async tick() { for (const one of timers.splice(0)) if (one.wait === 3500) one.run(); await settle(); },
    buttons: () => view.all("button").map((node) => node.textContent),
  };
}

const TESTS = {
  async "a card shows its newest ended job, with a log that is read once"() {
    const shown = await page(`#/card/${CARD}`, [card()], [job(OLD, "failed", { updated_at: NOW - 5000 }), job(NEW, "done")]);
    assert.match(shown.view.textContent, /Built/);
    assert.doesNotMatch(shown.view.textContent, /Failed/);
    assert.ok(!shown.buttons().includes("Stop build"));
    const box = await shown.openLog();
    assert.match(box.textContent, /one\ntwo/);
    await shown.tick();
    await shown.tick();
    await shown.again();
    assert.deepEqual(shown.logs(), [`/board/api/jobs/${NEW}/log`]);
  },
  async "each end has a name"() {
    for (const [phase, name] of Object.entries({ done: "Built", blocked: "Blocked", failed: "Failed", stopped: "Stopped" })) {
      assert.match((await page(`#/card/${CARD}`, [card()], [job(NEW, phase)])).view.textContent, new RegExp(`\\b${name}\\b`));
    }
  },
  async "a log that is not there yet is asked for again"() {
    const shown = await page(`#/card/${CARD}`, [card()], [job(NEW, "done")]);
    shown.answers.log = { lines: [], waiting: true };
    await shown.openLog();
    shown.answers.log = { lines: [], error: "no answer" };
    await shown.tick();
    shown.answers.log = { lines: ["three"], updated_at: NOW };
    await shown.tick();
    await shown.tick();
    assert.match(shown.view.textContent, /three/);
    assert.equal(shown.logs().length, 3);
  },
  async "a running job comes first and its log goes on"() {
    const shown = await page(`#/card/${CARD}`, [card({ status: "running" })], [job(NEW, "build"), job(OLD, "failed")]);
    assert.match(shown.view.textContent, /Building/);
    assert.doesNotMatch(shown.view.textContent, /Failed/);
    assert.ok(shown.buttons().includes("Stop build"));
    await shown.openLog();
    await shown.tick();
    await shown.tick();
    assert.equal(shown.logs().length, 3);
  },
  async "a build that ends loses its stop button and keeps its log open"() {
    const shown = await page(`#/card/${CARD}`, [card({ status: "running" })], [job(NEW, "build")]);
    await shown.openLog();
    shown.answers.state.jobs = [job(NEW, "stopped")];
    await shown.again();
    assert.ok(!shown.buttons().includes("Stop build"));
    assert.ok(shown.view.all("details").find((node) => node.attributes.class === "log").open);
  },
  async "a log from before the end is not taken for the last one"() {
    const shown = await page(`#/card/${CARD}`, [card()], [job(NEW, "failed")]);
    shown.answers.log = { lines: ["still building"], updated_at: NOW - 3600 };
    await shown.openLog();
    shown.answers.log = { lines: ["the reason"], updated_at: NOW };
    await shown.tick();
    await shown.tick();
    assert.match(shown.view.textContent, /the reason/);
    assert.equal(shown.logs().length, 2);
  },
  async "a card that builds again shows under No report yet"() {
    const cards = [card({ status: "running" })];
    const silent = await page("#/live", cards, [job(OLD, "blocked")]);
    assert.match(silent.view.textContent, /No report yet/);
    assert.doesNotMatch((await page("#/live", cards, [job(NEW, "setup"), job(OLD, "blocked")])).view.textContent, /No report yet/);
  },
  async "every repository is on offer"() {
    const names = (shown) => shown.view.all("option").map((node) => node.textContent);
    assert.deepEqual(names(await page("#/capture", [], [])), ["Decide later", "ha-config", "homelab-infra", "stacks"]);
    assert.deepEqual(names(await page("#/capture", [card({ repo: "other" })], [], { repos: undefined })), ["Decide later", "other"]);
    const suggested = card({ status: "triage", repo: "", for_person: true, suggestion: { title: "T", repo: "stacks", body: "B" } });
    assert.deepEqual(names(await page(`#/card/${CARD}`, [suggested], [])), ["Decide later", "ha-config", "homelab-infra", "stacks"]);
  },
};

(async () => {
  for (const [name, test] of Object.entries(TESTS)) {
    try {
      await test();
    } catch (error) {
      console.error(`${name}: ${error.stack}`);
      process.exitCode = 1;
    }
  }
  console.log(`${Object.keys(TESTS).length} tests of app.js`);
})();
