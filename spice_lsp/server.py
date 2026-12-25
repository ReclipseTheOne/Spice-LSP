"""The Spice language server: what an editor asks about a .spc file, answered with the compiler's help"""

import ast
import keyword as python_keyword
import logging
import re
import sys
import tokenize
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from lsprotocol.types import (
    CompletionItem,
    CompletionItemKind,
    CompletionList,
    CompletionParams,
    DefinitionParams,
    Diagnostic,
    DiagnosticSeverity,
    DidChangeTextDocumentParams,
    DidChangeWatchedFilesParams,
    DidCloseTextDocumentParams,
    DidOpenTextDocumentParams,
    DidSaveTextDocumentParams,
    DocumentSymbol,
    DocumentSymbolParams,
    Hover,
    HoverParams,
    InitializeParams,
    InsertTextFormat,
    Location,
    MarkupContent,
    MarkupKind,
    Position,
    PublishDiagnosticsParams,
    Range,
    SymbolKind,
    TextDocumentSyncKind,
)
from pygls.lsp.server import LanguageServer

import spice.annotations.builtins  # noqa: F401 - registers them
from spice.annotations import all_processors
from spice.compilation.implicit_imports import EXPORTS, REGISTRY
from spice.compilation.spicefile import SpiceFile
from spice.errors import SpiceError
from spice.parser import Parser
from spice.parser.ast_nodes import (
    ClassDeclaration,
    DataClassDeclaration,
    EnumDeclaration,
    FunctionDeclaration,
    InterfaceDeclaration,
)

from spice_lsp import __version__
from spice_lsp.workspace import SpiceWorkspace, path_to_uri, uri_to_path

# The editor may not show what a server prints, so a file gets it too
LOG_FILE = Path.home() / ".spice-lsp.log"
log_handlers = [logging.StreamHandler(sys.stderr)]
try:
    log_handlers.append(logging.FileHandler(LOG_FILE, mode='w'))
except OSError:
    # A read-only home must not prevent the server from starting
    pass
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=log_handlers,
)
logger = logging.getLogger(__name__)

server = LanguageServer("spice-lsp", __version__, text_document_sync_kind=TextDocumentSyncKind.Full)
workspace = SpiceWorkspace()


# Positions #

# The editor counts lines from 0, and the compiler from 1. Both count columns from 0

def _span(line: int, start: int, end: int) -> Range:
    return Range(start=Position(line=line, character=start), end=Position(line=line, character=end))


def _node_range(node: Any, name: str) -> Range:
    """Where a declaration starts. The AST doesn't have where it ends, so this is as long as its name"""
    return _span(max(0, node.line - 1), node.column, node.column + len(name))


def _match_at(pattern: str, line: str, column: int) -> Optional[re.Match]:
    """What matches `pattern` at the cursor, which can also be right behind it"""
    return next((match for match in re.finditer(pattern, line) if match.start() <= column <= match.end()), None)


# Documents #

def _place(error: Any) -> tuple[str, int, int]:
    """The message, line and column of whatever a check reports, counted like the compiler does"""
    if isinstance(error, tuple):
        line, column, message, _ = error
        return message, line, column
    if isinstance(error, SyntaxError):
        return error.msg, error.lineno or 1, (error.offset or 1) - 1
    return str(error), getattr(error, "line", 1), getattr(error, "column", 0)


