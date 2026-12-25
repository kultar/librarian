"""Shaping API responses: dotted paths and field selection, and the lines of a text.

Paths are dot-separated keys. Lists are traversed implicitly, so
`issues.fields.summary` picks the summary of every issue. A trailing `[]` on a
segment (`issues[].key`) is accepted for readability and means the same.

An answer that is text (a file, a diff, a log) has no fields to select. It has lines:
`text_part` hands over some of them, or the ones that contain a word, with what the
whole is, so that a text too large to hand over can still be read where it matters.
"""

from __future__ import annotations

import hashlib
from typing import Any, cast

from pydantic import BaseModel, Field

MAX_SELECT_PATHS = 50

Tree = dict[str, "Tree | None"]


def split_path(path: str) -> list[str]:
    return [part.removesuffix("[]") for part in path.strip().split(".") if part.removesuffix("[]")]


def get_path(data: Any, path: str) -> Any:
    """Follow a dotted path through dicts (lists are not traversed here)."""
    current = data
    for key in split_path(path):
        if not isinstance(current, dict):
            return None
        current = cast(dict[str, Any], current).get(key)
    return current


def set_path(data: Any, path: str, value: Any) -> Any:
    """Return a copy of `data` with `path` replaced by `value` (dicts only)."""
    keys = split_path(path)
    if not keys:
        return value
    if not isinstance(data, dict):
        return data
    copy = dict(cast(dict[str, Any], data))
    copy[keys[0]] = set_path(copy.get(keys[0]), ".".join(keys[1:]), value) if keys[1:] else value
    return copy


def _tree(paths: list[str]) -> Tree:
    root: Tree = {}
    for path in paths:
        node = root
        keys = split_path(path)
        for i, key in enumerate(keys):
            last = i == len(keys) - 1
            if last:
                node[key] = None  # select everything below
            else:
                child = node.get(key, {})
                if child is None:  # an ancestor is already fully selected
                    break
                node[key] = child
                node = child
    return root


def _apply(data: Any, tree: Tree | None) -> Any:
    if tree is None:
        return data
    if isinstance(data, list):
        return [_apply(item, tree) for item in cast(list[Any], data)]
    if isinstance(data, dict):
        source = cast(dict[str, Any], data)
        return {key: _apply(source[key], sub) for key, sub in tree.items() if key in source}
    return data


def select(data: Any, paths: list[str]) -> Any:
    """Keep only the selected paths. An empty selection returns the data unchanged."""
    if not paths:
        return data
    return _apply(data, _tree(paths))


OUTLINE_FIELDS = 40  # of one object: an outline has to stay small itself


def _fields(count: int) -> str:
    return f"{count} field" if count == 1 else f"{count} fields"


def outline(data: Any, depth: int = 4) -> Any:
    """The shape of an answer without its content: the fields of an object, and of a
    list how many items it has and the shape of the first. It is what an agent needs to
    ask for less with `select`, when the answer itself is too large to hand over."""
    if isinstance(data, dict):
        fields = cast(dict[str, Any], data)
        if depth <= 0:
            return f"object with {_fields(len(fields))}"
        shown = {
            key: outline(value, depth - 1) for key, value in list(fields.items())[:OUTLINE_FIELDS]
        }
        if len(fields) > OUTLINE_FIELDS:
            shown["..."] = f"{_fields(len(fields) - OUTLINE_FIELDS)} more"
        return shown
    if isinstance(data, list):
        items = cast(list[Any], data)
        if not items:
            return "empty list"
        return {"list of": len(items), "each": outline(items[0], depth - 1)}
    if isinstance(data, str):
        return f"text of {len(data):,} characters" if len(data) > 200 else "text"
    if isinstance(data, bool):
        return "true or false"
    if isinstance(data, int | float):
        return "number"
    return "nothing" if data is None else type(data).__name__


# -- text ------------------------------------------------------------------------------

# The most text one part holds, in bytes, where the request does not say less. A part is
# for a model to read: this is some twelve thousand tokens, about a thousand lines of code.
PART_BYTES = 50_000
# The most of one line that is handed over, in characters. A line longer than this is not
# prose or code anybody reads by the line (a minified script, a document on one line).
LINE_CHARS = 2_000
# `find`: the most lines one answer lists, and the most of each.
FIND_LINES = 200
FOUND_CHARS = 300


def _unless_none(value: Any) -> bool:
    return value is None


class TextPart(BaseModel):
    """Which part of a text answer was handed over, and what the whole is."""

    # The lines handed over, first and last, counted from 1; with `find`, the lines that
    # were looked through. None where there were none (an empty text, a line past its end).
    lines: tuple[int, int] | None = Field(default=None, exclude_if=_unless_none)
    total_lines: int
    total_bytes: int
    # Of the whole text as it was read: the same in every part of one version of it.
    sha256: str
    # Where to go on from, when the text has more lines than were handed over.
    next_line: int | None = Field(default=None, exclude_if=_unless_none)
    # `find`: what was looked for, how many lines contain it, how many of those are here.
    find: str | None = Field(default=None, exclude_if=_unless_none)
    found: int | None = Field(default=None, exclude_if=_unless_none)
    shown: int | None = Field(default=None, exclude_if=_unless_none)
    # What the caller has to know about this part, in words: that it holds fewer lines
    # than were asked for, that a line was cut, that the text itself is not all there.
    note: str | None = Field(default=None, exclude_if=_unless_none)


