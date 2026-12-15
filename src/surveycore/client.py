from __future__ import annotations

import asyncio
import copy
import random
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import httpx

from ._question_metas import to_question_metas
from .app.config import USER_AGENT_PRESETS
from .core.psychometrics.joint_optimizer import (
    JointPsychometricSamplePlan,
    build_joint_psychometric_answer_plan,
)
from .core.questions.config import (
    QuestionEntry,
    build_default_question_entries,
    configure_probabilities,
)
from .core.task import ExecutionConfig, ExecutionState
from .core.user_agent import UserAgentProfile
from .errors import ConfigError, SurveyParseError, SurveyUnavailableError, UnsupportedSurveyError
from .models import (
    RunConfig,
    SubmissionRequest,
    SubmissionResult,
    SurveyDefinition,
    SurveyQuestion,
)
from .network.http import bind
from .providers.common import (
    detect_survey_provider,
    normalize_survey_parse_url,
    normalize_survey_provider,
    supports_answer_datetime_window,
)
from .providers.contracts import SurveyQuestionMeta
from .providers.errors import SurveyProviderStatusError
from .providers.registry import fill_survey_http, parse_survey
from .runtime import completed_results
from .transport import require_async_client

_DATETIME_WINDOW_FALLBACK_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
)


def _parse_window_datetime(value: str) -> datetime:
    text = str(value or "").strip()
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in _DATETIME_WINDOW_FALLBACK_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ConfigError(f"作答日期时间窗口格式无效：{value!r}")


def _parse_answer_datetime_window_ms(window: tuple[str, str]) -> tuple[int, int]:
    if not isinstance(window, (list, tuple)) or len(window) != 2:
        raise ConfigError("answer_datetime_window 必须是包含起止时间的二元组")
    start_text = str(window[0] or "").strip()
    end_text = str(window[1] or "").strip()
    if not start_text and not end_text:
        return (0, 0)
    if not start_text or not end_text:
        raise ConfigError("作答日期时间窗口必须同时提供开始时间和结束时间")
    start_dt = _parse_window_datetime(start_text)
    end_dt = _parse_window_datetime(end_text)
    if (start_dt.tzinfo is None) != (end_dt.tzinfo is None):
        raise ConfigError("作答日期时间窗口的起止时间时区格式必须一致")
    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = int(end_dt.timestamp() * 1000)
    if end_ms <= start_ms:
        raise ConfigError("作答日期时间窗口的结束时间必须晚于开始时间")
    return (start_ms, end_ms)