class SpiceDocument:
    """An open document and what is wrong with it"""

    def __init__(self, uri: str, source: str):
        self.uri = uri
        self.source = source
        self.diagnostics: list[Diagnostic] = []

        # None if it doesn't parse #
        self.spice_file: Optional[SpiceFile] = None
        self.ast = None

        self._check()

    def _check(self) -> None:
        path = uri_to_path(self.uri)
        try:
            analysis = workspace.analyze(path, self.source) if path else workspace.analyze_unsaved(self.source)
        except SpiceError as error:
            self._report("spice-parser", str(error), getattr(error, "line", 0), getattr(error, "column", 0))
        except SyntaxError as error:
            self._report("spice-syntax", str(error), error.lineno or 1, (error.offset or 1) - 1, length=1)
        except Exception as error:
            logger.exception(f"Unexpected error in {self.uri}")
            self._report("spice-internal", f"Internal error: {error}")
        else:
            self.spice_file = analysis.file
            self.ast = analysis.file.ast
            for source, error in analysis.errors:
                self._report(source, *_place(error))
            for source, warning in analysis.warnings:
                self._report(source, *_place(warning), severity=DiagnosticSeverity.Warning)

    def _report(self, source: str, message: str, line: int = 1, column: int = 0, length: int = 10,
                severity: DiagnosticSeverity = DiagnosticSeverity.Error) -> None:
        line, column = max(0, line - 1), max(0, column)
        self.diagnostics.append(Diagnostic(range=_span(line, column, column + length), message=message, severity=severity, source=source))


# The open documents by URI. What modules there are and what they export takes long to find, so it is
# kept until a file changes

documents: dict[str, SpiceDocument] = {}
_module_cache: dict[str, list[tuple[str, str]]] = {}
_export_cache: dict[tuple[str, str], list[tuple[str, CompletionItemKind]]] = {}


def invalidate_caches() -> None:
    """Forget everything that was read from disk"""
    workspace.invalidate()
    _module_cache.clear()
    _export_cache.clear()


# Modules #

def get_lookup_paths(document_uri: str) -> list[Path]:
    """Where a build looks for the modules that a document imports"""
    path = uri_to_path(document_uri)
    if path is None:
        return []
    project = workspace.project_for(path)
    file = project.modules.get(path.resolve())
    return list(project.lookup_paths_for(file)) if file else [path.parent, *project.base_lookup_paths]


def resolve_module_path(module_name: str, document_uri: str) -> Optional[Path]:
    """The file that a build reads for a module"""
    path = uri_to_path(document_uri)
    if path is None:
        return None
    project = workspace.project_for(path)
    return project.resolve_module(module_name, project.modules.get(path.resolve()))


def scan_for_modules(document_uri: str) -> list[tuple[str, str]]:
    """The modules that a document can import, each with what it is"""
    if document_uri in _module_cache:
        return _module_cache[document_uri]

    found = {(name, "Python builtin") for name in sys.builtin_module_names}
    for path in get_lookup_paths(document_uri):
        try:
            for item in path.iterdir():
                if item.suffix == ".spc":
                    found.add((item.stem, "Spice module"))
                elif item.suffix == ".py":
                    found.add((item.stem, "Python module"))
                elif (item / "__init__.py").exists():
                    found.add((item.name, "Python package"))
                elif (item / "__init__.spc").exists():
                    found.add((item.name, "Spice module"))
        except OSError as error:
            logger.debug(f"Can't list {path}: {error}")
    _module_cache[document_uri] = sorted(module for module in found if not module[0].startswith(("_", ".")))
    return _module_cache[document_uri]


def get_module_exports(module_name: str, document_uri: str) -> list[tuple[str, CompletionItemKind]]:
    """The names in a module and what they are, found without running it"""
    key = (document_uri, module_name)
    if key not in _export_cache:
        _export_cache[key] = _read_exports(module_name, document_uri)
    return _export_cache[key]


def _read_exports(module_name: str, document_uri: str) -> list[tuple[str, CompletionItemKind]]:
    # ^ Those that make their names while running, which the compiler has a list of
    if module_name in EXPORTS:
        return [(name, _implicit_kind(record)) for name, record in sorted(EXPORTS[module_name].items())]

    # ^ Those with a source
    source = resolve_module_path(module_name, document_uri)
    if source is not None:
        return _spice_exports(source) if source.suffix == ".spc" else _python_exports(source)

    # ^ Compiled ones
    # shortcut: only those that the server itself has loaded. The others need stubs to look into
    return [
        (name, CompletionItemKind.Class if isinstance(value, type)
            else CompletionItemKind.Function if callable(value) else CompletionItemKind.Variable)
        for name, value in vars(sys.modules.get(module_name, object)).items() if not name.startswith("_")
    ]


