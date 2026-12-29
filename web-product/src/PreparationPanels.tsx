import type { Run } from "./domain.ts";
import type { Research } from "./preparation.ts";
import { MessageMarkdown } from "./MessageMarkdown.tsx";

export function PreliminaryAnalysisPanel({ run }: { run?: Run }) {
  const analysis = run?.preliminaryAnalysis;
  if (!analysis) return null;
  return <section className="facilitator-plan" aria-label="Первичный разбор" data-testid="preliminary-analysis">
    <p className="section-kicker">ПЕРВИЧНЫЙ РАЗБОР · ВЕРСИЯ {analysis.revision}</p>
    <h3>{analysis.state === "partial" ? "Частичный разбор вводных" : "Разбор вводных готов"}</h3>
    {([["Что удалось выяснить", analysis.findings], ["Возможные подходы", analysis.approaches],
      ["Допущения", analysis.assumptions], ["Что пока неизвестно", analysis.unknowns]] as const).map(([title, items]) =>
      <div key={title}><h4>{title}</h4>{items.length ? <ul>{items.map(text => <li key={text}><MessageMarkdown text={text} /></li>)}</ul> : <p className="muted">Не указано в разборе.</p>}</div>)}
    {analysis.externalClaims.length ? <details><summary>Основания выводов</summary><ul>
      {analysis.externalClaims.map((claim, i) => <li key={i}>Вывод {claim.findingIndex + 1}: <q>{claim.quote}</q>
        <small> · {run.research?.sources.find(s => s.id === claim.sourceId)?.title || claim.sourceId}</small></li>)}
    </ul></details> : null}
    <p className="muted">Это подготовка, не итоговый результат. Цитата подтверждает связь с прочитанным фрагментом, но не истинность вывода.</p>
  </section>;
}
const stateLabels: Record<Research["state"], string> = { running: "Поиск и чтение продолжаются", complete: "Источники прочитаны",
  partial: "Источники получены частично", blocked: "Внешний поиск недоступен", outcome_unknown: "Исход поиска не подтверждён" };
const reasons: Record<Research["reasons"][number], string> = { tool_unavailable: "Инструмент поиска не подключён", access_denied: "Доступ к поиску не разрешён",
  provider_error: "Ошибка поставщика поиска", network_error: "Сетевая ошибка при поиске или чтении", no_relevant_result: "Подходящие источники не найдены" };
const capability = { configured: "подключён", unavailable: "недоступен", denied: "не разрешён" };
export function SourceEvidencePanel({ run }: { run?: Run }) {
  if (run?.workflowVersion !== 2) return null;
  const research = run.research;
  return <section className="source-evidence" aria-label="Источники и ограничения">
    <h3>Источники и ограничения</h3>
    {!research ? <p className="muted">Сервис ещё не подтвердил поиск и чтение внешних источников.</p> : <>
      <p role="status">{stateLabels[research.state]}</p>
      <p className="muted">Поиск: {capability[research.capabilities.search]}. Чтение: {capability[research.capabilities.read]}.</p>
      {research.reasons.length ? <ul>{research.reasons.map(reason => <li key={reason}>{reasons[reason]}</li>)}</ul> : null}
      {research.sources.map(source => <article className="source-entry" key={source.id}>
        <h4><a href={source.url} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">{source.title}</a></h4>
        <small>Прочитан {new Date(source.fetchedAt).toLocaleString("ru")} · {source.stageId}</small>
        <blockquote>{source.excerpt}</blockquote>
      </article>)}
    </>}
    <p className="muted">Показываем только подтверждённые сервером чтения. Отсутствие источников не означает, что факты проверены.</p>
  </section>;
}
