"""``vapourlint lsp``: a language server over standard input and output.

It does four things, and never runs a script:

- publishes the static and catalog findings of ``check`` for each open document.
  Changes are gathered: a document is checked once the editor has been quiet for
  ``PAUSE`` seconds, or just before the next request is answered;
- ``textDocument/hover`` on a plugin call shows its signature;
- ``textDocument/documentSymbol`` lists the top-level steps (``name = call``);
- ``vapourlint/controls`` returns the controls listing (``vapourlint controls
  --json``) for one document, with positions as the editor counts them.

It is meant to run beside a Python language server, which does completion,
navigation and types.

Positions: VapourLint counts characters. LSP counts UTF-16 units unless the client
offers something else, so UTF-32 (one unit per character) is chosen when offered
and UTF-16 otherwise.

Limits, each stated in a constant below: the size of one message, the size of one
document, the number of open documents, and the number of messages waiting.
"""

from __future__ import annotations

import json
import queue
import threading
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__
from .catalog import Catalog, CatalogUnavailable, discover_data
from .checks import check
from .controls import MAX_SOURCE, CallEntry, Listing, Span, controls
from .diagnostics import Diagnostic
from .parsing import split_lines

PAUSE = 0.15  # seconds of quiet before changed documents are checked
MAX_MESSAGE = 16 * 1024 * 1024  # bytes in one message body
MAX_HEADER = 4096  # bytes before a header must have ended
MAX_DOCUMENTS = 256
MAX_WAITING = 256  # messages read and not yet handled; reading stops while it is full
CHUNK = 65536

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
NOT_INITIALIZED = -32002
ERROR, WARNING, INFO = 1, 2, 3  # both diagnostic severities and log message types
SEVERITY = {"error": ERROR, "warning": WARNING, "info": INFO}
VARIABLE = 13  # SymbolKind
ENCODINGS = ("utf-32", "utf-16")  # most wanted first


class Unframed(Exception):
    """The input is not a stream of LSP messages, and there is no way to find the next one."""


@dataclass(frozen=True)
class Refused:
    """A message that arrived and cannot be handled."""

    code: int
    reason: str


class Framer:
    """Bytes in, whole messages out, however the bytes are cut up on the way."""

    def __init__(self, max_message: int = MAX_MESSAGE) -> None:
        self.max_message = max_message
        self.buffer = bytearray()
        self.skip = 0  # bytes of an oversized body still to discard

    def feed(self, data: bytes) -> list[dict[str, Any] | Refused]:
        found: list[dict[str, Any] | Refused] = []
        self.buffer += data
        while True:
            if self.skip:
                dropped = min(self.skip, len(self.buffer))
                del self.buffer[:dropped]
                self.skip -= dropped
                if self.skip:
                    return found
            end = self.buffer.find(b"\r\n\r\n")
            if end < 0:
                if len(self.buffer) > MAX_HEADER:
                    raise Unframed(f"no header ended within {MAX_HEADER} bytes")
                return found
            length = _content_length(bytes(self.buffer[:end]))
            if length is None:
                raise Unframed("a header without a Content-Length")
            if length > self.max_message:
                del self.buffer[: end + 4]
                self.skip = length
                found.append(Refused(INVALID_REQUEST, f"a message of {length} bytes is over the limit of {self.max_message}"))
                continue
            if len(self.buffer) < end + 4 + length:
                return found
            body = bytes(self.buffer[end + 4 : end + 4 + length])
            del self.buffer[: end + 4 + length]
            try:
                message = json.loads(body)
            except ValueError as error:  # also covers bytes that are not UTF-8
                found.append(Refused(PARSE_ERROR, f"a message body is not JSON: {error}"))
                continue
            found.append(message if isinstance(message, dict) else Refused(INVALID_REQUEST, "a message is not a JSON object"))


def _content_length(header: bytes) -> int | None:
    for line in header.split(b"\r\n"):
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length" and value.strip().isdigit():
            return int(value)
    return None


def units(text: str, encoding: str) -> int:
    """How many code units ``text`` is in ``encoding``."""
    assert encoding in ENCODINGS, encoding
    return len(text) if encoding == "utf-32" else len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def characters(line: str, target: int, encoding: str) -> int:
    """How many characters of ``line`` fit in ``target`` code units. A position inside a character rounds down."""
    assert encoding in ENCODINGS, encoding
    if encoding == "utf-32":
        return max(0, min(target, len(line)))
    used = 0
    for index, ch in enumerate(line):
        used += 2 if ord(ch) > 0xFFFF else 1
        if used > target:
            return index
    return len(line)


