from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Tuple

from selectolax.lexbor import LexborHTMLParser

import surveycore.network.http as http_client
from surveycore.app.config import DEFAULT_HTTP_HEADERS
from surveycore.providers.common import SURVEY_PROVIDER_WJX
from surveycore.providers.contracts import SurveyDefinition, build_survey_definition
from surveycore.providers.errors import (
    SurveyEnterpriseUnavailableError,
    SurveyNotOpenError,
    SurveyPausedError,
    SurveyProviderStatusError,
    SurveyStoppedError,
)
from surveycore.wjx.provider.html_parser import (
    _normalize_html_text,
    extract_survey_title_from_html,
    parse_survey_questions_from_html,
)
from surveycore.wjx.provider.multilevel import load_multilevel_options

PAUSED_SURVEY_ERROR_MESSAGE = "问卷已暂停，需要前往问卷星后台重新发布"
STOPPED_SURVEY_ERROR_MESSAGE = "问卷已停止，无法作答"
ENTERPRISE_UNAVAILABLE_SURVEY_ERROR_MESSAGE = "问卷发布者企业标准版未购买或已到期，暂时不能填写"
NOT_OPEN_SURVEY_ERROR_MESSAGE = "该问卷暂未开放，无法解析"
_PAGE_SUMMARY_MAX_LENGTH = 120
_PARSE_RETRY_ATTEMPTS = 3
_PARSE_RETRY_DELAY_SECONDS = 0.35
_ALLOW_WEIXIN_RE = re.compile(r"^[ \t]*var[ \t]+allowWeiXin[ \t]*=[ \t]*([01])[ \t]*;", re.MULTILINE)
_IS_RUNNING_RE = re.compile(r"^[ \t]*var[ \t]+isRunning[ \t]*=[ \t]*([01])[ \t]*;", re.MULTILINE)
_NOW_TIME_RE = re.compile(
    r'^[ \t]*var[ \t]+nowTime[ \t]*=[ \t]*"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"[ \t]*;',
    re.MULTILINE,
)
_BEIJING_TIME = timezone(timedelta(hours=8))


def _build_unparseable_page_summary(html: str) -> str:
    text = _normalize_html_text(html)
    if not text:
        return "空页面"
    if len(text) > _PAGE_SUMMARY_MAX_LENGTH:
        text = f"{text[:_PAGE_SUMMARY_MAX_LENGTH]}..."
    return text

