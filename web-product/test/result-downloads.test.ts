import assert from "node:assert/strict";
import { test } from "node:test";
import { parseDownloadFormats, readResultDownload, resultDownloadPath } from "../src/resultDownloads.ts";

const source = "# Проверка\n\nУтреннее окно.\n";
const hex = (bytes: ArrayBuffer) => Array.from(new Uint8Array(bytes), x => x.toString(16).padStart(2, "0")).join("");
const sha256 = hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(source)));

function response(headers: Record<string, string> = {}, body = source) {
  return new Response(body, { headers: {
    "Content-Type": "text/markdown; charset=utf-8",
    "Content-Disposition": 'attachment; filename="coreteams-result-v1.md"',
    "X-Content-SHA256": sha256,
    "X-Source-SHA256": sha256,
    ...headers,
  } });
}

test("separates download capabilities from runner generation and defaults to HTML", () => {
  assert.equal(parseDownloadFormats({ outputFormats: { md: true, docx: true } }), undefined);
  assert.deepEqual(parseDownloadFormats({
    outputFormats: { md: true, docx: false }, downloadFormats: { html: true, md: true, docx: true },
    defaultDownloadFormat: "html",
  }), ["html", "docx", "md"]);
  assert.deepEqual(parseDownloadFormats({ downloadFormats: { html: true, md: true, docx: false } }), ["html", "md"]);
  assert.throws(() => parseDownloadFormats({ downloadFormats: { html: true } }));
});

test("pins downloads to the selected artifact's producing run", () => {
  assert.equal(resultDownloadPath("project/id", "old run", "a1", "md"),
    "projects/project%2Fid/runs/old%20run/artifacts/a1/download/md");
});

test("checks content, exact source for Markdown, MIME and safe attachment name", async () => {
  const file = await readResultDownload(response(), "md");
  assert.equal(file.name, "coreteams-result-v1.md");
  assert.equal(await file.blob.text(), source);
  await assert.rejects(readResultDownload(response({}, `${source}лишнее`), "md"), /контрольной суммой/);
  await assert.rejects(readResultDownload(response({"X-Source-SHA256": "0".repeat(64)}), "md"), /исходной версией/);
  await assert.rejects(readResultDownload(response({"Content-Type": "text/html"}), "md"), /формат/);
  await assert.rejects(readResultDownload(response({"Content-Disposition": 'attachment; filename="../a.md"'}), "md"), /имя/);
  await assert.rejects(readResultDownload(new Response(null, {status: 503}), "md"), /503/);
});
