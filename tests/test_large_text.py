"""A text too large to hand over whole: read by its lines, found by its words, or fetched
into a file by code.

One file of 700 kB stopped an agent that had every permission it needed: the answer did not
fit a tool result, the refusal told it to select fields that a text does not have, and
nothing on record said so. These tests are that agent's ways out, each run the way an agent
runs it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from mcp.server.mcpserver import Context
from pydantic import ValidationError

from librarian import mcp_server
from librarian.audit import AuditEvent, MemoryAuditSink
from librarian.calls import CallRequest
from librarian.console import _activity_rows  # pyright: ignore[reportPrivateUsage]
from librarian.executor import NOT_A_TEXT
from librarian.registry.models import ApiEntry
from librarian.secrets import FileSecretStore
from librarian.service import Librarian
from librarian.shaping import (
    FIND_LINES,
    LINE_CHARS,
    PART_BYTES,
    describe_text,
    largest_text,
    text_lines,
    text_part,
)
from tests.conftest import Router
from tests.surfaces import KEYS, a2a_read, mcp_at, served

RAW = "application/vnd.github.raw"
API = "https://code.example.test"
SCRIPTS = Path(__file__).parent.parent / "skills" / "librarian"
# A file's path with a space and a quote in it: it has to survive a shell command.
PATH = "docs/it's a big file.txt"
CODE: dict[str, Any] = {
    "id": "code",
    "name": "Code Host",
    "base_url": API,
    "status": "verified",
    "auth": {"type": "bearer", "secret_ref": "code/read"},
    "operations": [
        {
            "id": "repos_get-content",
            "method": "GET",
            "path": "/repos/{owner}/{repo}/contents/{path}",
            "access": "read",
            "parameters": [
                {"name": "owner", "in": "path"},
                {"name": "repo", "in": "path"},
                {"name": "path", "in": "path", "allow_slash": True},
                {"name": "ref", "in": "query"},
            ],
        },
        {"id": "meta_get", "method": "GET", "path": "/meta", "access": "read"},
    ],
}
FILE = {
    "api": "code",
    "operation": "repos_get-content",
    "args": {"owner": "acme", "repo": "payments", "path": PATH},
    "accept": RAW,
}


def big_text(lines: int = 20_000) -> str:
    """A source file of some 700 kB: a line of code to a line, a few of them marked."""
    rows = [
        f"def handler_{n}(order):  # {'REFUND' if n % 1000 == 7 else 'charge'} {n:06d}"
        for n in range(1, lines + 1)
    ]
    return "\n".join(rows) + "\n"


TEXT = big_text()


@pytest.fixture
async def code(librarian: Librarian, router: Router, secrets_store: FileSecretStore) -> None:
    await librarian.registry.save(ApiEntry.model_validate(CODE))
    await secrets_store.put("code/read", "r3ad-key-0123456789")
    there = f"{API}/repos/acme/payments/contents/" + PATH.replace(" ", "%20").replace("'", "%27")
    router.add(
        "GET", there, lambda r: httpx.Response(200, text=TEXT, headers={"content-type": RAW})
    )


@pytest.fixture
async def base(librarian: Librarian, code: None) -> AsyncIterator[str]:
    """A served librarian that knows the code host: the address an agent reaches it at.
    (A test opens its own session with `mcp_at`: one cannot be kept open by a fixture.)"""
    async with served(librarian, ()) as address:
        yield address


def sent_to(address: str) -> str:
    """How a command of a `too_large` answer ends, for an agent that reached librarian
    at `address`: the sandbox's own address for librarian where it has one, else that."""
    return f'"${{LIBRARIAN_URL:-{address}}}/v1/raw"'


KEY = '"Authorization: Bearer ${LIBRARIAN_KEY:-set-by-the-platform}"'


def told(result: Any) -> dict[str, Any]:
    assert not result.is_error, result.content
    return cast(dict[str, Any], result.structured_content)


# -- the lines of a text --------------------------------------------------------------


