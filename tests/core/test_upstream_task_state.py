from __future__ import annotations

import threading
import time

import pytest

from surveycore.core.task import ExecutionConfig, ExecutionState


class TestExecutionState:
    def test_wait_for_runtime_change_returns_after_notification(self) -> None:
        state = ExecutionState()
        result: dict[str, bool] = {}

        def waiter() -> None:
            result["value"] = state.wait_for_runtime_change(timeout=1.0)

        worker = threading.Thread(target=waiter, name="RuntimeWaiter")
        worker.start()
        time.sleep(0.02)
        state.notify_runtime_change()
        worker.join(timeout=1.0)

        assert not worker.is_alive()
        assert result["value"] is False

    def test_wait_for_runtime_change_observes_stop_signal(self) -> None:
        state = ExecutionState()
        stop_signal = threading.Event()
        result: dict[str, bool] = {}

        def waiter() -> None:
            result["value"] = state.wait_for_runtime_change(
                stop_signal=stop_signal,
                timeout=1.0,
            )

        worker = threading.Thread(target=waiter, name="RuntimeStopWaiter")
        worker.start()
        time.sleep(0.02)
        stop_signal.set()
        state.notify_runtime_change()
        worker.join(timeout=1.0)

        assert not worker.is_alive()
        assert result["value"] is True

    def test_joint_sample_reservations_are_unique_and_committed(self) -> None:
        state = ExecutionState()

        assert state.reserve_joint_sample(2, thread_name="Worker-1") == 0
        assert state.reserve_joint_sample(2, thread_name="Worker-2") == 1
        assert state.reserve_joint_sample(2, thread_name="Worker-3") is None
        assert state.mark_joint_sample_answering("Worker-2")
        assert state.commit_joint_sample("Worker-1") == 0
        assert state.release_joint_sample("Worker-2") == 1
        assert not state.is_joint_sample_quota_exhausted(2)

    def test_distribution_choices_commit_atomically(self) -> None:
        state = ExecutionState()
        state.reset_pending_distribution("Worker-1")
        state.append_pending_distribution_choice("q1", 1, 3, "Worker-1")
        state.append_pending_distribution_choice("q1", 2, 3, "Worker-1")

        assert state.commit_pending_distribution("Worker-1") == 2
        assert state.snapshot_distribution_stats("q1", 3) == (2, [0, 1, 1])
        assert state.commit_pending_distribution("Worker-1") == 0

    def test_thread_progress_clamps_steps_and_sorts_unknown_last(self) -> None:
        state = ExecutionState()
        state.update_thread_step("Worker-2", 99, 3, status_text="running", running=True)
        state.update_thread_status("Worker-?", "waiting", running=False)
        state.update_thread_step("Worker-1", 1, 4, status_text="step", running=True)

        rows = state.snapshot_thread_progress()
        assert [row["thread_name"] for row in rows] == ["Worker-1", "Worker-2", "Worker-?"]
        assert rows[1]["step_current"] == 3
        assert rows[1]["step_percent"] == 100

    def test_free_ai_prefill_cache_normalizes_and_clears_values(self) -> None:
        state = ExecutionState()
        state.set_free_ai_prefill_answers(" slot-1 ", {1: (" 答案 ", ""), -1: ("bad",)})
        state.set_free_ai_option_fill_prefill_answers(
            "slot-1",
            {(1, 0): " 补充 ", (0, 1): "bad"},
        )

        assert state.get_free_ai_prefill_answer("slot-1", 1) == ("答案",)
        assert state.get_free_ai_option_fill_prefill_answer("slot-1", 1, 0) == "补充"
        state.clear_free_ai_prefill_answers("slot-1")
        assert state.get_free_ai_prefill_answer("slot-1", 1) is None
        assert state.get_free_ai_option_fill_prefill_answer("slot-1", 1, 0) is None

    def test_setting_config_field_on_state_raises_clear_error(self) -> None:
        state = ExecutionState(config=ExecutionConfig())
        with pytest.raises(AttributeError, match="state.config.target_num"):
            state.target_num = 10

    def test_expire_stale_joint_reservation_does_not_release_workers_new_reverse_fill_row(self) -> None:
        from surveycore.core.reverse_fill.schema import ReverseFillSampleRow, ReverseFillSpec

        spec = ReverseFillSpec(
            source_path="demo.xlsx",
            selected_format="wjx_text",
            detected_format="wjx_text",
            start_row=2,
            total_samples=2,
            available_samples=2,
            target_num=2,
            samples=[
                ReverseFillSampleRow(data_row_number=1, worksheet_row_number=2, answers={}),
                ReverseFillSampleRow(data_row_number=2, worksheet_row_number=3, answers={}),
            ],
        )
        state = ExecutionState(config=ExecutionConfig(target_num=2, reverse_fill_spec=spec))
        state.initialize_reverse_fill_runtime()

        assert state.reserve_joint_sample(2, thread_name="Worker-1") == 0
        assert state.acquire_reverse_fill_sample("Worker-1").sample is not None
        state.joint_reserved_sample_started_at_by_thread["Worker-1"] -= 10.0

        entered_release = threading.Event()
        allow_release = threading.Event()
        original_release = state.release_reverse_fill_sample

        def intercepted_release(
            thread_name: str | None = None,
            *,
            requeue: bool = True,
            expected_row: int | None = None,
            expected_token: int | None = None,
        ) -> int | None:
            entered_release.set()
            assert allow_release.wait(timeout=2.0)
            return original_release(
                thread_name,
                requeue=requeue,
                expected_row=expected_row,
                expected_token=expected_token,
            )

        state.release_reverse_fill_sample = intercepted_release

        cleaner = threading.Thread(
            target=state.expire_stale_joint_sample_reservations,
            args=(1.0,),
            name="Cleaner",
        )
        cleaner.start()
        assert entered_release.wait(timeout=2.0)

        assert state.commit_reverse_fill_sample("Worker-1") == 1
        assert state.reserve_joint_sample(2, thread_name="Worker-1") == 0
        reacquired = state.acquire_reverse_fill_sample("Worker-1")
        assert reacquired.sample is not None
        assert reacquired.sample.data_row_number == 2

        allow_release.set()
        cleaner.join(timeout=2.0)
        assert not cleaner.is_alive()

        other = state.acquire_reverse_fill_sample("Worker-2")
        assert other.status == "waiting"
        assert state.commit_reverse_fill_sample("Worker-1") == 2

    def test_distribution_stats_preserve_total_equal_sum_counts_across_width_changes(self) -> None:
        state = ExecutionState()
        state.append_pending_distribution_choice("k", 1, 2, "Worker-1")
        assert state.commit_pending_distribution("Worker-1") == 1
        state.append_pending_distribution_choice("k", 0, 1, "Worker-1")
        assert state.commit_pending_distribution("Worker-1") == 1

        total_wide, counts_wide = state.snapshot_distribution_stats("k", 2)
        assert total_wide == 2
        assert counts_wide == [1, 1]
        assert total_wide == sum(counts_wide)

        total_narrow, counts_narrow = state.snapshot_distribution_stats("k", 1)
        assert counts_narrow == [1]
        assert total_narrow == sum(counts_narrow)

    def test_joint_sample_reservation_and_exhaustion_handle_shrinking_quota(self) -> None:
        state = ExecutionState()
        assert state.reserve_joint_sample(2, thread_name="A") == 0
        assert state.reserve_joint_sample(2, thread_name="B") == 1

        assert state.reserve_joint_sample(1, thread_name="B") is None
        assert state.peek_reserved_joint_sample("B") is None
        assert state.release_joint_sample("A") == 0
        assert state.reserve_joint_sample(1, thread_name="C") == 0

        state.joint_committed_sample_indexes.add(1)
        assert not state.is_joint_sample_quota_exhausted(1)
        assert state.commit_joint_sample("C") == 0
        assert state.is_joint_sample_quota_exhausted(1)

    def test_expire_stale_joint_reservation_invokes_legacy_hook_when_reverse_fill_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = ExecutionState()
        released: list[tuple[str, bool]] = []

        def legacy_release(thread_name: str, *, requeue: bool = True) -> None:
            released.append((thread_name, requeue))

        monkeypatch.setattr(state, "release_reverse_fill_sample", legacy_release)
        assert state.reserve_joint_sample(2, thread_name="Worker-1") == 0
        state.joint_reserved_sample_started_at_by_thread["Worker-1"] -= 10.0

        assert state.expire_stale_joint_sample_reservations(1.0) == 1
        assert released == [("Worker-1", True)]
