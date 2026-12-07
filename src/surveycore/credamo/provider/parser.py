from __future__ import annotations

import ast
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser

from surveycore.app.config import DEFAULT_USER_AGENT
from surveycore.providers.common import SURVEY_PROVIDER_CREDAMO
from surveycore.providers.contracts import (
    LOGIC_PARSE_STATUS_COMPLETE,
    LOGIC_PARSE_STATUS_INCOMPLETE,
    LOGIC_PARSE_STATUS_NONE,
)
from surveycore.providers.errors import SurveyPausedError

from .http_runtime import (
    _as_mapping_list,
    _CredamoHttpSession,
    _fetch_detail,
    _iter_raw_questions,
    _noauth_short_url,
    _numbered_raw_questions,
    _origin_from_url,
    _raw_option_count,
    _raw_provider_type,
    _raw_question_num,
    _raw_question_type,
    _raw_row_count,
    _request_headers,
    _short_url_from_url,
)

_CREDAMO_SURVEY_STATUS_PAUSED = 1
_QUESTION_NUMBER_RE = re.compile(r"^\s*(?:Q|题目?)\s*(\d+)\b", re.IGNORECASE)
_TYPE_ONLY_TITLE_RE = re.compile(r"^\s*\[[^\]]+\]\s*$")
_LEADING_TYPE_TAG_RE = re.compile(r"^(?:(?:\[[^\]]+\]|【[^】]+】)\s*)+")
_FORCE_SELECT_COMMAND_RE = re.compile(r"请(?:务必|一定|必须|直接)?\s*选(?:择)?")
_FORCE_SELECT_INDEX_RE = re.compile(r"^第?\s*(\d{1,3})\s*(?:个|项|选项|分|星)?$")
_FORCE_SELECT_SENTENCE_SPLIT_RE = re.compile(r"[。；;！？!\n\r]")
_FORCE_SELECT_CLEAN_RE = re.compile(r"[\s`'\"“”‘’【】\[\]\(\)（）<>《》,，、。；;:：!?！？]")
_FORCE_SELECT_LABEL_TARGET_RE = re.compile(r"^([A-Za-z])(?:项|选项|答案)?$")
_FORCE_SELECT_OPTION_LABEL_RE = re.compile(
    r"^(?:第\s*)?[\(（【\[]?\s*([A-Za-z])\s*[\)）】\]]?(?=$|[\.．、:：\-\s]|[\u4e00-\u9fff])"
)
_ARITHMETIC_EXPR_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?(?:\s*[+\-*/×xX÷]\s*\d+(?:\.\d+)?)+)(?!\d)")
_OPTION_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_FORCE_TEXT_RE = re.compile(r"请(?:务必|一定|必须|直接)?\s*(?:输入|填写|填入|写入)\s*[：:\s]*[\"“'‘]?([^\"”'’\s，,。；;！!？?）)]+)")
_MULTI_SELECT_LIMIT_RE = re.compile(
    r"(?:[\[【（(]\s*)?"
    r"(?P<kind>至多|最多|不超过|至多可|最多可|至少|最少|不少于)"
    r"\s*(?:可)?(?:选择|选)?\s*"
    r"(?P<count>\d{1,3}|[零〇一二两三四五六七八九十百]{1,4})\s*(?:个)?(?:选项|项)?"
    r"(?:\s*[\]】）)])?"
)
_MULTI_SELECT_RANGE_RE = re.compile(
    r"(?:[\[【（(]\s*)?"
    r"(?:请)?(?:选择|选)\s*"
    r"(?P<min>\d{1,3}|[零〇一二两三四五六七八九十百]{1,4})\s*"
    r"(?:-|~|～|至|到)\s*"
    r"(?P<max>\d{1,3}|[零〇一二两三四五六七八九十百]{1,4})\s*"
    r"(?:个)?(?:选项|项)"
    r"(?:\s*[\]】）)])?"
)


class CredamoParseError(RuntimeError):
    pass


def _normalize_text(value: Any) -> str:
    try:
        text = str(value or "").strip()
    except Exception:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(text.split())


def _normalize_force_select_text(value: Any) -> str:
    text = _normalize_text(value)
    return _FORCE_SELECT_CLEAN_RE.sub("", text).lower() if text else ""


