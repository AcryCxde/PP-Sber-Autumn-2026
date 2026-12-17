const FORMATS = ["html", "docx", "md"] as const;
export type ResultFormat = typeof FORMATS[number];

const CONTENT_TYPES: Record<ResultFormat, string> = {
  html: "text/html",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  md: "text/markdown",
};
const SHA256 = /^[\da-f]{64}$/;
const ATTACHMENT = /^attachment;\s*filename="?([\w-]{1,120}\.(?:html|docx|md))"?(?:;|$)/i;

export function parseDownloadFormats(value: unknown): ResultFormat[] | undefined {
  if (!value || typeof value !== "object" || !("downloadFormats" in value)) return undefined;
  const formats = value.downloadFormats;
  if (!formats || typeof formats !== "object" || !("html" in formats) || !("docx" in formats) || !("md" in formats) ||
      typeof formats.html !== "boolean" || typeof formats.docx !== "boolean" || typeof formats.md !== "boolean")
    throw new Error("Сервис вернул несовместимый список форматов скачивания");
  return FORMATS.filter(format => formats[format]);
}

export function resultDownloadPath(projectId: string, runId: string, artifactId: string, format: ResultFormat): string {
  return `projects/${encodeURIComponent(projectId)}/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(artifactId)}/download/${format}`;
}

export async function readResultDownload(response: Response, format: ResultFormat): Promise<{ blob: Blob; name: string }> {
  if (!response.ok) throw new Error(`Не удалось скачать полную версию (${response.status}). Повторите запрос или выберите другой формат.`);
  const type = response.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase();
  if (type !== CONTENT_TYPES[format]) throw new Error("Сервис вернул другой формат файла");
  const name = ATTACHMENT.exec(response.headers.get("Content-Disposition") ?? "")?.[1];
  if (!name?.endsWith(`.${format}`)) throw new Error("Сервис вернул недопустимое имя файла");
  const digest = response.headers.get("X-Content-SHA256") ?? "";
  const source = response.headers.get("X-Source-SHA256") ?? "";
  if (!SHA256.test(digest) || !SHA256.test(source)) throw new Error("Сервис не подтвердил файл контрольной суммой");
  if (format === "md" && digest !== source) throw new Error("Markdown не совпадает с исходной версией");
  const blob = await response.blob();
  const hash = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
  const actual = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("");
  if (actual !== digest) throw new Error("Файл не совпадает с подтверждённой контрольной суммой");
  return { blob, name };
}
