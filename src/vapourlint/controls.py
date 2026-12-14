"""The controls listing: every adjustable argument in a script, and exactly where it is.

Nothing is executed. The listing is what a slider, a number field or an agent
needs in order to change one value in the text and nothing else.

Listed calls:

- every plugin call (``core.std.Crop(...)``; ``clip.std.Crop(...)`` when a catalog
  is supplied). With a catalog each argument has its parameter's name and type,
  and the parameters the call leaves out are listed too. An argument whose
  parameter has a hint (``hints.py``: where its values start and end, or that it
  is a flag) carries it;
- every other call that has at least one literal argument, except Python's
  builtins. Most steps in real scripts are helper calls (``haf.QTGMC(...)``), and
  nothing is known about their parameters except what the call says.

Each argument is one of four kinds:

- ``literal``: a number, string, ``True``/``False`` or ``None``, with its value;
- ``list``: a list or tuple of literals, with its values. Its items may
  themselves be such lists, one level deep (``[(100, 240), 500]``);
- ``name``: a plain variable. ``set_line`` is the top-level line that last
  assigned it, when that is certain (straight-line module code only);
- ``expression``: anything else. It is listed and cannot be adjusted in place.

An argument written ``*args`` or ``**opts`` is listed by the expression after
the stars, and ``unpack`` says which stars it had. Such a call has no ``unset``
and no ``insert``: what it already supplies cannot be known from the text, and
a name written twice is an error when the script runs.

Positions: lines and columns count from 1, columns count characters, and a
span's end is exclusive. ``insert`` says where a new ``name=value`` goes and what
to write before it.

A call's ``id`` is its place in this listing and means nothing for another
version of the text. Its ``key`` (callee, assignment target, and order among
calls sharing both) stays the same when a value changes or an argument is added.
"""

from __future__ import annotations

import ast
import builtins
import io
import tokenize
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from .hints import HINTS, Hint
from .manifest import call_sites, where
from .parsing import parse, split_lines

if TYPE_CHECKING:
    from .catalog import Catalog, Function

SCHEMA = 1
MAX_SOURCE = 4 * 1024 * 1024  # characters
MAX_CALLS = 10_000
MAX_WRITTEN = 80  # characters of a callee's spelling; a longer one keeps its end
MAX_NESTING = 2  # a list of lists of literals, as in replace_ranges(a, b, [(100, 240)]); deeper is an expression
POSITIONS = "lines and columns count from 1; columns count characters; a span's end is exclusive"
BUILTINS = frozenset(dir(builtins))
COMPOUND = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.TryStar, ast.Match)
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
SKIPPED_TOKENS = {tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT}

Kind = Literal["literal", "list", "name", "expression"]


@dataclass(frozen=True)
class Span:
    line: int
    column: int
    end_line: int
    end_column: int

    def to_json(self) -> list[int]:
        return [self.line, self.column, self.end_line, self.end_column]


@dataclass(frozen=True)
class Argument:
    name: str | None  # the parameter it fills, when known
    position: int | None  # its place among the positional arguments; None for a keyword
    kind: Kind
    value: Any  # for "literal" and "list"
    text: str  # as written
    span: Span
    type: str | None = None  # from the catalog, in VapourSynth's words: int, float, data, vnode ...
    array: bool | None = None
    optional: bool | None = None
    set_line: int | None = None  # for "name"
    unpack: Literal["*", "**"] | None = None  # the stars before it; text and span are the expression after them
    hint: Hint | None = None  # what the parameter takes, where that is known and never moves

    def to_json(self) -> dict[str, Any]:
        data = {"name": self.name, "position": self.position, "kind": self.kind, "value": self.value, "text": self.text,
                "span": self.span.to_json(), "type": self.type, "array": self.array, "optional": self.optional,
                "unpack": self.unpack, "hint": self.hint.to_json() if self.hint else None}  # fmt: skip
        if self.kind == "name":
            data["set_line"] = self.set_line
        return data


@dataclass(frozen=True)
class Unset:
    name: str
    type: str
    array: bool
    optional: bool


@dataclass(frozen=True)
class Callee:
    kind: Literal["plugin", "python"]
    name: str | None  # "std.Crop"; for a helper, its dotted name through the script's imports, when it has one
    written: str  # as the script spells it
    form: Literal["core", "method"] | None  # plugin calls only


@dataclass(frozen=True)
class Insert:
    line: int
    column: int
    prefix: str  # what to write before the new "name=value"


