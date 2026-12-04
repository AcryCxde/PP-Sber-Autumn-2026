import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, type CtfApi } from "./api.ts";
import { csvSkillRules, type SkillReceipt, type SkillTarget } from "./csvSkill.ts";

export function CsvSkillPanel({ api, target, saved, approved, hasFile, blocked }: {
  api: CtfApi;
  target: SkillTarget;
  saved: boolean;
  approved: boolean;
  hasFile: boolean;
  blocked: boolean;
}) {
  return (
    <section className="artifact csv-skill" aria-label="Скилл для проверки CSV">
      <p className="section-kicker">ДЛЯ ОТВЕТСТВЕННОГО ЗА РЕАЛИЗАЦИЮ</p>
      <h3>Скилл для проверки CSV</h3>
      <p>Проверьте похожую таблицу в следующий раз по тем же правилам. Скилл будет связан с итоговым документом v{target.version}.</p>
      {!api.available ? <p className="helper">Сервис скиллов не подключён.</p> : !saved || !approved ? (
        <p className="helper">Сначала сохраните и согласуйте эту версию итогового результата.</p>
      ) : !hasFile ? <p className="helper">Полный файл итогового результата недоступен. Выберите другую версию.</p>
        : <SavedCsvSkill api={api} target={target} blocked={blocked} />}
    </section>
  );
}

function SavedCsvSkill({ api, target, blocked }: { api: CtfApi; target: SkillTarget; blocked: boolean }) {
  const { projectId, runId, artifactId, version } = target;
  const [receipt, setReceipt] = useState<SkillReceipt | null>();
  const [lookupError, setLookupError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [editing, setEditing] = useState(false);
  const [required, setRequired] = useState("");
  const [unique, setUnique] = useState("");
  const [action, setAction] = useState<"create" | "download">();
  const busy = useRef(false);
  const active = useRef(true);
  const [error, setError] = useState("");

  useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);
  useEffect(() => {
    let active = true;
    void api.csvSkill({ projectId, runId, artifactId, version }).then(
      data => { if (active) setReceipt(data); },
      () => { if (active) setLookupError(true); },
    );
    return () => { active = false; };
  }, [api, projectId, runId, artifactId, version, refresh]);

  function refreshSkill() {
    setError("");
    setLookupError(false);
    setReceipt(undefined);
    setRefresh(n => n + 1);
  }

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (blocked || busy.current) return;
    setError("");
    let rules;
    try { rules = csvSkillRules(required, unique); }
    catch (e) { setError(e instanceof Error ? e.message : "Проверьте правила для столбцов."); return; }
    setAction("create");
    busy.current = true;
    try {
      setReceipt(await api.createCsvSkill(target, rules));
    } catch (e) {
      setError(e instanceof ApiError && e.code === "skill_rules_conflict"
        ? "У этой версии уже есть скилл с другими правилами. Проверьте статус для скачивания или создайте новую версию результата для других правил."
        : e instanceof ApiError && e.code === "skill_not_available"
          ? "Скилл доступен для завершённого и согласованного итогового результата. Проверьте выбранную версию."
          : e instanceof ApiError && e.status === 422
            ? "Сервис не принял правила. Проверьте названия столбцов и попробуйте ещё раз."
            : "Сервис не подтвердил создание скилла. Проверьте статус или повторите с теми же правилами.");
    } finally {
      setAction(undefined);
      busy.current = false;
    }
  }

  async function download() {
    if (!receipt || blocked || busy.current) return;
    setError("");
    setAction("download");
    busy.current = true;
    try {
      const archive = await api.downloadCsvSkill(receipt);
      if (!active.current) return;
      const url = URL.createObjectURL(archive);
      const link = document.createElement("a");
      link.href = url;
      link.download = `coreteams-csv-skill-v${version}.zip`;
      try { link.click(); }
      finally { setTimeout(() => URL.revokeObjectURL(url), 1000); }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Не удалось скачать архив скилла.");
    } finally {
      setAction(undefined);
      busy.current = false;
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
          <p className="helper">После скачивания откройте README в архиве. В нём указано, как применить скилл к новой таблице.</p>
          <button type="button" className="secondary" disabled={blocked || Boolean(action)} onClick={() => void download()}>
            {action === "download" ? "Скачиваем архив…" : "Скачать архив скилла"}
          </button>
        </>
      ) : editing ? (
        <form onSubmit={create}>
          <p className="helper">Введите точные названия из первой строки CSV, по одному на строку.</p>
          <label className="field">
            Обязательные столбцы
            <textarea name="csv-skill-required" rows={3} value={required} onChange={e => setRequired(e.target.value)}
              placeholder={"Номер заявки\nДата"} required disabled={blocked || Boolean(action)} />
          </label>
          <label className="field">
            Столбцы для поиска дублей (необязательно)
            <textarea name="csv-skill-unique" rows={2} value={unique} onChange={e => setUnique(e.target.value)}
              placeholder="Номер заявки" disabled={blocked || Boolean(action)} />
          </label>
          <p className="helper">Если столбцов несколько, дублем считается совпадение всех перечисленных значений.</p>
          <div className="artifact-actions">
            <button type="submit" className="primary" disabled={blocked || Boolean(action)}>
              {action === "create" ? "Собираем скилл…" : "Собрать скилл"}
            </button>
            {error ? <button type="button" className="secondary" disabled={blocked || Boolean(action)} onClick={refreshSkill}>Проверить статус</button> : null}
          </div>
        </form>
      ) : <button type="button" className="secondary" disabled={blocked} onClick={() => setEditing(true)}>Настроить CSV-скилл</button>}
      {error ? <p className="note csv-skill-error" role="alert">{error}</p> : null}
    </>
  );
}
