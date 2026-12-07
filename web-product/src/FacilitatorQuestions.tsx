import { useState } from "react";
import { buildAnswers, type AnswerValue, type QuestionGroup } from "./domain.ts";

function completedQuestion(group: QuestionGroup, i: number, draft: Record<string, AnswerValue>) {
  try { buildAnswers({ ...group, questions: [group.questions[i]] }, draft); return true; }
  catch { return false; }
}

export function FacilitatorQuestions({ group, draft, disabled, sequential, onChange, onSubmit }: {
  group: QuestionGroup;
  draft: Record<string, AnswerValue>;
  disabled: boolean;
  sequential?: boolean;
  onChange: (draft: Record<string, AnswerValue>) => void;
  onSubmit: (answers: Record<string, string>) => void;
}) {
  const groupedFallback = sequential && group.questions.length > 1;
  const [index, setIndex] = useState(0);
  const earlierIncomplete = group.questions.findIndex((_, i) => i < index && !completedQuestion(group, i, draft));
  const visible = earlierIncomplete === -1 ? index : earlierIncomplete;
  const more = groupedFallback && visible < group.questions.length - 1;
  let answers: Record<string, string> | undefined;
  try { answers = buildAnswers(group, draft); } catch { /* Incomplete draft is not an error. */ }
  return <form className="question-box" onSubmit={e => {
    e.preventDefault();
    if (disabled) return;
    if (more) {
      if (completedQuestion(group, visible, draft)) setIndex(visible + 1);
      return;
    }
    if (answers) onSubmit(answers);
  }}>
    <span className="eyebrow">НУЖНО ВАШЕ РЕШЕНИЕ</span>
    <h3>{sequential ? "Вопрос фасилитатора" : "Вопросы фасилитатора"}</h3>
    {group.questions.map((q, i) => {
      if (groupedFallback && i !== visible) return null;
      const value = draft[q.text] || { selected: [], custom: "" };
      const change = (v: AnswerValue) => onChange({ ...draft, [q.text]: v });
      return <fieldset key={q.text} disabled={disabled} className="facilitator-question">
        <legend>{q.text}</legend>
        {q.header ? <p>{q.header}</p> : null}
        {q.multi_select ? <small>Можно выбрать несколько вариантов.</small> : null}
        {q.options.map(option => <label className="question-option" key={option.label}>
          <input type={q.multi_select ? "checkbox" : "radio"} name={`question-${group.id}-${i}`}
            checked={value.selected.includes(option.label)} onChange={e => change({
              selected: q.multi_select ? (e.target.checked ? [...value.selected, option.label] : value.selected.filter(v => v !== option.label)) : [option.label],
              custom: q.multi_select ? value.custom : "",
            })} />
          <span>{option.label}{option.description ? <small>{option.description}</small> : null}</span>
        </label>)}
        {q.allow_custom ? <label>
          {sequential || (group.questions.length === 1 && !q.options.length) ? "Ответ фасилитатору" : `Свой ответ — вопрос ${i + 1}`}
          <textarea rows={3} autoComplete="off" value={value.custom} onChange={e => change({
            selected: q.multi_select || !e.target.value.trim() ? value.selected : [], custom: e.target.value,
          })} />
        </label> : null}
      </fieldset>;
    })}
    <p className="muted">{sequential ? "Если данных нет, так и напишите. Ответ продолжит этот же запуск." :
      "Ответьте на каждый вопрос. Ответ продолжит этот же запуск. При замене вопроса прежние ответы не отправятся автоматически."}</p>
    {groupedFallback && visible > 0 ? <button type="button" className="secondary" disabled={disabled}
      onClick={() => setIndex(visible - 1)}>К предыдущему вопросу</button> : null}
    <button className="primary" disabled={disabled || (more ? !completedQuestion(group, visible, draft) : !answers)}>
      {more ? "К следующему вопросу" : "Ответить и продолжить"}
    </button>
  </form>;
}