@dataclass(frozen=True)
class CallEntry:
    id: int
    key: str
    callee: Callee
    span: Span
    statement: Span
    target: str | None  # the name the statement assigns, when it is a plain one
    top_level: bool  # a simple statement of the module, not under if/for/with or inside a def
    receiver: Argument | None  # the clip of a method-form plugin call
    arguments: tuple[Argument, ...]
    unset: tuple[Unset, ...] | None  # None: not known (no catalog entry, or *args / **kwargs)
    insert: Insert | None

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "key": self.key,
            "callee": vars(self.callee),
            "span": self.span.to_json(),
            "statement": {"span": self.statement.to_json(), "target": self.target, "top_level": self.top_level},
            "receiver": self.receiver.to_json() if self.receiver else None,
            "arguments": [a.to_json() for a in self.arguments],
            "unset": [vars(u) for u in self.unset] if self.unset is not None else None,
            "insert": vars(self.insert) if self.insert else None,
        }


@dataclass(frozen=True)
class Listing:
    calls: list[CallEntry]
    truncated: bool  # more than MAX_CALLS calls: the rest are left out
    vapoursynth: int | None

    def to_json(self, script: str) -> dict[str, Any]:
        from . import __version__

        return {
            "vapourlint": __version__,
            "schema": SCHEMA,
            "script": script,
            "positions": POSITIONS,
            "vapoursynth": self.vapoursynth,
            "truncated": self.truncated,
            "calls": [c.to_json() for c in self.calls],
        }


def controls(source: str, filename: str = "<script>", catalog: Catalog | None = None) -> Listing:
    """List the calls of one script. Raises SyntaxError for invalid Python, ValueError for an oversized script."""
    if len(source) > MAX_SOURCE:
        raise ValueError(f"{filename} is larger than {MAX_SOURCE} characters")
    tree = parse(source, filename)
    text = _Text(source)
    plugin = {site.where: site for site in call_sites(source, filename, catalog)}
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    imports, bound = _names(tree)
    nodes = sorted((n for n in ast.walk(tree) if isinstance(n, ast.Call)), key=lambda n: (n.lineno, n.col_offset))

    # First pass: decide what is listed, so that name lookups are done once per statement.
    chosen: list[tuple[ast.Call, ast.stmt, bool]] = []
    for node in nodes:
        if where(node) not in plugin and not _helper_worth_listing(node, bound):
            continue
        statement = node
        while not isinstance(statement, ast.stmt):
            statement = parents[statement]
        top_level = parents[statement] is tree and not isinstance(statement, (*COMPOUND, *SCOPES))
        chosen.append((node, statement, top_level))
    truncated = len(chosen) > MAX_CALLS
    chosen = chosen[:MAX_CALLS]
    set_lines = _set_lines(tree, {id(statement) for _, statement, top_level in chosen if top_level})
    inserts = _insert_points(text, [node for node, _, _ in chosen])

    calls: list[CallEntry] = []
    seen: dict[tuple[str, str], int] = {}
    for node, statement, top_level in chosen:
        site = plugin.get(where(node))
        function = catalog.get(site.call.namespace, site.call.function) if site and catalog else None
        lookup = set_lines.get(id(statement), {}) if top_level else {}
        written = _written(node.func)
        if site:
            callee = Callee("plugin", site.call.name, written, site.call.form)
        else:
            callee = Callee("python", _through_imports(node.func, imports), written, None)
        method = bool(site) and site.call.form == "method"
        receiver = None
        if method:
            first = function.params[0] if function and function.params else None
            receiver = _argument(node.func.value.value, first.python_name if first else None, None, first, text, lookup)  # type: ignore[union-attr]
        # A helper can be spelled like a plugin's function (a module named std): only a plugin call has hints.
        arguments = _arguments(node, function, 1 if method else 0, text, lookup, HINTS.get(site.call.name, {}) if site else {})
        target = _target(statement)
        label = callee.name or callee.written
        ordinal = seen.get((label, target or ""), 0)
        seen[(label, target or "")] = ordinal + 1
        calls.append(
            CallEntry(
                id=len(calls),
                key=f"{label}/{target or ''}/{ordinal}",
                callee=callee,
                span=text.span(node),
                statement=text.span(statement),
                target=target,
                top_level=top_level,
                receiver=receiver,
                arguments=arguments,
                unset=_unset(node, function, receiver, arguments),
                insert=None if _unpacks(node) else inserts.get(id(node)),
            )
        )
    return Listing(calls, truncated, catalog.vapoursynth if catalog else None)