def _python_exports(path: Path) -> list[tuple[str, CompletionItemKind]]:
    try:
        with tokenize.open(path) as stream:
            tree = ast.parse(stream.read(), str(path))
    except (OSError, SyntaxError, UnicodeError) as error:
        logger.debug(f"Can't read {path}: {error}")
        return []

    found: dict[str, CompletionItemKind] = {}
    # In source order, and into blocks such as `if` and `try`, but not into functions and classes
    waiting = tree.body[::-1]
    while waiting:
        node = waiting.pop()
        if isinstance(node, ast.ClassDef):
            found[node.name] = CompletionItemKind.Class
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = CompletionItemKind.Function
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for name in [name for target in targets for name in ast.walk(target)]:
                if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store):
                    found[name.id] = CompletionItemKind.Variable
        elif isinstance(node, ast.Import):
            for alias in node.names:
                found[alias.asname or alias.name.split(".")[0]] = CompletionItemKind.Module
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                found[alias.asname or alias.name] = CompletionItemKind.Variable
        else:
            waiting += [*ast.iter_child_nodes(node)][::-1]
    return [(name, kind) for name, kind in found.items() if not name.startswith(("_", "*"))]


def _parse(path: Path) -> Any:
    with tokenize.open(path) as stream:
        return Parser().parse_source(stream.read(), str(path))


def _spice_exports(path: Path) -> list[tuple[str, CompletionItemKind]]:
    try:
        return [(node.name, _kinds(node)[1]) for node in _parse(path).body if _kinds(node)]
    except Exception as error:
        logger.debug(f"Can't read {path}: {error}")
        return []


def find_symbol_in_file(path: Path, name: str) -> Optional[tuple[int, int]]:
    """The line and column of a declaration, both from 0"""
    try:
        if path.suffix == ".spc":
            for node in _parse(path).body:
                if _kinds(node) and node.name == name:
                    return node.line - 1, node.column
        else:
            pattern = re.compile(rf"(?:class|def)\s+({re.escape(name)})\b|{re.escape(name)}\s*=")
            for index, line in enumerate(path.read_text(encoding="utf-8").split("\n")):
                match = pattern.match(line)
                if match:
                    return index, max(0, match.start(1))
    except Exception as error:
        logger.debug(f"Can't look for {name} in {path}: {error}")
    return None


# Import lines #

def _typed_import(typed: str) -> Optional[tuple[Optional[str], str]]:
    """What is being written on an import line: the module and the start of a name in it, or None and the start of a module"""
    match = re.match(r"from\s+([\w.]+)\s+import\s+(?:[\w\s,]+,\s*)?(\w*)$", typed)
    if match:
        return match[1], match[2]
    match = re.match(r"from\s+(\w*)$|import\s+(?:[\w.\s,]+,\s*)?([\w.]*)$", typed)
    return (None, match[1] or match[2] or "") if match else None


def _import_at(line: str, column: int) -> Optional[tuple[str, Optional[str]]]:
    """The module that the cursor is on in an import line, or the module and the name imported from it"""
    match = re.match(r"from\s+([\w.]+)\s+import\s+(.+)$", line) or re.match(r"import\s+([\w.]+)", line)
    if match is None:
        return None
    if match.start(1) <= column <= match.end(1):
        return match[1], None
    if match.re.groups == 2:
        # Those before an `as`, and not what comes after it
        for name in re.finditer(r"(?:^|,)\s*(\w+)", match[2]):
            if name.start(1) <= column - match.start(2) < name.end(1):
                return match[1], name[1]
    return None


# What things look like #

