"""The controls listing: every adjustable argument in a script, and exactly where it is."""

import json
import re
from pathlib import Path

import pytest

from vapourlint.catalog import Catalog
from vapourlint.cli import main
from vapourlint import controls as controls_module
from vapourlint.controls import controls

FIXTURE = Path(__file__).parent / "fixtures" / "catalog.json"
HEADER = "import vapoursynth as vs\nfrom vapoursynth import core\nsrc = core.std.BlankClip()\n"


@pytest.fixture(scope="module")
def catalog():
    return Catalog.load(FIXTURE)


def listed(source, catalog=None):
    return controls(HEADER + source, catalog=catalog)


def call(listing, name):
    found = [c for c in listing.calls if c.callee.name == name or c.callee.written == name]
    assert len(found) == 1, [c.callee.written for c in listing.calls]
    return found[0]


def arg(found, name):
    return next(a for a in found.arguments if a.name == name)


def cut(source, span):
    """The text a span covers: lines and columns from 1, columns in characters, end exclusive."""
    lines = re.split(r"\r\n|\r|\n", source)
    if span.line == span.end_line:
        return lines[span.line - 1][span.column - 1 : span.end_column - 1]
    middle = lines[span.line : span.end_line - 1]
    return "\n".join([lines[span.line - 1][span.column - 1 :], *middle, lines[span.end_line - 1][: span.end_column - 1]])


def replace(source, span, text):
    lines = re.split(r"\r\n|\r|\n", source)
    head = lines[span.line - 1][: span.column - 1]
    tail = lines[span.end_line - 1][span.end_column - 1 :]
    return "\n".join([*lines[: span.line - 1], head + text + tail, *lines[span.end_line :]])


# what is listed


def test_a_core_call_lists_its_literals_with_catalog_types(catalog):
    found = call(listed("clip = core.std.Crop(src, 2, top=20)\n", catalog), "std.Crop")
    assert found.callee.kind == "plugin" and found.callee.form == "core" and found.target == "clip"
    assert [(a.name, a.position, a.kind, a.value, a.type) for a in found.arguments] == [
        ("clip", 0, "name", None, "vnode"),
        ("left", 1, "literal", 2, "int"),
        ("top", None, "literal", 20, "int"),
    ]
    assert [u.name for u in found.unset] == ["right", "bottom"]


def test_literal_text_is_kept_as_written(catalog):
    found = call(listed("clip = core.std.Crop(src, left=0x10, right=1_000, top=-4, bottom=(6))\n", catalog), "std.Crop")
    assert [(a.name, a.value, a.text) for a in found.arguments[1:]] == [
        ("left", 16, "0x10"),
        ("right", 1000, "1_000"),
        ("top", -4, "-4"),
        ("bottom", 6, "6"),
    ]


def test_lists_and_scalars_for_a_list_parameter(catalog):
    found = call(listed("clip = core.std.Levels(src, gamma=0.8, planes=[0, 1])\n", catalog), "std.Levels")
    gamma, planes = arg(found, "gamma"), arg(found, "planes")
    assert (gamma.kind, gamma.value, gamma.array) == ("literal", 0.8, True)
    assert (planes.kind, planes.value, planes.text, planes.array) == ("list", [0, 1], "[0, 1]", True)


def test_an_expression_is_listed_and_not_adjustable(catalog):
    found = call(listed("strength = 3\nclip = core.std.Crop(src, top=strength * 2, left=strength)\n", catalog), "std.Crop")
    assert (arg(found, "top").kind, arg(found, "top").text) == ("expression", "strength * 2")
    assert (arg(found, "left").kind, arg(found, "left").set_line) == ("name", 4)


def test_strings_bools_and_none_are_literals():
    found = call(listed('clip = core.fake.Thing(src, mode="fast", fast=True, extra=None)\n'), "fake.Thing")
    assert [(a.name, a.kind, a.value) for a in found.arguments[1:]] == [
        ("mode", "literal", "fast"),
        ("fast", "literal", True),
        ("extra", "literal", None),
    ]
    assert found.unset is None  # no catalog entry: what is missing is unknown


def test_a_literal_may_span_lines():
    found = call(listed('clip = core.fake.Thing(src, expr="x 2 *"\n    " y +", planes=(\n    0,  # luma\n    1))\n'), "fake.Thing")
    assert (arg(found, "expr").kind, arg(found, "expr").value) == ("literal", "x 2 * y +")
    assert (arg(found, "planes").kind, arg(found, "planes").value) == ("list", [0, 1])