def _extract_force_select_option_label(option_text: Any) -> Optional[str]:
    match = _FORCE_SELECT_OPTION_LABEL_RE.match(_normalize_text(option_text))
    if not match:
        return None
    label = str(match.group(1) or "").strip().upper()
    return label or None


def _extract_force_select_option(
    title_text: str,
    option_texts: List[str],
    extra_fragments: Optional[List[Any]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    if not option_texts:
        return None, None
    normalized_options: List[Tuple[int, str, str]] = []
    for idx, option_text in enumerate(option_texts):
        raw_text = _normalize_text(option_text)
        normalized = _normalize_force_select_text(raw_text)
        if normalized:
            normalized_options.append((idx, raw_text, normalized))
    if not normalized_options:
        return None, None

    fragments: List[str] = []
    seen: set[str] = set()
    for candidate in [title_text, *(extra_fragments or [])]:
        fragment = _normalize_text(candidate)
        if fragment and fragment not in seen:
            seen.add(fragment)
            fragments.append(fragment)

    for fragment in fragments:
        for command_match in _FORCE_SELECT_COMMAND_RE.finditer(fragment):
            sentence = _FORCE_SELECT_SENTENCE_SPLIT_RE.split(fragment[command_match.end():], maxsplit=1)[0]
            sentence = sentence.strip(" ：:，,、")
            compact_sentence = _normalize_force_select_text(sentence)
            if not compact_sentence:
                continue

            best_index: Optional[int] = None
            best_text: Optional[str] = None
            best_length = -1
            for option_idx, raw_text, normalized_text in normalized_options:
                if normalized_text.isdigit():
                    continue
                if normalized_text in compact_sentence and len(normalized_text) > best_length:
                    best_index = option_idx
                    best_text = raw_text
                    best_length = len(normalized_text)
            if best_index is not None:
                return best_index, best_text

            label_match = _FORCE_SELECT_LABEL_TARGET_RE.fullmatch(compact_sentence)
            if label_match:
                target_label = str(label_match.group(1) or "").strip().upper()
                for option_idx, raw_text, _ in normalized_options:
                    if _extract_force_select_option_label(raw_text) == target_label:
                        return option_idx, raw_text

            index_match = _FORCE_SELECT_INDEX_RE.fullmatch(sentence)
            if index_match:
                try:
                    target_idx = int(index_match.group(1)) - 1
                except Exception:
                    target_idx = -1
                if 0 <= target_idx < len(option_texts):
                    return target_idx, _normalize_text(option_texts[target_idx]) or None
    return None, None


def _safe_eval_arithmetic_expression(expression: str) -> Optional[float]:
    text = str(expression or "").strip().replace("×", "*").replace("x", "*").replace("X", "*").replace("÷", "/")
    if not text or not re.fullmatch(r"[\d\s+\-*/.]+", text):
        return None
    try:
        node = ast.parse(text, mode="eval")
    except Exception:
        return None

    def eval_node(current: ast.AST) -> Optional[float]:
        if isinstance(current, ast.Expression):
            return eval_node(current.body)
        if isinstance(current, ast.Constant) and isinstance(current.value, (int, float)):
            return float(current.value)
        if isinstance(current, ast.UnaryOp) and isinstance(current.op, (ast.UAdd, ast.USub)):
            value = eval_node(current.operand)
            if value is None:
                return None
            return value if isinstance(current.op, ast.UAdd) else -value
        if isinstance(current, ast.BinOp) and isinstance(current.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            left = eval_node(current.left)
            right = eval_node(current.right)
            if left is None or right is None:
                return None
            if isinstance(current.op, ast.Add):
                return left + right
            if isinstance(current.op, ast.Sub):
                return left - right
            if isinstance(current.op, ast.Mult):
                return left * right
            return None if abs(right) < 1e-12 else left / right
        return None

    return eval_node(node)


def _parse_count_token(raw: Any) -> Optional[int]:
    text = _normalize_text(raw)
    if not text:
        return None
    if text.isdigit():
        return int(text)
    digit_map = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    total = 0
    current = 0
    for ch in text:
        if ch in digit_map:
            current = digit_map[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
        else:
            return None
    result = total + current
    return result if result > 0 else None


def _extract_numeric_option_value(option_text: Any) -> Optional[float]:
    match = _OPTION_NUMBER_RE.search(_normalize_text(option_text))
    if not match:
        return None
    try:
        return float(match.group(0))
    except Exception:
        return None


def _extract_arithmetic_option(
    title_text: str,
    option_texts: List[str],
    extra_fragments: Optional[List[Any]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    if not option_texts:
        return None, None
    for candidate in [title_text, *(extra_fragments or [])]:
        fragment = _normalize_text(candidate)
        if not fragment:
            continue
        for match in _ARITHMETIC_EXPR_RE.finditer(fragment):
            result = _safe_eval_arithmetic_expression(match.group(1))
            if result is None:
                continue
            for option_idx, option_text in enumerate(option_texts):
                option_value = _extract_numeric_option_value(option_text)
                if option_value is not None and abs(option_value - result) < 1e-9:
                    return option_idx, _normalize_text(option_text) or None
    return None, None


def _extract_forced_texts(title_text: str, extra_fragments: Optional[List[Any]] = None) -> List[str]:
    forced: List[str] = []
    seen: set[str] = set()
    for candidate in [title_text, *(extra_fragments or [])]:
        fragment = _normalize_text(candidate)
        if not fragment:
            continue
        for match in _FORCE_TEXT_RE.finditer(fragment):
            text = _normalize_text(match.group(1))
            if text and text not in seen:
                seen.add(text)
                forced.append(text)
    return forced


def _extract_multi_select_limits(
    title_text: str,
    *,
    option_count: int = 0,
    extra_fragments: Optional[List[Any]] = None,
) -> Tuple[Optional[int], Optional[int]]:
    min_limit: Optional[int] = None
    max_limit: Optional[int] = None
    upper_bound = max(0, int(option_count or 0))
    seen: set[str] = set()
    fragments = []
    for candidate in [title_text, *(extra_fragments or [])]:
        fragment = _normalize_text(candidate)
        if fragment and fragment not in seen:
            seen.add(fragment)
            fragments.append(fragment)
    for fragment in fragments:
        for match in _MULTI_SELECT_LIMIT_RE.finditer(fragment):
            count = _parse_count_token(match.group("count"))
            if count is None:
                continue
            count = max(1, count)
            if upper_bound > 0:
                count = min(count, upper_bound)
            kind = str(match.group("kind") or "")
            if kind in {"至少", "最少", "不少于"}:
                min_limit = count if min_limit is None else max(min_limit, count)
            elif kind in {"至多", "最多", "不超过", "至多可", "最多可"}:
                max_limit = count if max_limit is None else min(max_limit, count)
        for match in _MULTI_SELECT_RANGE_RE.finditer(fragment):
            parsed_min = _parse_count_token(match.group("min"))
            parsed_max = _parse_count_token(match.group("max"))
            if parsed_min is None or parsed_max is None:
                continue
            range_min = max(1, parsed_min)
            range_max = max(range_min, parsed_max)
            if upper_bound > 0:
                range_min = min(range_min, upper_bound)
                range_max = min(range_max, upper_bound)
            min_limit = range_min if min_limit is None else max(min_limit, range_min)
            max_limit = range_max if max_limit is None else min(max_limit, range_max)
    if min_limit is not None and max_limit is not None and min_limit > max_limit:
        min_limit = max_limit
    return min_limit, max_limit


def _normalize_question_number(raw: Any, fallback_num: int) -> int:
    match = re.search(r"\d+", str(raw or ""))
    return max(1, int(match.group(0))) if match else max(1, int(fallback_num or 1))


def _infer_type_code(question: Dict[str, Any]) -> str:
    question_kind = str(question.get("question_kind") or "").strip().lower()
    input_types = {str(item or "").strip().lower() for item in question.get("input_types") or []}
    option_count = int(question.get("options") or 0)
    text_input_count = int(question.get("text_inputs") or 0)
    if question_kind == "multiple" or "checkbox" in input_types:
        return "4"
    if question_kind == "dropdown":
        return "7"
    if question_kind == "matrix":
        return "6"
    if question_kind == "scale":
        return "5"
    if question_kind == "order":
        return "11"
    if question_kind == "single" or "radio" in input_types:
        return "3"
    if question_kind in {"text", "multi_text"} or text_input_count > 0:
        return "1"
    if option_count >= 2:
        return "3"
    return "1"


def _resolve_matrix_option_texts(raw: Dict[str, Any], option_texts: List[str]) -> List[str]:
    question_kind = str(raw.get("question_kind") or "").strip().lower()
    provider_type = str(raw.get("provider_type") or "").strip().lower()
    if question_kind != "matrix" and provider_type != "matrix":
        return option_texts
    matrix_column_texts = [_normalize_text(text) for text in raw.get("matrix_column_texts") or []]
    if matrix_column_texts:
        return matrix_column_texts
    return option_texts


def _normalize_question(raw: Dict[str, Any], fallback_num: int) -> Dict[str, Any]:
    raw_title = _normalize_text(raw.get("title_full_text") or raw.get("title"))
    question_num = _normalize_question_number(raw.get("question_num"), fallback_num)
    title = raw_title
    match = _QUESTION_NUMBER_RE.match(raw_title)
    if match:
        question_num = _normalize_question_number(match.group(1), fallback_num)
        stripped_title = _normalize_text(_LEADING_TYPE_TAG_RE.sub("", raw_title[match.end():]))
        title = stripped_title if stripped_title and not _TYPE_ONLY_TITLE_RE.fullmatch(stripped_title) else raw_title or f"Q{question_num}"
    elif not title:
        title = f"Q{question_num}"

    option_texts = [_normalize_text(text) for text in raw.get("option_texts") or []]
    option_texts = _resolve_matrix_option_texts(raw, option_texts)
    text_inputs = max(0, int(raw.get("text_inputs") or 0))
    question_kind = str(raw.get("question_kind") or "").strip().lower()
    row_texts = [_normalize_text(text) for text in raw.get("row_texts") or []]
    type_code = _infer_type_code({**raw, "options": len(option_texts), "text_inputs": text_inputs})
    is_description = not (
        option_texts
        or text_inputs > 0
        or question_kind in {"single", "multiple", "dropdown", "scale", "order", "matrix", "text", "multi_text"}
    )
    if is_description:
        type_code = "0"

    extra_fragments = [raw.get("title_text"), raw.get("tip_text")]
    forced_option_index, forced_option_text = _extract_force_select_option(raw_title or title, option_texts, extra_fragments=extra_fragments)
    if forced_option_index is None:
        forced_option_index, forced_option_text = _extract_arithmetic_option(raw_title or title, option_texts, extra_fragments=extra_fragments)
    forced_texts = _extract_forced_texts(raw_title or title, extra_fragments=extra_fragments)
    raw_fillable_options = raw.get("fillable_options")
    fillable_options: List[int] = []
    if isinstance(raw_fillable_options, list):
        for raw_index in raw_fillable_options:
            try:
                option_index = int(raw_index)
            except Exception:
                continue
            if 0 <= option_index < len(option_texts) and option_index not in fillable_options:
                fillable_options.append(option_index)
    multi_min_limit: Optional[int] = None
    multi_max_limit: Optional[int] = None
    if type_code == "4":
        multi_min_limit, multi_max_limit = _extract_multi_select_limits(raw_title or title, option_count=len(option_texts), extra_fragments=extra_fragments)

    normalized: Dict[str, Any] = {
        "num": question_num,
        "title": title or raw_title or f"Q{question_num}",
        "description": _normalize_text(raw.get("tip_text")),
        "type_code": type_code,
        "options": len(option_texts),
        "rows": max(1, len(row_texts)),
        "row_texts": row_texts,
        "page": max(1, int(raw.get("page") or 1)),
        "option_texts": option_texts,
        "provider": SURVEY_PROVIDER_CREDAMO,
        "provider_question_id": str(raw.get("question_id") or question_num),
        "provider_page_id": str(raw.get("page") or 1),
        "provider_type": str(raw.get("provider_type") or question_kind or type_code).strip(),
        "has_jump": False,
        "jump_rules": [],
        "has_display_condition": False,
        "display_conditions": [],
        "has_dependent_display_logic": False,
        "controls_display_targets": [],
        "logic_parse_status": LOGIC_PARSE_STATUS_NONE,
        "question_media": list(raw.get("question_media") or []),
        "required": bool(raw.get("required")),
        "text_inputs": text_inputs,
        "text_input_labels": [],
        "is_description": is_description,
        "is_text_like": question_kind in {"text", "multi_text"} or (text_inputs > 0 and not option_texts),
        "is_multi_text": question_kind == "multi_text" or text_inputs > 1,
        "is_rating": False,
        "rating_max": max(len(option_texts), 1) if type_code == "5" else 0,
        "forced_option_index": forced_option_index,
        "forced_option_text": forced_option_text,
        "forced_texts": forced_texts,
        "fillable_options": fillable_options,
        "multi_min_limit": multi_min_limit,
        "multi_max_limit": multi_max_limit,
    }
    return normalized


def _is_answerable_question(question: Dict[str, Any]) -> bool:
    option_count = int(question.get("options") or 0)
    text_inputs = int(question.get("text_inputs") or 0)
    type_code = str(question.get("type_code") or "").strip()
    return option_count > 0 or text_inputs > 0 or type_code in {"3", "4", "5", "6", "7", "11"}


def _page_has_answerable_questions(questions: List[Dict[str, Any]]) -> bool:
    return any(_is_answerable_question(question) for question in questions)


def _first_text(raw: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        text = _normalize_text(raw.get(key))
        if text:
            return text
    return ""


def _item_texts(items: list[Mapping[str, Any]], *keys: str) -> list[str]:
    return [_first_text(item, *keys) for item in items]


def _question_media(
    title: str, choices: list[Mapping[str, Any]], answers: list[Mapping[str, Any]], *, matrix: bool,
) -> list[Dict[str, Any]]:
    fragments = [("title", None, title)]
    fragments.extend(("row" if matrix else "option", index, str(item.get("display") or "")) for index, item in enumerate(choices))
    if matrix:
        fragments.extend(("option", index, str(item.get("display") or "")) for index, item in enumerate(answers))
    result: list[Dict[str, Any]] = []
    for scope, index, fragment in fragments:
        if "<img" not in fragment.lower():
            continue
        for image in LexborHTMLParser(fragment).css("img[src]"):
            url = str(image.attributes.get("src") or "").strip()
            if url.startswith("//"):
                url = f"https:{url}"
            if url.startswith(("http://", "https://")) and urlsplit(url).netloc:
                result.append({
                    "kind": "image", "scope": scope, "index": index, "source_url": url,
                    "label": str(image.attributes.get("alt") or ""),
                })
    return result


def _payload_contains_choice_fill(value: Any, *, depth: int = 0) -> bool:
    if depth > 4 or value is None:
        return False
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key or "").strip().lower()
            if any(marker in key_text for marker in ("fill", "blank", "input", "other")):
                if item not in (None, "", [], {}, False):
                    return True
            if _payload_contains_choice_fill(item, depth=depth + 1):
                return True
        return False
    if isinstance(value, (list, tuple, set)):
        return any(_payload_contains_choice_fill(item, depth=depth + 1) for item in value)
    return False


def _fillable_choice_indices(choices: list[Mapping[str, Any]]) -> list[int]:
    fillable: list[int] = []
    for index, choice in enumerate(choices):
        extension = choice.get("extend")
        if isinstance(extension, Mapping) and "isTextEntry" in extension:
            if extension["isTextEntry"] is True:
                fillable.append(index)
        elif _payload_contains_choice_fill(choice):
            fillable.append(index)
    return fillable


def _raw_to_normalized_input(raw_question: Mapping[str, Any], *, fallback_num: int) -> Dict[str, Any]:
    provider_type = _raw_provider_type(raw_question)
    question_num = _raw_question_num(raw_question, fallback_num)
    qst_no = _first_text(raw_question, "qstNo", "questionNo", "qstNum", "sortNo") or f"Q{question_num}"
    title_html = str(raw_question.get("questionText") or "")
    title_text = _first_text(
        raw_question,
        "questionText",
        "qstTitle",
        "qstName",
        "questionTitle",
        "questionName",
        "title",
        "name",
        "content",
        "display",
    )
    full_title = _normalize_text(f"{qst_no} {title_text}") if title_text and not title_text.startswith(qst_no) else title_text or qst_no
    choices = _as_mapping_list(raw_question.get("choices"))
    answers = _as_mapping_list(raw_question.get("answers"))
    question_type = _raw_question_type(raw_question)
    option_texts = _item_texts(answers if question_type == 4 else choices, "display", "answerContent", "choiceContent", "choiceTitle", "answerTitle", "content", "text", "title", "name")
    row_texts = _item_texts(choices if question_type == 4 else [], "display", "choiceContent", "choiceTitle", "content", "text", "title", "name")
    if not option_texts and question_type != 1:
        option_texts = [f"选项 {index + 1}" for index in range(_raw_option_count(raw_question))]
    option_texts = [text or f"选项 {index}" for index, text in enumerate(option_texts, 1)]
    if question_type == 4 and not row_texts:
        row_texts = [f"第 {index + 1} 行" for index in range(_raw_row_count(raw_question))]
    row_texts = [text or f"第 {index} 行" for index, text in enumerate(row_texts, 1)]
    text_inputs = 1 if question_type == 1 else 0
    question_id = _first_text(raw_question, "questionId", "qstId", "id") or str(question_num)
    setting = raw_question.get("setting")
    return {
        "question_num": qst_no,
        "title": full_title,
        "title_full_text": full_title,
        "title_text": title_text,
        "tip_text": _first_text(raw_question, "qstTip", "tip", "tips", "remark", "description"),
        "question_kind": provider_type,
        "provider_type": provider_type,
        "option_texts": option_texts,
        "fillable_options": _fillable_choice_indices(choices) if question_type == 2 else [],
        "matrix_column_texts": option_texts if question_type == 4 else [],
        "row_texts": row_texts,
        "text_inputs": text_inputs,
        "question_media": _question_media(title_html, choices, answers, matrix=question_type == 4),
        "page": raw_question.get("page") or raw_question.get("pageNo") or 1,
        "question_id": question_id,
        "required": bool(
            raw_question.get("required") or raw_question.get("mustAnswer")
            or (isinstance(setting, Mapping) and setting.get("isForceResponse"))
        ),
    }


def _survey_title(detail_data: Mapping[str, Any]) -> str:
    title = _first_text(detail_data, "surveyName", "surveyTitle", "title", "name", "projectName")
    if title:
        return title
    survey = detail_data.get("survey")
    if isinstance(survey, Mapping):
        title = _first_text(survey, "surveyTitle", "title", "name")
        if title:
            return title
    return "Credamo 见数问卷"


def _choice_locator_index(raw_question: Mapping[str, Any], locator: Any) -> int | None:
    if not isinstance(locator, str) or not locator:
        return None
    return next(
        (index for index, option in enumerate(_as_mapping_list(raw_question.get("choices")))
         if str(option.get("choiceNo")) == locator),
        None,
    )


def _credamo_jump_rule(
    raw: Mapping[str, Any], rule: Mapping[str, Any], target_by_id: Mapping[str, int], end: int,
) -> dict[str, Any] | None:
    if rule.get("locator") or rule.get("skipEndUrl"):
        return None
    destination = str(rule.get("skipToDestination") or "")
    terminates = destination in {"ENDOFSURVEY", "ENDOFERROR"}
    target = end if terminates else target_by_id.get(destination)
    if target is None:
        return None
    jump: dict[str, Any] = {"jumpto": target, "terminates_survey": terminates}
    if destination == "ENDOFERROR":
        jump["rejects_survey"] = True
    question_type = _raw_question_type(raw)
    operator = rule.get("condition")
    if (question_type == 2 and operator in (1, 2)) or (
        question_type == 11 and raw.get("appType") not in (None, 0) and operator in (5, 6)
    ):
        index = _choice_locator_index(raw, rule.get("choiceLocator"))
        if index is None:
            return None
        jump.update(option_index=index, condition_mode="selected" if operator in (1, 5) else "not_selected")
    elif question_type == 2 and operator == 3:
        jump["option_index"] = -1
    elif question_type == 1 and operator in (5, 6) and isinstance(rule.get("inputValue"), str):
        jump.update(
            option_index=-1, condition_mode="text_equals" if operator == 5 else "text_not_equals",
            condition_value=rule["inputValue"],
        )
    else:
        return None
    return jump


def _attach_credamo_logic(
    questions: list[Dict[str, Any]], raw_by_num: Mapping[int, Mapping[str, Any]],
) -> None:
    by_id = {question["provider_question_id"]: question for question in questions}
    if len(by_id) != len(questions):
        raise CredamoParseError("见数详情返回了重复的题目 ID")
    target_by_id = {question_id: int(question["num"]) for question_id, question in by_id.items()}
    end = max(raw_by_num) + 1
    incomplete: set[int] = set()
    for question in questions:
        num = int(question["num"])
        raw = raw_by_num[num]
        if jumps := raw.get("skipLogic"):
            question["has_jump"] = True
            if not isinstance(jumps, list):
                incomplete.add(num)
            else:
                for item in jumps:
                    jump = (
                        _credamo_jump_rule(raw, item, target_by_id, end)
                        if isinstance(item, Mapping) and item.get("questionId") in (None, raw.get("questionId"))
                        else None
                    )
                    if jump is None:
                        incomplete.add(num)
                    else:
                        question["jump_rules"].append(jump)
        if displays := raw.get("displayLogic"):
            question["has_display_condition"] = True
            condition = displays[0] if isinstance(displays, list) and len(displays) == 1 else None
            if not isinstance(condition, Mapping):
                incomplete.add(num)
                continue
            source = by_id.get(str(condition.get("sourceQuestionId") or ""))
            if source is None:
                incomplete.add(num)
                continue
            source_num = int(source["num"])
            source_raw = raw_by_num[source_num]
            option = _choice_locator_index(source_raw, condition.get("choiceLocator"))
            operator = condition.get("operator")
            if (
                _raw_question_type(source_raw) != 2 or option is None or operator not in (1, 2)
                or condition.get("logicType") != 1 or condition.get("questionIsInLoop")
                or condition.get("leftOperand") or condition.get("rightOperand")
            ):
                incomplete.add(num)
                continue
            fields = {
                "condition_mode": "selected" if operator == 1 else "not_selected",
                "condition_option_indices": [option],
            }
            if source_num > num:
                fields["evaluate_in_order"] = True
            question["display_conditions"].append({"condition_question_num": source_num, **fields})
            source["has_dependent_display_logic"] = True
            source["controls_display_targets"].append({"target_question_num": num, **fields})
    for question in questions:
        if question["num"] in incomplete:
            question["logic_parse_status"] = LOGIC_PARSE_STATUS_INCOMPLETE
        elif question["has_jump"] or question["has_display_condition"] or question["has_dependent_display_logic"]:
            question["logic_parse_status"] = LOGIC_PARSE_STATUS_COMPLETE


async def parse_credamo_survey(url: str) -> Tuple[List[Dict[str, Any]], str]:
    origin = _origin_from_url(url)
    short_url = _noauth_short_url(_short_url_from_url(url))
    headers = _request_headers(origin=origin, short_url=short_url, user_agent=DEFAULT_USER_AGENT)
    async with _CredamoHttpSession() as session:
        detail_data = await _fetch_detail(session, origin=origin, short_url=short_url, headers=headers)

    status = detail_data.get("surveyStatus")
    if type(status) is int and status == _CREDAMO_SURVEY_STATUS_PAUSED:
        raise SurveyPausedError("见数问卷已暂停")

    raw_by_num = _numbered_raw_questions(_iter_raw_questions(detail_data))
    questions: List[Dict[str, Any]] = []
    for num, raw_question in raw_by_num.items():
        normalized = _normalize_question(_raw_to_normalized_input(raw_question, fallback_num=num), fallback_num=num)
        normalized["display_num"] = normalized["num"]
        normalized["num"] = num
        raw_type = _raw_question_type(raw_question)
        if raw_type not in {1, 2, 4, 6, 11}:
            normalized.update(
                type_code="0", is_description=False, unsupported=True,
                unsupported_reason=f"暂不支持见数题型：{raw_type}",
            )
        questions.append(normalized)
    if not questions:
        raise CredamoParseError("见数详情接口未返回可解析题目，请确认链接为免登录问卷且已开放")
    _attach_credamo_logic(questions, raw_by_num)
    return questions, _survey_title(detail_data)


__all__ = [
    "CredamoParseError",
    "parse_credamo_survey",
]