class _Document:
    def __init__(self, uri: str, version: int | None, text: str) -> None:
        self.uri = uri
        self.version = version
        self.text = text
        self.lines = split_lines(text)
        self._listing: Listing | None | bool = False  # False: not asked for yet

    def listing(self, catalog: Catalog | None) -> Listing | None:
        """The controls listing, or None when the text cannot be parsed or is too large."""
        if self._listing is False:
            try:
                self._listing = controls(self.text, self.uri, catalog)
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                self._listing = None
        assert self._listing is not False
        return self._listing  # type: ignore[return-value]


class _Server:
    def __init__(self, writer: BinaryIO, python: str | None, catalog: str | None) -> None:
        self.writer = writer
        self.python = python
        self.catalog_path = catalog
        self.catalog: Catalog | None = None
        self.catalog_tried = False
        self.encoding = "utf-16"
        self.initialized = False
        self.shut_down = False
        self.status: int | None = None  # set when the session is over
        self.documents: dict[str, _Document] = {}
        self.changed: dict[str, None] = {}  # documents waiting to be checked, in the order they changed

    # messages out

    def send(self, message: dict[str, Any]) -> None:
        body = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False, separators=(",", ":")).encode()
        self.writer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        self.writer.flush()

    def log(self, kind: int, text: str) -> None:
        self.send({"method": "window/logMessage", "params": {"type": kind, "message": f"vapourlint: {text}"}})

    def fail(self, id: Any, code: int, text: str) -> None:
        self.send({"id": id, "error": {"code": code, "message": text}})

    # messages in

    def handle(self, message: dict[str, Any] | Refused) -> None:
        if isinstance(message, Refused):
            self.fail(None, message.code, message.reason)
            return
        method, id, params = message.get("method"), message.get("id"), message.get("params")
        if not isinstance(method, str):
            return  # a reply to something the server sent; it sends no requests
        params = params if isinstance(params, dict) else {}
        if "id" not in message:
            self.notified(method, params)
            return
        if self.shut_down:
            self.fail(id, INVALID_REQUEST, "the server has been shut down")
        elif method == "initialize":
            self.send({"id": id, "result": self.initialize(params)})
        elif not self.initialized:
            self.fail(id, NOT_INITIALIZED, "initialize comes first")
        elif method == "shutdown":
            self.check_changed()
            self.shut_down = True
            self.send({"id": id, "result": None})
        elif method in REQUESTS:
            self.check_changed()  # an answer is never about text the diagnostics on screen do not match
            document = self.documents.get(_uri(params) or "")
            if document is None:
                self.fail(id, INVALID_PARAMS, f"{method} needs an open document; got {_uri(params)!r}")
                return
            try:
                self.send({"id": id, "result": REQUESTS[method](self, document, params)})
            except Exception:  # a fault in VapourLint: say so, keep the session
                self.fail(id, INTERNAL_ERROR, traceback.format_exc(limit=4))
        else:
            self.fail(id, METHOD_NOT_FOUND, f"vapourlint does not answer {method}")

    def initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        capabilities = params.get("capabilities")
        general = capabilities.get("general") if isinstance(capabilities, dict) else None
        offered = general.get("positionEncodings") if isinstance(general, dict) else None
        self.encoding = next((e for e in ENCODINGS if isinstance(offered, list) and e in offered), "utf-16")
        options = params.get("initializationOptions")
        if isinstance(options, dict):
            self.python = options.get("python") if isinstance(options.get("python"), str) else self.python
            self.catalog_path = options.get("catalog") if isinstance(options.get("catalog"), str) else self.catalog_path
        self.initialized = True
        return {
            "serverInfo": {"name": "vapourlint", "version": __version__},
            "capabilities": {
                "positionEncoding": self.encoding,
                "textDocumentSync": {"openClose": True, "change": 1},  # 1: the whole text on every change
                "hoverProvider": True,
                "documentSymbolProvider": True,
                "experimental": {"vapourlintControls": 1},
            },
        }

    def notified(self, method: str, params: dict[str, Any]) -> None:
        if method == "exit":
            self.status = 0 if self.shut_down else 1
        elif method == "initialized":
            self.find_catalog()
        elif method in ("textDocument/didOpen", "textDocument/didChange"):
            item = params.get("textDocument")
            uri = _uri(params)
            if method == "textDocument/didOpen":
                text = item.get("text") if isinstance(item, dict) else None
            else:
                changes = params.get("contentChanges")
                last = changes[-1] if isinstance(changes, list) and changes else None
                text = last.get("text") if isinstance(last, dict) and "range" not in last else None
            if uri is None or not isinstance(text, str):
                self.log(WARNING, f"{method} without a document and its whole text was ignored")
                return
            if uri not in self.documents and len(self.documents) >= MAX_DOCUMENTS:
                self.log(WARNING, f"{uri} is not checked: {MAX_DOCUMENTS} documents are open already")
                return
            version = item.get("version") if isinstance(item, dict) and isinstance(item.get("version"), int) else None
            self.documents[uri] = _Document(uri, version, text)
            self.changed.pop(uri, None)
            self.changed[uri] = None
        elif method == "textDocument/didClose":
            uri = _uri(params)
            if uri is not None and self.documents.pop(uri, None) is not None:
                self.changed.pop(uri, None)
                self.send({"method": "textDocument/publishDiagnostics", "params": {"uri": uri, "diagnostics": []}})

    # the catalog

    def find_catalog(self) -> None:
        if self.catalog_tried:
            return
        self.catalog_tried = True
        try:
            if self.catalog_path is not None:
                data = json.loads(Path(self.catalog_path).read_text(encoding="utf-8"))
            else:
                data = discover_data(self.python)
            self.catalog = Catalog.from_json(data)
        except (CatalogUnavailable, OSError, ValueError, KeyError, TypeError) as error:
            # Shown, not only logged: without a catalog an unknown function or argument is never reported.
            text = f"vapourlint: only the static rules run, since no plugin catalog was found ({error})"
            self.send({"method": "window/showMessage", "params": {"type": WARNING, "message": text}})
            return
        self.log(INFO, f"plugin catalog: {len(self.catalog.functions)} functions from VapourSynth R{self.catalog.vapoursynth} ({self.catalog.python})")

    # diagnostics

    def check_changed(self) -> None:
        self.find_catalog()
        while self.changed:
            uri = next(iter(self.changed))
            del self.changed[uri]
            document = self.documents[uri]
            try:
                found = self.diagnose(document)
            except Exception:  # a fault in a rule: say so, and show nothing rather than something stale
                self.log(ERROR, f"checking {uri} failed:\n{traceback.format_exc(limit=4)}")
                found = []
            params = {"uri": uri, "version": document.version, "diagnostics": found}
            self.send({"method": "textDocument/publishDiagnostics", "params": params})

    def diagnose(self, document: _Document) -> list[dict[str, Any]]:
        if len(document.text) > MAX_SOURCE:
            return [self.finding(document, Diagnostic(1, 1, "not-checked", f"not checked: larger than {MAX_SOURCE} characters", "warning"))]
        try:
            found = check(document.text, self.catalog, document.uri)
        except SyntaxError as error:
            where = Diagnostic(error.lineno or 1, error.offset or 1, "syntax-error", f"invalid Python: {error.msg}", "error")
            return [self.finding(document, where)]
        except (ValueError, RecursionError, MemoryError) as error:  # what Python's parser raises for text it gives up on
            return [self.finding(document, Diagnostic(1, 1, "not-checked", f"not checked: {type(error).__name__}: {error}", "warning"))]
        return [self.finding(document, d) for d in found]

    def finding(self, document: _Document, d: Diagnostic) -> dict[str, Any]:
        line = min(max(d.line, 1), len(document.lines))
        text = document.lines[line - 1]
        start = min(max(d.column - 1, 0), len(text))
        end = start
        while end < len(text) and (text[end].isalnum() or text[end] in "_."):
            end += 1  # the dotted name the finding starts at
        end = min(max(end, start + 1), len(text))
        return {
            "range": self.range(document, Span(line, start + 1, line, end + 1)),
            "severity": SEVERITY[d.severity],
            "code": d.code,
            "source": "vapourlint",
            "message": d.message,
        }

    # positions

    def position(self, document: _Document, line: int, column: int) -> dict[str, int]:
        """A place counted from 1 in characters, as the editor counts it."""
        assert 1 <= line <= len(document.lines), (line, len(document.lines))
        text = document.lines[line - 1]
        assert 1 <= column <= len(text) + 1, (column, len(text))
        return {"line": line - 1, "character": units(text[: column - 1], self.encoding)}

    def range(self, document: _Document, span: Span) -> dict[str, Any]:
        return {"start": self.position(document, span.line, span.column), "end": self.position(document, span.end_line, span.end_column)}

    # requests

    def hover(self, document: _Document, params: dict[str, Any]) -> dict[str, Any] | None:
        at = params.get("position")
        listing = document.listing(self.catalog)
        if not isinstance(at, dict) or not isinstance(at.get("line"), int) or not isinstance(at.get("character"), int):
            raise ValueError("textDocument/hover needs a position")
        if listing is None or self.catalog is None or not 0 <= at["line"] < len(document.lines):
            return None
        place = (at["line"] + 1, characters(document.lines[at["line"]], at["character"], self.encoding) + 1)
        inside = [c for c in listing.calls if (c.span.line, c.span.column) <= place < (c.span.end_line, c.span.end_column)]
        if not inside:
            return None
        # The innermost call: the one that starts last, and of those the one that ends first.
        call = max(inside, key=lambda c: (c.span.line, c.span.column, -c.span.end_line, -c.span.end_column))
        function = self.catalog.get(*call.callee.name.split(".", 1)) if call.callee.kind == "plugin" and call.callee.name else None
        if function is None:
            return None
        params_text = ", ".join(f"{p.python_name}{'?' if p.optional else ''}: {p.type}{'[]' if p.array else ''}" for p in function.params)
        any_text = ", **any" if function.accepts_any else ""
        value = f"```\n{call.callee.name}({params_text}{any_text})\n```\nVapourSynth R{self.catalog.vapoursynth}"
        return {"contents": {"kind": "markdown", "value": value}, "range": self.range(document, call.span)}

    def symbols(self, document: _Document, params: dict[str, Any]) -> list[dict[str, Any]]:
        listing = document.listing(self.catalog)
        found: dict[Span, CallEntry] = {}
        for call in listing.calls if listing else ():
            if call.top_level and call.target and call.statement not in found:
                found[call.statement] = call  # calls are in text order, so the first of a statement is its outermost
        return [
            {
                "name": call.target,
                "detail": call.callee.name or call.callee.written,
                "kind": VARIABLE,
                "range": self.range(document, statement),
                "selectionRange": self.range(document, Span(statement.line, statement.column, statement.line, statement.column + len(call.target or ""))),
            }
            for statement, call in found.items()
        ]

    def controls(self, document: _Document, params: dict[str, Any]) -> dict[str, Any] | None:
        listing = document.listing(self.catalog)
        if listing is None:
            return None
        data = listing.to_json(document.uri)
        del data["script"], data["positions"]
        calls = [self.as_the_editor_counts(document, call) for call in data.pop("calls")]
        return {**data, "uri": document.uri, "version": document.version, "positionEncoding": self.encoding, "calls": calls}

    def as_the_editor_counts(self, document: _Document, value: Any) -> Any:
        """The command line's JSON with every place rewritten: spans to ranges, lines from 0."""
        if isinstance(value, list):
            return [self.as_the_editor_counts(document, item) for item in value]
        if not isinstance(value, dict):
            return value
        changed: dict[str, Any] = {}
        for key, item in value.items():
            if key == "span":
                changed["range"] = self.range(document, Span(*item))
            elif key == "insert" and item is not None:
                changed[key] = {"position": self.position(document, item["line"], item["column"]), "prefix": item["prefix"]}
            elif key == "set_line":
                changed[key] = item - 1 if item is not None else None
            elif key == "value":
                changed[key] = item  # a literal's value: data, not structure
            else:
                changed[key] = self.as_the_editor_counts(document, item)
        return changed


