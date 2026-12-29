// Run with the product Vite server and Playwright installed. The HTTP boundary is mocked.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { readFile } = require("node:fs/promises");

const baseURL = process.env.FIXTURE_URL || "http://127.0.0.1:4191";
const stamp = "2026-12-06T14:58:00Z";
const artifact = { id: "robot-a1", documentId: "result", stageId: "result", version: 1, title: "Неизменяемый робот", content: "# Что известно", saved: true, savedAt: stamp,
  file: { name: "result.md", sizeBytes: Buffer.byteLength("# Что известно"), contentType: "text/markdown", downloadUrl: "/api/runs/exec-robot-1/events/3/file" } };
const first = { id: "robot-run-1", revision: 1, status: "completed", stageId: "result", messages: [], artifacts: [artifact] };
const recent = { ...first, id: "robot-run-2", artifacts: [{ ...artifact, id: "robot-a2", version: 2 }] };
const questions = ["Кто отвечает за безопасность площадки?", "Есть ли подтверждённая схема маршрута?"];
const waiting = { ...first, id: "robot-clarification", status: "waiting_for_input", artifacts: [], question: {
  id: "robot-fork", questions: questions.map(text => ({ text, header: null, options: [], multi_select: false, allow_custom: true })),
} };
const newRun = { ...waiting, id: "new-implementer-run", question: { ...waiting.question, id: "new-implementer-question", questions: [waiting.question.questions[0]] } };
const zip = Buffer.from([80, 75, 5, 6, ...Array(18).fill(0)]);
const receipt = { projectId: "robot-server-project", runId: first.id, artifactId: artifact.id,
  technicalRunId: "exec-robot-1", resultVersionId: artifact.id,
  version: 1, status: "not_run", sha256: createHash("sha256").update(zip).digest("hex") };
const skillPath = `/api/v2/projects/${receipt.projectId}/runs/${receipt.runId}/artifacts/${receipt.artifactId}/implementer-skill`;

