import { latestRoleEvents, roleEventLabel, roleName, type Run } from "./domain.ts";
import { teamActivity, teamStatusLabel, type Team } from "./team.ts";

type ActivityProps = { team?: Team; run?: Run };

// Keep project-wide history out of the conversation when a technical attempt
// cannot be linked to this run. The team tab still makes that history available.
export function TeamUpdate({ team, run }: ActivityProps) {
  const { scope, latest } = teamActivity(team, run);
  if (scope === "project" || !latest.length) return null;
  return <article className="chat-message facilitator" aria-label="Сведения о работе команды">
    <small>Фасилитатор · {scope === "retry" ? "повтор этапа" : "команда"}</small>
    {latest.map(item => <p key={item.id}>
      <strong>{item.name}</strong> · {item.taskLabel} · {item.label}
    </p>)}
  </article>;
}

export function RegisteredTeamSummary({ team, run }: ActivityProps) {
  const { scope, latest } = teamActivity(team, run);
  const roles = scope === "project" ? latestRoleEvents(run) : [];
  const items = roles.length
    ? roles.map(event => ({ id: event.id, name: roleName(event.roleId), label: roleEventLabel(event.type) }))
    : latest;
  const caption = roles.length ? "События ролей за весь запуск" : scope === "project" ? "Последние события проекта"
    : scope === "retry" ? "Последняя попытка" : "Текущий запуск";
  if (!items.length) return <p className="team-progress-waiting">{team ? "Поручений команде пока нет." : "Сервис ещё не подтвердил реестр участников."}</p>;
  return <>
    <p className="team-progress-caption">{caption}</p>
    <ul>{items.slice(0, 3).map(item => (
      <li key={item.id}><strong>{item.name}</strong><span>{item.label}</span></li>
    ))}</ul>
    {items.length > 3 && <p className="team-progress-caption">Ещё участников · {items.length - 3}</p>}
  </>;
}

export function RegisteredTeamPanel({ team, run, disabled, pending, draft, onDraft, onAdd }: ActivityProps & {
  disabled: boolean; pending: boolean; draft: string; onDraft: (value: string) => void; onAdd: () => void;
}) {
  const { scope, assignments } = teamActivity(team, run);
  return <section aria-label="Реестр участников проекта" className="registered-team">
    <h3>Участники проекта</h3>
    {!team ? <p className="muted">Сервис ещё не подтвердил реестр участников.</p> : team.agents.length ? <ul>
      {team.agents.map(agent => <li key={agent.id}><strong>{agent.name}</strong> · v{agent.version}<p>
        {agent.registration === "available" ? "Доступность в исполнителе подтверждена" : agent.registration === "requested" ? "Регистрация запрошена · доступность ещё не подтверждена" : "Регистрация не удалась"}
      </p>{agent.reason ? <small>{agent.reason === "runtime_unavailable" ? "Исполнитель недоступен" : "Ошибка регистрации"}</small> : null}</li>)}
    </ul> : <p className="muted">Зарегистрированных участников пока нет.</p>}
    <label>Какой компетенции не хватает?<input aria-label="Новая компетенция команды" maxLength={200} value={draft} disabled={disabled || pending} onChange={event => onDraft(event.target.value)} /></label>
    <button type="button" className="secondary" disabled={disabled || (!pending && !draft.trim())} onClick={onAdd}>{pending ? "Повторить запрос участника" : "Запросить участника"}</button>
    <p className="muted">Участник получит задание, когда фасилитатор подключит его к работе.</p>
    <h4>{scope === "project" ? "Задания по проекту" : scope === "retry" ? "Задания последней попытки" : "Задания текущего запуска"}</h4>
    {scope === "project" && run && assignments.length > 0 && <p className="muted">Связь с текущим запуском не подтверждена. Здесь показаны задания всего проекта.</p>}
    {assignments.length ? <ul>{assignments.map(a => <li key={a.id}>
      <strong>{a.name}</strong> · {a.taskLabel} · {a.label}
      {a.state === "accepted" && a.contributionId ? <small> · Есть подтверждённый вклад</small> : null}
    </li>)}</ul> : <p className="muted">Подтверждённых заданий пока нет.</p>}
    {team?.roleEvents.length ? <details><summary>История событий всего проекта · {team.roleEvents.length}</summary><ul>
      {team.roleEvents.map(event => <li key={event.id}>{team.agents.find(agent => agent.id === event.agentId)?.name} · {event.taskLabel} · {teamStatusLabel[event.type]}<small> · {new Date(event.at).toLocaleString("ru")}</small></li>)}
    </ul></details> : null}
  </section>;
}
