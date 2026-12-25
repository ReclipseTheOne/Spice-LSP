"""Editor behavior follows the current compiler numeric registry and policy"""
import keyword
import os
import subprocess
import sys

import pytest
from lsprotocol.types import CompletionParams, HoverParams, Position, TextDocumentIdentifier

from spice.compilation.implicit_imports import EXPORTS, REGISTRY
from spice_lsp import server
from spice_lsp.workspace import SpiceWorkspace, path_to_uri, uri_to_path


@pytest.fixture
def open_document(tmp_path):
    server.documents.clear()
    server.invalidate_caches()
    server.workspace.configure(workspace_folders=[tmp_path], extra_paths=[], strict_types=False, emit="py")

    def create(source):
        path = tmp_path / "main.spc"
        path.write_text(source, encoding="utf-8")
        document = server.SpiceDocument(path_to_uri(path), source)
        server.documents[document.uri] = document
        return document
    yield create
    server.documents.clear()
    server.invalidate_caches()


def at(document, needle, occurrence=0):
    index = -1
    for unused in range(occurrence + 1):
        index = document.source.index(needle, index + 1)
    return Position(line=document.source.count("\n", 0, index),
                    character=index - document.source.rfind("\n", 0, index) - 1)


def hover(document, needle, occurrence=0):
    return server.hover(HoverParams(text_document=TextDocumentIdentifier(uri=document.uri),
                                    position=at(document, needle, occurrence)))


@pytest.mark.parametrize("emit", ["py", "pyx", "exe"])
@pytest.mark.parametrize("strict", [False, True])
def test_numeric_validation_and_aliases_are_clean_for_all_targets(tmp_path, emit, strict, capsys):
    source = '''from spice.numbers import c_float as Single
def add(value: int64) -> int64:
    return value + 1
native: int64 = add(9223372036854775807)
floating: Single = Single(1.5)
'''
    path = tmp_path / "main.spc"
    path.write_text(source, encoding="utf-8")
    workspace = SpiceWorkspace()
    workspace.configure(workspace_folders=[tmp_path], emit=emit, strict_types=strict)
    analysis = workspace.analyze(path, source)
    assert analysis.errors == []
    assert analysis.file.native_types["int64"][2] == (64, True)
    assert analysis.file.native_types["Single"][2] == (32, None)
    assert analysis.file.ast.python_source == source
    assert list(tmp_path.iterdir()) == [path]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("emit", ["py", "pyx", "exe"])
def test_native_errors_are_reported_with_static_diagnostics_off(open_document, emit):
    server.workspace.configure(emit=emit, strict_types=False)
    document = open_document("def f(box):\n    box.value: int64 = 1\n")
    assert any(item.source == "spice-native" and "Only a class can declare" in item.message for item in document.diagnostics)
    assert not any(item.source == "spice-internal" for item in document.diagnostics)


def test_completions_use_the_full_registry_and_python_grammar(open_document):
    document = open_document("value: int64 = 0\n")
    result = server.completions(CompletionParams(text_document=TextDocumentIdentifier(uri=document.uri),
                                               position=Position(line=1, character=0)))
    labels = {item.label for item in result.items}
    assert {name for name in REGISTRY if not name.startswith("_")} <= labels
    assert not any(label.startswith("_spice") for label in labels)
    assert set(keyword.kwlist + keyword.softkwlist) <= labels
    assert {"int", "float", "complex", "bool"} <= labels
    item = next(item for item in result.items if item.label == "int64")
    assert "wraps" in item.documentation.value
    snippet = next(item for item in result.items if item.label == "native function")
    assert snippet.insert_text_format.value == 2


def test_hover_distinguishes_python_and_native_representations(open_document):
    document = open_document("huge: int = 1\nsmall: int64 = 1\nvalue: float32 = 1\n")
    assert "arbitrary-precision" in hover(document, "int").contents.value
    assert "-9223372036854775808" in hover(document, "int64").contents.value
    assert "wraps" in hover(document, "int64").contents.value
    assert "32-bit floating" in hover(document, "float32").contents.value


def test_imported_and_qualified_numeric_aliases_have_hover(open_document):
    document = open_document("from spice.numbers import Int64 as Wide\nimport spice.numbers as numbers\nvalue: Wide = 1\nother: numbers.Float32 = 2\n")
    assert "spice.numbers.Int64" in hover(document, "Wide", 1).contents.value
    assert "32-bit floating" in hover(document, "Float32").contents.value
    assert "spice.numbers.Int64" in hover(document, "Int64").contents.value


@pytest.mark.parametrize("source,needle,occurrence", [
    ("int64 = str\nvalue: int64 = 'hello'\n", "int64", 1),
    ("def echo(int64):\n    return int64\n", "int64", 1),
    ("from spice.numbers import Int64 as Wide\ndef echo(Wide):\n    return Wide\n", "Wide", 2),
    ("import spice.numbers as numbers\ndef echo(numbers):\n    return numbers.Float32\n", "Float32", 0),
])
def test_user_bindings_override_intrinsic_hover(open_document, source, needle, occurrence):
    document = open_document(source)
    result = hover(document, needle, occurrence)
    assert result is None or "Runtime reference:" not in result.contents.value


def test_local_shadowing_does_not_suggest_a_native_type(open_document):
    document = open_document("def echo(int64):\n    return int64\n")
    result = server.get_implicit_completions(document, Position(line=1, character=8))
    assert "int64" not in {item.label for item in result}


def test_a_document_that_does_not_parse_offers_no_internal_names(open_document):
    document = open_document("class {\n")
    labels = {item.label for item in server.get_implicit_completions(document, Position(line=0, character=0))}
    assert document.spice_file is None and "int64" in labels
    assert not any(label.startswith("_spice") for label in labels)


@pytest.mark.parametrize("number, shown", [
    ("2.50e1", "25"), ("1e10", "10,000,000,000"), ("1e9999999", "1e+9999999"), ("1e-9999999", "1e-9999999"),
])
def test_scientific_notation_is_written_out_unless_it_is_too_long(open_document, number, shown):
    assert hover(open_document(f"value = {number}\n"), number).contents.value.endswith(f"`{shown}`")


def test_paths_with_special_characters_survive_a_uri(tmp_path):
    path = tmp_path / "a #1 ü" / "main.spc"
    assert uri_to_path(path_to_uri(path)) == path.resolve()


def test_dynamic_runtime_exports_are_visible_without_importing_user_code(open_document):
    document = open_document("from spice.numbers import Int8\n")
    exported = dict(server.get_module_exports("spice.numbers", document.uri))
    assert set(EXPORTS["spice.numbers"]) <= set(exported)
    assert {"Int8", "UInt64", "Float32", "Complex128", "c_longdouble", "int64"} <= set(exported)


def test_future_implicit_features_do_not_need_editor_name_lists(open_document, monkeypatch):
    monkeypatch.setitem(REGISTRY, "fixture_symbol", ("math", "tau", None))
    document = open_document("value = fixture_symbol\n")
    items = server.get_implicit_completions(document, Position(line=1, character=0))
    assert "fixture_symbol" in {item.label for item in items}
    assert "math.tau" in hover(document, "fixture_symbol").contents.value


def test_read_only_log_directory_does_not_prevent_startup():
    script = """import logging
def blocked(*args, **kwargs):
    raise PermissionError('read-only home')
logging.FileHandler = blocked
import spice_lsp.server
print('started')
"""
    result = subprocess.run([sys.executable, "-c", script], env=os.environ.copy(), capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "started\n"
