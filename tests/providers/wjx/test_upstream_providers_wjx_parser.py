from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from surveycore.wjx.provider import parser as wjx_parser


class _FakeHttpResponse:
    def __init__(self, html: str, *, should_raise: Exception | None = None) -> None:
        self.text = html
        self._should_raise = should_raise

    def raise_for_status(self) -> None:
        if self._should_raise is not None:
            raise self._should_raise


class TestWjxParser:
    def test_status_helpers_ignore_page_copy_and_decoration(self) -> None:
        html = """
        <p>问卷已暂停</p>
        <div id="divTip">此问卷处于停止状态，无法作答！</div>
        <div>问卷发布者企业标准版已到期，暂时不能填写</div>
        <div>此问卷将于 2026-12-09 22:52 开放</div>
        <div id="divstarttime">开放时间</div>
        <script type="text/plain">var isRunning=0;</script>
        """
        assert not wjx_parser.is_paused_survey_page(html)
        assert not wjx_parser.is_stopped_survey_page(html)
        assert not wjx_parser.is_enterprise_unavailable_survey_page(html)
        assert wjx_parser.build_not_open_survey_message(html) is None

    @pytest.mark.asyncio
    async def test_parse_wjx_survey_raises_stopped_error_from_running_flag(self, patch_attrs) -> None:
        html = "<html><script>var isRunning=0;</script></html>"
        aget = AsyncMock(return_value=_FakeHttpResponse(html))
        patch_attrs(
            (wjx_parser.http_client, "aget", aget),
            (wjx_parser.asyncio, "sleep", AsyncMock()),
        )

        with pytest.raises(wjx_parser.SurveyStoppedError, match="问卷已停止"):
            await wjx_parser.parse_wjx_survey("https://www.wjx.cn/vm/demo.aspx")
        aget.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("server_time", "remaining"),
        [("2026-12-07 22:53:06", 172733), ("2026-12-07 22:54:03", 172676)],
    )
    async def test_parse_wjx_survey_computes_opening_time(self, patch_attrs, server_time, remaining):
        html = (
            f'<script>var nowTime = "{server_time}";</script>'
            f'<div id="divstarttime" left="{remaining}"></div>'
            '<script type="text/javascript">var isRunning=1;</script>'
        )
        aget = AsyncMock(return_value=_FakeHttpResponse(html))
        patch_attrs((wjx_parser.http_client, "aget", aget))

        with pytest.raises(wjx_parser.SurveyNotOpenError, match="2026-12-09 22:51:59") as captured:
            await wjx_parser.parse_wjx_survey("https://www.wjx.cn/vm/demo.aspx")

        aget.assert_awaited_once()
        expected = datetime(2026, 12, 9, 22, 51, 59, tzinfo=timezone(timedelta(hours=8)))
        assert captured.value.opens_at == expected
        assert captured.value.opens_at is not None
        assert captured.value.opens_at.utcoffset() == timedelta(hours=8)
        assert wjx_parser.build_not_open_survey_message(html) == str(captured.value)

    @pytest.mark.parametrize(
        ("html", "message"),
        [
            ('<div id="divstarttime" left="123"></div>', "缺少服务端 nowTime"),
            ('<div id="divstarttime" left="unknown"></div>', "非负整秒数"),
            ('<script>var isRunning=0;</script><script>var isRunning=1;</script>', "isRunning 值冲突"),
        ],
    )
    def test_status_fields_surface_malformed_response(self, html, message):
        with pytest.raises(ValueError, match=message):
            wjx_parser.build_not_open_survey_message(html)

    @pytest.mark.asyncio
    async def test_parse_wjx_survey_returns_http_parse_result(self, patch_attrs) -> None:
        aget = AsyncMock(return_value=_FakeHttpResponse("<html><body>ok</body></html>"))

        patch_attrs(
            (wjx_parser.http_client, "aget", aget),
            (
                wjx_parser,
                "parse_survey_questions_from_html",
                lambda _html: [{"num": 1, "title": "Q1", "type_code": "3"}],
            ),
            (wjx_parser, "extract_survey_title_from_html", lambda _html: "  标题  "),
        )

        info, title = await wjx_parser.parse_wjx_survey("https://www.wjx.cn/vm/demo.aspx")

        assert info == [{"num": 1, "title": "Q1", "type_code": "3"}]
        assert title == "标题"
        assert aget.await_args is not None
        assert aget.await_args.kwargs.get("proxies") == {}

    @pytest.mark.asyncio
    async def test_parse_wjx_survey_raises_when_http_parse_result_is_empty(
        self, patch_attrs
    ) -> None:
        patch_attrs(
            (
                wjx_parser.http_client,
                "aget",
                AsyncMock(return_value=_FakeHttpResponse("<html><body>http-empty</body></html>")),
            ),
            (wjx_parser, "parse_survey_questions_from_html", lambda _html: []),
            (wjx_parser, "extract_survey_title_from_html", lambda _html: "HTTP 标题"),
            (wjx_parser.asyncio, "sleep", AsyncMock()),
        )

        with pytest.raises(RuntimeError, match="无法打开问卷链接.*http-empty"):
            await wjx_parser.parse_wjx_survey("https://www.wjx.cn/vm/demo.aspx")

    @pytest.mark.asyncio
    async def test_parse_wjx_survey_retries_when_http_page_is_temporarily_empty(
        self, patch_attrs
    ) -> None:
        aget = AsyncMock(
            side_effect=[
                _FakeHttpResponse("<html><body>temp-empty</body></html>"),
                _FakeHttpResponse("<html><body>ok</body></html>"),
            ]
        )
        sleep = AsyncMock()

        patch_attrs(
            (wjx_parser.http_client, "aget", aget),
            (
                wjx_parser,
                "parse_survey_questions_from_html",
                lambda html: (
                    [] if "temp-empty" in html else [{"num": 1, "title": "Q1", "type_code": "3"}]
                ),
            ),
            (wjx_parser, "extract_survey_title_from_html", lambda _html: "标题"),
            (wjx_parser.asyncio, "sleep", sleep),
        )

        info, title = await wjx_parser.parse_wjx_survey("https://www.wjx.cn/vm/demo.aspx")

        assert info == [{"num": 1, "title": "Q1", "type_code": "3"}]
        assert title == "标题"
        assert aget.await_count == 2
        sleep.assert_awaited_once_with(wjx_parser._PARSE_RETRY_DELAY_SECONDS)

    @pytest.mark.asyncio
    async def test_parse_wjx_survey_surfaces_http_error_directly(self, patch_attrs) -> None:
        http_exc = RuntimeError("http failed")

        patch_attrs(
            (wjx_parser.http_client, "aget", AsyncMock(side_effect=http_exc)),
        )

        with pytest.raises(RuntimeError, match="无法获取问卷网页：http failed"):
            await wjx_parser.parse_wjx_survey("https://www.wjx.cn/vm/demo.aspx")