class _Text:
    """The script as lines, with the AST's byte offsets turned into character columns."""

    def __init__(self, source: str) -> None:
        self.lines = split_lines(source)
        self._encoded: dict[int, bytes] = {}

    def characters(self, line: int, offset: int) -> int:
        """How many characters come before byte ``offset`` on ``line``."""
        if line not in self._encoded:
            self._encoded[line] = self.lines[line - 1].encode()
        return len(self._encoded[line][:offset].decode(errors="replace"))

    def span(self, node: ast.AST) -> Span:
        assert node.end_lineno is not None and node.end_col_offset is not None  # type: ignore[attr-defined]
        return Span(
            node.lineno,  # type: ignore[attr-defined]
            self.characters(node.lineno, node.col_offset) + 1,  # type: ignore[attr-defined]
            node.end_lineno,  # type: ignore[attr-defined]
            self.characters(node.end_lineno, node.end_col_offset) + 1,  # type: ignore[attr-defined]
        )

    def cut(self, span: Span) -> str:
        if span.line == span.end_line:
            return self.lines[span.line - 1][span.column - 1 : span.end_column - 1]
        first, last = self.lines[span.line - 1][span.column - 1 :], self.lines[span.end_line - 1][: span.end_column - 1]
        return "\n".join([first, *self.lines[span.line : span.end_line - 1], last])


def _names(tree: ast.Module) -> tuple[dict[str, str], set[str]]:
    """Names bound to imports (name -> dotted origin), and every name the script binds itself."""
    imports: dict[str, str] = {}
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                imports[name] = alias.name if alias.asname else name
                bound.add(name)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                name = alias.asname or alias.name
                bound.add(name)
                if node.level == 0 and node.module and alias.name != "*":
                    imports[name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
    return imports, bound


def _helper_worth_listing(node: ast.Call, bound: set[str]) -> bool:
    func = node.func
    if isinstance(func, ast.Name) and func.id in BUILTINS and func.id not in bound:
        return False
    values = [*node.args, *(k.value for k in node.keywords)]
    return any(_literal(value) is not None for value in values)


def _literal(node: ast.expr, depth: int = 0) -> tuple[Kind, Any] | None:
    if isinstance(node, ast.Constant):
        return ("literal", node.value) if node.value is None or type(node.value) in (int, float, str, bool) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        inner = node.operand
        if isinstance(inner, ast.Constant) and type(inner.value) in (int, float):
            return "literal", -inner.value if isinstance(node.op, ast.USub) else inner.value
        return None
    if isinstance(node, (ast.List, ast.Tuple)) and depth < MAX_NESTING:
        items = [_literal(item, depth + 1) for item in node.elts]
        if all(item is not None for item in items):
            return "list", [item[1] for item in items]  # type: ignore[index]
    return None


def _as_lists(value: Any) -> Any:
    return [_as_lists(item) for item in value] if isinstance(value, (list, tuple)) else value


def _unpacks(node: ast.Call) -> bool:
    return any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords)


def _argument(
    node: ast.expr, name: str | None, position: int | None, param: Any, text: _Text, lookup: dict[str, int | None],
    unpack: Literal["*", "**"] | None = None, hint: Hint | None = None,
) -> Argument:  # fmt: skip
    span = text.span(node)
    written = text.cut(span)
    literal = _literal(node)
    kind: Kind = literal[0] if literal else "name" if isinstance(node, ast.Name) else "expression"
    # The span is what an edit will replace, so the text under it is checked against the node a second way.
    if literal:
        read_back = ast.literal_eval(f"({written}\n)")  # in parentheses: a literal may span lines
        assert _as_lists(read_back) == literal[1], (written, literal[1])
    elif isinstance(node, ast.Name):
        assert written == node.id, (written, node.id)
    else:
        assert written and written == written.strip(), written
    return Argument(
        name=name,
        position=position,
        kind=kind,
        value=literal[1] if literal else None,
        text=written,
        span=span,
        type=param.type if param else None,
        array=param.array if param else None,
        optional=param.optional if param else None,
        set_line=lookup.get(node.id) if isinstance(node, ast.Name) else None,
        unpack=unpack,
        hint=hint,
    )


def _arguments(
    node: ast.Call, function: Function | None, offset: int, text: _Text, lookup: dict[str, int | None], hints: dict[str, Hint],
) -> tuple[Argument, ...]:  # fmt: skip
    """The call's arguments. ``hints`` are those of the function called, by parameter."""
    found: list[Argument] = []
    certain = True  # positions mean nothing after *args
    for index, value in enumerate(node.args):
        if isinstance(value, ast.Starred):
            certain = False
            found.append(_argument(value.value, None, None, None, text, lookup, "*"))
            continue
        params = function.params if function and certain else ()
        param = params[index + offset] if index + offset < len(params) else None
        name = param.python_name if param else None
        found.append(_argument(value, name, index, param, text, lookup, hint=hints.get(name) if name else None))
    for keyword in node.keywords:
        if keyword.arg is None:  # **kwargs
            found.append(_argument(keyword.value, None, None, None, text, lookup, "**"))
            continue
        param = function.param(keyword.arg) if function else None
        found.append(_argument(keyword.value, keyword.arg, None, param, text, lookup, hint=hints.get(keyword.arg)))
    return tuple(found)


