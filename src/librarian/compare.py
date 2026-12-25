"""What is there now, beside what a write puts there.

The approval page shows a write as it will be sent. Where the entry says how to read
what the write replaces (`Operation.compare`), this module works out the read to make
and, from its answer, a row for each thing the write carries: its name, its size now and
its size after. Sizes, not contents: enough to see that a file of two thousand lines is
about to become one line.

Nothing here talks to an API. The service makes the read, as a read, when an approver
opens the page; the agent that asked for the write is not shown the answer.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field
from typing import Any, cast

from librarian.registry.models import Comparison

MAX_ROWS = 200
_SLOT = re.compile(r"^\{([A-Za-z0-9_.\-]+)\}$")


@dataclass
class Row:
    name: str
    now: int | None  # bytes; None: not there now
    after: int | None  # bytes; None: this request does not say (it comes from elsewhere)
    lines: int | None = None  # of the text the write carries, where it is text
    gone: bool = False  # the write takes it away


@dataclass
class Compared:
    """What the page shows for one write: the rows, or why there are none."""

    read: str
    rows: list[Row] = field(default_factory=list[Row])
    more: int = 0  # things beyond MAX_ROWS
    note: str = ""  # why nothing could be compared, or what the rows leave out


def _at(node: Any, path: str) -> Any:
    """The value at a dotted path of fields, or None."""
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = cast(dict[str, Any], node).get(part)
    return node


def _null_at(node: Any, path: str) -> bool:
    """Whether the field at a dotted path is there and null."""
    *above, last = path.split(".")
    for part in above:
        if not isinstance(node, dict):
            return False
        node = cast(dict[str, Any], node).get(part)
    if not isinstance(node, dict):
        return False
    fields = cast(dict[str, Any], node)
    return last in fields and fields[last] is None


def read_args(compare: Comparison, args: dict[str, Any], body: Any) -> dict[str, Any] | str:
    """The arguments of the read, from the write. A text instead: what is not known yet."""
    found: dict[str, Any] = {}
    for name, template in compare.args.items():
        slot = _SLOT.match(template)
        if slot is None:
            found[name] = template
            continue
        source = slot.group(1)
        value = _at(body, source[5:]) if source.startswith("body.") else args.get(source)
        if not isinstance(value, str | int | float) or isinstance(value, bool):
            return (
                f"`{source}` of this write is not a value that is known yet (it comes from "
                "an earlier step, or is not given), so what is there now cannot be read"
            )
        found[name] = value
    return found


def _things(node: Any, path: str | None) -> list[dict[str, Any]] | None:
    """The things at a path: a list of objects, or the one object when no path is given."""
    found = node if path is None else _at(node, path)
    if path is None:
        return [cast(dict[str, Any], found)] if isinstance(found, dict) else None
    if not isinstance(found, list):
        return None
    return [cast(dict[str, Any], item) for item in cast(list[Any], found) if isinstance(item, dict)]


def _size(value: Any, encoding: str = "text") -> tuple[int | None, int | None]:
    """(bytes, lines) of a size given as a number, or of a text; (None, None) otherwise."""
    if isinstance(value, bool):
        return None, None
    if isinstance(value, int | float):
        return int(value), None
    if isinstance(value, dict):
        # An upload the write names (`librarian.uploads`): bound, it says its own size.
        named = cast(dict[str, Any], value)
        size, lines = named.get("bytes"), named.get("lines")
        if "$upload" in named and isinstance(size, int):
            return size, lines if isinstance(lines, int) else None
        return None, None
    if not isinstance(value, str):
        return None, None
    if encoding == "base64":
        try:
            return len(base64.b64decode(value, validate=False)), None
        except (binascii.Error, ValueError):
            return None, None
    return len(value.encode("utf-8")), value.count("\n") + (0 if value.endswith("\n") else 1)


def rows(compare: Comparison, body: Any, answer: Any) -> Compared:
    """A row for each thing the write carries, matched with what the read answered."""
    result = Compared(read=compare.read)
    carried = _things(body, compare.items)
    there = _things(answer, compare.now)
    if carried is None:
        result.note = "the body of this write is not in the form the entry's `compare` names"
        return result
    if there is None:
        result.note = "the read did not answer in the form the entry's `compare` names"
        return result
    by_name: dict[str, dict[str, Any]] = {}
    if compare.key is not None:
        for thing in there:
            name = _at(thing, compare.key)
            if isinstance(name, str | int):
                by_name.setdefault(str(name), thing)
    for number, thing in enumerate(carried):
        if number >= MAX_ROWS:
            result.more = len(carried) - MAX_ROWS
            break
        if compare.key is None:
            name, current = "", there[0] if there else None
        else:
            named = _at(thing, compare.key)
            name = str(named) if isinstance(named, str | int) else f"(item {number + 1})"
            current = by_name.get(name)
        now, _ = _size(_at(current, compare.size_now)) if current is not None else (None, None)
        after, lines = _size(_at(thing, compare.size), compare.encoding)
        gone = compare.gone is not None and _null_at(thing, compare.gone)
        result.rows.append(Row(name=name, now=now, after=after, lines=lines, gone=gone))
    return result
