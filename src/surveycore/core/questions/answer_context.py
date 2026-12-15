from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class AnsweredQuestion:
    question_num: int
    question_type: str
    selected_indices: List[int] = field(default_factory=list)
    selected_texts: List[str] = field(default_factory=list)
    text_answer: str = ""
    row_answers: Dict[int, List[int]] = field(default_factory=dict)


_answered: ContextVar[Optional[Dict[int, AnsweredQuestion]]] = ContextVar(
    "surveycore_answered", default=None
)


def reset_context() -> None:

    _answered.set({})


def record_answer(
    question_num: int,
    question_type: str,
    selected_indices: Optional[List[int]] = None,
    selected_texts: Optional[List[str]] = None,
    text_answer: str = "",
    row_index: Optional[int] = None,
) -> None:
    existing = _answered.get()
    ctx = dict(existing) if existing is not None else {}
    if row_index is not None:
        current = ctx.get(question_num)
        if current is None:
            updated = AnsweredQuestion(
                question_num=question_num,
                question_type=question_type,
                row_answers={row_index: list(selected_indices or [])},
            )
        else:
            updated_rows = dict(current.row_answers)
            updated_rows[row_index] = list(selected_indices or [])
            updated = AnsweredQuestion(
                question_num=current.question_num,
                question_type=current.question_type,
                selected_indices=list(current.selected_indices),
                selected_texts=list(current.selected_texts),
                text_answer=current.text_answer,
                row_answers=updated_rows,
            )
        ctx[question_num] = updated
    else:
        ctx[question_num] = AnsweredQuestion(
            question_num=question_num,
            question_type=question_type,
            selected_indices=list(selected_indices or []),
            selected_texts=list(selected_texts or []),
            text_answer=text_answer,
        )
    _answered.set(ctx)


def get_answered() -> Dict[int, AnsweredQuestion]:

    answered = _answered.get()
    return answered if answered is not None else {}


def build_ai_context_prompt() -> str:

    parts: List[str] = []

    answered = get_answered()
    if answered:
        sorted_questions = sorted(answered.items(), key=lambda x: x[0])

        recent = sorted_questions[-10:]
        if recent:
            summary_lines = []
            for q_num, record in recent:
                if record.question_type == "text" and record.text_answer:
                    summary_lines.append(f"  第{q_num}题(填空): {record.text_answer[:50]}")
                elif record.selected_texts:
                    texts = "、".join(record.selected_texts[:3])
                    summary_lines.append(f"  第{q_num}题: 选了「{texts}」")
            if summary_lines:
                parts.append("你在这份问卷中前面的作答记录：")
                parts.extend(summary_lines)
                parts.append("请保持与前面回答的一致性。")

    return "\n".join(parts)