def test_fstrings_and_bytes_are_expressions():
    found = call(listed('clip = core.fake.Thing(src, a=f"{1}", b=b"raw")\n'), "fake.Thing")
    assert [a.kind for a in found.arguments[1:]] == ["expression", "expression"]


def test_method_form_shifts_positions_past_the_receiver(catalog):
    found = call(listed("clip = src.std.Crop(2, top=20)\n", catalog), "std.Crop")
    assert found.callee.form == "method"
    assert (found.receiver.kind, found.receiver.text, found.receiver.set_line) == ("name", "src", 3)
    assert [(a.name, a.position) for a in found.arguments] == [("left", 0), ("top", None)]
    assert [u.name for u in found.unset] == ["right", "bottom"]


def test_chained_calls_are_told_apart_though_they_start_together(catalog):
    listing = listed("clip = core.std.Crop(src, top=2).std.Trim(0, 9).set_output(1)\n", catalog)
    crop, trim = call(listing, "std.Crop"), call(listing, "std.Trim")
    assert (crop.callee.form, [a.name for a in crop.arguments]) == ("core", ["clip", "top"])
    assert (trim.callee.form, trim.receiver.kind, [a.name for a in trim.arguments]) == ("method", "expression", ["first", "last"])
    assert call(listing, "core.std.Crop(…).std.Trim(…).set_output").callee.kind == "python"


def test_starred_arguments_make_unset_unknown(catalog):
    found = call(listed("opts = {}\nclip = core.std.Crop(src, **opts)\n", catalog), "std.Crop")
    assert found.unset is None


def test_star_arguments_are_marked_and_listed_by_what_follows_the_stars(catalog):
    source = "args = [src]\nopts = {}\nclip = core.std.Crop(*args, top=2, **opts)\n"
    found = call(listed(source, catalog), "std.Crop")
    star, top, double = found.arguments
    assert (star.unpack, star.text, star.kind, star.name, star.position) == ("*", "args", "name", None, None)
    assert (double.unpack, double.text, double.kind, double.name, double.position) == ("**", "opts", "name", None, None)
    assert top.unpack is None and top.name == "top"
    assert cut(HEADER + source, star.span) == "args" and cut(HEADER + source, double.span) == "opts"
    assert [a["unpack"] for a in found.to_json()["arguments"]] == ["*", None, "**"]


@pytest.mark.parametrize("call_text", ["core.std.Crop(src, **opts)", "core.std.Crop(*args, top=2)", "resize(src, 2, **opts)"])
def test_a_call_that_unpacks_has_no_insert_point(catalog, call_text):
    # Python allows a keyword after **opts, but a name written twice fails when the script runs,
    # and the text cannot say what the unpacked value already supplies.
    listing = listed(f"args = [src]\nopts = {{}}\nclip = {call_text}\n", catalog)
    found = next(c for c in listing.calls if c.target == "clip")
    assert found.insert is None and found.unset is None
    assert found.to_json()["insert"] is None


def test_a_list_of_literal_lists_is_a_list_one_level_deep():
    source = "clip = replace_ranges(src, src, [(100, 240), 500], exclusive=True)\n"
    ranges = call(listed(source), "replace_ranges").arguments[2]
    assert (ranges.kind, ranges.value, ranges.text) == ("list", [[100, 240], 500], "[(100, 240), 500]")
    deeper = call(listed("clip = helper(src, [[(1, 2)]], 3)\n"), "helper").arguments[1]
    assert (deeper.kind, deeper.value) == ("expression", None)
    mixed = call(listed("clip = helper(src, [(1, n)], 3)\n"), "helper").arguments[1]
    assert (mixed.kind, mixed.value) == ("expression", None)


# Python helpers: most steps in real scripts are these


def test_a_helper_call_is_listed_and_named_through_its_import():
    source = "import havsfunc as haf\nfrom vsdenoise import BM3D as bm\nclip = haf.QTGMC(src, TFF=True, Preset='Slow')\nclip = bm(clip, sigma=1.5)\n"
    listing = listed(source)
    qtgmc = call(listing, "havsfunc.QTGMC")
    assert (qtgmc.callee.kind, qtgmc.callee.written) == ("python", "haf.QTGMC")
    assert [(a.name, a.position, a.kind, a.type) for a in qtgmc.arguments] == [
        (None, 0, "name", None),
        ("TFF", None, "literal", None),
        ("Preset", None, "literal", None),
    ]
    assert qtgmc.unset is None
    assert call(listing, "vsdenoise.BM3D").arguments[1].value == 1.5


