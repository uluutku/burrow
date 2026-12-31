"""Every text the user can see has a translation with the same placeholders."""

import ast
import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from burrow.jobs.shrink import Refusal
from burrow.video_rules import WhyNot

_PACKAGE = Path(__file__).parent.parent / "burrow"
_UI = _PACKAGE / "ui"
_PLACEHOLDER = re.compile(r"\{(\w+)(?::([^}]*))?\}")
_JS_CALL = re.compile(
    r"""(?<![\w.])t\(\s*((?:(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')[\s+]*)+)[,)]"""
)
_JS_STRING = re.compile(r""""((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'""")
_JS_JOINED = re.compile(
    r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')(?:\s*\+\s*"(?:[^"\\]|\\.)*")*"""
)
_JS_TABLE = re.compile(r"^const [A-Z_]+ = [\[{].*?^[\]}];", re.MULTILINE | re.DOTALL)
_HTML_TEXT = re.compile(r'data-(?:text|placeholder|label)="([^"]+)"')


def _python_texts() -> Iterator[str]:
    """First arguments of message(), BurrowError() and step(), and the names of units."""
    for path in _PACKAGE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                is_text = name in ("message", "BurrowError", "step", "report", "remove_records")
                for argument in node.args if is_text else ():
                    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                        yield argument.value
                for keyword in node.keywords:
                    if keyword.arg == "unit" and isinstance(keyword.value, ast.Constant):
                        yield str(keyword.value.value)
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                names = [getattr(target, "id", "") for target in node.targets]
                if any(name.startswith("_CHANGED_") for name in names):
                    yield str(node.value.value)
    for reasons in (WhyNot, Refusal):
        yield from map(str, reasons)


_JS_CONSTANT = re.compile(r"^const [A-Z_]+ =\s+(\".*?);$", re.MULTILINE | re.DOTALL)


def _join_js(source: str) -> str:
    return "".join(json.loads(f'"{a}"') if a else b for a, b in _JS_STRING.findall(source))


def _page_texts() -> Iterator[str]:
    yield from _HTML_TEXT.findall((_UI / "index.html").read_text(encoding="utf-8"))
    for path in _UI.glob("*.js"):
        source = path.read_text(encoding="utf-8")
        yield from map(_join_js, _JS_CALL.findall(source))
        yield from map(_join_js, _JS_CONSTANT.findall(source))
        for table in _JS_TABLE.findall(source):
            for text in map(_join_js, _JS_JOINED.findall(table)):
                if re.match(r"[A-Z].*[a-z]", text) and "<" not in text:
                    yield text
    # The buttons for a selection and in the settings.
    for name in ("selection.js", "dialogs.js", "files.js"):
        source = (_UI / name).read_text(encoding="utf-8")
        yield from re.findall(r'(?:button|field|heading)\("([^"]+)"', source)
    actions = (_UI / "selection.js").read_text(encoding="utf-8")
    actions = actions[actions.index("const actions = [") : actions.index("return actions")]
    for text in re.findall(r'"([A-Z][^"]+)"', actions):
        yield text


_TEXTS = sorted({text for text in (*_python_texts(), *_page_texts()) if text and text != "bytes"})
_TABLE = json.loads((_UI / "tr.json").read_text(encoding="utf-8"))


def _placeholders(text: str) -> list[tuple[str, str]]:
    kinds = []
    for name, form in _PLACEHOLDER.findall(text):
        is_kind = form in ("", "size", "text", "when")
        kinds.append((name, form if is_kind else "words"))
    return sorted(set(kinds))


def test_texts_were_found() -> None:
    assert len(_TEXTS) > 150


@pytest.mark.parametrize("language", ["tr"])
def test_every_text_is_translated(language: str) -> None:
    table = json.loads((_UI / f"{language}.json").read_text(encoding="utf-8"))
    assert [text for text in _TEXTS if text not in table] == []
    assert [text for text in table if text not in _TEXTS] == []


def test_translations_have_the_same_placeholders() -> None:
    assert {k: v for k, v in _TABLE.items() if _placeholders(k) != _placeholders(v)} == {}