def _unset(node: ast.Call, function: Function | None, receiver: Argument | None, arguments: tuple[Argument, ...]) -> tuple[Unset, ...] | None:
    if function is None or _unpacks(node):
        return None
    supplied = {a.name for a in arguments if a.name} | ({receiver.name} if receiver else set())
    return tuple(Unset(p.python_name, p.type, p.array, p.optional) for p in function.params if p.python_name not in supplied)


def _target(statement: ast.stmt) -> str | None:
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
        return statement.targets[0].id
    if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
        return statement.target.id
    return None


def _dotted(func: ast.expr) -> list[str] | None:
    parts: list[str] = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if not isinstance(func, ast.Name):
        return None
    return [func.id, *reversed(parts)]


def _written(func: ast.expr) -> str:
    """The callee as the script spells it, with the arguments of any call inside it left out.

    ``a.b(2).c`` is written ``a.b(…).c``, so a value changed inside it does not change the name.
    """
    parts: list[str] = []
    node: ast.expr | None = func
    while node is not None:
        if isinstance(node, ast.Attribute):
            parts.append("." + node.attr)
            node = node.value
        elif isinstance(node, ast.Call):
            parts.append("(…)")
            node = node.func
        elif isinstance(node, ast.Subscript):
            parts.append("[…]")
            node = node.value
        else:
            parts.append(node.id if isinstance(node, ast.Name) else "…")
            node = None
    written = "".join(reversed(parts))
    return written if len(written) <= MAX_WRITTEN else "…" + written[-(MAX_WRITTEN - 1) :]


def _through_imports(func: ast.expr, imports: dict[str, str]) -> str | None:
    parts = _dotted(func)
    if not parts or parts[0] not in imports:
        return None
    return ".".join([imports[parts[0]], *parts[1:]])


def _stores(node: ast.AST) -> set[str]:
    """Names a statement binds in the module's scope."""
    found: set[str] = set()
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.Name) and isinstance(current.ctx, (ast.Store, ast.Del)):
            found.add(current.id)
        elif isinstance(current, (ast.Import, ast.ImportFrom)):
            found.update(a.asname or a.name.split(".")[0] for a in current.names)
        elif isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.add(current.name)
            continue  # its body is another scope
        elif isinstance(current, ast.ExceptHandler) and current.name:
            found.add(current.name)
        elif isinstance(current, SCOPES):
            continue
        stack.extend(ast.iter_child_nodes(current))
    return found


def _set_lines(tree: ast.Module, wanted: set[int]) -> dict[int, dict[str, int | None]]:
    """For each wanted top-level statement: the line that last assigned each name it reads, when that is certain."""
    moved_by_global = {name for node in ast.walk(tree) if isinstance(node, ast.Global) for name in node.names}
    lines: dict[str, int | None] = {}
    result: dict[int, dict[str, int | None]] = {}
    for statement in tree.body:
        if id(statement) in wanted:
            reads = {n.id for n in ast.walk(statement) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
            result[id(statement)] = {name: lines.get(name) for name in reads if name not in moved_by_global}
        uncertain = isinstance(statement, COMPOUND)
        for name in _stores(statement):
            lines[name] = None if uncertain else statement.lineno
    return result


def _insert_points(text: _Text, nodes: list[ast.Call]) -> dict[int, Insert]:
    """Where a new argument goes in each call: after its last token, comments and line ends aside."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO("\n".join(text.lines)).readline))
    except (tokenize.TokenError, SyntaxError):
        return {}
    closers = {token.start: index for index, token in enumerate(tokens) if token.type == tokenize.OP and token.string == ")"}
    points: dict[int, Insert] = {}
    for node in nodes:
        assert node.end_lineno is not None and node.end_col_offset is not None
        index = closers.get((node.end_lineno, text.characters(node.end_lineno, node.end_col_offset) - 1))
        if index is None:
            continue
        index -= 1
        while index >= 0 and tokens[index].type in SKIPPED_TOKENS:
            index -= 1
        if index < 0:
            continue
        last = tokens[index]
        prefix = "" if last.string == "(" else " " if last.string == "," else ", "
        points[id(node)] = Insert(last.end[0], last.end[1] + 1, prefix)
    return points
