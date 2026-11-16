"""The language server, driven the way an editor drives it: framed JSON-RPC messages in, messages out."""

import io
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from vapourlint import lsp
from vapourlint.catalog import Catalog
from vapourlint.controls import controls

FIXTURE = Path(__file__).parent / "fixtures" / "catalog.json"
URI = "file:///work/episode.vpy"
HEADER = "import vapoursynth as vs\nfrom vapoursynth import core\nsrc = core.std.BlankClip()\n"
QUIET = 60.0  # a pause no test waits out: diagnostics are then published only ahead of a request


def frame(message):
    body = json.dumps(message, ensure_ascii=False).encode()
    return b"Content-Length: %d\r\n\r\n" % len(body) + body


def unframe(data):
    messages = []
    while data:
        head, _, rest = data.partition(b"\r\n\r\n")
        length = int(head.split(b":")[1])
        messages.append(json.loads(rest[:length]))
        data = rest[length:]
    return messages


def request(id, method, params=None):
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}


def note(method, params=None):
    return {"jsonrpc": "2.0", "method": method, "params": params or {}}


def opened(text, version=1, uri=URI):
    return note("textDocument/didOpen", {"textDocument": {"uri": uri, "languageId": "python", "version": version, "text": text}})


def changed(text, version, uri=URI):
    return note("textDocument/didChange", {"textDocument": {"uri": uri, "version": version}, "contentChanges": [{"text": text}]})


def session(*messages, encodings=None, catalog=FIXTURE, raw=b"", **options):
    """Initialize, send the messages, shut down; return (exit status, everything the server sent)."""
    general = {"positionEncodings": encodings} if encodings else {}
    start = [request(0, "initialize", {"capabilities": {"general": general}, "initializationOptions": {"catalog": str(catalog)} if catalog else {}}),
             note("initialized")]  # fmt: skip
    end = [request(999, "shutdown"), note("exit")]
    data = b"".join(frame(m) for m in [*start, *messages]) + raw + b"".join(frame(m) for m in end)
    out = io.BytesIO()
    status = lsp.serve(io.BytesIO(data), out, pause=QUIET, **options)
    return status, unframe(out.getvalue())


def reply(sent, id):
    (found,) = [m for m in sent if m.get("id") == id and "method" not in m]
    return found


def published(sent, uri=URI):
    return [m["params"] for m in sent if m.get("method") == "textDocument/publishDiagnostics" and m["params"]["uri"] == uri]


def under(text, found, encoding="utf-16"):
    """The text an LSP range covers, counting code units the way the client would."""
    lines = text.split("\n")
    def cut(line, units):  # the characters of `line` that fit in `units` code units
        size = 2 if encoding == "utf-16" else 4
        return line.encode(f"{encoding}-le")[: units * size].decode(f"{encoding}-le")
    start, end = found["start"], found["end"]
    if start["line"] == end["line"]:
        line = lines[start["line"]]
        return cut(line, end["character"])[len(cut(line, start["character"])) :]
    first = lines[start["line"]]
    return "\n".join([first[len(cut(first, start["character"])) :], *lines[start["line"] + 1 : end["line"]], cut(lines[end["line"]], end["character"])])


# life cycle


def test_initialize_states_what_the_server_does():
    status, sent = session()
    result = reply(sent, 0)["result"]
    assert status == 0
    assert result["serverInfo"]["name"] == "vapourlint"
    assert result["capabilities"] == {
        "positionEncoding": "utf-16",
        "textDocumentSync": {"openClose": True, "change": 1},
        "hoverProvider": True,
        "documentSymbolProvider": True,
        "experimental": {"vapourlintControls": 1},
    }
    assert reply(sent, 999)["result"] is None


def test_utf32_positions_are_chosen_when_the_client_offers_them():
    assert reply(session(encodings=["utf-8", "utf-32", "utf-16"])[1], 0)["result"]["capabilities"]["positionEncoding"] == "utf-32"
    assert reply(session(encodings=["utf-8"])[1], 0)["result"]["capabilities"]["positionEncoding"] == "utf-16"


def test_exit_without_shutdown_is_a_failure():
    out = io.BytesIO()
    assert lsp.serve(io.BytesIO(frame(request(0, "initialize")) + frame(note("exit"))), out, pause=QUIET) == 1
    assert lsp.serve(io.BytesIO(frame(request(0, "initialize"))), io.BytesIO(), pause=QUIET) == 1  # the client vanished


