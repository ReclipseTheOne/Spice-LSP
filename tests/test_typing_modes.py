"""The editor uses the same typing policy and block syntax as compilation"""

import pytest

from spice_lsp.workspace import SpiceWorkspace


@pytest.mark.parametrize("emit, strict, expected", [
    ("py", False, False), ("py", True, True),
    ("pyx", False, False), ("exe", False, False),
    ("pyx", True, True), ("exe", True, True),
])
def test_typing_policy(tmp_path, emit, strict, expected):
    source = 'def greet(name):\n    return name\nvalue = greet("Spice")\n'
    path = tmp_path / "main.spc"
    path.write_text(source, encoding="utf-8")
    workspace = SpiceWorkspace()
    workspace.configure(workspace_folders=[tmp_path], emit=emit, strict_types=strict)
    analysis = workspace.analyze(path, source)
    typing_errors = [error for label, error in analysis.errors if label == "spice-type"]
    assert bool(typing_errors) is expected
    if expected:
        assert any("Parameter 'name'" in str(error) for error in typing_errors)
    assert not path.with_suffix(".py").exists()
    assert not path.with_suffix(".pyx").exists()


def test_typed_indented_method_is_visible(tmp_path):
    source = 'class Greeter:\n    def greet(self, name: str) -> str:\n        return name\n'
    path = tmp_path / "main.spc"
    path.write_text(source, encoding="utf-8")
    workspace = SpiceWorkspace()
    workspace.configure(workspace_folders=[tmp_path], strict_types=True)
    analysis = workspace.analyze(path, source)
    assert analysis.errors == []
    assert "Greeter" in workspace.visible_symbols(analysis.file)
    declaration = workspace.declaration_of(analysis.file, "greet")
    assert declaration is not None
    assert declaration[2].node.line == 2


def test_full_python_grammar_has_no_legacy_checker_errors(tmp_path):
    source = '''async def run(value):
    match value:
        case [first, *rest]:
            return [item async for item in first if item]
    return lambda x, /, *, default=None: x or default
def replaced():
    return 1
def replaced():
    return 2
'''
    path = tmp_path / "modern.spc"
    path.write_text(source, encoding="utf-8")
    workspace = SpiceWorkspace()
    workspace.configure(workspace_folders=[tmp_path])
    analysis = workspace.analyze(path, source)
    assert analysis.errors == []
    assert "run" in workspace.visible_symbols(analysis.file)
    assert not path.with_suffix(".py").exists()