def test_lines_are_counted_as_an_editor_counts_them() -> None:
    assert text_lines("a\nb\n") == ["a", "b"]
    assert text_lines("a\nb") == ["a", "b"]  # no line feed at the end: still a line
    assert text_lines("a\r\nb\r\n") == ["a", "b"]  # a carriage return is not the line's
    assert text_lines("a\n\nb\n") == ["a", "", "b"]
    assert text_lines("") == []
    # Only a line feed ends a line: what `str.splitlines` also splits at does not, or the
    # numbers would not be the ones `grep -n` and an editor give.
    assert text_lines("a\x0cb\u2028c\n") == ["a\x0cb\u2028c"]


def test_the_lines_asked_for_are_handed_over_as_they_are() -> None:
    data, part = text_part(TEXT, [3, 5])
    assert data == "\n".join(TEXT.split("\n")[2:5])
    assert part.lines == (3, 5) and part.next_line == 6 and part.note is None
    assert (part.total_lines, part.total_bytes) == (20_000, len(TEXT.encode()))
    assert part.sha256 == hashlib.sha256(TEXT.encode()).hexdigest()
    assert part.find is None and part.found is None
    # To the end, and past it.
    data, part = text_part(TEXT, [19_999, 30_000])
    assert data.count("\n") == 1 and part.lines == (19_999, 20_000) and part.next_line is None
    data, part = text_part(TEXT, [20_001])
    assert data == "" and part.lines is None
    assert part.note == "The text has 20,000 lines: there is no line 20,001."


def test_a_text_is_read_whole_by_going_on_where_each_part_ends() -> None:
    """What an agent with no shell does with a text of any size: it is told where each
    part ends, and the parts together are the text."""
    read: list[str] = []
    line: int | None = 1
    parts = 0
    while line is not None:
        data, part = text_part(TEXT, [line])
        assert len(data.encode()) <= PART_BYTES and part.lines is not None
        assert part.lines[0] == line
        if part.next_line is not None:
            assert f"Go on with `lines: [{part.next_line}]`" in (part.note or "")
        read.append(data)
        line = part.next_line
        parts += 1
    assert "\n".join(read) + "\n" == TEXT
    assert parts == len(TEXT.encode()) // PART_BYTES + 1
    # A smaller budget: more parts, the same text.
    small: list[str] = []
    line = 1
    while line is not None:
        data, part = text_part(TEXT, [line], budget=3_000)
        small.append(data)
        line = part.next_line
    assert "\n".join(small) + "\n" == TEXT and len(small) > 200


def test_fewer_lines_than_asked_for_says_so_and_a_long_line_is_cut() -> None:
    data, part = text_part(TEXT, [1, 5_000])
    assert part.lines is not None and part.lines[1] < 5_000
    given = part.lines[1]
    assert part.note is not None
    assert part.note.startswith(f"Lines 1 to {given:,} of the 5,000 asked for: one part holds")
    assert part.next_line == given + 1
    # One line of a megabyte (a script made small, a document on one line): its beginning,
    # and what it is. It is handed over however small the budget is.
    wide = "x" * 1_000_000
    data, part = text_part(f"first\n{wide}\nlast\n", [2], budget=10)
    assert data.startswith("x" * LINE_CHARS + " … [cut: this line has 1,000,000 characters]")
    assert part.lines == (2, 2) and part.next_line == 3
    assert "Line 2 is longer than 2,000 characters and cut there" in (part.note or "")
    assert len(data) < LINE_CHARS + 100


def test_find_gives_the_lines_that_contain_a_text_with_their_numbers() -> None:
    data, part = text_part(TEXT, None, "refund")  # letters in either case
    rows = data.split("\n")
    assert len(rows) == 20 and rows[0] == "7: def handler_7(order):  # REFUND 000007"
    assert rows[1].startswith("1007: ") and rows[-1].startswith("19007: ")
    assert (part.find, part.found, part.shown) == ("refund", 20, 20)
    assert part.lines == (1, 20_000) and part.next_line is None and part.note is None
    # Among some lines only.
    data, part = text_part(TEXT, [2_000, 4_999], "REFUND")
    assert [row.split(":")[0] for row in data.split("\n")] == ["2007", "3007", "4007"]
    assert part.lines == (2_000, 4_999) and part.found == 3
    # Nothing found is an answer too.
    data, part = text_part(TEXT, None, "no such thing")
    assert data == "" and (part.found, part.shown) == (0, 0)
    assert part.note == "No line of the text contains it (letters in either case)."
    data, part = text_part(TEXT, [1, 6], "refund")
    assert part.note == "No line of lines 1 to 6 contains it (letters in either case)."


