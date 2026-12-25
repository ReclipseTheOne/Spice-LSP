# Spice Language Server

Language Server Protocol (LSP) implementation for the Spice programming language.

## Features

- Diagnostics from the compiler's own checks - types, interfaces, overloads,
  generic bounds and final reassignment - **resolved across module boundaries**
- Go to definition, including names that arrived on an import
- Completion for keywords, snippets, compile-time annotations, imports, and
  every symbol the file can actually name
- Hover for keywords, annotations, scientific-notation literals, and declared
  symbols (with the module they came from)
- Document symbols, for the outline and breadcrumbs
- Registry-driven completion, import exports, and hover for implicit numeric
  types: signed/unsigned integers, floats, complex types, and C ABI aliases
- Native declaration validation even when optional static diagnostics are off
- Structs in completion, hover, the outline and across modules, and typed arrays
- With `emit` set to `pyx` or `exe`, a warning for whatever stays in Python though it
  declares C types, or an error after `# spice - strict c: on`, as in a build
- Python grammar/keywords, optional braces, and user-defined name shadowing

## Installation

```bash
pip install -e .
```

## Usage

The LSP server is automatically started by the VSCode extension. To run it manually:

```bash
spice-lsp
```

## Architecture

The server does not resolve modules itself. It builds a `SpiceProject` - the
compiler's own model of a build - and asks it the same questions the compiler
asks:

- `spice_lsp.workspace.SpiceWorkspace` - one `SpiceProject` per root, cached
  between requests and dropped when a file is saved or changes on disk
- `spice.compilation.SpiceProject` - the module graph, lookup paths, and
  symbols visible from any given file
- `spice.compilation.checks` - the checks, run over the edited buffer once its
  imports have been parsed

That last part is the point. Running the checks against a single file made a
class implementing an interface declared in another module report as
implementing an unknown one, in code that compiles.

### Configuration

Sent by the client as `initializationOptions`:

| Option | Meaning |
| --- | --- |
| `lookupPaths` | Extra directories to resolve module names against, on top of the workspace folders and the interpreter's own paths. |
| `strictTypes` | Opt in to static type diagnostics for any output target (default `false`). |
| `emit` | Target: `py` (default), `pyx`, or `exe`. Independent of `strictTypes`. |

### Notes for anything embedding this

- The compiler's stage logging writes to **stdout**, which is the LSP's
  JSON-RPC channel. `spice_lsp.workspace` silences it on import; anything that
  drives the compiler alongside a stdio server has to do the same.
- Requires the matching current `spice-lang` compiler with `SpiceProject`, numeric
  lowering, and the implicit-import registry. Use the same Python environment for
  the compiler and LSP. The server uses pygls 2 and lsprotocol 2025.
- Editor analysis validates copies of native lowering input and preserves source
  positions; it never writes generated `.py`, `.pyx`, or executable output.
- Compiler logging is silenced on stdout. Server logs go to stderr (the VS Code
  output channel), with an additional home-directory log when writable.

## Tests

```bash
pytest tests/ -q
```
