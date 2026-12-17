import { workflowPhaseLabel, type WorkflowState, type WorkflowAction } from "./workflow.ts";
export function WorkflowPanel({ state, disabled, text, onText, onAction }: {
  state: WorkflowState; disabled: boolean; text: string; onText: (text: string) => void; onAction: (action: WorkflowAction) => void;
}) {
  const comparison = state.comparison;
  const noViableOption = comparison?.recommendedOptionId === null;
  const selected = comparison?.options.find(o => o.id === state.selectedOptionId);
  return <section className="workflow-panel" aria-label="Решения по задаче" data-testid="workflow-panel">
    <h3>{state.phase === "awaiting_selection" && noViableOption ? "Нет подходящих вариантов" : workflowPhaseLabel[state.phase]}</h3>
    {state.activeStage ? <p><strong>{state.activeStage.title}</strong>: {state.activeStage.goal}</p> : null}
    {state.nextAction === "wait" ? <p role="status">Работа продолжается. Статус обновится автоматически; новый запуск не создаём.</p> : null}
    {state.nextAction === "retry" ? <p className="error-note">Этап не завершён. Проверьте ошибку текущего запуска. Сохранённые варианты и выбор не заменяются догадкой.</p> : null}
    {state.understanding ? <details open={state.phase === "understanding_ready"}>
      <summary>Разбор задачи</summary><ul>{state.understanding.findings.map(item => <li key={item}>{item}</li>)}</ul>
      <h4>Допущения и неизвестное</h4><ul>{[...state.understanding.assumptions, ...state.understanding.unknowns].map((item, i) => <li key={i}>{item}</li>)}</ul>
    </details> : null}
    {state.nextAction === "start_work" && state.planVersion ? <button className="primary" disabled={disabled}
      data-testid="workflow-start-work" onClick={() => onAction({ type: "start_work", planVersion: state.planVersion! })}>
      {state.nextStageId ? `Продолжить план · ${state.nextStageId}` : state.phase === "understanding_ready" ? "Перейти к сравнению вариантов" : "Подтвердить команду и начать разбор задачи"}
    </button> : null}
    {comparison ? <section aria-label="Сравнение вариантов">
      <h4>Варианты · версия {comparison.version}</h4>
      <p>Критерии: {comparison.criteria.join("; ")}</p>
      {comparison.options.map(option => <article className="workflow-option" key={option.id}>
        <h4>{option.title}{option.id === comparison.recommendedOptionId ? " · рекомендация команды" : ""}</h4>
        <p>{option.summary}</p><p><strong>{option.eligible ? "Допустим" : "Недоступен"}:</strong> {option.reason}</p>
        {option.tradeoffs.length ? <ul>{option.tradeoffs.map((item, i) => <li key={i}>{item}</li>)}</ul> : null}
        {state.nextAction === "choose_option" && !noViableOption ? <button className="secondary" disabled={disabled || !option.eligible}
          data-testid={`choose-option-${option.id}`} onClick={() => onAction({ type: "choose_option", optionsVersion: state.optionsVersion, optionId: option.id })}>
          Выбрать «{option.title}»
        </button> : null}
        {option.id === state.selectedOptionId ? <p className="note">Ваш выбор подтверждён сервером</p> : null}
      </article>)}
      <p className="muted">{noViableOption ? "Ни один вариант не отвечает текущим требованиям. Обсудите ограничения с фасилитатором или измените требования и запустите новое сравнение." : "Рекомендация не является вашим выбором. Даже единственный вариант требует явного подтверждения."}</p>
    </section> : null}
    {comparison && ["choose_option", "confirm_clarifications"].includes(state.nextAction) ? <>
      <label className="field">{selected ? `Уточнения к варианту «${selected.title}»` : "Вопрос о вариантах или изменение требований"}
        <textarea name="workflow-clarifications" aria-label="Уточнения к вариантам" rows={3} maxLength={3000} value={text} disabled={disabled} onChange={event => onText(event.target.value)} />
      </label>
      <div className="actions">
        <button className="secondary" disabled={disabled || !text.trim()} onClick={() => onAction({ type: "discuss_options", optionsVersion: state.optionsVersion, message: text })}>Обсудить варианты</button>
        <button className="secondary" disabled={disabled || !text.trim()} onClick={() => onAction({ type: "revise_requirements", optionsVersion: state.optionsVersion, text })}>Изменить требования и сравнить заново</button>
        {state.nextAction === "confirm_clarifications" && state.selectedOptionId ? <>
          <button className="primary" data-testid="confirm-clarifications" disabled={disabled || !text.trim()} onClick={() => onAction({ type: "confirm_clarifications", optionsVersion: state.optionsVersion, optionId: state.selectedOptionId!, text })}>Подтвердить уточнения и готовить результат</button>
          <button className="secondary" data-testid="confirm-without-clarifications" disabled={disabled} onClick={() => onAction({ type: "confirm_without_clarifications", optionsVersion: state.optionsVersion, optionId: state.selectedOptionId! })}>Продолжить без дополнительных уточнений</button>
        </> : null}
      </div>
      <p className="muted">Обсуждение не выбирает вариант и не запускает итоговый документ. Изменение требований сбрасывает прежний выбор.</p>
    </> : null}
    {state.additionalResults?.length ? <details><summary>Результаты дополнительных этапов · {state.additionalResults.length}</summary>
      {state.additionalResults.map(item => <section key={item.artifactId}><h4>{item.stageId}</h4><p style={{ whiteSpace: "pre-wrap" }}>{item.markdown}</p></section>)}
    </details> : null}
    {state.clarifications ? <p className="note">Подтверждённые уточнения: {state.clarifications.withoutAdditional ? "Без дополнительных уточнений" : state.clarifications.text}</p> : null}
    {state.history.length ? <details><summary>История решений · {state.history.length}</summary><ol>
      {state.history.map((item, i) => <li key={i}>{typeof item.message === "string" ? item.message : typeof item.requirements === "string" ? item.requirements :
        typeof item.type === "string" ? ({ plan_accepted: "План принят", work_started: "Этап запущен", phase_completed: "Этап завершён", option_selected: "Вариант выбран", clarifications_confirmed: "Уточнения подтверждены", options_discussed: "Варианты обсуждены", requirements_revised: "Требования изменены" }[item.type] || "Сохранено действие") : "Сохранено действие"}</li>)}
    </ol></details> : null}
  </section>;
}
