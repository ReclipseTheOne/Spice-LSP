"""The projects the editor has files open in. Modules are found and checked by the compiler itself, so both agree"""

from __future__ import annotations

import ast
import logging
import re
import symtable
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import unquote, urlparse

try:
    from spice.compilation import BuildFlags, SpiceProject
except ImportError as error:  # pragma: no cover - depends on what is installed
    # The editor starts the server in the background, where nobody sees a bare ImportError
    raise ImportError(
        "This version of spice-lsp needs a newer spice-lang than the one "
        "installed (it requires spice.compilation.SpiceProject). "
        "Upgrade with: pip install -U spice-lang"
    ) from error

from spice.compilation.checks import (
    FinalChecker,
    GenericBoundChecker,
    InterfaceChecker,
    MethodOverloadResolver,
    SymbolTableBuilder,
    TypeChecker,
)
from spice.compilation.fixed_width import _bindings, prepare
from spice.compilation.implicit_imports import REGISTRY, discover, uses_implicit
from spice.compilation.pipeline import SpicePipeline
from spice.compilation.spicefile import SpiceFile
from spice.errors import CheckError, SpiceError
from spice.parser.ast_nodes import ClassDeclaration, FunctionDeclaration
from spice.printils import set_log_mode
from spice.transformer import Transformer

logger = logging.getLogger(__name__)

# The compiler logs to stdout, which is what the server talks to the editor through. One stray line
# there and the editor drops the connection
set_log_mode("none")

# What marks the top of a project, which is where module names start from
ROOT_MARKERS = ("build.spice.py", "pyproject.toml", "setup.py", ".git", "__main__.spc")


def uri_to_path(uri: str) -> Optional[Path]:
    """The path of a `file://` URI, or None for any other"""
    if not uri.startswith("file://"):
        return None
    path = unquote(urlparse(uri).path)
    # On Windows it is /C:/x here
    return Path(path[1:] if sys.platform == "win32" and path.startswith("/") else path)


def path_to_uri(path: Path) -> str:
    return Path(path).resolve().as_uri()


def _scopes(table: symtable.SymbolTable) -> Iterator[symtable.SymbolTable]:
    """A symbol table and all that are inside it, inner ones last"""
    yield table
    for child in table.get_children():
        yield from _scopes(child)


@dataclass
class Analysis:
    """What checking a document found"""

    file: SpiceFile
    # Each with the name of the check that found it, which the editor shows next to it
    errors: list[tuple[str, Any]] = field(default_factory=list)
    warnings: list[tuple[str, Any]] = field(default_factory=list)


