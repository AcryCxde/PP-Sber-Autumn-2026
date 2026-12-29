import { decisionLabel, workflowStatus, type WorkflowState, type WorkflowAction } from "./workflow.ts";
import { MessageMarkdown } from "./MessageMarkdown.tsx";
export function WorkflowPanel({ state, disabled, text, onText, onAction, nextStageTitle }: {
  state: WorkflowState; disabled: boolean; text: string; onText: (text: string) => void; onAction: (action: WorkflowAction) => void;
  nextStageTitle?: string;
}) {
  const comparison = state.comparison;
  const noViableOption = comparison?.recommendedOptionId === null;
  const selected = comparison?.options.find(o => o.id === state.selectedOptionId);
  return <section className="workflow-panel" aria-label="Решения по задаче" data-testid="workflow-panel">
    <h3>{workflowStatus(state)}</h3>
    {state.activeStage ? <p><strong>{state.activeStage.title}</strong>: {state.activeStage.goal}</p> : null}
    {state.nextAction === "wait" ? <p role="status">Работа продолжается. Статус обновится автоматически; новый запуск не создаём.</p> : null}
    {state.nextAction === "retry" ? <p>Уже сохранённые материалы можно открыть в истории этапов.</p> : null}
    {state.understanding ? <details open={state.phase === "understanding_ready"}>
      <summary>Разбор задачи</summary><ul>{state.understanding.findings.map(item => <li key={item}><MessageMarkdown text={item} /></li>)}</ul>
      {state.understanding.assumptions.length || state.understanding.unknowns.length ? <>
        <h4>Допущения и неизвестное</h4><ul>{[...state.understanding.assumptions, ...state.understanding.unknowns].map((item, i) => <li key={i}><MessageMarkdown text={item} /></li>)}</ul>
      </> : null}
    </details> : null}
    {state.nextAction === "start_work" && state.planVersion ? <button className="primary" disabled={disabled}
      data-testid="workflow-start-work" onClick={() => onAction({ type: "start_work", planVersion: state.planVersion! })}>
      {nextStageTitle ? `Продолжить · ${nextStageTitle}` : state.phase === "understanding_ready" ? "Перейти к сравнению вариантов" : "Продолжить работу"}
    </button> : null}
    {comparison ? <details key={comparison.id} open={state.nextAction === "choose_option"} aria-label="Сравнение вариантов">
      <summary>Варианты · версия {comparison.version}</summary>
      <p>Критерии: {comparison.criteria.join("; ")}</p>
      {comparison.options.map(option => <article className="workflow-option" key={option.id}>
        <h4>{option.title}{option.id === comparison.recommendedOptionId ? " · рекомендация команды" : ""}</h4>
        <MessageMarkdown text={option.summary} />
        <p><strong>{option.eligible ? "Допустим" : "Недоступен"}</strong> · {option.reason}</p>
        {option.tradeoffs.length ? <ul>{option.tradeoffs.map((item, i) => <li key={i}><MessageMarkdown text={item} /></li>)}</ul> : null}
        {state.nextAction === "choose_option" && !noViableOption ? <button className="secondary" disabled={disabled || !option.eligible}
          data-testid={`choose-option-${option.id}`} onClick={() => onAction({ type: "choose_option", optionsVersion: state.optionsVersion, optionId: option.id })}>
          Выбрать «{option.title}»
        </button> : null}
        {option.id === state.selectedOptionId ? <p className="note">Ваш выбор подтверждён сервером</p> : null}
      </article>)}
      {!selected ? <p className="muted">{noViableOption ? "Обсудите ограничения с фасилитатором или измените требования и запустите новое сравнение." : "Выберите подходящий вариант, чтобы перейти к уточнениям."}</p> : null}
    </details> : null}
    {comparison && ["choose_option", "confirm_clarifications"].includes(state.nextAction) ? <>
      <label className="field">{selected ? `Уточнения к варианту «${selected.title}»` : "Вопрос о вариантах или изменение требований"}
        <textarea name="workflow-clarifications" aria-label="Уточнения к вариантам" rows={3} maxLength={3000} value={text} disabled={disabled} onChange={event => onText(event.target.value)} />
      </label>
      <div className="actions">
        {state.nextAction === "confirm_clarifications" && state.selectedOptionId ? <>
          <button className={text.trim() ? "primary" : "secondary"} data-testid="confirm-clarifications" disabled={disabled || !text.trim()} onClick={() => onAction({ type: "confirm_clarifications", optionsVersion: state.optionsVersion, optionId: state.selectedOptionId!, text })}>Подтвердить уточнения и готовить результат</button>
          <button className={text.trim() ? "secondary" : "primary"} data-testid="confirm-without-clarifications" disabled={disabled || Boolean(text.trim())} onClick={() => onAction({ type: "confirm_without_clarifications", optionsVersion: state.optionsVersion, optionId: state.selectedOptionId! })}>Продолжить без дополнительных уточнений</button>
        </> : null}
        <p className="muted">{selected ? "Обсуждение или изменение требований запустит новое сравнение. Вариант понадобится выбрать заново." : "Обсудите варианты или измените требования, чтобы обновить сравнение."}</p>
        <button className="secondary" disabled={disabled || !text.trim()} onClick={() => onAction({ type: "discuss_options", optionsVersion: state.optionsVersion, message: text })}>Обсудить варианты</button>
        <button className="secondary" disabled={disabled || !text.trim()} onClick={() => onAction({ type: "revise_requirements", optionsVersion: state.optionsVersion, text })}>Изменить требования и сравнить заново</button>
      </div>
    </> : null}
    {state.additionalResults?.length ? <details><summary>Результаты дополнительных этапов · {state.additionalResults.length}</summary>
      {state.additionalResults.map(item => <section key={item.artifactId}><h4>{item.stageId}</h4><MessageMarkdown text={item.markdown} /></section>)}
    </details> : null}
    {state.clarifications ? <p className="note">Подтверждённые уточнения: {state.clarifications.withoutAdditional ? "Без дополнительных уточнений" : state.clarifications.text}</p> : null}
    {state.history.length ? <details><summary>История решений · {state.history.length}</summary><ol>
      {state.history.map((item, i) => <li key={i}>{decisionLabel(item, comparison)}</li>)}
    </ol></details> : null}
  </section>;
}
