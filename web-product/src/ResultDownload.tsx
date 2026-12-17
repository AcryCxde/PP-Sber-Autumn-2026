import { useEffect, useRef, useState } from "react";
import { UNAUTHORIZED_EVENT, type CtfApi } from "./api.ts";
import { readResultDownload, resultDownloadPath, type ResultFormat } from "./resultDownloads.ts";

interface Props {
  api: CtfApi;
  projectId: string;
  runId: string;
  artifactId: string;
  formats: readonly ResultFormat[];
  loadingFormats: boolean;
  retryFormats: () => void;
  onDownload: () => void;
}

export function ResultDownload({ api, projectId, runId, artifactId, formats, loadingFormats, retryFormats, onDownload }: Props) {
  const [selected, setSelected] = useState<ResultFormat>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const format = selected && formats.includes(selected) ? selected : formats[0];

  useEffect(() => () => {
    request.current?.abort();
    request.current = null;
  }, []);

  async function download() {
    if (!format || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    // Leave time after the server's 35-second DOCX budget to transfer and verify the file.
    const timeout = setTimeout(() => controller.abort(), 45_000);
    setBusy(true);
    setError("");
    try {
      const route = resultDownloadPath(projectId, runId, artifactId, format);
      const response = await fetch(`${api.base.replace(/\/$/, "")}/${route}`, {
        credentials: "same-origin", signal: controller.signal,
      });
      if (response.status === 401) window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
      const { blob, name } = await readResultDownload(response, format);
      if (request.current !== controller || controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = name;
      try { link.click(); }
      finally { setTimeout(() => URL.revokeObjectURL(url), 1000); }
      onDownload();
    } catch (reason) {
      if (request.current === controller) {
        setError(controller.signal.aborted ? "Скачивание не завершилось вовремя. Повторите запрос." :
          reason instanceof Error ? reason.message : "Не удалось скачать результат");
      }
    } finally {
      clearTimeout(timeout);
      if (request.current === controller) {
        request.current = null;
        setBusy(false);
      }
    }
  }

  if (!format) return (
    <>
      <p className="helper" role="status">{loadingFormats ? "Проверяем форматы скачивания…" : "Сервис не подтвердил доступные форматы скачивания."}</p>
      <button type="button" className="secondary" disabled={loadingFormats} onClick={retryFormats}>Проверить форматы ещё раз</button>
    </>
  );
  return (
    <>
      <label className="field">
        <span className="field-label">Формат скачивания</span>
        <select className="input" value={format} disabled={busy}
          onChange={event => setSelected(formats.find(item => item === event.target.value))}>
          {formats.map(item => <option key={item} value={item}>{item.toUpperCase()}</option>)}
        </select>
      </label>
      <button type="button" className="secondary" disabled={busy} onClick={() => void download()}>
        {busy ? "Скачиваем…" : "Скачать результат"}
      </button>
      {error ? <p className="note" role="alert">{error}</p> : null}
    </>
  );
}
