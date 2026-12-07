from __future__ import annotations

import ast
import dataclasses
import inspect
import tokenize
from pathlib import Path
from typing import Any, cast, get_args, get_origin, get_type_hints

import pytest

from surveycore import ConfigError, SurveyClient, models
from surveycore import config as config_module
from surveycore._question_metas import to_question_metas
from surveycore.client import _question_from_meta
from surveycore.core.task import ExecutionConfig, ExecutionState
from surveycore.providers import contracts, hooks, registry

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "surveycore"
TESTS_ROOT = REPO_ROOT / "tests"

PLATFORM_PACKAGES = ("surveycore.wjx", "surveycore.tencent", "surveycore.credamo")
GENERIC_LAYER_DIRS = ("core", "network", "runtime", "providers")


def _sample_value_for_meta_field(name: str, field_type: Any) -> Any:
    if name == "logic_parse_status":
        return contracts.LOGIC_PARSE_STATUS_COMPLETE
    if name == "provider":
        return "qq"
    origin = get_origin(field_type)
    args = get_args(field_type)
    if origin is list:
        elem = args[0] if args else Any
        if get_origin(elem) is dict or elem is dict:
            return [{"key": name, "value": 1}]
        if elem is int:
            return [1, 2]
        return [f"{name}-a", f"{name}-b"]
    if field_type is bool:
        return True
    if field_type is int or (origin is not None and int in args):
        return 7
    if field_type is str:
        return f"val-{name}"
    return f"any-{name}"


def test_dual_model_boundary_and_field_parity() -> None:
    assert models.SurveyDefinition is not contracts.SurveyDefinition

    assert cast(Any, models.SurveyQuestion).__dataclass_params__.frozen is True
    assert cast(Any, models.SurveyDefinition).__dataclass_params__.frozen is True
    assert cast(Any, contracts.SurveyQuestionMeta).__dataclass_params__.frozen is False

    question_hints = get_type_hints(models.SurveyQuestion)
    for field_name, annotation in question_hints.items():
        assert "list[" not in str(annotation), (
            f"SurveyQuestion.{field_name} must use tuple instead of list: {annotation}"
        )

    public_field_names = tuple(f.name for f in dataclasses.fields(models.SurveyQuestion))
    contract_field_names = tuple(f.name for f in dataclasses.fields(contracts.SurveyQuestionMeta))
    public_fields = set(public_field_names)
    contract_fields = set(contract_field_names)
    assert public_fields - contract_fields == set()
    assert contract_fields - public_fields == {"provider"}

    expected_public_prefix = (
        "num", "title", "type_code", "provider_question_id", "provider_page_id",
        "options", "rows", "option_texts", "row_texts", "page", "required",
        "display_num", "description", "forced_option_index", "forced_option_text",
        "forced_texts", "fillable_options", "attached_option_selects",
        "has_attached_option_select", "rating_max", "text_inputs", "text_input_labels",
        "is_multi_text", "question_media", "slider_min", "slider_max", "slider_step",
        "multi_min_limit", "multi_max_limit", "provider_type", "provider_page_raw",
        "is_text_like", "is_location", "is_description", "is_rating", "is_slider_matrix",
        "has_jump", "jump_rules", "has_display_condition", "display_conditions",
        "has_dependent_display_logic", "controls_display_targets", "logic_parse_status",
        "unsupported", "unsupported_reason",
    )
    expected_contract_prefix = (
        "num", "title", "display_num", "description", "type_code", "options", "rows",
        "row_texts", "page", "option_texts", "forced_option_index", "forced_option_text",
        "forced_texts", "fillable_options", "attached_option_selects",
        "has_attached_option_select", "is_location", "is_rating", "is_description",
        "rating_max", "text_inputs", "text_input_labels", "is_multi_text", "is_text_like",
        "is_slider_matrix", "has_jump", "jump_rules", "has_display_condition",
        "display_conditions", "has_dependent_display_logic", "controls_display_targets",
        "logic_parse_status", "question_media", "slider_min", "slider_max", "slider_step",
        "multi_min_limit", "multi_max_limit", "provider", "provider_question_id",
        "provider_page_id", "provider_type", "provider_page_raw", "unsupported",
        "unsupported_reason", "required",
    )
    assert public_field_names[: len(expected_public_prefix)] == expected_public_prefix, (
        "New fields on SurveyQuestion must be appended at the end to preserve positional compatibility"
    )
    assert contract_field_names[: len(expected_contract_prefix)] == expected_contract_prefix, (
        "New fields on SurveyQuestionMeta must be appended at the end to preserve positional compatibility"
    )


def test_dual_model_round_trip_preserves_every_field() -> None:
    meta_hints = get_type_hints(contracts.SurveyQuestionMeta)
    kwargs = {
        f.name: _sample_value_for_meta_field(f.name, meta_hints[f.name])
        for f in dataclasses.fields(contracts.SurveyQuestionMeta)
    }
    original = contracts.SurveyQuestionMeta(**kwargs)

    public_question = _question_from_meta(original)
    round_tripped = to_question_metas([public_question])[0]

    for field in dataclasses.fields(models.SurveyQuestion):
        assert getattr(round_tripped, field.name) == getattr(original, field.name), (
            f"Round-trip mismatch on field {field.name!r}: "
            f"{getattr(round_tripped, field.name)!r} != {getattr(original, field.name)!r}"
        )