def test_more_matches_than_one_answer_lists_are_reached_by_going_on() -> None:
    seen: list[int] = []
    line: int | None = 1
    answers = 0
    while line is not None:
        data, part = text_part(TEXT, [line], "charge")
        numbers = [int(row.split(":")[0]) for row in data.split("\n")]
        assert len(numbers) <= FIND_LINES and part.found is not None
        if part.next_line is not None:
            assert part.shown == FIND_LINES and numbers[-1] + 1 == part.next_line
            assert f"`lines: [{part.next_line}]` and the same `find`" in (part.note or "")
        seen += numbers
        line = part.next_line
        answers += 1
        if answers > 3:
            break
    assert seen[:3] == [1, 2, 3] and 7 not in seen  # line 7 says REFUND
    assert len(seen) == 4 * FIND_LINES and seen == sorted(set(seen))
    # A match deep in a long line is shown with what is around it.
    wide = "a" * 5_000 + " NEEDLE " + "b" * 5_000
    data, part = text_part(f"{wide}\n", None, "needle")
    assert data.startswith("1: … ") and data.endswith(" …") and " NEEDLE " in data
    assert len(data) < 400


def test_a_text_that_was_not_read_to_its_end_says_so() -> None:
    _, part = text_part("a\nb\n", [1, 2], incomplete=True)
    assert part.note == (
        "Only the first 4 bytes of the answer were read: what follows them is not here."
    )


def test_what_a_request_may_ask_of_a_text() -> None:
    def ask(**more: Any) -> CallRequest:
        return CallRequest(api="code", operation="meta_get", **more)

    assert ask().lines == [] and ask().find is None and ask().part_bytes == PART_BYTES
    assert ask(lines=[5]).lines == [5] and ask(lines=[5, 5]).lines == [5, 5]
    assert ask(find="").find is None and ask(find="  ").find is None
    assert ask(find=" two words ").find == " two words "
    for wrong in ([0], [-1, 4], [9, 2], [1, 2, 3]):
        with pytest.raises(ValidationError):
            ask(lines=wrong)
    with pytest.raises(ValidationError, match="without a line break"):
        ask(find="a\nb")
    with pytest.raises(ValidationError):
        ask(part_bytes=PART_BYTES + 1)


def test_where_most_of_an_answer_is() -> None:
    data = {"name": "a.txt", "content": "x" * 900, "links": [{"self": "u" * 30}, {"git": "g"}]}
    assert largest_text(data) == ("content", 900)
    assert largest_text([{"a": {"b": "zz"}}, {"a": {"b": "zzzz"}}]) == ("a.b", 4)
    assert largest_text({"n": 1, "ok": True}) == ("", 0)
    assert describe_text("ab\nc\n") == {"bytes": 5, "lines": 2, "longest_line": 2}


# -- over MCP -------------------------------------------------------------------------