# In the outline, and in a list of completions
KINDS = {
    ClassDeclaration: (SymbolKind.Class, CompletionItemKind.Class),
    DataClassDeclaration: (SymbolKind.Struct, CompletionItemKind.Class),
    EnumDeclaration: (SymbolKind.Enum, CompletionItemKind.Enum),
    InterfaceDeclaration: (SymbolKind.Interface, CompletionItemKind.Interface),
    FunctionDeclaration: (SymbolKind.Function, CompletionItemKind.Function),
}
SYMBOL_KINDS = {
    "class": CompletionItemKind.Class,
    "interface": CompletionItemKind.Interface,
    "function": CompletionItemKind.Function,
    "variable": CompletionItemKind.Variable,
}


def _kinds(node: Any) -> Optional[tuple[SymbolKind, CompletionItemKind]]:
    """Both kinds of a declaration, or None for any other node"""
    if getattr(node, "is_struct", False):
        return SymbolKind.Struct, CompletionItemKind.Struct
    return KINDS.get(type(node))


def _implicit_kind(record: tuple) -> CompletionItemKind:
    return CompletionItemKind.Variable if record[2] is None else CompletionItemKind.Class


def _markdown(text: str) -> MarkupContent:
    return MarkupContent(kind=MarkupKind.Markdown, value=text)


def _struct_fields(node: ClassDeclaration) -> list:
    """A struct's fields. They are what its generated constructor, its last member, takes"""
    return node.body[-1].params


def _signature_of(kind: str, symbol: Any) -> str:
    """A declaration on one line"""
    name, node = symbol.name, symbol.node
    if kind == "interface":
        return f"interface {name} ({len(node.methods)} method{'s' if len(node.methods) != 1 else ''})"

    if kind == "class" and getattr(node, "is_struct", False):
        fields = "".join(f"{field.name}: {field.type_annotation}; " for field in _struct_fields(node))
        return f"struct {name} {{ {fields}}}"

    if kind == "class":
        # An enum has none of these
        parameters = [parameter.name for parameter in getattr(node, "type_parameters", [])]
        text = f"class {name}" + (f"<{', '.join(parameters)}>" if parameters else "")
        for word, types in (("extends", getattr(node, "bases", [])), ("implements", getattr(node, "interfaces", []))):
            text += f" {word} {', '.join(types)}" if types else ""
        return text

    if kind in ("function", "method"):
        parameters = [f"{parameter.name}: {parameter.type_annotation}" if parameter.type_annotation else parameter.name
                      for parameter in symbol.params if parameter.name != "self"]
        return f"def {name}({', '.join(parameters)})" + (f" -> {symbol.return_type}" if symbol.return_type else "")

    return f"{name}: {symbol.type_annotation}" if symbol.type_annotation else name


# Documentation #

KEYWORDS = {
    "interface": ("keyword", "Declares an interface (Protocol in Python) that defines method signatures"),
    "abstract": ("modifier", "Marks a class or method as abstract (must be overridden)"),
    "final": ("modifier", "Prevents a class from being inherited or a method from being overridden"),
    "static": ("modifier", "Declares a static method that belongs to the class rather than instances"),
    "extends": ("keyword", "Specifies class inheritance"),
    "implements": ("keyword", "Specifies that a class implements one or more interfaces"),
    "data": ("modifier", "Declares a data class (auto-generated `__init__`, equality, and repr from its fields)"),
    "enum": ("keyword", "Declares an enumeration of named members"),
    "struct": ("keyword", "Declares a small value of C numbers and other structs. Giving it to another variable copies it"),
    "switch": ("keyword", "Matches a value against `case` patterns, with an optional `default` branch"),
    "case": ("keyword", "A branch of a `switch` statement matched against a pattern"),
    "default": ("keyword", "The fallback branch of a `switch` statement"),
}

PYTHON_TYPES = {
    "int": "Python arbitrary-precision integer on every output target.",
    "float": "Python double-precision float semantics on every output target.",
    "bool": "Python boolean; static checking is optional on every target.",
    "complex": "Python complex value on every output target.",
    "str": "Python Unicode string.",
    "bytes": "Python immutable byte string.",
    "list": "Python dynamic list.",
    "dict": "Python dictionary.",
    "tuple": "Python immutable tuple.",
    "set": "Python set.",
    "object": "Python dynamic object.",
}


