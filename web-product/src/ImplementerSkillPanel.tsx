import { useEffect, useRef, useState } from "react";
import { ApiError, type CtfApi } from "./api.ts";
import type { SkillTarget } from "./csvSkill.ts";
import type { ImplementerSkillReceipt } from "./implementerSkill.ts";

type Props = { api: CtfApi; target: SkillTarget; saved: boolean; approved: boolean; hasFile: boolean; blocked: boolean };
type Action = "create" | "download";

export function ImplementerSkillPanel({ api, target, saved, approved, hasFile, blocked }: Props) {
  return (
    <section className="artifact csv-skill" aria-label="Скилл ответственного за реализацию">
      <p className="section-kicker">ДЛЯ ОТВЕТСТВЕННОГО ЗА РЕАЛИЗАЦИЮ</p>
      <h3>Скилл для проверки решения на площадке</h3>
      <p>Скилл использует подтверждённые ответы этого запуска и привязан к итоговому документу v{target.version}.</p>
      {!api.available ? <p className="helper">Сервис скиллов не подключён.</p> : !saved || !approved ? (
        <p className="helper">Сначала сохраните и согласуйте эту версию итогового результата.</p>
      ) : !hasFile ? <p className="helper">Полный файл итогового результата недоступен. Выберите другую версию.</p>
        : <SavedImplementerSkill api={api} target={target} blocked={blocked} />}
    </section>
  );
}

function SavedImplementerSkill({ api, target, blocked }: Pick<Props, "api" | "target" | "blocked">) {
  const { projectId, runId, artifactId, version } = target;
  const [receipt, setReceipt] = useState<ImplementerSkillReceipt | null>();
  const [lookupError, setLookupError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState<Action>();
  const [error, setError] = useState("");
  const action = useRef<Action | undefined>(undefined);
  const active = useRef(true);
  useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);
  useEffect(() => {
    let current = true;
    void api.implementerSkill({ projectId, runId, artifactId, version }).then(
      data => { if (current) setReceipt(data); },
      () => { if (current) setLookupError(true); },
    );
    return () => { current = false; };
  }, [api, projectId, runId, artifactId, version, refresh]);

  function refreshSkill() {
    setError("");
    setLookupError(false);
    setReceipt(undefined);
    setRefresh(n => n + 1);
  }

  async function perform(kind: Action) {
    if (blocked || action.current || (kind === "download" && !receipt)) return;
    setError("");
    action.current = kind;
    setBusy(kind);
    try {
      if (kind === "create") {
        const created = await api.createImplementerSkill(target);
        if (active.current) setReceipt(created);
      } else if (receipt) {
        const archive = await api.downloadImplementerSkill(receipt);
        if (!active.current) return;
        const url = URL.createObjectURL(archive);
        const link = document.createElement("a");
        link.href = url;
        link.download = `coreteams-implementer-skill-v${version}.zip`;
        try { link.click(); }
        finally { setTimeout(() => URL.revokeObjectURL(url), 1000); }
      }
    } catch (e) {
      if (!active.current) return;
      setError(kind === "download" ? (e instanceof Error ? e.message : "Не удалось скачать архив скилла.")
        : e instanceof ApiError && e.code === "skill_not_available"
          ? "Скилл недоступен для этой версии. Нужен сохранённый результат завершённого запуска с подтверждёнными вводными."
          : "Сервис не подтвердил создание скилла. Проверьте статус или повторите попытку.");
    } finally {
      action.current = undefined;
      if (active.current) setBusy(undefined);
    }
  }

  if (lookupError) return (
    <>
      <p className="note" role="alert">Не удалось проверить, есть ли скилл для этой версии.</p>
      <button type="button" className="secondary" disabled={blocked} onClick={refreshSkill}>Проверить ещё раз</button>
    </>
  );
  if (receipt === undefined) return <p className="helper" role="status">Проверяем, есть ли скилл для этой версии…</p>;
  return (
    <>
      {receipt ? (
        <>
          <p className="note" role="status">Черновик · нет подтверждения пробного запуска</p>
          <p className="helper">В архиве есть инструкция и пример. Чтобы попробовать скилл, откройте README.</p>
          <button type="button" className="secondary" disabled={blocked || Boolean(busy)} onClick={() => void perform("download")}>
            {busy === "download" ? "Скачиваем ZIP…" : "Скачать ZIP скилла"}
          </button>
        </>
      ) : (
        <div className="artifact-actions">
          <button type="button" className="primary" disabled={blocked || Boolean(busy)} onClick={() => void perform("create")}>
            {busy === "create" ? "Собираем скилл…" : "Создать скилл"}
          </button>
          {error ? <button type="button" className="secondary" disabled={blocked || Boolean(busy)} onClick={refreshSkill}>Проверить статус</button> : null}
        </div>
      )}
      {error ? <p className="note csv-skill-error" role="alert">{error}</p> : null}
    </>
  );
}