def test_helpers_without_a_literal_and_builtins_are_left_out():
    listing = listed("def mine(c, n):\n    return c\nclip = mine(src, n=3)\nother = mine(src, len('abc'))\nprint(1)\nx = int('5')\n")
    assert [c.callee.written for c in listing.calls] == ["core.std.BlankClip", "mine"]
    assert call(listing, "mine").callee.name is None  # not reached through an import


# where the clip comes from


def test_a_rebound_name_points_at_the_line_before(catalog):
    listing = listed("clip = core.std.Crop(src, top=2)\nclip = core.std.Crop(clip, top=4)\n", catalog)
    first, second = [c for c in listing.calls if c.callee.name == "std.Crop"]
    assert (first.arguments[0].set_line, second.arguments[0].set_line) == (3, 4)


def test_names_set_under_a_branch_or_inside_a_function_are_not_resolved(catalog):
    source = "if src.width > 0:\n    src = core.std.Crop(src, top=2)\nclip = core.std.Crop(src, top=4)\n\ndef chain(c):\n    return core.std.Crop(c, top=6)\n"
    crops = [c for c in listed(source, catalog).calls if c.callee.name == "std.Crop"]
    assert [c.arguments[0].set_line for c in crops] == [None, None, None]
    assert [c.top_level for c in crops] == [False, True, False]


# exact places


SAMPLE = (
    'title = "日本語のタイトル"; clip = core.std.Crop(src, top=20, left=4)\n'
    "clip = core.std.Levels(\n"
    "    clip,\n"
    "    gamma=0.8,  # brighter\n"
    "    planes=[0, 1],\n"
    ")\n"
    "import havsfunc as haf\n"
    "clip = haf.QTGMC(clip, TFF=True, Preset='Slow', Sharpness=-0.2)\n"
)


def test_every_span_covers_exactly_its_text(catalog):
    source = HEADER + SAMPLE
    listing = controls(source, catalog=catalog)
    assert len(listing.calls) == 4
    for found in listing.calls:
        assert cut(source, found.span).endswith(")")
        for a in found.arguments:
            assert cut(source, a.span) == a.text, (found.callee.written, a.name)


def test_columns_count_characters_not_bytes(catalog):
    source = HEADER + SAMPLE
    top = arg(call(controls(source, catalog=catalog), "std.Crop"), "top")
    assert (top.span.line, top.span.column) == (4, source.splitlines()[3].index("20") + 1)


def test_changing_one_value_through_its_span_changes_only_that_value(catalog):
    source = HEADER + SAMPLE
    before = controls(source, catalog=catalog)
    edited = 0
    for i, found in enumerate(before.calls):
        for j, a in enumerate(found.arguments):
            if a.kind != "literal" or isinstance(a.value, bool) or not isinstance(a.value, (int, float)):
                continue
            after = controls(replace(source, a.span, "7"), catalog=catalog)
            assert [c.key for c in after.calls] == [c.key for c in before.calls]
            for i2, (old, new) in enumerate(zip(before.calls, after.calls)):
                for j2, (x, y) in enumerate(zip(old.arguments, new.arguments)):
                    assert (y.name, y.kind) == (x.name, x.kind)
                    assert y.value == (7 if (i2, j2) == (i, j) else x.value)
            edited += 1
    assert edited == 4  # top, left, gamma, Sharpness


@pytest.mark.parametrize(
    ("call_text", "expected"),
    [
        ("core.std.Crop()", "core.std.Crop(top=9)"),
        ("core.std.Crop(src)", "core.std.Crop(src, top=9)"),
        ("core.std.Crop(src, left=2,)", "core.std.Crop(src, left=2, top=9)"),
        ("core.std.Crop((src))", "core.std.Crop((src), top=9)"),
        ("core.std.Crop(\n    src,\n    left=2,  # why\n)", "core.std.Crop(\n    src,\n    left=2, top=9  # why\n)"),
        ("core.std.Crop(src, left=(2))", "core.std.Crop(src, left=(2), top=9)"),
    ],
)
def test_the_insert_point_takes_a_new_argument(catalog, call_text, expected):
    source = HEADER + f"clip = {call_text}\n"
    found = call(controls(source, catalog=catalog), "std.Crop")
    point = found.insert
    lines = source.split("\n")
    line = lines[point.line - 1]
    lines[point.line - 1] = line[: point.column - 1] + point.prefix + "top=9" + line[point.column - 1 :]
    after = "\n".join(lines)
    assert after == HEADER + f"clip = {expected}\n"
    grown = call(controls(after, catalog=catalog), "std.Crop")
    assert arg(grown, "top").value == 9 and grown.key == found.key  # the same control, one argument richer