(async () => {
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || "chromium", headless: true });
  try {
    for (const width of [1440, 390]) {
      const context = await browser.newContext({ viewport: { width, height: 900 } });
      const page = await context.newPage(), errors = [];
      page.setDefaultTimeout(7500);
      page.on("pageerror", e => errors.push(e.message));
      let generated = false, lookupFailed = false;
      const creates = [], downloads = [], answers = [], starts = [];
      await page.route("**/api/**", async route => {
        const request = route.request(), path = new URL(request.url()).pathname;
        const json = (value, status = 200) => route.fulfill({ json: value, status });
        if (path === "/api/auth/me") return json({ id: "implementer-fixture", email: "fixture@example.test", role: "member", created_at: stamp });
        if (path === "/api/v2/projects" && request.method() === "POST") return json({ id: "new-implementer-project" });
        if (path === "/api/v2/projects/new-implementer-project/runs" && request.method() === "POST") {
          starts.push(request.postDataJSON());
          return json(newRun);
        }
        if (path === `/api/v2/projects/new-implementer-project/runs/${newRun.id}`) return json(newRun);
        if (path === `/api/v2/projects/robot-qa/runs/${waiting.id}`) return json(waiting);
        if (path === `/api/v2/projects/robot-qa/runs/${waiting.id}/answers`) {
          answers.push(request.postDataJSON());
          return json({ ...waiting, revision: 2, status: "completed", question: undefined });
        }
        if (path === skillPath && request.method() === "GET") {
          if (!lookupFailed) { lookupFailed = true; return json({ code: "skill_unavailable" }, 503); }
          return generated ? json(receipt) : json({ code: "skill_not_found" }, 404);
        }
        if (path === skillPath && request.method() === "POST") {
          creates.push(request.postDataJSON());
          if (creates.length === 1) return route.abort("failed");
          generated = true;
          return json(receipt, 201);
        }
        if (path === `${skillPath}/zip` && request.method() === "GET") {
          downloads.push(path);
          return route.fulfill({ contentType: "application/zip", body: zip });
        }
        if (path.includes("skill")) errors.push(`Unexpected request: ${request.method()} ${path}`);
        return route.fulfill({ status: 404 });
      });
      await page.goto(baseURL);
      await page.evaluate(async () => {
        const { KEY } = await import("/src/domain.ts");
        localStorage.setItem(`${KEY}:learned`, "true");
      });
      await page.getByRole("button", { name: /Новый проект/ }).click();
      const ownerRole = page.getByRole("radio", { name: "Владелец решения" });
      const implementerRole = page.getByRole("radio", { name: "Ответственный за реализацию" });
      assert(await ownerRole.isChecked());
      await implementerRole.check();
      assert(await implementerRole.isChecked());
      assert(!(await ownerRole.isChecked()));
      const current = await page.evaluate(async () => {
        const { KEY } = await import("/src/domain.ts");
        const draft = JSON.parse(localStorage.getItem(`${KEY}:implementer-fixture`));
        return draft.projects[0];
      });
      assert.equal(current.workflow, "facilitated");
      assert.equal(current.workflowVersion, 2);
      assert.equal(current.persona, "implementer");
      assert(current.team.includes("implementer"));
      const goal = "Уточнить условия испытания неизменяемого робота";
      await page.getByLabel("Название проекта").fill("Новая проверка площадки");
      await page.getByLabel("Какую задачу нужно решить?").fill(goal);
      const discuss = page.getByRole("button", { name: "Обсудить с фасилитатором", exact: true });
      await discuss.waitFor();
      assert(await discuss.isEnabled());
      assert.equal(await page.getByRole("button", { name: "К выбору команды" }).count(), 0);

      // Only a previously saved legacy draft uses the manual team and plan screens.
      const legacyTitle = "Сохранённая проверка площадки";
      await page.evaluate(async title => {
        const { KEY, newProject } = await import("/src/domain.ts");
        const key = `${KEY}:implementer-fixture`;
        const draft = JSON.parse(localStorage.getItem(key));
        draft.projects.push({ ...newProject(), title });
        localStorage.setItem(key, JSON.stringify(draft));
      }, legacyTitle);
      await page.reload();
      await page.getByRole("button").filter({ hasText: legacyTitle }).click();
      assert(await ownerRole.isChecked());
      await implementerRole.check();
      assert(await implementerRole.isChecked());
      await page.getByLabel("Какую задачу нужно решить?").fill(goal);
      await page.getByRole("button", { name: "К выбору команды" }).click();
      await page.getByRole("heading", { name: /Выберите команду/ }).waitFor();
      assert.equal(await page.getByText("Какое решение вы хотите принять или что получить?", { exact: true }).count(), 0);
      assert.equal(await page.getByRole("navigation", { name: "Подготовка проекта" }).getByRole("button", { name: /Вопросы/ }).count(), 0);
      await page.getByRole("button", { name: "← Вернуться к задаче" }).click();
      assert(await implementerRole.isChecked());
      await page.getByRole("button", { name: "К выбору команды" }).click();
      await page.getByRole("button", { name: "Команда подходит — к плану" }).click();
      assert.equal(await page.getByLabel("Название этапа 1").inputValue(), "Проверка технического решения");
      assert.equal(await page.getByLabel("Название этапа 2").count(), 0);
      await page.getByRole("button", { name: "План подходит — в рабочее пространство" }).click();
      await page.getByRole("button", { name: "Запустить работу команды" }).click();
      await page.getByText(questions[0], { exact: true }).waitFor();
      assert.equal(starts.length, 1);
      assert.deepEqual(starts[0].answers, ["", "", ""]);
      assert(starts[0].team.includes("implementer"));
      assert.equal(starts[0].stageId, "result");
      await page.evaluate(async ({ first, recent, receipt, stamp, waiting }) => {
        const { KEY, newProject, IMPLEMENTER_ROLE } = await import("/src/domain.ts");
        const p = { ...newProject(), id: "implementer-draft", serverId: receipt.projectId, step: 4, title: "Проект испытания робота", goal: "Проверяем площадку",
          run: recent, runs: [first], approvals: {
            [receipt.artifactId]: { receiptId: "agreed", artifactId: receipt.artifactId, version: 1, approved: true, approvedAt: stamp },
          } };
        p.team.push(IMPLEMENTER_ROLE);
        const q = { ...p, id: "implementer-qa", serverId: "robot-qa", title: "Уточнения по площадке", run: waiting, runs: [], approvals: {} };
        localStorage.setItem(`${KEY}:implementer-fixture`, JSON.stringify({ version: 3, projects: [p, q] }));
      }, { first, recent, receipt, stamp, waiting });

      const skill = page.getByRole("region", { name: "Скилл ответственного за реализацию" });
      const open = async () => {
        await page.reload();
        await page.getByRole("button").filter({ hasText: "Проект испытания робота" }).click();
        await skill.getByText(/Сначала сохраните и согласуйте/).waitFor();
        assert.equal(await skill.getByRole("button", { name: "Создать скилл" }).count(), 0);
        await page.getByLabel("Версия артефакта").selectOption(artifact.id);
      };
      const download = async () => {
        const event = page.waitForEvent("download");
        await skill.getByRole("button", { name: "Скачать ZIP скилла" }).click();
        const file = await event;
        assert.equal(file.suggestedFilename(), "coreteams-implementer-skill-v1.zip");
        assert.deepEqual(await readFile(await file.path()), zip);
      };

      await open();
      await skill.getByRole("alert").filter({ hasText: "Не удалось проверить" }).waitFor();
      await skill.getByRole("button", { name: "Проверить ещё раз" }).click();
      await skill.getByRole("button", { name: "Создать скилл" }).click();
      await skill.getByRole("alert").filter({ hasText: "не подтвердил создание" }).waitFor();
      await skill.getByRole("button", { name: "Создать скилл" }).click();
      await skill.getByText("Черновик · нет подтверждения пробного запуска").waitFor();
      assert.equal(await page.getByRole("region", { name: "Скилл для проверки CSV" }).count(), 0);
      assert.equal(await skill.getByRole("textbox").count(), 0);
      await download();
      await open();
      await skill.getByText("Черновик · нет подтверждения пробного запуска").waitFor();
      await download();
      assert.deepEqual(creates, [{}, {}]);
      assert.deepEqual(downloads, Array(2).fill(`${skillPath}/zip`));
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await page.reload();
      await page.getByRole("button").filter({ hasText: "Уточнения по площадке" }).click();
      await page.getByText(questions[0], { exact: true }).waitFor();
      assert.equal(await page.getByText(questions[1], { exact: true }).count(), 0);
      assert(await page.getByRole("button", { name: "К следующему вопросу" }).isDisabled());
      await page.getByLabel("Ответ фасилитатору").fill("Пока неизвестно");
      await page.getByRole("button", { name: "К следующему вопросу" }).click();
      await page.getByText(questions[1], { exact: true }).waitFor();
      assert.equal(await page.getByText(questions[0], { exact: true }).count(), 0);
      assert.equal(answers.length, 0);
      await page.getByLabel("Ответ фасилитатору").fill("Схема не подтверждена");
      const sent = page.waitForResponse(response => response.url().endsWith("/answers"));
      await page.getByRole("button", { name: "Ответить и продолжить" }).click();
      await sent;
      assert.deepEqual(answers, [{ questionId: waiting.question.id, answers: {
        [questions[0]]: "Пока неизвестно", [questions[1]]: "Схема не подтверждена",
      } }]);
      assert.deepEqual(errors, []);
      await context.close();
      console.log(`PASS implementer ZIP ${width}: V2 facilitation, legacy preparation, approved historical version, no manual inputs, retry, draft, unchanged download after reload, one question visible at a time`);
    }
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