def test_generic_layers_do_not_import_platform_packages() -> None:
    violations: list[str] = []
    for layer in GENERIC_LAYER_DIRS:
        layer_dir = SRC_ROOT / layer
        for path in sorted(layer_dir.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith(PLATFORM_PACKAGES):
                            violations.append(f"{path.relative_to(REPO_ROOT)} -> {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    if module.startswith(PLATFORM_PACKAGES):
                        violations.append(f"{path.relative_to(REPO_ROOT)} -> {module}")
                    elif node.level > 0 and module.split(".")[0] in {"wjx", "tencent", "credamo"}:
                        violations.append(f"{path.relative_to(REPO_ROOT)} -> .{module}")
    assert violations == [], f"Platform imports leaked into generic layers: {violations}"


def test_library_never_instantiates_httpx_clients() -> None:
    violations: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in {"AsyncClient", "Client"}:
                if isinstance(func.value, ast.Name) and func.value.id == "httpx":
                    violations.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
            elif isinstance(func, ast.Name) and func.id == "AsyncClient":
                violations.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
    assert violations == [], f"Library code must not create httpx clients: {violations}"

    with pytest.raises(ConfigError):
        SurveyClient(cast(Any, object()))


@pytest.mark.asyncio
async def test_provider_registry_hooks_are_lazy_async_and_browser_fallback_removed() -> None:
    expected_targets = {
        "wjx": (registry._WJX_PARSE, registry._WJX_FILL_HTTP),
        "qq": (registry._QQ_PARSE, registry._QQ_FILL_HTTP),
        "credamo": (registry._CREDAMO_PARSE, registry._CREDAMO_FILL_HTTP),
    }
    assert set(registry._PROVIDER_REGISTRY.keys()) == set(expected_targets.keys())

    for provider_name, (parse_target, fill_target) in expected_targets.items():
        parse_fn = hooks._load_hook(parse_target)
        fill_fn = hooks._load_hook(fill_target)
        assert inspect.iscoroutinefunction(parse_fn), f"{provider_name} parse hook must be async"
        assert inspect.iscoroutinefunction(fill_fn), f"{provider_name} http fill hook must be async"

        config = ExecutionConfig(survey_provider=provider_name)
        state = ExecutionState(config=config)
        with pytest.raises(RuntimeError, match="纯 HTTP"):
            await registry.fill_survey(None, config, state, provider=provider_name)


def test_config_serialization_api_is_strict() -> None:
    for fn_name in ("serialize_config", "deserialize_config", "dumps_config", "loads_config"):
        assert callable(getattr(config_module, fn_name, None))

    with pytest.raises(ConfigError):
        config_module.deserialize_config({"schema_version": 999, "url": "https://example.invalid"})
    with pytest.raises(ConfigError):
        config_module.deserialize_config(
            {"schema_version": 1, "url": "https://example.invalid", "unknown_field": True}
        )
    with pytest.raises(ConfigError):
        config_module.deserialize_config(
            {
                "schema_version": 1,
                "url": "https://example.invalid",
                "questions": [{"question_type": "single", "unknown_q_field": 1}],
            }
        )


def test_async_tests_explicitly_declare_asyncio_marker() -> None:
    def _has_asyncio_marker(decorators: list[ast.expr]) -> bool:
        return any("asyncio" in ast.unparse(dec) for dec in decorators)

    unmarked: list[str] = []
    for path in sorted(TESTS_ROOT.rglob("test_*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        module_marked = any(
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
            and "asyncio" in ast.unparse(node.value)
            for node in tree.body
        )
        if module_marked:
            continue
        for node in tree.body:
            if isinstance(node, ast.AsyncFunctionDef) and node.name.startswith("test_"):
                if not _has_asyncio_marker(node.decorator_list):
                    unmarked.append(f"{path.relative_to(REPO_ROOT)}::{node.name}")
            elif isinstance(node, ast.ClassDef):
                cls_marked = _has_asyncio_marker(node.decorator_list)
                for item in node.body:
                    if isinstance(item, ast.AsyncFunctionDef) and item.name.startswith("test_"):
                        if not (cls_marked or _has_asyncio_marker(item.decorator_list)):
                            unmarked.append(f"{path.relative_to(REPO_ROOT)}::{node.name}.{item.name}")
    assert unmarked == [], f"Async tests missing @pytest.mark.asyncio: {unmarked}"


def test_no_code_comments_in_source_and_tests() -> None:
    violations: list[str] = []
    for base in (REPO_ROOT / "src", TESTS_ROOT):
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            with path.open("rb") as fp:
                for tok in tokenize.tokenize(fp.readline):
                    if tok.type == tokenize.COMMENT:
                        rel = path.relative_to(REPO_ROOT).as_posix()
                        violations.append(f"{rel}:{tok.start[0]}: {tok.string}")
    assert violations == [], f"Code comments are forbidden: {violations}"


def test_no_empty_or_redundant_src_packages() -> None:
    violations: list[str] = []
    for directory in sorted(SRC_ROOT.rglob("*")):
        if not directory.is_dir() or "__pycache__" in directory.parts:
            continue
        py_files = sorted(f.name for f in directory.iterdir() if f.is_file() and f.suffix == ".py")
        other_files = [f for f in directory.iterdir() if f.is_file() and f.suffix != ".py"]
        subdirs = [d for d in directory.iterdir() if d.is_dir() and d.name != "__pycache__"]
        if not subdirs and not other_files and py_files in ([], ["__init__.py"]):
            violations.append(directory.relative_to(REPO_ROOT).as_posix())
    assert violations == [], f"Empty or single-__init__.py subpackages found: {violations}"