def _python_types(doc: SpiceDocument, position: Position) -> dict[str, str]:
    """PYTHON_TYPES without the names that mean something else at the cursor"""
    top, local = workspace.own_names(doc.spice_file, position.line, position.character)
    return {name: text for name, text in PYTHON_TYPES.items() if name not in top and name not in local}


def _implicit_documentation(name: str, record: tuple) -> str:
    """What to say about a name that needs no import. `record` is what the compiler's registry has for it"""
    module, symbol, native = record
    if module == "spice.arrays":
        return (f"**`{name}`**\n\nC numbers or structs side by side: `array[float64](1000)` or `array[int32]([1, 2, 3])`."
                " Checks its bounds and converts what is put into it.\n\n"
                f"Available without an import. Runtime reference: `{module}.{symbol}`.")
    description = _number_description(*native) if native else "Implicit language symbol."
    access = "Available without an import." if name in REGISTRY else "Explicitly imported numeric alias."
    return f"**`{name}`**\n\n{description}\n\n{access} Runtime reference: `{module}.{symbol}`; native emits preserve the same semantics."


def _number_description(bits: int, signed: Any) -> str:
    """`signed` is None for a float, and "complex" for a complex number"""
    if signed == "complex":
        return f"Complex numeric type with {bits // 2}-bit real/imaginary components."
    if signed is None:
        return f"{bits}-bit floating-point type with explicit precision."
    if bits == 1:
        return "Boolean conversion by truth value; one-byte native storage."
    low, high = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
    return f"{'Signed' if signed else 'Unsigned'} {bits}-bit integer. Range: `{low}` to `{high}`. Arithmetic wraps on overflow."


def _annotation_doc(name: str) -> str:
    processor = all_processors()[name]
    targets = ", ".join(target.__name__ for target in processor.targets) or "any declaration"
    parts = [f"**@!{name}** compile-time annotation", f"Applies to: {targets}", (type(processor).__doc__ or "").strip()]
    return "\n\n".join(part for part in parts if part)


# Completion #

SNIPPETS = [
    ("def function", "Dynamic Python function",
     "def ${1:name}(${2:args}) {\n\t${0:pass};\n}"),
    ("native function", "Explicit numeric types; no import required",
     "def ${1:name}(${2:value}: ${3:int64}) -> $3 {\n\treturn ${0:value};\n}"),
    ("interface", "Interface declaration",
     "interface ${1:Name} {\n\tdef ${2:method}(${3:params}) -> ${4:ReturnType};\n}"),
    ("abstract class", "Abstract class declaration",
     "abstract class ${1:Name} {\n\tabstract def ${2:method}() -> ${3:ReturnType};\n}"),
    ("enum", "Enum declaration",
     "enum ${1:Name} {\n\t${2:FIRST},\n\t${3:SECOND}\n}"),
    ("data class", "Data class declaration",
     "data class ${1:Name}(${2:field}: ${3:Type});"),
    ("struct", "Struct declaration",
     "struct ${1:Name} {\n\t${2:field}: ${3:float64};\n}"),
    ("switch", "Switch statement",
     "switch (${1:value}) {\n\tcase ${2:pattern}:\n\t\t${3:pass};\n\tdefault:\n\t\t${4:pass};\n}"),
]


@server.feature("textDocument/completion")
def completions(params: CompletionParams) -> Optional[CompletionList]:
    doc, line = _under_cursor(params)
    if doc is None:
        return None
    typed = (line or "")[:params.position.character]

    annotation = re.match(r"\s*(@!?)([\w.]*)$", typed)
    importing = _typed_import(typed)
    if annotation:
        # A runtime `@` is a Python decorator, and any function can be one
        items = get_annotation_completions(annotation[2]) if annotation[1] == "@!" else []
    elif importing:
        items = get_import_completions(doc.uri, *importing)
    else:
        items = [*get_keyword_completions().items, *get_symbol_completions(doc), *get_implicit_completions(doc, params.position)]
    return CompletionList(is_incomplete=False, items=items)


