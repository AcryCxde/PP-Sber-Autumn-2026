const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { readFile } = require("node:fs/promises");

const base = new URL(process.argv[2]);
assert.equal(base.hostname, "127.0.0.1", "Only the owned local test server is allowed");
const question = "Площадка уже выбрана и когда она доступна?";
const executionQuestion = "Какой срок согласован для первого шага?";
const finalHeading = "Итоговая проверка";
const source = Buffer.from(`# ${finalHeading}\n\nУсловия и следующий шаг.\n`);
const hash = (bytes) => createHash("sha256").update(bytes).digest("hex");
const postRun = (response) => response.request().method() === "POST" && /\/projects\/[^/]+\/runs$/.test(response.url());

async function answerQuestion(page, path, text, answer, runId) {
  const waiting = await ready(page, path, "waiting_for_input");
  assert.deepEqual(waiting.question.questions.map(it => it.text), [text]);
  await page.getByText(text, { exact: true }).waitFor();
  await page.getByLabel("Ответ фасилитатору").fill(answer);
  const submitted = page.waitForResponse(response => response.url().endsWith(`${path}/answers`));
  await page.getByRole("button", { name: "Ответить и продолжить" }).click();
  const acknowledged = await submitted;
  assert.equal(acknowledged.status(), 200, await acknowledged.text());
  assert.equal((await acknowledged.json()).id, runId);
}

async function ready(page, path, status) {
  const deadline = Date.now() + 8_000;
  let run;
  do {
    const response = await page.request.get(path);
    assert(response.ok(), await response.text());
    run = await response.json();
    if (run.status === status) return run;
    assert(!["failed", "outcome_unknown"].includes(run.status), JSON.stringify(run));
    await new Promise(resolve => setTimeout(resolve, 100));
  } while (Date.now() < deadline);
  assert.fail(`Expected ${status}; last snapshot: ${JSON.stringify(run)}`);
}

async function sidebarEvidence(page, role, outcome) {
  const evidence = page.getByRole("region", { name: "Команда проекта", exact: true });
  const label = evidence.getByText(role, { exact: true });
  const status = evidence.getByText(outcome, { exact: true });
  await label.waitFor();
  await status.waitFor();
  assert.equal(await evidence.locator("li").count(), 1, "Only the latest event per current-run role is shown");
  for (const text of [label, status]) {
    await text.scrollIntoViewIfNeeded();
    assert.equal(await text.isVisible(), true);
    assert.equal(await text.evaluate(element => {
      const rect = element.getBoundingClientRect();
      const style = getComputedStyle(element);
      return rect.left >= 0 && rect.right <= innerWidth && rect.top >= 0 && rect.bottom <= innerHeight &&
        element.scrollWidth <= element.clientWidth && Number.parseFloat(style.fontSize) >= 12;
    }), true, "Role evidence must be readable and unclipped at the scenario viewport");
  }
  return evidence;
}

async function download(page, format) {
  const responseEvent = page.waitForResponse(response => response.url().endsWith(`/download/${format}`));
  const downloadEvent = page.waitForEvent("download");
  await page.getByRole("combobox", { name: "Формат скачивания" }).selectOption(format);
  await page.getByRole("button", { name: "Скачать результат", exact: true }).click();
  const response = await responseEvent;
  assert.equal(response.status(), 200, await response.text().catch(() => ""));
  const file = await downloadEvent;
  assert.match(file.suggestedFilename(), new RegExp(`^coreteams-result-v1\\.${format}$`));
  const data = await readFile(await file.path());
  assert.equal(response.headers()["x-content-sha256"], hash(data));
  assert.equal(response.headers()["x-source-sha256"], hash(source));
  return data;
}

