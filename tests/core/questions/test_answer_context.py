from __future__ import annotations

from surveycore.core.questions import answer_context as context


class TestAnswerContext:
    def test_record_answer_tracks_normal_and_matrix_answers(self) -> None:
        context.reset_context()
        context.record_answer(1, "single", selected_indices=[0], selected_texts=["喜欢"])
        context.record_answer(2, "matrix", selected_indices=[1], row_index=3)

        answered = context.get_answered()

        assert answered[1].selected_indices == [0]
        assert answered[1].selected_texts == ["喜欢"]
        assert answered[2].row_answers == {3: [1]}

    def test_prompt_uses_only_recent_answers(self) -> None:
        context.reset_context()
        for idx in range(1, 13):
            context.record_answer(idx, "single", selected_texts=[f"选项{idx}"])
        context.record_answer(13, "text", text_answer="这是一段很长的填空内容" * 5)

        prompt = context.build_ai_context_prompt()

        assert prompt.startswith("你在这份问卷中前面的作答记录：")
        assert "第3题" not in prompt
        assert "第12题: 选了「选项12」" in prompt
        assert "第13题(填空):" in prompt
        assert "请保持与前面回答的一致性。" in prompt

    def test_build_ai_context_prompt_returns_empty_when_no_context(self) -> None:
        context.reset_context()

        assert context.build_ai_context_prompt() == ""

    def test_copied_context_isolates_recorded_answers(self) -> None:
        from contextvars import copy_context

        context.reset_context()
        context.record_answer(1, "single", selected_indices=[0])
        child = copy_context()
        child.run(context.record_answer, 7, "single", [2])

        assert 7 not in context.get_answered()
        assert 7 in child.run(context.get_answered)
