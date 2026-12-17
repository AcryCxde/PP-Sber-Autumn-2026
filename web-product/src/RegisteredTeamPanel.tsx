import { teamStatusLabel, type Team } from "./team.ts";
export function RegisteredTeamPanel({ team, runId, disabled, pending, draft, onDraft, onAdd }: {
  team?: Team; runId?: string; disabled: boolean; pending: boolean; draft: string; onDraft: (value: string) => void; onAdd: () => void;
}) {
  return <section aria-label="Реестр участников проекта" className="registered-team">
    <h3>Участники проекта</h3>
    {!team ? <p className="muted">Сервис ещё не подтвердил реестр участников.</p> : team.agents.length ? <ul>
      {team.agents.map(agent => <li key={agent.id}><strong>{agent.name}</strong> · v{agent.version}<p>
        {agent.registration === "available" ? "Доступность в исполнителе подтверждена" : agent.registration === "requested" ? "Регистрация запрошена · доступность ещё не подтверждена" : "Регистрация не удалась"}
      </p>{agent.reason ? <small>{agent.reason === "runtime_unavailable" ? "Исполнитель недоступен" : "Ошибка регистрации"}</small> : null}</li>)}
    </ul> : <p className="muted">Зарегистрированных участников пока нет.</p>}
    <label>Какой компетенции не хватает?<input aria-label="Новая компетенция команды" maxLength={200} value={draft} disabled={disabled || pending} onChange={event => onDraft(event.target.value)} /></label>
    <button className="secondary" disabled={disabled || (!pending && !draft.trim())} onClick={onAdd}>{pending ? "Повторить запрос участника" : "Запросить участника"}</button>
    <p className="muted">Запрос не доказывает регистрацию или работу. Повтор сохраняет прежний ID. Упоминание или исключение роли не создаёт участника.</p>
    <h4>Задания текущего запуска</h4>
    {team?.assignments.some(a => a.runId === runId) ? <ul>{team.assignments.filter(a => a.runId === runId).map(a => <li key={a.id}>
      <strong>{team.agents.find(agent => agent.id === a.agentId && agent.version === a.agentVersion)?.name}</strong>: {a.taskLabel} · {teamStatusLabel[a.state]}
      {a.contributionId ? <small> · Есть подтверждённый вклад</small> : null}
    </li>)}</ul> : <p className="muted">Подтверждённых заданий текущего запуска пока нет.</p>}
    {team?.roleEvents.length ? <details><summary>История событий участников · {team.roleEvents.length}</summary><ul>
      {team.roleEvents.map(event => <li key={event.id}>{team.agents.find(agent => agent.id === event.agentId)?.name}: {event.taskLabel} · {teamStatusLabel[event.type]}<small> · {new Date(event.at).toLocaleString("ru")}</small></li>)}
    </ul></details> : null}
  </section>;
}