async def test_a_text_too_large_says_how_to_get_it_and_is_on_record(
    librarian: Librarian, audit: MemoryAuditSink, base: str
) -> None:
    async with mcp_at(base) as session:
        large = told(await session.call_tool("execute", FILE))
        size = len(TEXT.encode())
        assert (large["status"], large["data"], large["status_code"]) == ("too_large", None, 200)
        assert large["outline"] == f"text of {size:,} bytes in 20,000 lines"
        said = large["message"]
        assert said.startswith(
            f"The answer is one text of {size:,} bytes in 20,000 lines: too large"
        )
        assert "the limit is 1,000,000" in said and "`select` does not apply to a text" in said
        assert "`lines: [1, 400]`" in said and '`find: "words"`' in said
        # What did not help the agent this was written for is not said to it again.
        assert "name the fields you need" not in said and "fewer pages" not in said
        assert "part" not in large and large["provenance"]["operation"] == "repos_get-content"

        # All of it, for an agent with a shell: the request as it has to be sent, and the
        # command that sends it, with the address librarian is reached at.
        assert said.endswith("To have all of it in a file, where you have a shell, see `download`.")
        download = large["download"]
        assert download["request"] == FILE
        assert download["command"].startswith(f"wget -q -O FILE --header {KEY} --post-data '")
        assert download["or_with_curl"].startswith(f"curl -fsS -o FILE -H {KEY} -d '")
        assert download["command"].endswith(sent_to(base)) and download["or_with_curl"].endswith(
            sent_to(base)
        )
        assert "the API's own address is not open to you" in download["note"]
        assert "sh download.sh '<request, as JSON>' FILE" in download["note"]

        # On record as what it is, with where it was asked for: found by a search.
        [event] = [e for e in audit.events if e.event == "too_large"]
        assert (event.caller, event.api, event.operation) == (
            "agent-a",
            "code",
            "repos_get-content",
        )
        assert event.status_code == 200 and event.bytes is None
        assert event.extra["kind"] == "text" and event.extra["accept"] == RAW
        assert event.extra["limit"] == 1_000_000 and event.extra["sent_bytes"] > 2 * size
        assert event.extra["url"].startswith(f"{API}/repos/acme/payments/contents/docs/")
        assert "was not handed over" in (event.detail or "")
        assert f"{event.extra['sent_bytes']:,} bytes as sent" in (event.detail or "")
        assert "r3ad-key" not in event.model_dump_json()
        # The read itself is on record as before, and the console shows the other as a failure.
        assert [e.status_code for e in audit.events if e.event == "call"] == [200]
        row = _activity_rows([event])
        assert "<td class=bad>Answer too large</td>" in row and "was not handed over" in row


async def test_an_agent_reads_the_part_it_needs(base: str) -> None:
    async with mcp_at(base) as session:
        rows = TEXT.split("\n")
        some = told(await session.call_tool("execute", {**FILE, "lines": [401, 800]}))
        assert some["status"] == "ok" and some["data"] == "\n".join(rows[400:800])
        assert some["part"] == {
            "lines": [401, 800],
            "total_lines": 20_000,
            "total_bytes": len(TEXT.encode()),
            "sha256": hashlib.sha256(TEXT.encode()).hexdigest(),
            "next_line": 801,
        }
        found = told(await session.call_tool("execute", {**FILE, "find": "refund 012007"}))
        assert found["status"] == "ok"
        assert found["data"] == "12007: def handler_12007(order):  # REFUND 012007"
        assert (found["part"]["found"], found["part"]["shown"]) == (1, 1)
        assert found["part"]["lines"] == [1, 20_000] and found["part"]["find"] == "refund 012007"
        # Then what is around it.
        near = told(await session.call_tool("execute", {**FILE, "lines": [12_005, 12_009]}))
        assert near["data"].split("\n")[2] == rows[12_006]
        # An argument left empty is an argument not used: the whole answer, which is too large.
        unused = told(await session.call_tool("execute", {**FILE, "lines": [], "find": ""}))
        assert unused["status"] == "too_large"
        refused = await session.call_tool("execute", {**FILE, "lines": [9, 2]})
        assert refused.is_error and "the first line before the last" in str(refused.content)


async def test_every_part_fits_whatever_the_text_is_made_of(
    librarian: Librarian, router: Router, base: str
) -> None:
    """A tool result carries the text twice, written as JSON once and then twice. Quotes,
    backslashes and control characters grow several times over on that way, so a part is
    sized for the worst of them: asked to go on, an agent always gets a part, never
    `too_large` again."""
    async with mcp_at(base) as session:
        nasty = "".join(
            ('"\\' * 40 if n % 3 == 0 else "\x01\x02\x1f" * 30 if n % 3 == 1 else "é√" * 40) + "\n"
            for n in range(4_000)
        )
        router.add(
            "GET",
            f"{API}/meta",
            lambda r: httpx.Response(200, text=nasty, headers={"content-type": "text/plain"}),
        )
        read = {"api": "code", "operation": "meta_get", "accept": "text/plain"}
        for limit in (1_000_000, 120_000, 40_000):
            librarian.settings.mcp_max_result_bytes = limit
            whole = told(await session.call_tool("execute", read))
            assert whole["status"] == "too_large", limit
            got: list[str] = []
            line: int | None = 1
            largest = 0
            while line is not None:
                answer = told(await session.call_tool("execute", {**read, "lines": [line]}))
                assert answer["status"] == "ok", (limit, line, answer.get("message"))
                largest = max(largest, mcp_server.sent_bytes(answer))
                got.append(answer["data"])
                line = answer["part"].get("next_line")
            assert "\n".join(got) + "\n" == nasty, limit
            assert largest <= limit, (limit, largest)
            # Not sized so small that reading is no use: the parts use the room there is.
            assert largest > limit // 30 or limit == 1_000_000, (limit, largest)
        assert (
            mcp_server.part_bytes(0) == PART_BYTES
            and mcp_server.part_bytes(1_000_000) == PART_BYTES
        )
        assert mcp_server.part_bytes(40_000) == (40_000 - 6_000) // 13
        assert mcp_server.part_bytes(100) == 1  # no room at all: still a line at a time