def _starting_with(typed: str, items: list[CompletionItem]) -> list[CompletionItem]:
    return [item for item in items if item.label.lower().startswith(typed.lower())]


def get_annotation_completions(typed: str) -> list[CompletionItem]:
    return _starting_with(typed, [CompletionItem(
        label=name, kind=CompletionItemKind.Function, detail="Compile-time annotation", documentation=_markdown(_annotation_doc(name)),
    ) for name in sorted(all_processors())])


def get_import_completions(uri: str, module: Optional[str], typed: str) -> list[CompletionItem]:
    """The names in a module, or all modules if there is none yet"""
    if module is not None:
        return _starting_with(typed, [CompletionItem(label=name, kind=kind, detail=f"from {module}", sort_text=name)
                                      for name, kind in get_module_exports(module, uri)])
    # Spice's come first, and those built into Python last
    order = {"Spice module": 0, "Python builtin": 2}
    return _starting_with(typed, [CompletionItem(label=name, kind=CompletionItemKind.Module, detail=what, sort_text=f"{order.get(what, 1)}{name}")
                                  for name, what in scan_for_modules(uri)])


def get_keyword_completions() -> CompletionList:
    """Keywords and snippets"""
    python = [word for word in python_keyword.kwlist + python_keyword.softkwlist if word not in KEYWORDS]
    items = [CompletionItem(label=word, kind=CompletionItemKind.Keyword, detail="Spice keyword") for word in [*KEYWORDS, *python]]
    items += [CompletionItem(label=label, kind=CompletionItemKind.Snippet, detail=detail,
                             insert_text=text, insert_text_format=InsertTextFormat.Snippet) for label, detail, text in SNIPPETS]
    return CompletionList(is_incomplete=False, items=items)


def get_symbol_completions(doc: SpiceDocument) -> list[CompletionItem]:
    """What the document and its imports declare"""
    items = []
    for name, (kind, symbol) in sorted(workspace.visible_symbols(doc.spice_file).items()):
        signature = _signature_of(kind, symbol)
        items.append(CompletionItem(
            label=name,
            kind=CompletionItemKind.Struct if getattr(symbol.node, "is_struct", False) else SYMBOL_KINDS[kind],
            detail=signature,
            documentation=_markdown(f"```spice\n{signature}\n```"),
            # After the keywords, which are what a few letters usually mean
            sort_text=f"zz{name}",
        ))
    return items


def get_implicit_completions(doc: SpiceDocument, position: Position) -> list[CompletionItem]:
    """The types that need no import, Spice's and Python's"""
    items = [CompletionItem(
        label=name, kind=_implicit_kind(record), detail=f"Implicit {record[0]}.{record[1]}",
        documentation=_markdown(_implicit_documentation(name, record)), sort_text=f"zy{name}",
    ) for name, record in sorted(workspace.implicit_symbols(doc.spice_file, position.line, position.character).items()) if "." not in name]
    return items + [CompletionItem(label=name, kind=CompletionItemKind.Class, detail=text)
                    for name, text in _python_types(doc, position).items()]


# Hover #