async function scenario(browser, { n, width, implementer, sufficient, answer }) {
  const context = await browser.newContext({ baseURL: base.href, viewport: { width, height: 900 }, acceptDownloads: true });
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(9_000);
    const errors = [], starts = [];
    let capabilityRequests = 0;
    if (sufficient) await page.route("**/api/v2/capabilities", route => {
      capabilityRequests += 1;
      return capabilityRequests === 1 ? route.fulfill({ status: 503 }) : route.continue();
    });
    page.on("pageerror", error => errors.push(error.message));
    page.on("request", request => {
      if (request.method() === "POST" && /\/api\/v2\/projects\/[^/]+\/runs$/.test(request.url()))
        starts.push(request.postDataJSON());
    });
    const registration = await page.request.post(new URL("/api/auth/register", base).href, { data: {
      email: `test-persona-${n}@example.test`, password: "Synthetic-PPS-293",
    } });
    assert.equal(registration.status(), 201, await registration.text());
    const title = `Площадка, сценарий ${n}`;
    await page.goto(new URL("/product/?workflow=1", base).href);
    await page.getByRole("button", { name: "Начать свою задачу", exact: true }).click();
    const nextTour = page.getByRole("button", { name: "Дальше", exact: true });
    for (let step = 0; step < 4; step++) await nextTour.click();
    await page.getByRole("button", { name: "Открыть рабочее пространство примера" }).click();
    await page.getByRole("button", { name: "Начать свой проект", exact: true }).click();
    if (implementer) await page.getByRole("radio", { name: "Ответственный за реализацию" }).check();
    await page.getByLabel("Название проекта", { exact: true }).fill(title);
    await page.getByLabel("Какую задачу нужно решить?").fill(implementer ? "Техническая персона: составить план проверки" : "Составить план проверки");
    await page.getByLabel("Контекст, факты и ссылки").fill(sufficient ? "Данных достаточно: место известно и согласовано." : "Нужно выяснить условия площадки.");
    await page.getByLabel("Добавить вводные файлы").setInputFiles({
      name: "brief.txt", mimeType: "text/plain", buffer: Buffer.from("A synthetic material for the facilitator\n"),
    });
    await page.getByRole("button").filter({ hasText: "brief.txt" }).waitFor();
    const startFacilitation = page.getByRole("button", { name: "Обсудить с фасилитатором" });
    await startFacilitation.waitFor();
    const prepRequest = page.waitForResponse(postRun);
    await startFacilitation.click();
    const prepResponse = await prepRequest;
    assert.equal(prepResponse.status(), 201, await prepResponse.text());
    const preparation = await prepResponse.json();
    const path = new URL(prepResponse.url()).pathname + `/${preparation.id}`;
    assert.equal(preparation.facilitation, true);
    assert.equal(starts[0].stageId, "facilitation");

    if (!sufficient) {
      await ready(page, path, "waiting_for_input");
      assert.equal(starts.length, 1);
      await page.reload();
      await page.getByRole("button").filter({ hasText: title }).click();
      await answerQuestion(page, path, question, answer, preparation.id);
    } else {
      const failed = await ready(page, path, "failed");
      assert.equal(failed.errorCode, "facilitator_plan_invalid");
      assert(failed.retryAttemptId);
      assert.equal(await page.getByRole("button", { name: "План подходит — выбрать команду" }).count(), 0);
      const retryResponse = page.waitForResponse(response => response.url().endsWith(`${path}/retry`));
      await page.getByRole("button", { name: "Повторить на доступной модели" }).click();
      const retried = await retryResponse;
      assert.equal(retried.status(), 200, await retried.text());
      assert.equal((await retried.json()).id, preparation.id);
    }

    const prepared = await ready(page, path, "completed");
    assert.equal(starts.length, 1, "No execution before accepting the plan");
    const expected = sufficient ? "Подготовить согласованный план проверки" : answer.includes("утром") ? "Согласовать утреннее окно" : "Уточнить условия выбора площадки";
    assert.equal(prepared.facilitatorPlan?.summary, expected, JSON.stringify(prepared));
    assert.deepEqual(prepared.roleEvents ?? [], [], "Preparation must not claim execution by roles");
    assert.equal(await page.getByRole("region", { name: "Команда проекта", exact: true }).count(), 0,
      "Team execution evidence is not shown during preparation");
    if (answer) assert.equal(prepared.messages.filter(it => it.role === "user" && it.text === answer).length, 1);
    const proposal = page.getByRole("region", { name: "План фасилитатора" });
    await proposal.getByText(expected, { exact: true }).waitFor();
    let acceptedPreparation = preparation.id;
    if (sufficient) {
      await page.getByTestId("restart-facilitation").click();
      await page.getByLabel("Контекст, факты и ссылки").fill("Данных достаточно. Уточнённые вводные: встреча в понедельник");
      const revisedRequest = page.waitForResponse(postRun);
      await startFacilitation.click();
      const revisedResponse = await revisedRequest;
      assert.equal(revisedResponse.status(), 201, await revisedResponse.text());
      assert.equal(revisedResponse.url(), prepResponse.url());
      const revised = await revisedResponse.json();
      assert.notEqual(revised.id, preparation.id);
      const revisedPlan = await ready(page, `${new URL(revisedResponse.url()).pathname}/${revised.id}`, "completed");
      assert.equal(revisedPlan.facilitatorPlan?.summary, "Назначить встречу на понедельник");
      assert.deepEqual(await (await page.request.get(path)).json(), prepared);
      await proposal.getByText("Назначить встречу на понедельник", { exact: true }).waitFor();
      acceptedPreparation = revised.id;
    }
    const preparationCount = sufficient ? 2 : 1;
    await proposal.getByRole("button", { name: "План подходит — выбрать команду" }).click();
    const team = page.getByRole("region", { name: "Выбор команды" });
    await team.waitFor();
    assert.equal(starts.length, preparationCount);
    const workRequest = page.waitForResponse(postRun);
    await team.getByRole("button", { name: "Подтвердить команду и запустить работу" }).click();
    const workResponse = await workRequest;
    assert.equal(workResponse.status(), 201, await workResponse.text());
    const execution = await workResponse.json();
    assert.equal(starts[preparationCount].facilitationRunId, acceptedPreparation);
    assert.notEqual(execution.id, acceptedPreparation);
    assert.equal(starts[preparationCount].team.includes("implementer"), Boolean(implementer));
    const runPath = new URL(workResponse.url()).pathname + `/${execution.id}`;
    if (!sufficient) {
      const waiting = await ready(page, runPath, "waiting_for_input");
      assert.deepEqual(waiting.roleEvents, []);
      await page.getByText(executionQuestion, { exact: true }).waitFor();
      const waitingEvidence = page.getByRole("region", { name: "Команда проекта", exact: true });
      const waitingText = waitingEvidence.getByText("Ожидаем события ролей текущего запуска. Выбор команды не подтверждает исполнение.", { exact: true });
      await waitingText.waitFor();
      assert.equal(await waitingText.isVisible(), true);
      assert.equal(await waitingEvidence.locator("li").count(), 0, "Selected team is not observed work");
      await answerQuestion(page, runPath, executionQuestion, "До пятницы", execution.id);
    }
    const run = await ready(page, runPath, "completed");
    const final = run.artifacts.find(artifact => artifact.documentId === "result");
    assert(final?.saved);
    const sidebar = page.getByRole("complementary", { name: "Навигация по проекту" });
    assert.deepEqual(run.roleEvents.map(event => [event.roleId, event.type]), [
      ["architect", "role.started"], ["architect", "role.completed"],
    ]);
    assert.equal(await page.getByRole("heading", { name: "Исполнение по событиям сервиса" }).count(), 0);
    await sidebarEvidence(page, "Архитектор", "работа завершена");
    await sidebar.getByRole("button", { name: /Команда проекта/ }).click();
    await page.getByRole("heading", { name: "Исполнение по событиям сервиса" }).waitFor();
    await page.locator(".role-evidence").getByText(/Архитектор: работа начата/).waitFor();
    await page.locator(".role-evidence").getByText(/Архитектор: работа завершена/).waitFor();
    const stages = sidebar.getByRole("navigation", { name: "Этапы работы" });
    await stages.getByRole("button", { name: /Итог/ }).click();
    await page.locator(".artifact-head").getByRole("heading", { name: finalHeading, exact: true }).waitFor();
    if (sufficient) {
      assert.equal(capabilityRequests, 1);
      await page.getByRole("button", { name: "Проверить форматы ещё раз" }).click();
      await page.getByRole("combobox", { name: "Формат скачивания" }).waitFor();
      assert.equal(capabilityRequests, 2);
    }
    assert.equal(await page.getByRole("combobox", { name: "Формат скачивания" }).inputValue(), "html");
    const html = await download(page, "html");
    assert.match(html.toString(), /Итоговая проверка/);
    assert.deepEqual(await download(page, "md"), source);
    const docx = await download(page, "docx");
    assert.equal(docx.subarray(0, 2).toString(), "PK");
    assert.equal(starts.length, preparationCount + 1, "Format changes must not create runs");
    assert.equal(await page.getByRole("button", { name: "Скачать ZIP версии" }).count(), 0);

    const root = await page.request.get(new URL("/", base).href);
    assert.equal(root.status(), 200);
    const classic = await root.text();
    assert.match(classic, /<title>CoreTeams<\/title>/);
    assert.doesNotMatch(classic, /src="\/product\/assets\//);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);

    if (implementer) {
      const skill = page.getByRole("region", { name: "Скилл ответственного за реализацию" });
      assert.equal(await skill.getByRole("button", { name: "Создать скилл" }).count(), 0);
      await page.getByRole("button", { name: "Согласовать результат" }).click();
      await skill.getByRole("button", { name: "Создать скилл" }).click();
      const skillEvent = page.waitForEvent("download");
      await skill.getByRole("button", { name: "Скачать ZIP скилла" }).click();
      const zip = await skillEvent;
      assert.equal((await readFile(await zip.path())).subarray(0, 2).toString(), "PK");
      await page.getByLabel("Вопрос или замечание к результату").fill("Уточните следующий шаг");
      const revisionRequest = page.waitForResponse(postRun);
      await page.getByRole("button", { name: "Доработать в новом запуске" }).click();
      const revised = await (await revisionRequest).json();
      assert.equal(revised.parentRunId, execution.id);
      const reworked = await ready(page, `${new URL(workResponse.url()).pathname}/${revised.id}`, "completed");
      assert.deepEqual(reworked.roleEvents.map(event => [event.roleId, event.type]), [
        ["test", "role.started"], ["test", "role.failed"],
      ]);
      await page.locator(".artifact-head").getByRole("heading", { name: "Вторая версия", exact: true }).waitFor();
      assert.equal(await page.getByRole("heading", { name: "Исполнение по событиям сервиса" }).count(), 0);
      const currentEvidence = await sidebarEvidence(page, "Тестировщик", "ошибка при выполнении");
      assert.equal(await currentEvidence.getByText("Архитектор", { exact: true }).count(), 0,
        "The parent run's role must not leak into current-run navigation");
      await sidebar.getByRole("button", { name: /Команда проекта/ }).click();
      const history = page.locator(".role-evidence");
      await history.getByText(/Архитектор: работа начата/).waitFor();
      await history.getByText(/Архитектор: работа завершена/).waitFor();
      await history.getByText(/Тестировщик: работа начата/).waitFor();
      await history.getByText(/Тестировщик: ошибка при выполнении/).waitFor();
      await stages.getByRole("button", { name: /Итог/ }).click();
      await page.getByLabel("Версия артефакта").selectOption(final.id);
      assert.deepEqual(await download(page, "md"), source);
    } else {
      assert.equal(await page.getByRole("region", { name: "Скилл ответственного за реализацию" }).count(), 0);
      assert.equal(await page.getByRole("region", { name: "Скилл для проверки CSV" }).count(), 0);
    }
    assert.deepEqual(errors, []);
    console.log(`PASS persona ${n} at ${width}px: ${expected}; saved HTML/DOCX/MD`);
  } finally { await context.close(); }
}

(async () => {
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || "chrome", headless: true });
  try {
    await scenario(browser, { n: 1, width: 1440, answer: "Площадка согласована, доступ только утром" });
    await scenario(browser, { n: 2, width: 390, implementer: true, answer: "Площадка ещё не выбрана" });
    await scenario(browser, { n: 3, width: 1440, sufficient: true });
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