async def test_an_answer_with_fields_is_told_what_it_was_told_and_where_its_size_is(
    librarian: Librarian, router: Router, audit: MemoryAuditSink, base: str
) -> None:
    async with mcp_at(base) as session:
        encoded = "QUJD" * 250_000
        there = f"{API}/repos/acme/payments/contents/big.bin"
        router.add(
            "GET",
            there,
            lambda r: httpx.Response(
                200, json={"name": "big.bin", "encoding": "base64", "content": encoded}
            ),
        )
        call = {
            "api": "code",
            "operation": "repos_get-content",
            "args": {"owner": "acme", "repo": "payments", "path": "big.bin"},
        }
        large = told(await session.call_tool("execute", call))
        assert large["status"] == "too_large"
        assert large["outline"] == {
            "name": "text",
            "encoding": "text",
            "content": "text of 1,000,000 characters",
        }
        said = large["message"]
        assert "name the fields you need in `select`" in said
        assert "Most of it is one text, `content` (1,000,000 characters)" in said
        assert "`accept`" in said and "`lines` and `find`" in said and "see `download`" in said
        assert large["download"]["request"] == call
        assert large["download"]["command"].endswith(sent_to(base))
        assert [e.extra["kind"] for e in audit.events if e.event == "too_large"] == ["json"]
        # Without the one field it fits, as the message says.
        rest = told(await session.call_tool("execute", {**call, "select": ["name", "encoding"]}))
        assert rest["status"] == "ok" and rest["data"] == {"name": "big.bin", "encoding": "base64"}
        # `lines` of an answer that has fields: handed over as it is, and told why.
        asked = told(
            await session.call_tool("execute", {**call, "select": ["name"], "lines": [1, 5]})
        )
        assert asked["status"] == "ok" and asked["data"] == {"name": "big.bin"}
        assert asked["warnings"] == [NOT_A_TEXT] and "part" not in asked


async def test_what_an_api_refused_with_is_handed_over_whole(router: Router, base: str) -> None:
    async with mcp_at(base) as session:
        router.add(
            "GET",
            f"{API}/meta",
            lambda r: httpx.Response(404, text="no such thing\nlook elsewhere\n"),
        )
        read = {"api": "code", "operation": "meta_get", "accept": "text/plain", "lines": [2, 2]}
        answer = told(await session.call_tool("execute", read))
        assert (answer["ok"], answer["status_code"]) == (False, 404)
        assert answer["data"] == "no such thing\nlook elsewhere\n" and "part" not in answer


async def test_a_refusal_too_large_is_told_by_its_beginning(
    router: Router, audit: MemoryAuditSink, base: str
) -> None:
    """A page of an error, by the megabyte: the agent is not sent to read it by lines,
    which leave a refusal whole and would bring the same answer again."""
    page = "<html><title>503 Service Unavailable</title>" + "<p>try later</p>\n" * 60_000
    router.add("GET", f"{API}/meta", lambda r: httpx.Response(503, text=page))
    read = {"api": "code", "operation": "meta_get", "accept": "text/html"}
    async with mcp_at(base) as session:
        for more in ({}, {"lines": [1, 5]}, {"find": "try"}):
            large = told(await session.call_tool("execute", {**read, **more}))
            assert (large["status"], large["ok"], large["status_code"]) == ("too_large", False, 503)
            assert large["message"].startswith("The API answered HTTP 503, and what it answered")
            assert "`begins` is how it starts." in large["message"]
            assert large["begins"] == page[:2_000] and large["data"] is None
            assert "`lines" not in large["message"] and "download" not in large
    assert [e.status_code for e in audit.events if e.event == "too_large"] == [503, 503, 503]