@pytest.mark.parametrize("line_end", ["\r\n", "\r"])
def test_other_line_ends_do_not_move_spans(catalog, line_end):
    spread = "clip = core.std.Levels(clip, planes=[\n    0,\n    1,\n])\n"
    source = (HEADER + SAMPLE + spread).replace("\n", line_end)
    listing = controls(source, catalog=catalog)
    assert len(listing.calls) == 5
    for found in listing.calls:
        for a in found.arguments:
            assert cut(source, a.span) == a.text
    planes = arg(listing.calls[-1], "planes")
    assert (planes.value, planes.text, planes.span.end_line - planes.span.line) == ([0, 1], "[\n    0,\n    1,\n]", 3)


# identity


def test_keys_tell_equal_calls_apart_by_order(catalog):
    listing = listed("clip = core.std.Crop(src, top=2)\nclip = core.std.Crop(clip, top=4)\nout = core.std.Crop(clip, top=6)\n", catalog)
    assert [c.key for c in listing.calls if c.callee.name == "std.Crop"] == ["std.Crop/clip/0", "std.Crop/clip/1", "std.Crop/out/0"]
    assert [c.id for c in listing.calls] == list(range(len(listing.calls)))


def test_a_value_inside_a_chained_callee_does_not_change_the_key():
    before = listed("mask = src.rgvs.RemoveGrain(2).rgvs.RemoveGrain(2).hist.Luma(1)\n")
    after = listed("mask = src.rgvs.RemoveGrain(9).rgvs.RemoveGrain(2).hist.Luma(1)\n")
    assert [c.callee.written for c in before.calls][1:] == [
        "src.rgvs.RemoveGrain(…).rgvs.RemoveGrain(…).hist.Luma",
        "src.rgvs.RemoveGrain(…).rgvs.RemoveGrain",
        "src.rgvs.RemoveGrain",
    ]
    assert [c.key for c in before.calls] == [c.key for c in after.calls]


# limits


def test_a_script_with_too_many_calls_is_cut_short_and_says_so(monkeypatch):
    monkeypatch.setattr(controls_module, "MAX_CALLS", 3)
    listing = listed("".join(f"c{i} = core.std.Crop(src, top={i})\n" for i in range(10)))
    assert len(listing.calls) == 3 and listing.truncated


def test_an_oversized_script_is_refused(monkeypatch):
    monkeypatch.setattr(controls_module, "MAX_SOURCE", 64)
    with pytest.raises(ValueError, match="larger than"):
        listed("clip = core.std.Crop(src, top=2)\n" * 4)


# command line


def test_cli_json(tmp_path, capsys):
    script = tmp_path / "a.vpy"
    script.write_text(HEADER + "clip = core.std.Crop(src, top=20)\n", encoding="utf-8")
    assert main(["controls", str(script), "--json", "--catalog", str(FIXTURE)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == 1 and report["vapoursynth"] == 81 and not report["truncated"]
    crop = report["calls"][1]
    assert crop["callee"] == {"kind": "plugin", "name": "std.Crop", "written": "core.std.Crop", "form": "core"}
    assert crop["arguments"][1] == {
        "name": "top", "position": None, "kind": "literal", "value": 20, "text": "20",
        "span": [4, 31, 4, 33], "type": "int", "array": False, "optional": True, "unpack": None, "hint": None,
    }  # fmt: skip
    assert crop["unset"][0] == {"name": "left", "type": "int", "array": False, "optional": True}


def test_cli_text_and_syntax_error(tmp_path, capsys):
    script = tmp_path / "a.vpy"
    script.write_text(HEADER + "clip = core.std.Crop(src, top=20)\n", encoding="utf-8")
    assert main(["controls", str(script), "--catalog", str(FIXTURE)]) == 0
    assert "std.Crop" in (text := capsys.readouterr().out) and "top = 20" in text
    script.write_text("clip = core.std.Crop(\n", encoding="utf-8")
    assert main(["controls", str(script)]) == 2
