"""Hints: what a parameter takes, where that never moves, and the listing that carries it."""

import json
from pathlib import Path

import pytest

from vapourlint.catalog import Catalog
from vapourlint.cli import main
from vapourlint.controls import controls
from vapourlint.hints import FLAG, HINTS, Hint, hint

FIXTURE = Path(__file__).parent / "fixtures" / "catalog.json"
HEADER = "import vapoursynth as vs\nfrom vapoursynth import core\nsrc = core.std.BlankClip()\n"
# Two functions the fixture catalog does not have, as VapourSynth R81 declares them.
MORE = Catalog.from_json(
    {
        "vapoursynth": 81,
        "plugins": [
            {"namespace": "std", "functions": [{"name": "Merge", "signature": "clipa:vnode:all;clipb:vnode:all;weight:float[]:opt;"}]},
            {"namespace": "text", "functions": [{"name": "Text", "signature": "clip:vnode:all;text:data;alignment:int:opt;scale:int:opt;"}]},
        ],
    }
)


def hints_of(source, catalog=None, call=-1):
    return {(a.name, a.position): a.hint for a in controls(HEADER + source, catalog=catalog).calls[call].arguments}


# the table


def test_every_row_says_one_thing_that_a_control_can_use():
    assert HINTS, "a table"
    for function, rows in HINTS.items():
        namespace, _, name = function.partition(".")
        assert namespace in ("std", "text", "resize") and name, f"{function}: only VapourSynth's own functions have rows"
        assert rows, function
        for parameter, row in rows.items():
            ends = (row.least, row.most, row.above)
            if row.flag:
                assert ends == (None, None, None), f"{function} {parameter}: a flag has no ends"
                continue
            assert ends != (None, None, None), f"{function} {parameter}: a row that says nothing"
            assert row.least is None or row.above is None, f"{function} {parameter}: two starts"
            start = row.least if row.least is not None else row.above
            assert row.most is None or start is None or start < row.most, f"{function} {parameter}: ends the wrong way round"


def test_a_row_is_found_by_function_and_parameter():
    assert hint("std.Merge", "weight") == Hint(least=0, most=1)
    assert hint("std.SeparateFields", "tff") == FLAG
    assert hint("resize.Spline36", "width") == hint("resize.Bicubic", "width") == Hint(least=1)
    assert hint("resize.Bob", "width") is None, "Bob has no size to set"
    assert hint("std.BoxBlur", "hradius") is None, "0 is taken while the other radius is not 0: found by trying"
    assert hint("std.Merge", "clipa") is None and hint("bm3d.Basic", "sigma") is None
    assert hint(None, "weight") is None and hint("std.Merge", None) is None


def test_a_hint_in_words():
    said = [Hint(least=0, most=1), Hint(least=1), Hint(most=9), Hint(above=0), FLAG, Hint(least=0.5, most=2.25)]
    assert [row.words() for row in said] == ["0 to 1", "from 1", "up to 9", "above 0", "flag", "0.5 to 2.25"]


# the listing


def test_an_argument_written_by_name_carries_its_hint_with_no_catalog():
    found = hints_of("a = core.std.Merge(src, src, weight=0.25)\n")
    assert found[("weight", None)] == Hint(least=0, most=1)
    assert found[(None, 0)] is None and found[(None, 1)] is None


def test_an_argument_written_by_place_carries_its_hint_when_the_catalog_names_it():
    source = 'a = core.text.Text(src, "x", 7, 2)\n'
    assert set(hints_of(source).values()) == {None}, "no name, no hint"
    found = hints_of(source, MORE)
    assert (found[("alignment", 2)], found[("scale", 3)]) == (Hint(least=1, most=9), Hint(least=1))
    assert found[("clip", 0)] is None and found[("text", 1)] is None


def test_a_method_call_carries_hints_past_its_receiver():
    found = hints_of("a = src.std.Merge(src, 0.5)\n", MORE)
    assert found[("weight", 1)] == Hint(least=0, most=1)


def test_a_hint_is_of_the_parameter_whatever_is_written_for_it():
    found = hints_of("w = 0.5\na = core.std.Merge(src, src, weight=w)\nb = core.std.Merge(src, src, weight=[0.2, 2 * w])\n", call=-2)
    assert found[("weight", None)] == Hint(least=0, most=1), "a name"
    listing = controls(HEADER + "b = core.std.Levels(src, gamma=[1.0, 2 * 1.0])\n", catalog=Catalog.load(FIXTURE))
    assert [(a.kind, a.hint) for a in listing.calls[-1].arguments if a.name == "gamma"] == [("expression", Hint(above=0))]


def test_a_helper_spelled_like_a_plugin_function_has_no_hint():
    # A module named std: the callee is named std.Merge through the import, and is no plugin call.
    listing = controls("import std\na = std.Merge(1, 2, weight=0.25)\n")
    assert (listing.calls[0].callee.kind, listing.calls[0].callee.name) == ("python", "std.Merge")
    assert [a.hint for a in listing.calls[0].arguments] == [None, None, None]


def test_a_parameter_with_no_row_has_no_hint():
    found = hints_of("a = core.std.Crop(src, left=2)\nb = core.std.Trim(src, first=1, length=5)\n", Catalog.load(FIXTURE))
    assert (found[("first", None)], found[("length", None)]) == (None, Hint(least=1))


# command line


def test_the_listing_says_a_hint_as_json_and_as_text(tmp_path, capsys):
    script = tmp_path / "a.vpy"
    script.write_text(HEADER + "a = core.std.Splice([src, src], mismatch=1)\nb = core.std.Levels(a, gamma=1.0, min_in=0)\n", encoding="utf-8")
    assert main(["controls", str(script), "--json", "--catalog", str(FIXTURE)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == 1, "a field more, and the schema it was added under"
    splice, levels = report["calls"][1], report["calls"][2]
    assert splice["arguments"][1]["hint"] == {"least": None, "most": None, "above": None, "flag": True}
    assert [a["hint"] for a in levels["arguments"]] == [None, {"least": None, "most": None, "above": 0, "flag": False}, None]
    assert main(["controls", str(script), "--catalog", str(FIXTURE)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[-1] for line in lines if "mismatch = 1" in line] == ["flag"]
    assert [line.endswith("  above 0") for line in lines if "gamma = 1.0" in line] == [True]
    assert not any(line.rstrip().endswith(("flag", "above 0")) for line in lines if "min_in = 0" in line)


@pytest.mark.parametrize("source", ["a = core.std.Splice([src, src], mismatch=1)\n"])
def test_the_language_server_sends_hints_as_they_are(source):
    from test_lsp import URI, opened, reply, request, session

    sent = session(opened(HEADER + source, version=1), request(1, "vapourlint/controls", {"textDocument": {"uri": URI}}))[1]
    arguments = reply(sent, 1)["result"]["calls"][-1]["arguments"]
    assert [a["hint"] for a in arguments] == [None, {"least": None, "most": None, "above": None, "flag": True}]