async def test_no_file_is_offered_where_downloads_are_off_or_the_answer_is_several_pages(
    librarian: Librarian, base: str
) -> None:
    async with mcp_at(base) as session:
        librarian.settings.files.download_max_bytes = 0
        large = told(await session.call_tool("execute", FILE))
        assert large["status"] == "too_large" and "download" not in large
        assert "`download`" not in large["message"] and "`lines: [1, 400]`" in large["message"]
        librarian.settings.files.download_max_bytes = 50_000_000
        large = told(await session.call_tool("execute", FILE))
        assert large["download"]["command"].endswith(sent_to(base))
        # Several pages are not one answer, and a raw download is one: no command for them.
        paged = told(await session.call_tool("execute", {**FILE, "max_pages": 3}))
        assert paged["status"] == "too_large" and "download" not in paged
        assert "`download`" not in paged["message"]


async def test_the_address_is_the_one_the_agent_reached_librarian_at(
    librarian: Librarian, base: str
) -> None:
    """A sandbox on a platform that signs an agent's requests reaches librarian by one
    exact name: the one its tools are set up with. Its DNS knows no other, so an address
    from librarian's own configuration (the Service's short name) would be no use to it."""
    librarian.settings.a2a_url = "http://librarian.librarian.svc:8080"  # what a chart sets
    async with mcp_at(base) as session:
        large = told(await session.call_tool("execute", FILE))
    assert large["download"]["command"].endswith(sent_to(base))
    assert large["download"]["or_with_curl"].endswith(sent_to(base))
    assert "librarian.librarian.svc" not in str(large)
    # As on Agent Substrate: the tools are set up with the Service's full name and its
    # port, the name arrives without the port, and the address has both again.
    full = "librarian.librarian.svc.cluster.local"
    async with mcp_at(base, {"Host": full}) as session:
        large = told(await session.call_tool("execute", FILE))
    assert large["download"]["command"].endswith(sent_to(f"http://{full}:8080"))
    # A gateway in front that calls librarian by another name says which name it was
    # called by, and code beside the agent goes the same way as the agent's tools.
    async with mcp_at(base, {"X-Forwarded-Host": "gateway.agents.example:3000"}) as session:
        large = told(await session.call_tool("execute", FILE))
    assert large["download"]["command"].endswith(sent_to("http://gateway.agents.example:3000"))


def test_only_a_host_is_repeated_as_the_address(librarian: Librarian) -> None:
    def came_to(
        netloc: str, scheme: str = "http", forwarded: str | None = None, **more: str
    ) -> str | None:
        url = SimpleNamespace(netloc=netloc, scheme=scheme)
        headers = {"x-forwarded-host": forwarded} if forwarded is not None else {}
        headers.update({f"x-forwarded-{name}": value for name, value in more.items()})
        request = SimpleNamespace(url=url, headers=headers)
        ctx = SimpleNamespace(request_context=SimpleNamespace(request=request))
        return mcp_server._address(cast(Context, ctx), librarian)  # pyright: ignore[reportPrivateUsage]

    assert came_to("librarian.librarian:8080") == "http://librarian.librarian:8080"
    assert came_to("gw.example.com", "https") == "https://gw.example.com"
    assert came_to("[::1]:8080") == "http://[::1]:8080"
    odd = ("a b", "a;rm -rf x", "a/b", "$(id)", "a'b", 'a"b', "a`id`", "", "x" * 300, "h:99999999")
    for name in odd:
        assert came_to(name) is None, name
        # What a gateway says it was called by is held to the same, and is not passed
        # over for the other name when it is not a host.
        if name:
            assert came_to("librarian:8080", forwarded=name) is None, name
    assert came_to("librarian:8080", "file") is None
    assert came_to("10.0.0.7:8080", forwarded="gw.example.com:3000, inner") == (
        "http://gw.example.com:3000"
    )
    assert came_to("librarian:8080", forwarded="") == "http://librarian:8080"
    # A gateway says the scheme and the port it was called with beside the name.
    assert came_to("10.0.0.7:8080", forwarded="gw.example.com", proto="https") == (
        "https://gw.example.com"
    )
    assert came_to("10.0.0.7:8080", forwarded="gw.example.com", proto="https", port="8443") == (
        "https://gw.example.com:8443"
    )
    assert came_to("10.0.0.7:8080", forwarded="gw.example.com", proto="gopher", port="0") == (
        "http://gw.example.com"
    )
    assert came_to("librarian", port="99999999") == "http://librarian"
    assert came_to("librarian:80") == "http://librarian"  # the usual port is not written