def _question_from_meta(item: SurveyQuestionMeta) -> SurveyQuestion:
    def dicts(value: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
        return tuple(copy.deepcopy(entry) for entry in list(value or []) if isinstance(entry, dict))

    return SurveyQuestion(
        num=int(item.num or 0),
        title=str(item.title or ""),
        type_code=str(item.type_code or "0"),
        provider_question_id=str(item.provider_question_id or ""),
        provider_page_id=str(item.provider_page_id or ""),
        options=int(item.options or 0),
        rows=int(item.rows or 1),
        option_texts=tuple(str(value or "") for value in list(item.option_texts or [])),
        row_texts=tuple(str(value or "") for value in list(item.row_texts or [])),
        page=int(item.page or 1),
        required=bool(item.required),
        display_num=item.display_num,
        description=str(item.description or ""),
        forced_option_index=item.forced_option_index,
        forced_option_text=str(item.forced_option_text or ""),
        forced_texts=tuple(str(v or "") for v in (item.forced_texts or [])),
        fillable_options=tuple(int(v) for v in (item.fillable_options or [])),
        attached_option_selects=dicts(item.attached_option_selects),
        has_attached_option_select=bool(item.has_attached_option_select),
        rating_max=int(item.rating_max or 0),
        text_inputs=int(item.text_inputs or 0),
        text_input_labels=tuple(str(v or "") for v in (item.text_input_labels or [])),
        is_multi_text=bool(item.is_multi_text),
        question_media=dicts(item.question_media),
        slider_min=item.slider_min,
        slider_max=item.slider_max,
        slider_step=item.slider_step,
        multi_min_limit=item.multi_min_limit,
        multi_max_limit=item.multi_max_limit,
        provider_type=str(item.provider_type or ""),
        provider_page_raw=copy.deepcopy(item.provider_page_raw),
        is_text_like=bool(item.is_text_like),
        is_location=bool(item.is_location),
        is_description=bool(item.is_description),
        is_rating=bool(item.is_rating),
        is_slider_matrix=bool(item.is_slider_matrix),
        has_jump=bool(item.has_jump),
        jump_rules=dicts(item.jump_rules),
        has_display_condition=bool(item.has_display_condition),
        display_conditions=dicts(item.display_conditions),
        has_dependent_display_logic=bool(item.has_dependent_display_logic),
        controls_display_targets=dicts(item.controls_display_targets),
        logic_parse_status=str(item.logic_parse_status or "unknown"),
        unsupported=bool(item.unsupported),
        unsupported_reason=str(item.unsupported_reason or ""),
    )


@dataclass(frozen=True)
class _BatchRequest(SubmissionRequest):
    plan: JointPsychometricSamplePlan | None = None


class SurveyClient:
    """Async survey parser and HTTP submitter using a caller-owned client."""

    def __init__(self, http_client: httpx.AsyncClient) -> None:
        self.http_client = require_async_client(http_client)

    @staticmethod
    def _resolve_provider(config: RunConfig) -> str:
        detected = detect_survey_provider(config.url, default="")
        provider = config.provider or detected
        if provider not in {"wjx", "qq", "credamo"}:
            raise UnsupportedSurveyError(f"不支持的问卷平台：{provider or config.url}")
        if config.provider and detected and config.provider != detected:
            raise UnsupportedSurveyError(f"问卷链接平台与配置不一致：{config.provider} != {detected}")
        return provider

    async def parse(self, url: str) -> SurveyDefinition:
        normalized = normalize_survey_parse_url(url)
        provider = detect_survey_provider(normalized, default="")
        if not provider:
            raise UnsupportedSurveyError(f"不支持的问卷链接：{url}")
        try:
            async with bind(self.http_client):
                definition = await parse_survey(normalized)
        except (UnsupportedSurveyError, SurveyUnavailableError):
            raise
        except SurveyProviderStatusError as exc:
            raise SurveyUnavailableError(str(exc)) from exc
        except Exception as exc:
            raise SurveyParseError(str(exc) or "问卷解析失败") from exc
        questions = tuple(_question_from_meta(item) for item in definition.questions)
        return SurveyDefinition(
            provider=definition.provider,
            title=definition.title,
            url=normalized,
            questions=questions,
            allow_weixin=definition.allow_weixin,
        )

    def _execution_config(self, config: RunConfig, survey: SurveyDefinition | None) -> ExecutionConfig:
        provider = self._resolve_provider(config)
        normalized_url = normalize_survey_parse_url(config.url)
        effective_provider = normalize_survey_provider(
            survey.provider if survey is not None else provider,
            default=provider,
        )
        legacy_questions = to_question_metas(
            survey.questions if survey else (),
            provider=effective_provider,
        )
        entries: list[QuestionEntry] = [QuestionEntry(**{
            key: getattr(item, key) for key in QuestionEntry.__dataclass_fields__
            if hasattr(item, key)
        }) for item in config.questions]
        for entry in entries:
            entry.survey_provider = effective_provider
        if not entries and legacy_questions:
            entries = list(build_default_question_entries(legacy_questions, survey_url=normalized_url, existing_entries=[]))
        weixin_only = bool(survey and survey.allow_weixin)
        effective_ua_ratios = (
            {"wechat": 100, "mobile": 0, "pc": 0}
            if weixin_only
            else dict(config.user_agent_ratios)
        )
        parsed_window_ms = _parse_answer_datetime_window_ms(config.answer_datetime_window)
        window_ms = parsed_window_ms if supports_answer_datetime_window(provider) else (0, 0)
        execution = ExecutionConfig(
            url=normalized_url,
            survey_provider=provider,
            target_num=max(1, int(config.target)),
            num_threads=max(1, int(config.concurrency)),
            answer_duration_range_seconds=(config.answer_duration[0], config.answer_duration[1]),
            submit_interval_range_seconds=(config.submit_interval[0], config.submit_interval[1]),
            answer_datetime_window_ms=window_ms,
            random_user_agent_enabled=weixin_only or bool(config.random_user_agent),
            user_agent_ratios=effective_ua_ratios,
            answer_rules=list(config.answer_rules),
            psycho_target_alpha=float(config.target_alpha),
            stop_on_fail_enabled=False,
            pause_on_aliyun_captcha=False,
        )
        execution.answer_generator = config.answer_generator
        execution.question_entries = entries
        execution.questions_metadata = {item.num: item for item in legacy_questions if item.num > 0}
        configure_probabilities(entries, execution, reliability_mode_enabled=bool(config.reliability_mode))
        return execution

    async def submit(self, request: SubmissionRequest | RunConfig) -> SubmissionResult:
        config = request.config if isinstance(request, SubmissionRequest) else request
        survey = request.survey if isinstance(request, SubmissionRequest) else None
        started = time.perf_counter()
        provider = self._resolve_provider(config)
        execution = self._execution_config(config, survey)
        state = ExecutionState(config=execution, http_submit_step_min_visible_seconds=0.0)
        profile = None
        if execution.random_user_agent_enabled:
            category = random.choices(
                ["wechat", "mobile", "pc"],
                weights=[execution.user_agent_ratios[key] for key in ("wechat", "mobile", "pc")],
            )[0]
            preset_key = {"wechat": "wechat_android", "mobile": "mobile_android", "pc": "pc_web"}[category]
            preset = USER_AGENT_PRESETS[preset_key]
            profile = UserAgentProfile(
                category=category, preset_key=preset_key, ua=preset["ua"], label=preset["label"],
            )
        try:
            async with bind(self.http_client):
                success = await fill_survey_http(
                    execution,
                    state,
                    stop_signal=asyncio.Event(),
                    thread_name="surveycore",
                    psycho_plan=request.plan if isinstance(request, _BatchRequest) else None,
                    user_agent=profile.ua if profile is not None else None,
                    user_agent_profile=profile,
                    provider=provider,
                )
        except Exception as exc:
            return SubmissionResult(0, provider, False, time.perf_counter() - started, str(exc) or "提交失败")
        return SubmissionResult(0, provider, bool(success), time.perf_counter() - started, None if success else "平台未确认提交成功")

    async def run(self, config: RunConfig) -> AsyncGenerator[SubmissionResult, None]:
        survey = await self.parse(config.url)
        batch = None
        if config.reliability_mode and config.target > 1:
            batch = build_joint_psychometric_answer_plan(self._execution_config(config, survey))

        async def attempt(index: int) -> SubmissionResult:
            if index > 1:
                low, high = config.submit_interval
                if high > 0:
                    await asyncio.sleep(random.uniform(low, high))
            plan = batch.build_sample_plan(index - 1) if batch is not None else None
            result = await self.submit(_BatchRequest(config=replace(config, target=1), survey=survey, plan=plan))
            return replace(result, attempt=index)

        async with aclosing(completed_results(config.target, config.concurrency, attempt)) as results:
            async for result in results:
                yield result


__all__ = ["SurveyClient"]