def text_lines(text: str) -> list[str]:
    """The lines of a text as an editor counts them: ended by a line feed, the last one
    also by the end of the text. A carriage return before the line feed is not part of
    the line."""
    rows = text.split("\n")
    if rows and rows[-1] == "":
        rows.pop()
    return [row.removesuffix("\r") for row in rows]


def describe_text(text: str) -> dict[str, int]:
    """How large a text is, for telling an agent what it could not be handed whole."""
    rows = text_lines(text)
    return {
        "bytes": len(text.encode()),
        "lines": len(rows),
        "longest_line": max((len(row) for row in rows), default=0),
    }


def _numbers(lines: list[int]) -> str:
    listed = ", ".join(f"{n:,}" for n in lines[:5])
    return listed if len(lines) <= 5 else f"{listed} and {len(lines) - 5:,} more"


def _around(row: str, at: int, width: int) -> str:
    """A long line as it is shown for a match: what is around the match."""
    if len(row) <= FOUND_CHARS:
        return row
    start = max(0, min(at - FOUND_CHARS // 3, len(row) - FOUND_CHARS))
    end = min(len(row), max(start + FOUND_CHARS, at + width))
    return ("… " if start else "") + row[start:end] + (" …" if end < len(row) else "")


def text_part(
    text: str,
    lines: list[int] | None = None,
    find: str | None = None,
    budget: int = PART_BYTES,
    *,
    incomplete: bool = False,
) -> tuple[str, TextPart]:
    """Some lines of a text, and which they are.

    `lines` is `[first, last]`, or `[first]` for as many as the budget holds from there
    (none: from the first line). With `find`, the lines among them that contain it
    (letters in either case), each led by its number, as `grep -n` writes them. At least
    one line is handed over where there is one, whatever the budget. `incomplete`: the
    text is only the beginning of what the API has (the answer was cut where it was read).
    """
    rows = text_lines(text)
    total = len(rows)
    first = lines[0] if lines else 1
    last = min(lines[1], total) if lines and len(lines) > 1 else total
    notes: list[str] = []
    part = TextPart(
        total_lines=total,
        total_bytes=len(text.encode()),
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        find=find or None,
    )
    if incomplete:
        notes.append(
            f"Only the first {part.total_bytes:,} bytes of the answer were read: what "
            "follows them is not here."
        )
    if first > total:
        part.note = " ".join([f"The text has {total:,} lines: there is no line {first:,}.", *notes])
        if find:
            part.found = part.shown = 0
        return "", part

    kept: list[str] = []
    size = 0
    if find:
        needle = find.lower()
        found = 0
        last_shown = first
        full = False
        for number in range(first, last + 1):
            row = rows[number - 1]
            at = row.lower().find(needle)
            if at < 0:
                continue
            found += 1
            if full:
                continue
            line = f"{number}: {_around(row, at, len(find))}"
            cost = len(line.encode()) + 1
            if kept and (len(kept) >= FIND_LINES or size + cost > budget):
                full = True
                continue
            kept.append(line)
            size += cost
            last_shown = number
        part.lines = (first, last)
        part.found, part.shown = found, len(kept)
        if len(kept) < found:
            part.next_line = last_shown + 1
            notes.insert(
                0,
                f"These are the first {len(kept):,} of {found:,} lines that contain it. Go on "
                f"with `lines: [{last_shown + 1}]` and the same `find`, or look for something "
                "more particular.",
            )
        elif not found:
            where = "the text" if (first, last) == (1, total) else f"lines {first:,} to {last:,}"
            notes.insert(0, f"No line of {where} contains it (letters in either case).")
        part.note = " ".join(notes) or None
        return "\n".join(kept), part

    cut: list[int] = []
    given = first - 1
    for number in range(first, last + 1):
        row = rows[number - 1]
        if len(row) > LINE_CHARS:
            line = f"{row[:LINE_CHARS]} … [cut: this line has {len(row):,} characters]"
        else:
            line = row
        cost = len(line.encode()) + 1
        if kept and size + cost > budget:
            break
        if len(row) > LINE_CHARS:
            cut.append(number)
        kept.append(line)
        size += cost
        given = number
    part.lines = (first, given)
    if given < total:
        part.next_line = given + 1
    if given < last:
        asked = f" of the {last - first + 1:,} asked for" if lines and len(lines) > 1 else ""
        notes.insert(
            0,
            f"Lines {first:,} to {given:,}{asked}: one part holds about {budget:,} bytes. "
            f"Go on with `lines: [{given + 1}]`.",
        )
    if cut:
        which = "Line" if len(cut) == 1 else "Lines"
        verb = "is" if len(cut) == 1 else "are"
        notes.append(
            f"{which} {_numbers(cut)} {verb} longer than {LINE_CHARS:,} characters and "
            "cut there: the rest of such a line can only be had with the whole text."
        )
    part.note = " ".join(notes) or None
    return "\n".join(kept), part


def largest_text(data: Any, path: str = "") -> tuple[str, int]:
    """The longest text inside an answer, as the path that leads to it and its length
    in characters: where most of an answer too large to hand over usually is (a file
    that an API holds encoded in one field)."""
    best = ("", 0)
    if isinstance(data, str):
        return (path, len(data))
    if isinstance(data, dict):
        for key, value in cast(dict[str, Any], data).items():
            found = largest_text(value, f"{path}.{key}" if path else str(key))
            if found[1] > best[1]:
                best = found
    elif isinstance(data, list):
        for item in cast(list[Any], data):
            found = largest_text(item, path)
            if found[1] > best[1]:
                best = found
    return best