@server.feature("textDocument/hover")
def hover(params: HoverParams) -> Optional[Hover]:
    """Explain the number or name at the cursor. The first of these that knows it answers"""
    doc, line = _under_cursor(params)
    if line is None:
        return None
    row, column = params.position.line, params.position.character

    # ^ A number like 2.5e-3
    number = _match_at(r"\d+\.?\d*[eE][+-]?\d+", line, column)
    plain = number and _plain_number(number.group())
    if plain:
        return Hover(contents=_markdown(f"**Scientific Notation for:** `{plain}`"), range=_span(row, *number.span()))

    name = _match_at(r"\w+", line, column)
    if name is None:
        return None
    word, span = name.group(), _span(row, *name.span())

    # ^ A C number, by itself, as part of `module.name`, or where it is imported
    records = workspace.implicit_symbols(doc.spice_file, row, column)
    qualified = _match_at(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", line, column)
    record = records.get(qualified.group() if qualified else word)
    module, imported = _import_at(line, column) or (None, None)
    if imported:
        record = EXPORTS.get(module, {}).get(imported)
    if record:
        return Hover(contents=_markdown(_implicit_documentation(word, record)), range=span)

    # ^ Something that is part of a language
    text = _word_documentation(doc, params.position, line, word)
    if text:
        return Hover(contents=_markdown(text))

    # ^ A declaration
    found = workspace.declaration_of(doc.spice_file, word)
    if found is None:
        return None
    module, kind, symbol = found
    text = f"```spice\n{_signature_of(kind, symbol)}\n```"
    if module.path != doc.spice_file.path:
        text += f"\n\n*from `{module.path.name}`*"
    return Hover(contents=_markdown(text), range=span)


def _word_documentation(doc: SpiceDocument, position: Position, line: str, word: str) -> Optional[str]:
    # `struct` is a name anywhere else, like the module's
    if word in KEYWORDS and (word != "struct" or re.match(r"\s*struct\s+\w+\s*[{:]", line)):
        what, text = KEYWORDS[word]
        return f"**{word}** {what}\n\n{text}"
    if word in all_processors():
        return _annotation_doc(word)
    text = _python_types(doc, position).get(word)
    return f"**`{word}`**\n\n{text}" if text else None


def _plain_number(text: str) -> Optional[str]:
    """A number in scientific notation written out, unless that takes too many digits"""
    try:
        number = Decimal(text)
        if number and not Decimal("1e-30") <= number < Decimal("1e30"):
            return f"{number:.10g}"
        plain = f"{number:,f}"
        return plain.rstrip("0").rstrip(".") if "." in plain else plain
    except ArithmeticError:
        # An exponent too big for Decimal
        return None


# Go to definition #

@server.feature("textDocument/definition")
def definition(params: DefinitionParams) -> Optional[Location]:
    doc, line = _under_cursor(params)
    if line is None:
        return None

    imported = _import_at(line, params.position.character)
    if imported:
        return _import_location(doc.uri, *imported)

    name = _match_at(r"\w+", line, params.position.character)
    found = name and workspace.declaration_of(doc.spice_file, name.group())
    if not found:
        return None
    module, _, symbol = found
    return Location(uri=path_to_uri(module.path), range=_node_range(symbol.node, name.group()))


def _import_location(uri: str, module_name: str, name: Optional[str]) -> Optional[Location]:
    """Where a module declares a name, or its first line without one"""
    path = resolve_module_path(module_name, uri)
    if path is None:
        return None
    found = find_symbol_in_file(path, name) if name else None
    line, column = found or (0, 0)
    return Location(uri=path_to_uri(path), range=_span(line, column, column + len(name) if found else 0))


# Outline #

@server.feature("textDocument/documentSymbol")
def document_symbols(params: DocumentSymbolParams) -> Optional[list[DocumentSymbol]]:
    doc = documents.get(params.text_document.uri)
    if doc is None or doc.ast is None:
        return None
    return [_outline_symbol(node) for node in doc.ast.body if _kinds(node)] or None


def _outline_symbol(node: Any) -> DocumentSymbol:
    """A declaration with all that are inside it"""
    body, fields = getattr(node, "body", []), getattr(node, "fields", [])
    if getattr(node, "is_struct", False):
        body, fields = body[:-1], _struct_fields(node)
    children = [_outline_symbol(member) for member in body if _kinds(member)]
    children += [_outline_entry(method, method.name, SymbolKind.Method) for method in getattr(node, "methods", [])]
    # Fields don't know where they are, so they lead to what they belong to
    children += [_outline_entry(node, field.name, SymbolKind.Field, detail=field.type_annotation) for field in fields]
    return _outline_entry(node, node.name, _kinds(node)[0], children=children or None)


def _outline_entry(node: Any, name: str, kind: SymbolKind, **more: Any) -> DocumentSymbol:
    span = _node_range(node, name)
    return DocumentSymbol(name=name, kind=kind, range=span, selection_range=span, **more)


# The session #

@server.feature("initialize")
def initialize(ls: LanguageServer, params: InitializeParams) -> None:
    """Take the opened folders and the settings from the editor"""
    folders = [folder.uri for folder in params.workspace_folders or []] or [params.root_uri or ""]
    options = params.initialization_options
    workspace.configure(
        workspace_folders=[path for path in map(uri_to_path, folders) if path is not None],
        extra_paths=_configured_lookup_paths(_option(options, "lookupPaths", None)),
        strict_types=bool(_option(options, "strictTypes", False)),
        emit=_option(options, "emit", "py"),
    )
    logger.info(f"Folders: {workspace.workspace_folders}; extra lookup paths: {workspace.extra_paths}")


def _option(options: Any, name: str, default: Any) -> Any:
    """Editors send an object, which can arrive as a dict or as something with attributes"""
    return options.get(name, default) if isinstance(options, dict) else getattr(options, name, default)


def _configured_lookup_paths(entries: Any) -> list[Path]:
    """The directories in the `spice.lookupPaths` setting"""
    paths = []
    for entry in entries or []:
        try:
            path = Path(str(entry)).expanduser()
            if path.exists():
                paths.append(path)
            else:
                logger.warning(f"Configured lookup path does not exist: {path}")
        except (OSError, RuntimeError, ValueError) as error:
            logger.warning(f"Bad lookup path {entry!r}: {error}")
    return paths


def _under_cursor(params: Any) -> tuple[Optional[SpiceDocument], Optional[str]]:
    """The document that a request is about, and the line with the cursor. None if there is no such thing"""
    doc = documents.get(params.text_document.uri)
    lines = doc.source.split("\n") if doc else []
    return doc, lines[params.position.line] if params.position.line < len(lines) else None


def _publish(ls: LanguageServer, uri: str, source: str) -> None:
    """Check a document and tell the editor what is wrong with it"""
    documents[uri] = SpiceDocument(uri, source)
    ls.text_document_publish_diagnostics(PublishDiagnosticsParams(uri=uri, diagnostics=documents[uri].diagnostics))


def _republish_all(ls: LanguageServer) -> None:
    """Check all open documents again, as a change in one file can break another or fix it"""
    invalidate_caches()
    for uri, doc in list(documents.items()):
        _publish(ls, uri, doc.source)


@server.feature("textDocument/didOpen")
def did_open(ls: LanguageServer, params: DidOpenTextDocumentParams) -> None:
    _publish(ls, params.text_document.uri, params.text_document.text)


@server.feature("textDocument/didChange")
def did_change(ls: LanguageServer, params: DidChangeTextDocumentParams) -> None:
    if params.content_changes:
        _publish(ls, params.text_document.uri, params.content_changes[0].text)


@server.feature("textDocument/didSave")
def did_save(ls: LanguageServer, params: DidSaveTextDocumentParams) -> None:
    _republish_all(ls)


@server.feature("textDocument/didClose")
def did_close(ls: LanguageServer, params: DidCloseTextDocumentParams) -> None:
    uri = params.text_document.uri
    documents.pop(uri, None)
    ls.text_document_publish_diagnostics(PublishDiagnosticsParams(uri=uri, diagnostics=[]))
    # The others read the saved file from now on
    _republish_all(ls)


@server.feature("workspace/didChangeWatchedFiles")
def did_change_watched_files(ls: LanguageServer, params: DidChangeWatchedFilesParams) -> None:
    """A file changed outside the editor"""
    _republish_all(ls)


def start_server() -> None:
    logger.info(f"Starting the Spice language server {__version__}")
    server.start_io()


if __name__ == "__main__":
    start_server()
