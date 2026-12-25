"""Structs, across modules too, and what a compiled target keeps in Python"""

import pytest
from lsprotocol.types import DocumentSymbolParams, Position, TextDocumentIdentifier

from spice_lsp import server
from spice_lsp.workspace import path_to_uri

SHAPES = """struct Vec {
    x: float64;
    y: float64 = 0;

    def __add__(other: Vec) -> Vec { return Vec(self.x + other.x, self.y + other.y); }
}
"""


@pytest.fixture
def open_document(tmp_path):
    def create(source, emit="py", **modules):
        for name, text in {**modules, "main": source}.items():
            (tmp_path / f"{name}.spc").write_text(text, encoding="utf-8")
        server.invalidate_caches()
        server.workspace.configure(workspace_folders=[tmp_path], extra_paths=[], strict_types=False, emit=emit)
        uri = path_to_uri(tmp_path / "main.spc")
        server.documents[uri] = server.SpiceDocument(uri, source)
        return server.documents[uri]
    yield create
    server.documents.clear()
    server.invalidate_caches()
    server.workspace.configure(emit="py")


def found(document):
    return [(item.severity.name, item.range.start.line + 1, item.message) for item in document.diagnostics]


def test_a_struct_shows_its_fields_and_not_its_generated_constructor(open_document):
    document = open_document(SHAPES)
    assert found(document) == []
    outline = server.document_symbols(DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=document.uri)))
    assert outline[0].kind.name == "Struct"
    assert [child.name for child in outline[0].children] == ["__add__", "x", "y"]
    items = {item.label: item for item in server.get_symbol_completions(document)}
    assert items["Vec"].kind.name == "Struct"
    assert items["Vec"].detail == "struct Vec { x: float64; y: float64; }"
    offered = {item.label for item in server.get_implicit_completions(document, Position(line=0, character=0))}
    assert "array" in offered and not any(name.startswith("_spice") for name in offered)


@pytest.mark.parametrize("source", [
    "from middle import Body;\nstruct Pair { first: Body; }\np = Pair(Body(Vec(1)));\np.first.at.x += 1;\n",
    "from middle import Body, Vec\nb = Body(Vec(1))\nb.at.x += 1\n",
])
def test_imported_structs_are_structs(open_document, source):
    middle = "from shapes import Vec;\nstruct Body { at: Vec; }\n"
    assert found(open_document(source, middle=middle, shapes=SHAPES)) == []
    wrong = open_document(source + "v: Body = Body(Vec(1))\nv.nope = 1\n", middle=middle, shapes=SHAPES)
    assert [item[2] for item in found(wrong)] == ["Struct 'Body' has no field 'nope'"]


def test_errors_show_at_the_declaration_they_name(open_document):
    (_, line, message), = found(open_document("x = 1;\n\nstruct S { a: str; }\n"))
    assert line == 3 and "can't hold 'str'" in message


@pytest.mark.parametrize("emit, strict, severity", [
    ("py", "", None), ("pyx", "", "Warning"), ("exe", "", "Warning"),
    ("py", "# spice - strict c: on\n", None), ("exe", "# spice - strict c: on\n", "Error"),
])
def test_what_stays_in_python_shows_like_in_a_build(open_document, emit, strict, severity):
    document = open_document(strict + "def f(n: int64) {\n    yield n;\n}\n", emit)
    if severity is None:
        assert found(document) == []
    else:
        (shown, line, message), = found(document)
        assert (shown, line) == (severity, 2 if strict else 1)
        assert message.startswith("'f' keeps its C numbers in Python")


def test_snippets_compile(tmp_path):
    import re
    for item in server.get_keyword_completions().items:
        if item.kind.name != "Snippet":
            continue
        source = re.sub(r"\$\d", "int64", re.sub(r"\$\{\d+:([^{}]*)\}", r"\1", item.insert_text))
        (tmp_path / "main.spc").write_text(source, encoding="utf-8")
        assert server.SpiceDocument(path_to_uri(tmp_path / "main.spc"), source).diagnostics == [], item.label