def test_a_port_dropped_on_the_way_is_put_back_for_the_same_service(librarian: Librarian) -> None:
    """Seen on kagent with Agent Substrate: the agent's tools are set up with
    `librarian.librarian.svc.cluster.local:8080`, its gateway passes the name on without
    the port, and from the sandbox only the name with the port is let through (the name
    alone and the Service's short name are both answered 403). The chart writes the
    short name and the port as `a2a_url`: the port is taken from there, the name is not."""

    def came_to(netloc: str, scheme: str = "http") -> str | None:
        request = SimpleNamespace(url=SimpleNamespace(netloc=netloc, scheme=scheme), headers={})
        ctx = SimpleNamespace(request_context=SimpleNamespace(request=request))
        return mcp_server._address(cast(Context, ctx), librarian)  # pyright: ignore[reportPrivateUsage]

    full = "librarian.librarian.svc.cluster.local"
    librarian.settings.a2a_url = "http://librarian.librarian.svc:8080"
    assert came_to(full) == f"http://{full}:8080"
    assert came_to(f"{full}:8080") == f"http://{full}:8080"
    assert came_to("librarian.librarian.svc") == "http://librarian.librarian.svc:8080"
    assert came_to(f"{full}:9090") == f"http://{full}:9090"  # a port that is said counts
    # Another name is another way in: nothing of the configured address is lent to it.
    assert came_to("gateway.agents.example") == "http://gateway.agents.example"
    assert came_to("librarian.librarian.svc.evil.example.") == (
        "http://librarian.librarian.svc.evil.example.:8080"
    )  # a name under the same one is taken for the same: the caller named it for itself
    assert came_to("mylibrarian.librarian.svc.cluster.local") == (
        "http://mylibrarian.librarian.svc.cluster.local"
    )
    # Where the address for agents is behind TLS on a port of its own.
    librarian.settings.a2a_url = "https://librarian.example.com:8443/"
    assert came_to("librarian.example.com") == "https://librarian.example.com:8443"
    assert came_to("LIBRARIAN.example.com") == "https://LIBRARIAN.example.com:8443"
    librarian.settings.a2a_url = None
    assert came_to(full) == f"http://{full}"
    no_http = SimpleNamespace(request_context=SimpleNamespace(request=None))
    assert mcp_server._address(cast(Context, no_http), librarian) is None  # pyright: ignore[reportPrivateUsage]


# -- the other ways in ----------------------------------------------------------------


async def test_the_same_two_arguments_over_a2a(
    librarian: Librarian, router: Router, code: None
) -> None:
    asked = {k: v for k, v in FILE.items() if k not in ("api", "operation")}
    reply = await a2a_read(librarian, **{**FILE, **asked, "lines": [7, 8]})
    assert reply.state == "completed", reply.raw
    assert reply.data["data"] == "\n".join(TEXT.split("\n")[6:8])
    assert reply.data["part"]["lines"] == [7, 8] and reply.data["part"]["total_lines"] == 20_000
    reply = await a2a_read(librarian, **{**FILE, **asked, "find": "REFUND 000007"})
    assert reply.data["data"].startswith("7: def handler_7(order)")
    assert reply.data["part"]["found"] == 1
    # A whole answer says nothing of parts, as before.
    router.add("GET", f"{API}/meta", lambda r: httpx.Response(200, json={"version": "3"}))
    reply = await a2a_read(librarian, api="code", operation="meta_get")
    assert reply.state == "completed", reply.raw
    assert reply.data["data"] == {"version": "3"} and "part" not in reply.data