class SpiceWorkspace:
    """Every project with an open file.

    Reading all that a file imports is too much to do on each keystroke, so projects are kept until any
    file is saved or changes on disk
    """

    def __init__(self) -> None:
        self._projects: dict[Path, SpiceProject] = {}   # by root
        self._roots: dict[Path, Path] = {}              # by file
        self.workspace_folders: list[Path] = []
        self.extra_paths: list[Path] = []
        self.strict_types = False
        self.emit = "py"

    def configure(self, workspace_folders: Optional[list[Path]] = None, extra_paths: Optional[list[Path]] = None,
                  strict_types: Optional[bool] = None, emit: Optional[str] = None) -> None:
        """Change what is given and keep the rest"""
        if workspace_folders is not None:
            self.workspace_folders = [Path(folder) for folder in workspace_folders]
        if extra_paths is not None:
            self.extra_paths = [Path(path) for path in extra_paths]
        if strict_types is not None:
            self.strict_types = strict_types
        if emit is not None:
            if emit not in ("py", "pyx", "exe"):
                raise ValueError(f"Unknown Spice output target: {emit}")
            self.emit = emit
        self.invalidate()

    # Projects #

    def root_for(self, path: Path) -> Path:
        """The directory that the module names in `path` start from"""
        path = Path(path).resolve()
        if path not in self._roots:
            self._roots[path] = self._detect_root(path)
        return self._roots[path]

    def _detect_root(self, path: Path) -> Path:
        # ^ What the user opened, and the innermost if there are several
        folders = [folder.resolve() for folder in self.workspace_folders]
        around = [folder for folder in folders if path.is_relative_to(folder)]
        if around:
            return max(around, key=lambda folder: len(folder.parts))

        # ^ The nearest directory that looks like the top of a project
        for folder in path.parents:
            if any((folder / marker).exists() for marker in ROOT_MARKERS):
                return folder
        return path.parent

    def flags_for(self, path: Path) -> BuildFlags:
        return BuildFlags(source=Path(path), output=None, emit=self.emit,
                          strict_types=self.strict_types, log_mode="none")

    def project_for(self, path: Path) -> SpiceProject:
        """The project that `path` is in"""
        root = self.root_for(path)
        if root not in self._projects:
            project = SpiceProject(root, self.flags_for(path))
            for extra in self.extra_paths:
                project.add_lookup_path(extra)
            self._projects[root] = project
        return self._projects[root]

    def invalidate(self) -> None:
        """Forget all projects, as any file can depend on the one that changed"""
        self._projects.clear()
        self._roots.clear()

    # Checking #

    def analyze(self, path: Path, source: str) -> Analysis:
        """Check a document as it is in the editor, which can be newer than the file"""
        path = Path(path).resolve()
        project, flags = self.project_for(path), self.flags_for(path)
        file = project.module_for(path)
        file.reload(source)
        project.entry = file
        SpicePipeline.tokenize(file, flags)

        result = Analysis(file)
        try:
            SpicePipeline.resolve_imports(file, project, flags)
        except Exception as error:
            # Often a module that isn't written yet, so the rest still gets checked
            result.errors.append(("spice-import", error))

        self._read_imports(file, project, flags)
        self._check(result)
        if self.emit != "py" and not result.errors:
            self._check_lowering(result)
        return result

    def analyze_unsaved(self, source: str) -> Analysis:
        """Check a document that isn't a file yet, and so has nowhere to import from"""
        file = SpiceFile.empty(source)
        SpicePipeline.tokenize(file, self.flags_for(file.path))
        result = Analysis(file)
        self._check(result)
        return result

    def _read_imports(self, file: SpiceFile, project: SpiceProject, flags: BuildFlags) -> None:
        """Build the symbol table of all modules that `file` needs, so its checks know their names"""
        seen, waiting, modules = {file.path.resolve()}, list(file.spc_imports), []
        while waiting:
            module = waiting.pop()
            if module.path.resolve() in seen:
                continue
            seen.add(module.path.resolve())
            try:
                if not module.tokens:
                    SpicePipeline.tokenize(module, flags)
                    SpicePipeline.resolve_imports(module, project, flags)
            except Exception as error:
                # This shows when that file is open. Here some names just stay unknown
                logger.debug(f"Skipping unreadable dependency {module.path}: {error}")
                continue
            modules.append(module)
            waiting.extend(module.spc_imports)

        # Only now, as a module's structs can hold those of the modules it imports
        for module in modules:
            try:
                module.structs()
                if module.symbol_table is None:
                    self._note_native_types(module)
                    SymbolTableBuilder().check(module)
            except Exception as error:
                logger.debug(f"Skipping broken dependency {module.path}: {error}")

    def _check(self, result: Analysis) -> None:
        """Run the checks of a build. Annotations stay out, as they move code away from where the author wrote it"""
        file = result.file
        try:
            self._note_native_types(file)
        except (SyntaxError, ValueError) as error:
            result.errors.append(("spice-native", error if getattr(error, "lineno", None) else self._placed(file, str(error))))
        SymbolTableBuilder().check(file)

        # ^ Python syntax, which only strict typing has anything to say about
        if hasattr(file.ast, "python_ast"):
            if self.strict_types:
                from spice.parser.python_frontend import strict_errors
                result.errors += [("spice-type", error) for error in strict_errors(file.ast)]
            return

        # ^ Spice syntax
        checks = [
            ("spice-overload", MethodOverloadResolver()),
            ("spice-interface", InterfaceChecker()),
            ("spice-generic", GenericBoundChecker()),
            ("spice-final", FinalChecker()),
        ]
        if self.strict_types:
            checks.insert(1, ("spice-type", TypeChecker(require_annotations=True)))
        for name, check in checks:
            try:
                if not check.check(file):
                    result.errors += [(name, error) for error in check.errors]
            except Exception as error:
                logger.exception(f"{name} failed on {file.path}: {error}")
        result.warnings += [("spice", warning) for warning in file.warnings]

    def _check_lowering(self, result: Analysis) -> None:
        """Report what was meant to be C and stays Python, as a build does"""
        file = result.file
        transformer = Transformer(emit=self.emit)
        transformer.files = file.struct_files()
        try:
            transformer.transform(file.ast)
        except Exception as error:
            logger.exception(f"Lowering failed on {file.path}: {error}")
            return
        for message in transformer.fallbacks:
            try:
                file.fall_back(message)
            except SpiceError:
                # The file says that this is an error
                found = result.errors
            else:
                found = result.warnings
            found.append(("spice-native", self._placed(file, message)))

    @staticmethod
    def _placed(file: SpiceFile, message: str) -> Any:
        """`message` at the first thing it names that this file declares"""
        # shortcut: the compiler finds these in generated code and gives no line, so a wrong field
        # shows at its struct. Drop this once `prepare` reports source lines
        named = re.findall(r"'(\w+)'", message)
        for node in file.walk():
            if isinstance(node, (ClassDeclaration, FunctionDeclaration)) and node.name in named:
                return CheckError(message, node.line, node.column)
        return message

    @staticmethod
    def _note_native_types(file: SpiceFile) -> None:
        """Set which names in `file` are C numbers, and raise if it uses one in a wrong way"""
        file.native_types = {}
        if not hasattr(file.ast, "python_source") and not uses_implicit(file.ast) and not file.struct_files():
            return
        source = Transformer.as_python(file.ast)
        file.native_types = _bindings(ast.parse(source, filename=str(file.path)), discover(source))
        prepare(source, "py", str(file.path), files=file.struct_files())

    # What a name means #

    # `file` is None in these when the document doesn't parse

    @staticmethod
    def own_names(file: Optional[SpiceFile], line: int, character: int) -> tuple[set, set]:
        """The names that `file` gives a meaning of its own: at its top, and in the function or class at the cursor"""
        if file is None:
            return set(), set()
        source = getattr(file.ast, "python_source", None)
        if source is None:
            # shortcut: what is local to a function counts only in Python syntax. Spice syntax would need scopes with positions
            return set(SpiceWorkspace._symbols_from_table(file.symbol_table)), set()

        table = symtable.symtable(source, str(file.path), "exec")
        top = {symbol.get_name() for symbol in table.get_symbols()
               if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()}

        # symtable says what names a scope has but not where it ends, and the AST the other way round. A
        # name and a line are what they have in common
        scopes = {(scope.get_name(), scope.get_lineno()): scope for scope in _scopes(table)}
        cursor = (line + 1, character)
        local, around = set(), []
        for node in ast.walk(file.ast.python_ast):
            if isinstance(node, ast.arg):
                if node.lineno == line + 1 and node.col_offset <= character < node.col_offset + len(node.arg):
                    local.add(node.arg)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                body = node.body[0] if isinstance(node.body, list) else node.body
                scope = scopes.get((getattr(node, "name", "lambda"), node.lineno))
                if scope and (body.lineno, body.col_offset) <= cursor <= (node.end_lineno, node.end_col_offset):
                    around.append((node.lineno, node.col_offset, scope))
        if around:
            # The one that starts last is the innermost
            scope = max(around, key=lambda item: item[:2])[2]
            local.update(symbol.get_name() for symbol in scope.get_symbols()
                         if symbol.is_local() or symbol.is_free() or symbol.is_nonlocal())
        return top, local

    def implicit_symbols(self, file: Optional[SpiceFile], line: int, character: int) -> dict:
        """The names at the cursor that need no import, and those of imported number types, with their registry records"""
        top, local = self.own_names(file, line, character)
        found = {name: record for name, record in REGISTRY.items() if name not in top and name not in local}
        found.update({name: record for name, record in getattr(file, "native_types", {}).items()
                      if name.split(".")[0] not in local})
        # Without what the compiler imports for itself
        return {name: record for name, record in found.items() if not name.startswith("_spice")}

    def declaration_of(self, file: Optional[SpiceFile], name: str) -> Optional[tuple[SpiceFile, str, Any]]:
        """The module that declares `name` for `file`, with what it is and its symbol"""
        project = getattr(file, "project", None)
        return None if project is None else project.find_declaration(file, name)

    def visible_symbols(self, file: Optional[SpiceFile]) -> dict[str, tuple[str, Any]]:
        """What `file` and its imports declare: what each name is, and its symbol"""
        if file is None:
            return {}
        levels = [[file]] if file.project is None else file.project.import_levels(file)
        found = {}
        # Farthest first, so a nearer declaration replaces it
        for module in [module for level in reversed(levels) for module in level]:
            found.update(self._symbols_from_table(module.symbol_table))
        return found

    @staticmethod
    def _symbols_from_table(table: Any) -> dict[str, tuple[str, Any]]:
        if table is None:
            return {}
        top = table.scopes["global"]
        return {
            **{name: ("interface", symbol) for name, symbol in table.interfaces.items()},
            **{name: ("class", symbol) for name, symbol in table.classes.items()},
            **{name: ("function", overloads[0]) for name, overloads in top.functions.items()},
            **{name: ("variable", symbol) for name, symbol in top.variables.items()},
        }
