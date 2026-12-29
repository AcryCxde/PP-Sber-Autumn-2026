const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { readFile } = require("node:fs/promises");
const { createHash } = require("node:crypto");
const base = new URL(process.argv[2]);
assert.equal(base.hostname, "127.0.0.1", "Only the owned local test server is allowed");
const hash = data => createHash("sha256").update(data).digest("hex");
async function closeWithin(label, close) {
  let timer;
  try { await Promise.race([close(), new Promise((_, reject) => { timer = setTimeout(() => reject(Error(`${label} did not close within 30 seconds`)), 30000); })]); }
  finally { clearTimeout(timer); }
}
async function scenario(browser, width, implementer) {
  const context = await browser.newContext({ baseURL: base.href, viewport: { width, height: 900 }, acceptDownloads: true });
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(15000);
    const errors = [], actions = [];
    page.on("pageerror", e => errors.push(e.message));
    const runSnapshots = new Map();
    page.on("response", async response => {
      if (!response.ok() && response.url().endsWith("/workflow/actions")) console.error("Action rejected", await response.text());
      if (response.ok() && /\/runs\/[^/]+$/.test(new URL(response.url()).pathname)) {
        const run = await response.json().catch(() => null);
        if (run?.status === "completed") {
          const previous = runSnapshots.get(run.id);
          if (previous && JSON.stringify(previous) !== JSON.stringify(run)) console.error("Terminal drift", JSON.stringify(previous), JSON.stringify(run));
          runSnapshots.set(run.id, run);
        }
      }
    });
    page.on("request", request => { if (request.method() === "POST" && request.url().endsWith("/workflow/actions")) actions.push(request.postDataJSON()); });
    const registered = await page.request.post(new URL("/api/auth/register", base).href, { data: { email: `test-workflow-${width}@example.test`, password: "Synthetic-Workflow-293" } });
    assert.equal(registered.status(), 201, await registered.text());
    await page.goto(new URL("/product/", base).href);
    await page.getByRole("button", { name: "Начать свою задачу", exact: true }).click();
    for (let i = 0; i < 4; i++) await page.getByRole("button", { name: "Дальше", exact: true }).click();
    await page.getByRole("button", { name: "Открыть рабочее пространство примера" }).click();
    await page.getByRole("button", { name: "Начать свой проект", exact: true }).click();
    if (implementer) await page.getByRole("radio", { name: "Ответственный за реализацию" }).check();
    const sourcePolicy = page.getByRole("combobox", { name: /Источники для анализа/ });
    assert.equal(await sourcePolicy.inputValue(), "materials_only");
    if (!implementer) await sourcePolicy.selectOption("public_allowed");
    await page.getByLabel("Название проекта", { exact: true }).fill(`Сравнить сервисы ${width}`);
    await page.getByLabel("Какую задачу нужно решить?").fill("Выбрать сервис для обязательной выгрузки отчётов");
    await page.getByLabel("Контекст, факты и ссылки").fill("Только предоставленные материалы, объём пока неизвестен");
    const started = page.waitForResponse(r => r.request().method() === "POST" && /\/projects\/[^/]+\/runs$/.test(r.url()));
    await page.getByTestId("start-facilitation").click();
    const response = await started.catch(async error => { console.error("Initial request diagnostics", await page.locator('[role=\"alert\"], .error-note, .banner').allTextContents()); throw error; });
    assert.equal(response.status(), 201, await response.text());
    assert.equal(response.request().postDataJSON().sourcePolicy, implementer ? "materials_only" : "public_allowed");
    const prep = await response.json();
    const projectsPath = new URL(response.url()).pathname.replace(/\/runs$/, "");
    const statePath = `${projectsPath}/workflow`;
    await page.getByTestId("preliminary-analysis").getByText("Первичный разбор: обязательна выгрузка отчётов", { exact: true }).waitFor();
    const question = page.getByText("Какой месячный объём операций?", { exact: true });
    await question.waitFor();
    const ordering = await page.evaluate(() => {
      const a = document.querySelector('[data-testid="preliminary-analysis"]');
      const q = document.querySelector('.facilitator-questions, form[aria-label]');
      return Boolean(a) && (!q || Boolean(a.compareDocumentPosition(q) & Node.DOCUMENT_POSITION_FOLLOWING));
    });
    assert.equal(ordering, true, "Persisted preliminary analysis precedes the question");
    await page.getByLabel("Ответ фасилитатору").fill("Около 1000 операций в месяц");
    const answered = page.waitForResponse(r => r.request().method() === "POST" && r.url().endsWith(`/runs/${prep.id}/answers`));
    await page.getByRole("button", { name: "Ответить и продолжить" }).click();
    assert.equal((await answered).status(), 200);
    await page.getByTestId("accept-facilitator-plan").waitFor();
    await page.reload();
    await page.getByRole("button").filter({ hasText: `Сравнить сервисы ${width}` }).click();
    await page.getByTestId("preliminary-analysis").waitFor();
    await page.getByTestId("accept-facilitator-plan").click();
    const registry = page.getByRole("region", { name: "Реестр участников проекта" });
    await registry.getByLabel("Новая компетенция команды").fill("аналитик");
    const registration = page.waitForResponse(r => r.request().method() === "POST" && r.url().endsWith("/team/agents"));
    await registry.getByRole("button", { name: "Запросить участника" }).click();
    const teamReceipt = await registration;
    assert.equal(teamReceipt.status(), 200, await teamReceipt.text());
    const registrySnapshot = await teamReceipt.json();
    assert(registrySnapshot.agents.some(agent => agent.registration === "requested"), "Requested is not runtime availability");
    await registry.getByText("Регистрация запрошена · доступность ещё не подтверждена", { exact: true }).first().waitFor();
    await page.getByTestId("workflow-start-work").click();
    await page.getByTestId("workflow-start-work").click().catch(async error => {
      console.error("Understanding diagnostics", await (await page.request.get(statePath)).json(), await page.locator('[role="alert"], .error-note, .banner').allTextContents()); throw error;
    });
    await page.getByTestId("choose-option-B").waitFor().catch(async error => {
      console.error("Comparison diagnostics", await (await page.request.get(statePath)).json(), await page.locator('[role="alert"], .error-note, .banner').allTextContents()); throw error;
    });
    let state = await (await page.request.get(statePath)).json();
    assert.equal(state.selectedOptionId, null, "Recommendation is not a user choice");
    assert.equal(state.comparison.recommendedOptionId, "A");
    assert.equal(state.phase, "awaiting_selection", "No final phase before explicit choice");
    const comparisonRun = await (await page.request.get(`${projectsPath}/runs/${state.comparison.runId}`)).json();
    assert.equal(comparisonRun.artifacts.some(a => a.stageId === "result"), false, "No final document before explicit choice");
    assert.equal(await page.getByRole("button", { name: "Скачать результат", exact: true }).isEnabled(), true, "Intermediate comparison remains downloadable");
    assert.equal(await page.getByRole("button", { name: "Согласовать результат", exact: true }).isDisabled(), true, "Intermediate source is not an approved final result");
    await page.getByTestId("choose-option-B").click();
    const proceed = page.getByTestId("confirm-without-clarifications");
    await proceed.waitFor();
    // Measure before a click or focus can scroll the next action into view.
    const layout = await proceed.evaluate(button => {
      const thread = button.closest(".chat-thread");
      const header = thread.closest(".conversation").querySelector(".chat-header");
      const status = header.querySelector(".status-pill");
      const title = header.querySelector("h2").getBoundingClientRect();
      const pill = status.getBoundingClientRect();
      const frame = thread.getBoundingClientRect();
      const action = button.getBoundingClientRect();
      return {
        status: status.innerText.trim(),
        separated: title.right <= pill.left || pill.right <= title.left || title.bottom <= pill.top || pill.bottom <= title.top,
        fits: action.top >= frame.top && action.bottom <= frame.top + thread.clientHeight &&
          action.left >= frame.left && action.right <= frame.left + thread.clientWidth,
        overflow: thread.scrollWidth - thread.clientWidth,
      };
    });
    assert.equal(layout.status, "Подтвердите уточнения", "The header shows the next decision after selection");
    assert(layout.separated, "The status must not cover the conversation title");
    assert(layout.fits, "Continue without clarifications must be fully visible inside the conversation");
    assert.equal(layout.overflow, 0, "No horizontal scroll inside the conversation");
    await page.reload();
    await page.getByRole("button").filter({ hasText: `Сравнить сервисы ${width}` }).click();
    await page.getByTestId("confirm-without-clarifications").waitFor();
    state = await (await page.request.get(statePath)).json();
    assert.equal(state.selectedOptionId, "B");
    const chosen = state.comparison.options.find(option => option.id === "B");
    const history = await page.getByTestId("workflow-panel").locator("details ol li").allTextContents();
    assert(history.includes(`Выбран вариант «${chosen.title}»`), "Decision history identifies the selected option after reload");
    await page.getByLabel("Уточнения к вариантам").fill("Сохранить выгрузку отчётов в исходном формате");
    await page.getByTestId("confirm-clarifications").click();
    await page.locator(".artifact-head").getByRole("heading", { name: "Обоснование варианта Б", exact: true }).waitFor();
    await page.getByTestId("result-review").waitFor();
    assert.equal(await page.getByRole("button", { name: "Согласовать результат", exact: true }).isDisabled(), true, "Unreviewed result is not auto-ready");
    assert.equal(await page.getByRole("button", { name: "Скачать результат", exact: true }).isEnabled(), true, "Unreviewed source remains downloadable");
    for (const format of ["html", "docx", "md"]) {
      await page.getByRole("combobox", { name: "Формат скачивания" }).selectOption(format);
      const fetched = page.waitForResponse(r => r.url().endsWith(`/download/${format}`));
      const handed = page.waitForEvent("download");
      await page.getByRole("button", { name: "Скачать результат", exact: true }).click();
      const file = await handed, receipt = await fetched;
      assert.equal(receipt.status(), 200);
      const data = await readFile(await file.path());
      assert.equal(receipt.headers()["x-content-sha256"], hash(data));
      if (format === "docx") assert.equal(data.subarray(0, 2).toString(), "PK");
      else assert.match(data.toString(), /Обоснование варианта Б/);
    }
    state = await (await page.request.get(statePath)).json();
    assert.equal(state.phase, "result_ready");
    assert.equal(state.selection.optionId, "B");
    assert.equal(state.clarifications.withoutAdditional, false);
    assert.deepEqual(actions.map(action => action.type), ["accept_plan", "start_work", "start_work", "choose_option", "confirm_clarifications"]);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, "No horizontal scroll");
    assert.deepEqual(errors, []);
    console.log(`PASS workflow v2 ${width}px ${implementer ? "implementer" : "decision_owner"}: analysis before question, explicit B, clarification, unreviewed download and reload`);
  } finally { await closeWithin(`Context ${width}`, () => context.close()); }
}
(async () => {
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || "chrome", headless: true });
  try { await scenario(browser, 1440, false); await scenario(browser, 390, true); }
  finally { await closeWithin("Browser", () => browser.close()); }
})().catch(error => { console.error(error); process.exitCode = 1; });
