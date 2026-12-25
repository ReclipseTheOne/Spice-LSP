"""Exercise the same stdio initialization and numeric requests as the editor"""
import json
import os
import subprocess
import sys
from importlib.metadata import version


def test_stdio_native_target_initialization_keeps_typing_optional(tmp_path):
    source = "def echo(value):\n    return value\n\nnumber: int64 = 1\n"
    path = tmp_path / "main.spc"
    path.write_text(source, encoding="utf-8")
    messages = [
        {"id": 1, "method": "initialize", "params": {
            "processId": None, "rootUri": tmp_path.as_uri(), "capabilities": {},
            "workspaceFolders": [{"uri": tmp_path.as_uri(), "name": "fixture"}],
            "initializationOptions": {"emit": "exe", "strictTypes": False},
        }},
        {"method": "initialized", "params": {}},
        {"method": "textDocument/didOpen", "params": {"textDocument": {
            "uri": path.as_uri(), "languageId": "spice", "version": 1, "text": source,
        }}},
        {"id": 2, "method": "textDocument/completion", "params": {
            "textDocument": {"uri": path.as_uri()}, "position": {"line": 4, "character": 0},
        }},
        {"id": 3, "method": "textDocument/hover", "params": {
            "textDocument": {"uri": path.as_uri()}, "position": {"line": 3, "character": 10},
        }},
        {"id": 4, "method": "shutdown", "params": None},
        {"method": "exit", "params": None},
    ]
    framed = bytearray()
    for message in messages:
        body = json.dumps(dict(jsonrpc="2.0", **message)).encode("utf-8")
        framed.extend(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    result = subprocess.run([sys.executable, "-m", "spice_lsp.server"], input=bytes(framed),
                            env=os.environ.copy(), capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr.decode("utf-8")
    responses = []
    remaining = result.stdout
    while remaining:
        header, remaining = remaining.split(b"\r\n\r\n", 1)
        assert header.startswith(b"Content-Length:"), header
        length = int(header.split(b"\r\n")[0].split(b":", 1)[1])
        responses.append(json.loads(remaining[:length]))
        remaining = remaining[length:]
    replies = {message["id"]: message for message in responses if "id" in message}
    assert all("error" not in message for message in replies.values()), replies
    assert replies[1]["result"]["serverInfo"]["version"] == version("spice-lsp")
    labels = {item["label"] for item in replies[2]["result"]["items"]}
    assert {"int64", "float32", "complex128", "c_double"} <= labels
    assert "wraps" in replies[3]["result"]["contents"]["value"]
    diagnostics = [message["params"]["diagnostics"] for message in responses
                   if message.get("method") == "textDocument/publishDiagnostics"]
    assert diagnostics and all(not items for items in diagnostics)
    assert list(tmp_path.iterdir()) == [path]