def test_requests_are_refused_before_initialize_and_after_shutdown():
    out = io.BytesIO()
    data = [request(1, "textDocument/hover"), request(0, "initialize"), request(2, "shutdown"), request(3, "textDocument/hover"), note("exit")]
    lsp.serve(io.BytesIO(b"".join(map(frame, data))), out, pause=QUIET)
    sent = unframe(out.getvalue())
    assert reply(sent, 1)["error"]["code"] == -32002
    assert reply(sent, 3)["error"]["code"] == -32600


def test_unknown_requests_are_answered_and_unknown_notifications_ignored():
    status, sent = session(request(5, "textDocument/formatting"), note("$/setTrace", {"value": "off"}), note("workspace/whatever"))
    assert status == 0 and reply(sent, 5)["error"]["code"] == -32601


# framing


def test_a_body_that_is_not_json_gets_a_parse_error_and_the_server_carries_on():
    status, sent = session(raw=b"Content-Length: 5\r\n\r\n{nope" + frame(request(7, "textDocument/formatting")))
    assert status == 0
    assert [m["error"]["code"] for m in sent if m.get("id") is None and "error" in m] == [-32700]
    assert reply(sent, 7)["error"]["code"] == -32601


def test_an_oversized_message_is_skipped_and_the_next_one_is_read():
    framer = lsp.Framer(max_message=64)
    big = frame(opened("x" * 500))
    after = frame(request(1, "shutdown"))
    found = []
    for i in range(0, len(big + after), 7):  # in small pieces, as a pipe may deliver them
        found += framer.feed((big + after)[i : i + 7])
    assert isinstance(found[0], lsp.Refused) and found[0].code == -32600
    assert found[1:] == [request(1, "shutdown")]


def test_input_that_is_not_framed_ends_the_session():
    assert lsp.serve(io.BytesIO(frame(request(0, "initialize")) + b"GET / HTTP/1.1\r\n\r\n"), io.BytesIO(), pause=QUIET) == 1
    with pytest.raises(lsp.Unframed):
        lsp.Framer().feed(b"x" * 5000)


# diagnostics


def test_open_publishes_static_and_catalog_findings_with_the_version():
    text = HEADER + "clip = core.std.Trimm(src)\nclip = core.std.SetFrameProps(src, _Range=1)\n"
    (found,) = published(session(opened(text, version=7))[1])
    assert found["version"] == 7
    assert [(d["code"], d["severity"], d["source"]) for d in found["diagnostics"]] == [
        ("unknown-function", 1, "vapourlint"),
        ("range-literal", 2, "vapourlint"),
    ]
    assert under(text, found["diagnostics"][0]["range"]) == "core.std.Trimm"
    assert "R81" in found["diagnostics"][0]["message"]


def test_ranges_count_utf16_units_or_code_points():
    text = HEADER + 'title = "日本語 🎬"; clip = core.std.Trimm(src)\n'
    for encoding, start in (("utf-16", 25), ("utf-32", 24)):  # the film clapper is two UTF-16 units
        (found,) = published(session(opened(text), encodings=[encoding])[1])
        (diagnostic,) = found["diagnostics"]
        assert diagnostic["range"]["start"] == {"line": 3, "character": start}
        assert under(text, diagnostic["range"], encoding) == "core.std.Trimm"


def test_changes_are_gathered_and_only_the_latest_text_is_checked():
    bad = HEADER + "clip = core.std.Trimm(src)\n"
    good = HEADER + "clip = core.std.Trim(src, 0, 9)\n"
    sent = session(opened(bad, 1), changed(bad + "\n", 2), changed(bad + "\n\n", 3), changed(good, 4))[1]
    assert [(p["version"], len(p["diagnostics"])) for p in published(sent)] == [(4, 0)]


def test_each_document_keeps_its_own_findings_and_close_clears_them():
    other = "file:///work/other.vpy"
    sent = session(
        opened(HEADER + "core.std.Trimm(src)\n"),
        opened(HEADER, uri=other),
        request(1, "textDocument/documentSymbol", {"textDocument": {"uri": URI}}),
        note("textDocument/didClose", {"textDocument": {"uri": URI}}),
    )[1]
    assert [len(p["diagnostics"]) for p in published(sent)] == [1, 0]
    assert published(sent)[-1].get("version") is None  # the document is closed
    assert [len(p["diagnostics"]) for p in published(sent, other)] == [0]