class _WjxStateFields(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.running: str | None = None
        self.now_time: str | None = None
        self.left_seconds: int | None = None
        self._inline_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in {"div", "script"}:
            return
        fields = dict(attrs)
        if tag == "script":
            self._inline_script = "src" not in fields and fields.get("type") in (
                None,
                "",
                "text/javascript",
                "application/javascript",
            )
            return
        if fields.get("id") == "divstarttime" and "left" in fields:
            left = fields["left"]
            if left is None or not left.isascii() or not left.isdecimal():
                raise ValueError("问卷星定时开放响应中的 left 不是非负整秒数")
            if self.left_seconds is not None:
                raise ValueError("问卷星定时开放响应包含多个 left 字段")
            self.left_seconds = int(left)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._inline_script = False

    def handle_data(self, data: str) -> None:
        if not self._inline_script:
            return
        for running in _IS_RUNNING_RE.finditer(data):
            if self.running is not None and self.running != running[1]:
                raise ValueError("问卷星响应中的 isRunning 值冲突")
            self.running = running[1]
        for now_time in _NOW_TIME_RE.finditer(data):
            if self.now_time is not None and self.now_time != now_time[1]:
                raise ValueError("问卷星响应中的 nowTime 值冲突")
            self.now_time = now_time[1]


def _get_wjx_page_state_error(html: str) -> SurveyProviderStatusError | None:
    fields = _WjxStateFields()
    fields.feed(html)
    fields.close()
    if fields.left_seconds is not None and fields.left_seconds > 0:
        if fields.now_time is None:
            raise ValueError("问卷星定时开放响应缺少服务端 nowTime")
        server_time = datetime.fromisoformat(fields.now_time).replace(tzinfo=_BEIJING_TIME)
        opens_at = server_time + timedelta(seconds=fields.left_seconds)
        return SurveyNotOpenError(
            f"{NOT_OPEN_SURVEY_ERROR_MESSAGE}，预计开放时间：{opens_at:%Y-%m-%d %H:%M:%S}（北京时间）",
            opens_at=opens_at,
        )
    if fields.running == "0":
        return SurveyStoppedError(STOPPED_SURVEY_ERROR_MESSAGE)
    return None


def is_paused_survey_page(html: str) -> bool:
    return isinstance(_get_wjx_page_state_error(html), SurveyPausedError)


def is_stopped_survey_page(html: str) -> bool:
    return isinstance(_get_wjx_page_state_error(html), SurveyStoppedError)


def is_enterprise_unavailable_survey_page(html: str) -> bool:
    return isinstance(_get_wjx_page_state_error(html), SurveyEnterpriseUnavailableError)


def build_not_open_survey_message(html: str) -> str | None:
    error = _get_wjx_page_state_error(html)
    return str(error) if isinstance(error, SurveyNotOpenError) else None


def _raise_wjx_page_state_errors(html: str) -> None:
    error = _get_wjx_page_state_error(html)
    if error is not None:
        raise error


def _parse_wjx_html(html: str) -> Tuple[List[Dict[str, Any]], str]:
    _raise_wjx_page_state_errors(html)
    return parse_survey_questions_from_html(html), extract_survey_title_from_html(html) or ""


def _extract_allow_weixin(html: str) -> bool | None:
    for script in LexborHTMLParser(html).css("script:not([src])"):
        match = _ALLOW_WEIXIN_RE.search(script.text())
        if match is not None:
            return match[1] == "1"
    return None


async def _load_wjx_survey(url: str) -> tuple[list[dict[str, Any]], str, str]:
    html = ""
    try:
        for attempt in range(1, _PARSE_RETRY_ATTEMPTS + 1):
            resp = await http_client.aget(url, timeout=12, headers=DEFAULT_HTTP_HEADERS, proxies={})
            resp.raise_for_status()
            html = resp.text
            info, title = _parse_wjx_html(html)
            if info:
                await load_multilevel_options(info, html, url)
                return info, _normalize_html_text(title) if title else "", html
            if attempt >= _PARSE_RETRY_ATTEMPTS:
                break
            summary = _build_unparseable_page_summary(html)
            logging.warning(
                "问卷星解析命中临时空页面，准备重试 | url=%r | attempt=%s/%s | summary=%s",
                url,
                attempt,
                _PARSE_RETRY_ATTEMPTS,
                summary,
            )
            await asyncio.sleep(_PARSE_RETRY_DELAY_SECONDS)
    except SurveyProviderStatusError:
        raise
    except Exception as exc:
        if getattr(exc, "winerror", None) == 10013:
            raise RuntimeError(f"无法获取问卷网页：WinError 10013：{exc}") from exc
        raise RuntimeError(f"无法获取问卷网页：{exc}") from exc
    summary = _build_unparseable_page_summary(html)
    raise RuntimeError(f"无法打开问卷链接，HTTP 页面未返回可解析题目：{summary}")


async def parse_wjx_survey(url: str) -> Tuple[List[Dict[str, Any]], str]:
    questions, title, _ = await _load_wjx_survey(url)
    return questions, title


async def parse_wjx_survey_definition(url: str) -> SurveyDefinition:
    questions, title, html = await _load_wjx_survey(url)
    return build_survey_definition(
        SURVEY_PROVIDER_WJX, title, questions, allow_weixin=_extract_allow_weixin(html)
    )


__all__ = [
    "PAUSED_SURVEY_ERROR_MESSAGE",
    "STOPPED_SURVEY_ERROR_MESSAGE",
    "ENTERPRISE_UNAVAILABLE_SURVEY_ERROR_MESSAGE",
    "NOT_OPEN_SURVEY_ERROR_MESSAGE",
    "SurveyPausedError",
    "SurveyStoppedError",
    "SurveyEnterpriseUnavailableError",
    "SurveyNotOpenError",
    "build_not_open_survey_message",
    "is_enterprise_unavailable_survey_page",
    "is_paused_survey_page",
    "is_stopped_survey_page",
    "parse_wjx_survey",
]
