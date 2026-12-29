// Run with the product Vite server and Playwright installed. Network is mocked for this UI smoke test.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { readFile } = require("node:fs/promises");

const URL = process.env.FIXTURE_URL || "http://127.0.0.1:4191";
const stamp = "2026-12-04T17:00:00Z";
const content = "# Правила импорта\n\n| Поле | Тип |\n| --- | --- |\n| **Имя** | Текст |\n\n<em>Данные из файла</em>\n\n![Пример](/preview.png)";
const artifact = { id: "csv-a1", documentId: "result", stageId: "result", version: 1, title: "Итог CSV", content, saved: true, savedAt: stamp,
  file: { name: "result.md", sizeBytes: Buffer.byteLength(content), contentType: "text/markdown", downloadUrl: "/api/runs/exec-csv-1/events/3/file" } };
const first = { id: "csv-run-1", revision: 1, status: "completed", stageId: "result", messages: [], artifacts: [artifact] };
const recent = { ...first, id: "csv-run-2", artifacts: [{ ...artifact, id: "csv-a2", version: 2 }] };
const zip = Buffer.from([80, 75, 5, 6, ...Array(18).fill(0)]);
const receipt = { projectId: "csv-server-project", runId: first.id, artifactId: artifact.id,
  version: 1, status: "not_run", sha256: createHash("sha256").update(zip).digest("hex") };
const skillPath = `/api/v2/projects/${receipt.projectId}/runs/${receipt.runId}/artifacts/${receipt.artifactId}/skill`;

(async () => {
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || "chromium", headless: true });
  try {
    for (const width of [1440, 390]) {
      const context = await browser.newContext({ viewport: { width, height: 900 } });
      const page = await context.newPage(), errors = [];
      page.setDefaultTimeout(7500);
      page.on("pageerror", e => errors.push(e.message));
      let generated = false, lookupFailed = false;
      const creates = [], downloads = [];
      await page.route("**/api/**", async route => {
        const request = route.request(), path = new globalThis.URL(request.url()).pathname;
        const json = (value, status = 200) => route.fulfill({ json: value, status });
        if (path === "/api/auth/me") return json({ id: "csv-fixture", email: "fixture@example.test", role: "member", created_at: stamp });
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
        if (path.includes("/skill")) errors.push(`Unexpected request: ${request.method()} ${path}`);
        return route.fulfill({ status: 404 });
      });
      await page.goto(URL);
      await page.evaluate(async ({ first, recent, receipt, stamp }) => {
        const { KEY, newProject } = await import("/src/domain.ts");
        const p = { ...newProject(), id: "csv-draft", serverId: receipt.projectId, step: 4, title: "Проект проверки заявок", goal: "Проверяем CSV", run: recent, runs: [first], approvals: {
          [receipt.artifactId]: { receiptId: "agreed", artifactId: receipt.artifactId, version: 1, approved: true, approvedAt: stamp },
        } };
        localStorage.setItem(`${KEY}:csv-fixture`, JSON.stringify({ version: 3, projects: [p] }));
      }, { first, recent, receipt, stamp });

      const skill = page.getByRole("region", { name: "Скилл для проверки CSV" });
      const open = async () => {
        await page.reload();
        await page.getByRole("button").filter({ hasText: "Проект проверки заявок" }).click();
        await skill.getByText(/Сначала сохраните и согласуйте/).waitFor(); // current v2 is unapproved
        await page.getByLabel("Версия артефакта").selectOption(artifact.id);
        const preview = page.locator(".artifact .document");
        assert.equal(await preview.locator("table td strong").innerText(), "Имя");
        assert.equal(await preview.locator("em, img").count(), 0, "Raw HTML and embedded images stay inert");
        assert.equal(await preview.evaluate(el => el.scrollWidth <= el.clientWidth), true);
      };
      const download = async () => {
        const event = page.waitForEvent("download");
        await skill.getByRole("button", { name: "Скачать архив скилла" }).click();
        const file = await event;
        assert.equal(file.suggestedFilename(), "coreteams-csv-skill-v1.zip");
        assert.deepEqual(await readFile(await file.path()), zip);
      };

      await open();
      await skill.getByRole("alert").filter({ hasText: "Не удалось проверить" }).waitFor();
      await skill.getByRole("button", { name: "Проверить ещё раз" }).click();
      await skill.getByRole("button", { name: "Настроить CSV-скилл" }).click();
      await skill.getByLabel("Обязательные столбцы").fill("Номер\nДата");
      await skill.getByLabel(/Столбцы для поиска дублей/).fill("Номер");
      await skill.getByRole("button", { name: "Собрать скилл" }).click();
      await skill.getByRole("alert").filter({ hasText: "не подтвердил создание" }).waitFor();
      await skill.getByRole("button", { name: "Собрать скилл" }).click();
      await skill.getByText("Черновик · нет подтверждения пробного запуска").waitFor();
      await download();
      await open();
      await skill.getByText("Черновик · нет подтверждения пробного запуска").waitFor();
      await download();
      assert.deepEqual(creates, Array(2).fill({ requiredColumns: ["Номер", "Дата"], uniqueColumns: ["Номер"] }));
      assert.deepEqual(downloads, Array(2).fill(`${skillPath}/zip`));
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      assert.deepEqual(errors, []);
      await context.close();
      console.log(`PASS CSV skill ${width}: requires approval; retries lookup/create; honest draft; exact historical ZIP after reload`);
    }
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
