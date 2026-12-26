// Drives the board against board_demo.py at the size of a phone, in both themes, and saves a picture of each view.
// By hand: python3 tests/agent/board_demo.py 8651 & node tests/agent/board_shots.js http://127.0.0.1:8651 <folder>
"use strict";

const path = require("path");
const { chromium } = require(process.env.PLAYWRIGHT || "playwright");

const [origin, folder] = process.argv.slice(2);
const problems = [];
const check = (right, text) => { if (!right) problems.push(text); };

async function look(browser, theme) {
  const context = await browser.newContext({
    viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true, colorScheme: theme, permissions: ["clipboard-read", "clipboard-write"],
  });
  const page = await context.newPage();
  page.on("dialog", (dialog) => { problems.push(`${theme}: a script from a card ran: ${dialog.message()}`); dialog.dismiss(); });
  page.on("pageerror", (error) => problems.push(`${theme}: ${error.message}`));
  page.on("console", (message) => { if (message.type() === "error" && !message.text().includes("401")) problems.push(`${theme}: ${message.text()}`); });
  const shot = (name, full = false) => page.screenshot({ path: path.join(folder, `${theme}-${name}.png`), fullPage: full });
  const open = async (view) => { await page.goto(`${origin}/board/#/${view}`); await page.waitForTimeout(350); };

  await open("review");
  await page.getByText("Sign in to see the board.").waitFor();
  await shot("signed-out");
  await page.getByRole("link", { name: "Sign in with Hermes" }).click();
  await page.locator("input[type=password]").fill("x");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("heading", { name: "Review", level: 1 }).waitFor();
  await page.locator("article.review").first().waitFor();
  check(page.url().endsWith("#/review"), "the view was not remembered over the login");

  for (const view of ["inbox", "live", "review", "infra", "capture"]) {
    await open(view);
    await page.locator("#view > :not(.empty)").first().waitFor();
    if (view === "inbox" || view === "live") {
      for (const note of ["Waiting: ha-config is busy with another build", "Waiting: all build slots are taken"]) await page.getByText(note).waitFor();
    }
    if (view === "live") {
      await page.getByText("Log", { exact: true }).first().click();
      await page.getByText("build step 29 finished").first().waitFor();
    }
    if (view === "review") {
      for (const image of await page.locator(".pair img").all()) { await image.scrollIntoViewIfNeeded(); await image.evaluate((one) => one.decode()); }
      await page.evaluate(() => scrollTo(0, 0));
    }
    await shot(view);
    await shot(`${view}-whole`, true);
    const wide = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    check(wide <= 0, `${theme} ${view}: ${wide} pixels too wide`);
    const small = await page.evaluate(() => [...document.querySelectorAll("button, nav a, summary, select, textarea")]
      .filter((node) => node.getClientRects().length && node.getBoundingClientRect().height < 43.5).map((node) => node.textContent.slice(0, 30)));
    check(!small.length, `${theme} ${view}: too small to tap: ${small}`);
  }

  // A refresh keeps what the operator is doing.
  await open("review");
  const field = page.locator("article.review textarea").first();
  await field.fill("The one inside decides.");
  await page.waitForTimeout(6000);
  check(await field.inputValue() === "The one inside decides.", `${theme}: a refresh lost the answer`);
  if (theme === "light") {
    await page.locator("article.review button[type=submit]").first().click();
    await page.getByText("Your answer is on the card").waitFor();
    await open("inbox");
    await page.getByRole("button", { name: "Start Build" }).first().click();
    await page.getByText("Handed to the builder").waitFor();
    await shot("started");
    await open("live");
    await page.getByRole("button", { name: "Stop build" }).first().click();
    await shot("stop");
    await page.locator("#ask-yes").click();
    await page.getByText("The build is stopping.").waitFor();
    await open("capture");
    await page.locator("#idea").fill("Dim the hall at night\nOnly when nobody walks through it.");
    await page.locator("#repo").selectOption("ha-config");
    await page.getByRole("button", { name: "Save to Inbox" }).click();
    await page.getByText("Saved to the Inbox").waitFor();
    await page.getByRole("button", { name: "Create new token" }).click();
    await page.locator("#ask-yes").click();
    await page.getByText("Token, shown once").waitFor();
    await shot("token", true);
    await open("inbox");
    await page.getByRole("link", { name: "Dim the hall at night" }).click();
    await page.locator("article.page").waitFor();
  } else {
    await open("inbox");
    await page.getByRole("link", { name: /heat pump/ }).click();
    await page.locator("article.page").waitFor();
  }
  await page.waitForTimeout(300);
  await shot("card");
  if (theme === "dark") {
    await open("inbox");
    await page.getByRole("link", { name: /hall lights too bright/ }).click();
    await page.getByText("Suggested text", { exact: true }).waitFor();
    await shot("suggestion", true);
    await page.getByRole("button", { name: "Use this text" }).click();
    await page.getByRole("button", { name: "Start Build" }).waitFor();
    await shot("suggestion-used", true);
  }
  await page.locator("#facts summary").click();
  await shot("spend");

  // Nothing asks while the page is hidden.
  let asked = 0;
  page.on("request", (request) => { if (request.url().includes("/api/")) asked += 1; });
  await page.evaluate(() => { Object.defineProperty(document, "hidden", { value: true, configurable: true }); document.dispatchEvent(new Event("visibilitychange")); });
  await page.waitForTimeout(6000);
  check(asked === 0, `${theme}: ${asked} requests while hidden`);
  const cached = await page.evaluate(async () => {
    const names = await caches.keys();
    return (await Promise.all(names.map(async (name) => (await (await caches.open(name)).keys()).map((one) => new URL(one.url).pathname)))).flat();
  });
  check(cached.length === 7 && cached.every((one) => !/api|inbox/.test(one)), `${theme}: the worker keeps ${cached}`);
  await context.close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM || undefined });
  for (const theme of ["dark", "light"]) await look(browser, theme);
  await browser.close();
  console.log(problems.length ? problems.join("\n") : "nothing wrong");
  process.exit(problems.length ? 1 : 0);
})();