def test_a_syntax_error_is_one_finding_where_python_puts_it():
    text = HEADER + "clip = core.std.Trim(src,\n"
    (found,) = published(session(opened(text))[1])
    (diagnostic,) = found["diagnostics"]
    assert (diagnostic["code"], diagnostic["severity"], diagnostic["range"]["start"]["line"]) == ("syntax-error", 1, 3)


def test_without_a_catalog_the_static_rules_still_run(tmp_path):
    text = HEADER + "clip = core.std.Trimm(src)\nclip = core.std.SetFrameProps(src, _Range=1)\n"
    status, sent = session(opened(text), catalog=tmp_path / "missing.json")
    assert status == 0
    assert [d["code"] for d in published(sent)[0]["diagnostics"]] == ["range-literal"]
    shown = [m["params"] for m in sent if m.get("method") == "window/showMessage"]
    assert len(shown) == 1 and shown[0]["type"] == 2 and "static rules" in shown[0]["message"]


def test_a_document_the_server_cannot_check_does_not_end_the_session():
    deep = HEADER + "x = " + "(" * 5000 + "1" + ")" * 5000 + "\n"
    status, sent = session(opened(deep), opened(HEADER + "core.std.Trimm(src)\n", uri="file:///b.vpy"))
    assert status == 0
    assert [d["code"] for d in published(sent)[0]["diagnostics"]] in (["syntax-error"], ["not-checked"])
    assert len(published(sent, "file:///b.vpy")[0]["diagnostics"]) == 1


# positions


def test_code_units_and_back():
    line = "a🎬b日"  # the film clapper is two UTF-16 units
    assert [lsp.units(line[:n], "utf-16") for n in range(5)] == [0, 1, 3, 4, 5]
    assert [lsp.units(line[:n], "utf-32") for n in range(5)] == [0, 1, 2, 3, 4]
    assert [lsp.characters(line, units, "utf-16") for units in range(7)] == [0, 1, 1, 2, 3, 4, 4]  # 2 is inside the pair
    assert [lsp.characters(line, units, "utf-32") for units in range(6)] == [0, 1, 2, 3, 4, 4]
    for n in range(5):
        assert lsp.characters(line, lsp.units(line[:n], "utf-16"), "utf-16") == n


# hover