async def test_a_raw_download_is_the_whole_answer(librarian: Librarian, code: None) -> None:
    async with (
        served(librarian, ()) as base,
        httpx.AsyncClient(base_url=base, headers={"Authorization": "Bearer key-a"}) as http,
    ):
        for more in ({"lines": [1, 5]}, {"find": "refund"}):
            refused = await http.post("/v1/raw", json={**FILE, **more})
            assert refused.status_code == 400
            assert "`lines` and `find` do not apply here" in refused.json()["error"]
        whole = await http.post("/v1/raw", json=FILE)
        assert whole.status_code == 200 and whole.content == TEXT.encode()


async def _sh(command: str, *args: str, **env: str) -> tuple[int, str]:
    import asyncio

    process = await asyncio.create_subprocess_exec(
        "sh",
        "-c",
        command,
        "sh",
        *args,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/nonexistent", **env},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    said, _ = await asyncio.wait_for(process.communicate(), 120)
    return process.returncode or 0, said.decode()


async def _run_as_given(run: str, out: Path, **env: str) -> tuple[int, str]:
    """Run a command of an answer as an agent would: the file's name put in the place of
    FILE, nothing else touched. The agent has a key here (where a platform signs its
    requests it has none, and needs none)."""
    assert run.count(" FILE ") == 1, run
    command = run.replace(" FILE ", ' "$1" ')
    return await _sh(command, str(out), LIBRARIAN_KEY=KEYS["agent-a"], **env)


@pytest.mark.skipif(shutil.which("wget") is None, reason="the command needs wget")
async def test_the_command_the_answer_gives_gets_the_file(base: str, tmp_path: Path) -> None:
    """The agent is given a command, not a description of one: run as it stands, with a
    file's name put in, it leaves the whole text in that file. The request in it holds a
    path with a space and a quote. No script of ours is needed for it."""
    async with mcp_at(base) as session:
        large = told(await session.call_tool("execute", FILE))
        out = tmp_path / "big file.txt"
        code, said = await _run_as_given(large["download"]["command"], out)
        assert code == 0, said
        assert out.read_bytes() == TEXT.encode()
        if shutil.which("curl") is not None:
            other = tmp_path / "other.txt"
            code, said = await _run_as_given(large["download"]["or_with_curl"], other)
            assert code == 0, said
            assert other.read_bytes() == TEXT.encode()
        # With the skill: its script and the request, as the note says. It names what
        # it got, and from where.
        third = tmp_path / "third.txt"
        code, said = await _sh(
            'sh "$1" "$2" "$3"',
            str(SCRIPTS / "download.sh"),
            json.dumps(large["download"]["request"]),
            str(third),
            LIBRARIAN_URL=base,
            LIBRARIAN_KEY=KEYS["agent-a"],
        )
        assert code == 0, said
        assert third.read_bytes() == TEXT.encode()
        assert f"{len(TEXT.encode())} bytes in {third}" in said

    # A sandbox that is told its own address for librarian (`LIBRARIAN_URL`) uses that
    # one: the address in the command is for a sandbox that was told nothing.
    elsewhere = {"X-Forwarded-Host": "127.0.0.1:9"}  # nothing listens there
    async with mcp_at(base, elsewhere) as session:
        large = told(await session.call_tool("execute", FILE))
        assert large["download"]["command"].endswith(sent_to("http://127.0.0.1:9"))
        lost = tmp_path / "lost.txt"
        code, said = await _run_as_given(large["download"]["command"], lost)
        assert code != 0 and (not lost.exists() or lost.read_bytes() == b"")
        found = tmp_path / "found.txt"
        code, said = await _run_as_given(large["download"]["command"], found, LIBRARIAN_URL=base)
        assert code == 0, said
        assert found.read_bytes() == TEXT.encode()

    # What librarian refuses is a failure of the command, not a file of its words.
    async with mcp_at(base) as session:
        large = told(await session.call_tool("execute", FILE))
        refused = tmp_path / "refused.txt"
        code, said = await _sh(
            large["download"]["command"].replace(" FILE ", ' "$1" '),
            str(refused),
            LIBRARIAN_KEY="no",
        )
        assert code != 0 and (not refused.exists() or refused.read_bytes() == b"")


def test_an_event_this_console_does_not_know_is_still_shown() -> None:
    row = _activity_rows([AuditEvent(event="something_new", caller="agent-a")])
    assert "Something new" in row and "class=bad" not in row
