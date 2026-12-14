"""Hints: what a parameter takes, where that never moves.

A plugin declares the type of each parameter and nothing more. So a slider cannot
know where its scale starts, and a check cannot know that an ``int`` means off or
on. For VapourSynth's own functions those facts are fixed, and this table holds them.

A hint says one of these about a parameter:

- ``least`` and ``most``: the function refuses every value below ``least`` and
  every value above ``most``, whatever the clip and the other arguments are;
- ``above``: it refuses that value and every value below it;
- ``flag``: it reads the parameter as off (0) or on (any other number).

So a scale that ends at a hint leaves out no value the function could use, and a
check in place of a flag's number loses nothing.

An end holds wherever the function reads the parameter. Two rows have a case where
it does not: AssumeFPS given ``src`` takes its rate from that clip and does not look
at ``fpsden``, and Levels does not look at the ``gamma`` of a plane it is not told to
process. There any number is taken, and none does anything.

A hint never says that a value is taken. BoxBlur refuses a radius of 0 only while
the other radius is 0 too, and a crop's limit is the width of its clip. No table
holds limits like those: they are found by trying.

What is left out:

- a limit that a scale from 0 already keeps, such as a border that must not be
  negative;
- a limit that is far past any value a hand would set: BoxBlur's radius must be
  less than 30000, and that is no end for a scale;
- every function that is not VapourSynth's own. A row is written from the
  function's source and tried against the function itself, and neither can be
  done here for a plugin that is not at hand.

Each row was read from the source of VapourSynth R81, and each flag is also what
its documentation says. The file each comes from is named beside it.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Hint:
    least: float | None = None
    most: float | None = None
    above: float | None = None
    flag: bool = False

    def to_json(self) -> dict[str, float | bool | None]:
        return {"least": self.least, "most": self.most, "above": self.above, "flag": self.flag}

    def words(self) -> str:
        """The hint as the text listing says it: ``0 to 1``, ``from 1``, ``above 0``, ``flag``."""
        if self.flag:
            return "flag"
        if self.above is not None:
            return f"above {self.above:g}"
        if self.least is not None and self.most is not None:
            return f"{self.least:g} to {self.most:g}"
        return f"from {self.least:g}" if self.least is not None else f"up to {self.most:g}"


FLAG = Hint(flag=True)

# textfilter.cpp: "alignment must be between 1 and 9", "scale must be a positive integer".
_TEXT = {"alignment": Hint(least=1, most=9), "scale": Hint(least=1)}
# vsresize.cpp reads both sizes as unsigned, so a number below 0 is "out of range", and a clip
# of no width or no height is no clip. The two flags are what resize.rst says they are.
_RESIZE = {"width": Hint(least=1), "height": Hint(least=1), "approximate_gamma": FLAG, "chromatic_adaptation": FLAG}

HINTS: dict[str, dict[str, Hint]] = {
    # simplefilters.cpp: fpsDen < 1 || fpsNum < 1 is "invalid framerate specified".
    "std.AssumeFPS": {"fpsnum": Hint(least=1), "fpsden": Hint(least=1)},
    # averageframesfilter.cpp: "scale must be a positive number"; scenechange is read with !!.
    "std.AverageFrames": {"scale": Hint(above=0), "scenechange": FLAG},
    # simplefilters.cpp: width <= 0, height <= 0 and numFrames <= 0 are each invalid; keep is
    # read with !!, and varsize and varformat by whether they are 0.
    "std.BlankClip": {"width": Hint(least=1), "height": Hint(least=1), "length": Hint(least=1), "keep": FLAG, "varsize": FLAG, "varformat": FLAG},
    # genericfilters.cpp: saturate is read with !!.
    "std.Convolution": {"saturate": FLAG},
    # simplefilters.cpp, cropVerify: "negative/zero cropping dimensions not allowed".
    "std.CropAbs": {"width": Hint(least=1), "height": Hint(least=1)},
    # simplefilters.cpp: tff is read with !!.
    "std.DoubleWeave": {"tff": FLAG},
    # reorderfilters.cpp: all three are read with !!.
    "std.Interleave": {"extend": FLAG, "mismatch": FLAG, "modify_duration": FLAG},
    # genericfilters.cpp: gamma <= 0 is "gamma must be finite and positive".
    "std.Levels": {"gamma": Hint(above=0)},
    # lutfilters.cpp: floatout is read with !!.
    "std.Lut": {"floatout": FLAG},
    "std.Lut2": {"floatout": FLAG},
    # mergefilters.cpp: both are read with !!.
    "std.MaskedMerge": {"first_plane": FLAG, "premultiplied": FLAG},
    # mergefilters.cpp: "weights must be between 0 and 1".
    "std.Merge": {"weight": Hint(least=0, most=1)},
    # simplefilters.cpp: plane < 0 || plane >= numPlanes is invalid, and no format has more than three.
    "std.PlaneStats": {"plane": Hint(least=0, most=2)},
    # reorderfilters.cpp: cycle <= 1 is an "invalid cycle size"; modify_duration is read with !!.
    "std.SelectEvery": {"cycle": Hint(least=2), "modify_duration": FLAG},
    # simplefilters.cpp: both are read with !!.
    "std.SeparateFields": {"tff": FLAG, "modify_duration": FLAG},
    # simplefilters.cpp: "value must be 0, 1 or 2".
    "std.SetFieldBased": {"value": Hint(least=0, most=2)},
    # reorderfilters.cpp: mismatch is read with !!.
    "std.Splice": {"mismatch": FLAG},
    # reorderfilters.cpp: "invalid length specified (less than 1)".
    "std.Trim": {"length": Hint(least=1)},
    **{f"text.{name}": _TEXT for name in ("ClipInfo", "CoreInfo", "FrameNum", "FrameProps", "Text")},
    **{f"resize.{name}": _RESIZE for name in ("Bicubic", "Bilinear", "Lanczos", "Point", "Spline16", "Spline36", "Spline64")},
    # vsresize.cpp: Bob hands tff to SeparateFields, and it has no size of its own to set.
    "resize.Bob": {"tff": FLAG, "approximate_gamma": FLAG, "chromatic_adaptation": FLAG},
}


def hint(function: str | None, parameter: str | None) -> Hint | None:
    """The hint for a parameter of a function named as the listing names it (``std.Merge``)."""
    if function is None or parameter is None:
        return None
    return HINTS.get(function, {}).get(parameter)