def position(text, needle, encoding="utf-16"):
    line = next(i for i, l in enumerate(text.split("\n")) if needle in l)
    before = text.split("\n")[line].split(needle)[0]
    return {"line": line, "character": len(before.encode(f"{encoding}-le")) // (2 if encoding == "utf-16" else 4)}


def hover(text, needle, **options):
    params = {"textDocument": {"uri": URI}, "position": position(text, needle)}
    return reply(session(opened(text), request(1, "textDocument/hover", params), **options)[1], 1)["result"]


def test_hover_on_a_plugin_call_shows_its_signature():
    text = HEADER + 'title = "🎬"; clip = core.std.Crop(src, top=20)\n'
    found = hover(text, "Crop")
    assert "std.Crop(clip: vnode, left?: int, right?: int, top?: int, bottom?: int)" in found["contents"]["value"]
    assert "VapourSynth R81" in found["contents"]["value"]
    assert under(text, found["range"]) == "core.std.Crop(src, top=20)"


def test_hover_picks_the_innermost_call_and_ignores_everything_else():
    text = HEADER + "clip = core.std.Trim(core.std.Crop(src, top=20), 0, 9)\nprint(len('x'))\n"
    assert "std.Crop(" in hover(text, "top=")["contents"]["value"]
    assert "std.Trim(" in hover(text, ", 0, 9")["contents"]["value"]
    assert hover(text, "print") is None
    assert hover(text, "import vapoursynth") is None
    # No catalog: named explicitly, so that a VapourSynth installed on this machine is not found instead.
    assert hover(HEADER + "clip = core.std.Crop(src, top=20)\n", "Crop", catalog=None, python="/nonexistent/python") is None


# the controls listing


def test_controls_is_the_command_line_listing_in_the_editors_positions():
    text = HEADER + 'title = "日本語 🎬"; clip = core.std.Crop(src, top=20)\nimport havsfunc as haf\nclip = haf.QTGMC(clip, Preset="Slow")\n'
    for encoding in ("utf-16", "utf-32"):
        sent = session(opened(text, version=3), request(1, "vapourlint/controls", {"textDocument": {"uri": URI}}), encodings=[encoding])[1]
        found = reply(sent, 1)["result"]
        assert (found["schema"], found["uri"], found["version"], found["positionEncoding"]) == (1, URI, 3, encoding)
        listing = controls(text, catalog=Catalog.load(FIXTURE))
        assert [c["key"] for c in found["calls"]] == [c.key for c in listing.calls]
        for sent_call, call in zip(found["calls"], listing.calls):
            assert "span" not in sent_call and "span" not in sent_call["statement"]
            assert under(text, sent_call["range"], encoding).endswith(")")
            for sent_argument, argument in zip(sent_call["arguments"], call.arguments):
                assert under(text, sent_argument["range"], encoding) == argument.text
                assert (sent_argument["kind"], sent_argument["value"]) == (argument.kind, argument.value)
        crop = found["calls"][1]
        assert crop["arguments"][0]["set_line"] == 2  # lines count from 0 here
        assert crop["insert"]["prefix"] == ", "
        end = crop["insert"]["position"]
        assert under(text, {"start": {"line": end["line"], "character": 0}, "end": end}, encoding).endswith("top=20")


def test_controls_for_a_broken_or_unknown_document():
    params = {"textDocument": {"uri": URI}}
    assert reply(session(opened("clip = (\n"), request(1, "vapourlint/controls", params))[1], 1)["result"] is None
    assert reply(session(request(1, "vapourlint/controls", params))[1], 1)["error"]["code"] == -32602
    assert reply(session(request(1, "vapourlint/controls", {}))[1], 1)["error"]["code"] == -32602


# document symbols


def test_symbols_are_the_top_level_steps():
    text = HEADER + "clip = core.std.Crop(src, top=20)\ndef helper(c):\n    return core.std.Crop(c, top=2)\nout = core.std.Trim(core.std.Crop(clip, left=2), 0, 9)\n"
    sent = session(opened(text), request(1, "textDocument/documentSymbol", {"textDocument": {"uri": URI}}))[1]
    found = reply(sent, 1)["result"]
    assert [(s["name"], s["detail"], s["kind"]) for s in found] == [
        ("src", "std.BlankClip", 13),
        ("clip", "std.Crop", 13),
        ("out", "std.Trim", 13),
    ]
    assert under(text, found[1]["range"]) == "clip = core.std.Crop(src, top=20)"
    assert under(text, found[1]["selectionRange"]) == "clip"


# limits


def test_more_open_documents_than_the_limit_are_refused_and_said_so(monkeypatch):
    monkeypatch.setattr(lsp, "MAX_DOCUMENTS", 2)
    sent = session(*(opened(HEADER + "core.std.Trimm(src)\n", uri=f"file:///{i}.vpy") for i in range(3)))[1]
    assert [len(published(sent, f"file:///{i}.vpy")) for i in range(3)] == [1, 1, 0]
    assert any(m.get("method") == "window/logMessage" and "file:///2.vpy" in m["params"]["message"] for m in sent)


def test_an_oversized_document_is_not_checked(monkeypatch):
    monkeypatch.setattr(lsp, "MAX_SOURCE", 64)
    (found,) = published(session(opened(HEADER + "core.std.Trimm(src)\n"))[1])
    assert [d["code"] for d in found["diagnostics"]] == ["not-checked"]


# the real thing: a separate process, real pipes, and the pause


def test_as_a_process_it_publishes_after_a_pause_without_being_asked():
    server = subprocess.Popen([sys.executable, "-m", "vapourlint", "lsp", "--catalog", str(FIXTURE)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # fmt: skip
    received, framer = [], lsp.Framer()

    def read():
        while data := server.stdout.read1(65536):
            received.extend(framer.feed(data))

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def wait_for(test, seconds=20.0):
        for _ in range(int(seconds / 0.02)):
            if found := [m for m in list(received) if test(m)]:
                return found[0]
            threading.Event().wait(0.02)
        raise AssertionError(f"no such message in {received}")

    try:
        for message in (request(0, "initialize"), note("initialized"), opened(HEADER + "core.std.Trimm(src)\n")):
            server.stdin.write(frame(message))
        server.stdin.flush()
        found = wait_for(lambda m: m.get("method") == "textDocument/publishDiagnostics")
        assert [d["code"] for d in found["params"]["diagnostics"]] == ["unknown-function"]
        server.stdin.write(frame(request(1, "shutdown")) + frame(note("exit")))
        server.stdin.flush()
        assert server.wait(timeout=20) == 0
    finally:
        server.kill()
        server.wait()
    assert server.stderr.read() == b""
