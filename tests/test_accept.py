"""`accept`: a caller asks an API for another form of the answer than JSON.

GitHub answers a file as JSON with its content base64-encoded, which a model cannot read,
and as plain text when asked with `Accept: application/vnd.github.raw`. The media type
belongs to the call, not to the registry entry (an entry learned from a spec is rewritten
when the spec changes), so `execute` takes it as an argument.

What has to hold: nothing but one media type gets into the header; exactly one Accept
header is sent; the answer is treated like any other, so the credential never comes back
in it; and a form the caller chose teaches librarian nothing about the API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from librarian.audit import MemoryAuditSink
from librarian.calls import Caller, CallRequest
from librarian.observations import SHAPE_MISMATCH_LIMIT
from librarian.registry.models import Parameter
from librarian.secrets import FileSecretStore
from librarian.service import Librarian
from tests.conftest import BASE, Router

CALLER = Caller(agent="agent-a", principal="kim")
RAW = "application/vnd.github.raw"
ROOT = Path(__file__).parent.parent
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x10\x00\x00\x00\x10" + bytes(range(256)) * 4


@pytest.fixture(autouse=True)
async def tracker_secret(secrets_store: FileSecretStore) -> None:
    await secrets_store.put("tracker/readonly", "s3cret-token-0123456789")


def whoami(**more: Any) -> CallRequest:
    return CallRequest(api="tracker", operation="whoami", **more)


@pytest.mark.parametrize(
    "media_type",
    [
        RAW,
        "application/vnd.github.raw+json",
        "application/vnd.github.v3.diff",
        "text/plain",
        "text/plain; charset=utf-8",
        "application/json;as=Table;v=v1;g=meta.k8s.io",
        "*/*",
    ],
)
def test_a_media_type_can_be_asked_for(media_type: str) -> None:
    assert whoami(accept=media_type).accept == media_type


@pytest.mark.parametrize(
    "not_one",
    [
        "text/plain\r\nX-Injected: 1",
        "text/plain\nAuthorization: Bearer other",
        "text/plain\x00",
        "text/plain, application/json",  # one type, not a list of them
        'text/plain; note="a, b"',
        "text/plain; charset",
        "text",
        "text/",
        "/plain",
        "text/pl ain",
        "tëxt/plain",
        "text/plain;",
        "x" * 150 + "/" + "y" * 150,  # longer than any real one
    ],
    ids=lambda value: repr(value)[:24],
)
def test_nothing_but_one_media_type_gets_into_the_header(not_one: str) -> None:
    with pytest.raises(ValidationError):
        whoami(accept=not_one)


def test_an_empty_accept_is_none_given() -> None:
    """Models fill in arguments they do not use, with "" as often as with nothing."""
    assert whoami(accept="").accept is None
    assert whoami(accept="   ").accept is None
    assert whoami(accept=None).accept is None
    assert whoami(accept=f" {RAW} ").accept == RAW


async def test_a_read_asks_for_json_unless_the_caller_asks_for_another_form(
    librarian: Librarian, router: Router
) -> None:
    router.add("GET", f"{BASE}/v1/me", lambda r: httpx.Response(200, json={"login": "kim"}))
    await librarian.executor.execute(whoami(), CALLER)
    await librarian.executor.execute(whoami(accept=RAW), CALLER)
    plain, asked = router.requests
    assert plain.headers.get_list("accept") == ["application/json"]
    assert asked.headers.get_list("accept") == [RAW]
    assert asked.headers["authorization"] == plain.headers["authorization"]  # nothing else differs


async def test_the_answer_in_another_form_comes_back_as_its_text(
    librarian: Librarian, router: Router
) -> None:
    source = "def main() -> None:\n    print('héllo')\n"
    router.add(
        "GET",
        f"{BASE}/v1/me",
        lambda r: httpx.Response(
            200, content=source.encode(), headers={"content-type": f"{RAW}; charset=utf-8"}
        ),
    )
    result = await librarian.executor.execute(whoami(accept=RAW), CALLER)
    assert result.ok and result.data == source
    assert result.content_type == f"{RAW}; charset=utf-8"
    # Fields cannot be chosen from text: asking for some changes nothing.
    chosen = await librarian.executor.execute(whoami(accept=RAW, select=["name"]), CALLER)
    assert chosen.data == source


async def test_an_answer_that_says_it_is_json_is_read_as_json_in_any_form(
    librarian: Librarian, router: Router
) -> None:
    """GitHub's `raw+json` answers a `.json` file with a content type that says JSON:
    the file then arrives as data, and `select` works on it. Its text is what `raw` gives."""
    router.add(
        "GET",
        f"{BASE}/v1/me",
        lambda r: httpx.Response(
            200,
            content=b'{"name": "librarian", "version": "1"}',
            headers={"content-type": "application/vnd.github.raw+json; charset=utf-8"},
        ),
    )
    result = await librarian.executor.execute(
        whoami(accept="application/vnd.github.raw+json", select=["name"]), CALLER
    )
    assert result.data == {"name": "librarian"}


async def test_the_credential_does_not_come_back_in_an_answer_of_another_form(
    librarian: Librarian, router: Router, audit: MemoryAuditSink
) -> None:
    router.add(
        "GET",
        f"{BASE}/v1/me",
        lambda r: httpx.Response(
            200, text=f"you sent {r.headers['authorization']}", headers={"content-type": RAW}
        ),
    )
    result = await librarian.executor.execute(whoami(accept=RAW), CALLER)
    assert isinstance(result.data, str) and result.data.startswith("you sent ")
    assert "s3cret" not in result.model_dump_json()
    assert "s3cret" not in audit.events[-1].model_dump_json()


async def test_one_accept_header_is_sent_whatever_the_operation_declares(
    librarian: Librarian, router: Router
) -> None:
    """An API's description may declare the header as an argument of its own, in any
    case. That one replaces the default; what the caller asks for with `accept`
    replaces both. Two Accept headers are never sent."""
    entry = librarian.registry.get("tracker")
    assert entry is not None
    declared = [
        op.model_copy(
            update={
                "parameters": [
                    *op.parameters,
                    Parameter.model_validate({"name": "accept", "in": "header"}),
                ]
            }
        )
        if op.id == "whoami"
        else op
        for op in entry.operations
    ]
    await librarian.registry.save(entry.model_copy(update={"operations": declared}))
    librarian.registry.load()
    router.add("GET", f"{BASE}/v1/me", lambda r: httpx.Response(200, json={}))

    await librarian.executor.execute(whoami(), CALLER)
    await librarian.executor.execute(whoami(args={"accept": "text/csv"}), CALLER)
    await librarian.executor.execute(whoami(args={"accept": "text/csv"}, accept=RAW), CALLER)
    sent = [request.headers.get_list("accept") for request in router.requests]
    assert sent == [["application/json"], ["text/csv"], [RAW]]


async def test_a_form_the_caller_chose_is_not_learned_as_what_the_operation_answers(
    librarian: Librarian, router: Router
) -> None:
    entry = librarian.registry.get("tracker")
    assert entry is not None
    op = entry.operation("whoami")
    assert op is not None
    usual = {"login": "kim", "id": 7, "teams": [{"name": "payments"}]}
    other = {"columnDefinitions": [{"name": "Name"}], "rows": [{"cells": ["kim"]}]}

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=other if request.headers["accept"] != "application/json" else usual
        )

    router.add("GET", f"{BASE}/v1/me", answer)
    table = "application/json;as=Table;v=v1;g=meta.k8s.io"

    # Asked for first in another form: the call succeeded, and that is all that is noted.
    await librarian.executor.execute(whoami(accept=table), CALLER)
    seen = librarian.observations.get(entry, op)
    assert seen is not None and seen.confirmed_at is not None and not seen.shape

    await librarian.executor.execute(whoami(), CALLER)
    seen = librarian.observations.get(entry, op)
    assert seen is not None
    baseline = list(seen.shape or [])
    assert "login" in baseline

    # Asked for in another form as often as would make a change of the API: nothing is
    # counted against the operation, and nothing is reported to its owners.
    for _ in range(SHAPE_MISMATCH_LIMIT + 1):
        result = await librarian.executor.execute(whoami(accept=table), CALLER)
        assert result.data == other
    seen = librarian.observations.get(entry, op)
    assert seen is not None
    assert (seen.shape, seen.shape_mismatches, seen.reported) == (baseline, 0, [])
    assert librarian.observations.warnings(entry, op) == []


async def test_the_audit_record_says_which_form_was_asked_for(
    librarian: Librarian, router: Router, audit: MemoryAuditSink
) -> None:
    router.add("GET", f"{BASE}/v1/me", lambda r: httpx.Response(200, json={}))
    await librarian.executor.execute(whoami(), CALLER)
    await librarian.executor.execute(whoami(accept=RAW), CALLER)
    plain, asked = (event for event in audit.events if event.event == "call")
    assert "accept" not in plain.extra
    assert asked.extra["accept"] == RAW


async def test_an_answer_that_is_not_text_is_not_handed_over(
    librarian: Librarian, router: Router, audit: MemoryAuditSink
) -> None:
    """A model that asks for a file as it is will ask for an image sooner or later. Read
    as text it is tens of thousands of tokens of noise: it is told what it is instead."""
    router.add(
        "GET",
        f"{BASE}/v1/me",
        lambda r: httpx.Response(
            200, content=PNG, headers={"content-type": f"{RAW}; charset=utf-8"}
        ),
    )
    result = await librarian.executor.execute(whoami(accept=RAW), CALLER)
    assert result.status_code == 200 and result.data is None
    assert result.error is not None
    assert result.error.startswith(f"The answer is not text ({RAW}, {len(PNG):,} bytes)")
    assert "`accept`" in result.error
    assert "�" not in result.model_dump_json() and "IHDR" not in result.model_dump_json()
    assert audit.events[-1].bytes == len(PNG)

    # The same without `accept`, and when the answer was cut off at the size limit.
    librarian.executor.max_response_bytes = 100
    cut = await librarian.executor.execute(whoami(), CALLER)
    assert cut.data is None and cut.truncated
    assert cut.error is not None and "more than 100 bytes" in cut.error


async def test_text_is_handed_over_whatever_it_is_called(
    librarian: Librarian, router: Router
) -> None:
    """Only what holds a NUL byte counts as not text: a wrong or missing content type,
    and bytes that are not UTF-8, are passed on as text as before."""
    answers = iter(
        [
            httpx.Response(
                200, content=b"plain", headers={"content-type": "application/octet-stream"}
            ),
            httpx.Response(200, content=b"caf\xe9"),
        ]
    )
    router.add("GET", f"{BASE}/v1/me", lambda r: next(answers))
    first = await librarian.executor.execute(whoami(accept="application/octet-stream"), CALLER)
    second = await librarian.executor.execute(whoami(), CALLER)
    assert (first.data, first.error) == ("plain", None)
    assert (second.data, second.error) == ("caf�", None)


def test_accept_is_said_where_people_and_agents_read_about_execute() -> None:
    readme = (ROOT / "README.md").read_text("utf-8")
    skills = readme[readme.index("\n## Skills (A2A)\n") :]
    row = next(line for line in skills.splitlines() if line.startswith("| `execute` |"))
    assert "`accept`" in row and RAW in row
    # The skill is what an agent is given to read: it has the argument as it is written.
    assert f'`"accept": "{RAW}"`' in (ROOT / "skills" / "librarian" / "SKILL.md").read_text("utf-8")
    # Whoever writes entries is told why an entry does not hold it.
    guide = (ROOT / "docs" / "registry.md").read_text("utf-8")
    section = guide[guide.index("\n## Another form than JSON\n") :].split("\n## ")[1]
    assert "`accept`" in section and "not a field of the\nentry" in section
