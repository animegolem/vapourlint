"""One way to parse a script."""

from __future__ import annotations

import ast
import re
import warnings

NEWLINE = re.compile(r"\r\n|\r|\n")


def split_lines(source: str) -> list[str]:
    """The script's lines as Python numbers them. ``str.splitlines`` also splits at form feeds and U+2028, which Python does not."""
    return NEWLINE.split(source)


def parse(source: str, filename: str = "<script>") -> ast.Module:
    """Parse without printing Python's own SyntaxWarnings: they describe the script, not VapourLint's findings."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source, filename=filename)