REQUESTS = {
    "textDocument/hover": _Server.hover,
    "textDocument/documentSymbol": _Server.symbols,
    "vapourlint/controls": _Server.controls,
}


def _uri(params: dict[str, Any]) -> str | None:
    item = params.get("textDocument")
    uri = item.get("uri") if isinstance(item, dict) else None
    return uri if isinstance(uri, str) else None


_END = object()


def serve(reader: BinaryIO, writer: BinaryIO, pause: float = PAUSE, python: str | None = None, catalog: str | None = None) -> int:
    """Serve one client until it says exit or goes away. Returns the process's exit status.

    ``reader`` must hand over whatever bytes have arrived without waiting for more: an
    unbuffered file (``sys.stdin.buffer.raw``) or an in-memory one. A buffered reader would
    wait for a full chunk, and holds a lock that stops the process from exiting cleanly.
    """
    waiting: queue.Queue[Any] = queue.Queue(MAX_WAITING)

    def read() -> None:
        framer = Framer()
        try:
            while data := reader.read(CHUNK):
                for message in framer.feed(data):
                    waiting.put(message)
        except Unframed:
            pass
        waiting.put(_END)

    threading.Thread(target=read, name="vapourlint-lsp-reader", daemon=True).start()
    server = _Server(writer, python, catalog)
    while server.status is None:
        try:
            message = waiting.get(timeout=pause if server.changed else None)
        except queue.Empty:
            server.check_changed()  # the editor has been quiet
            continue
        if message is _END:
            return 1  # the client went away, or sent something that is not LSP, without saying exit
        server.handle(message)
    return server.status
