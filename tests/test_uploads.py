"""Files that code hands to librarian, so that a model does not have to type them.

Until now a write's body came from a tool call, and a tool call's arguments are written by
a model. For a file that means the model types the file. Code beside the model can upload
the bytes instead, by plain HTTP and as the agent itself, and a write then names the
upload where the content goes. What the approver decides on, and what is sent, are those
bytes: bound by their hash when the write is asked for, checked against it when it goes out.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from librarian.approvals import ApprovalState, WriteApproval
from librarian.audit import MemoryAuditSink
from librarian.calls import Caller, WriteRequest
from librarian.config import CallerKey
from librarian.registry.models import ApiEntry
from librarian.server import create_app
from librarian.service import Librarian, LibrarianError, WriteRefused
from librarian.uploads import UploadError, describe, references
from librarian.web import approval_routes
from tests.conftest import Router
from tests.test_hostile_api import DATABASES, emptied, on_database
from tests.test_plans import AGENT, FORGE, FORGE_URL, WHERE, WRITE_KEY, Forge, waiting

KEY = "the-agents-key"
TEXT = b"def bill(order):\n    return order.total\n"
PNG = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0xFF, 0xFE])


@pytest.fixture
async def forge(librarian: Librarian, router: Router) -> Forge:
    """The forge of the plan tests: its entry, its keys, and the API itself."""
    api = Forge()
    for path in Forge.ANSWERS:
        router.add("POST", f"{FORGE_URL}/repos/acme/payments{path}", api.handle)
    await librarian.registry.save(ApiEntry.model_validate(FORGE))
    await librarian.secrets.put("forge/readonly", "r3ad-key-0123456789")
    await librarian.secrets.put("forge/write", WRITE_KEY)
    return api


def over_http(
    librarian: Librarian, key: str = KEY, *, others_write: bool = True
) -> httpx.AsyncClient:
    """The agents' listener, as a script in the agent's sandbox reaches it: two agents
    the configuration names, each with a key."""
    librarian.settings.callers = [
        CallerKey(
            agent=AGENT.agent,
            key_ref="librarian/keys/release-notes",
            write_apis=["forge"],
            owner=AGENT.owner,
        ),
        CallerKey(
            agent="someone-else",
            key_ref="librarian/keys/someone-else",
            write_apis=["forge"] if others_write else [],
        ),
    ]
    keys = {AGENT.agent: KEY, "someone-else": "another-key"}
    app = create_app(librarian, caller_keys=keys)
    app.state.caller_keys.update(keys)  # what starting the app does; the fixture has started it
    # In this event loop, so that what librarian starts in the background keeps running.
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://librarian",
        headers={"Authorization": f"Bearer {key}"},
    )


async def put(librarian: Librarian, data: bytes, caller: Caller = AGENT) -> str:
    kept, _ = await librarian.uploads.put(caller, data)
    return kept.id


def blob(upload: Any, **more: Any) -> WriteRequest:
    return WriteRequest(
        api="forge", operation="createBlob", args=WHERE, body={"content": upload, **more}
    )


def pages(librarian: Librarian) -> TestClient:
    return TestClient(
        Starlette(
            routes=approval_routes(
                librarian.approvals,
                librarian.settings.approvers,
                librarian.as_form,
                librarian.compared,
                librarian.uploads.content,
            )
        )
    )


# -- handing a file over -----------------------------------------------------------------------


async def test_code_uploads_a_file_as_the_agent(
    librarian: Librarian, audit: MemoryAuditSink
) -> None:
    c = over_http(librarian)
    made = await c.post("/v1/uploads", content=TEXT)
    assert made.status_code == 201, made.text
    told = made.json()
    assert told["bytes"] == len(TEXT) and told["sha256"] == hashlib.sha256(TEXT).hexdigest()
    assert told["text"] is True and made.headers["x-librarian-upload"] == told["upload"]
    kept = await librarian.uploads.known(told["upload"])
    assert kept is not None and (kept.agent, kept.lines) == (AGENT.agent, 2)
    assert await librarian.uploads.content(told["upload"]) == TEXT
    [event] = [e for e in audit.events if e.event == "upload"]
    assert (event.caller, event.bytes, event.extra["sha256"]) == (
        AGENT.agent,
        len(TEXT),
        told["sha256"],
    )
    # Bytes that are not text are kept as they are, and known as that.
    binary = (await c.post("/v1/uploads", content=PNG)).json()
    assert binary["text"] is False and binary["bytes"] == len(PNG)
    # Only an agent librarian knows may upload, and an upload has to have something in it.
    assert (
        await c.post("/v1/uploads", content=TEXT, headers={"Authorization": ""})
    ).status_code == 401
    wrong = await c.post("/v1/uploads", content=TEXT, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert (await c.post("/v1/uploads", content=b"")).status_code == 400


async def test_uploads_have_limits(librarian: Librarian) -> None:
    librarian.settings.files.upload_max_bytes = librarian.uploads.max_bytes = 100
    librarian.uploads.kept_bytes = 250
    c = over_http(librarian)
    assert (await c.post("/v1/uploads", content=b"x" * 101)).status_code == 413
    assert "100 bytes at most" in (await c.post("/v1/uploads", content=b"x" * 101)).json()["error"]
    for _ in range(2):
        assert (await c.post("/v1/uploads", content=b"x" * 100)).status_code == 201
    # What one agent has waiting is limited too; another agent has its own allowance.
    full = await c.post("/v1/uploads", content=b"x" * 100)
    assert full.status_code == 400 and "250 bytes of uploads waiting" in full.json()["error"]
    other = await c.post(
        "/v1/uploads", content=b"x", headers={"Authorization": "Bearer another-key"}
    )
    assert other.status_code == 201
    # Switched off: there is no such thing here.
    librarian.settings.files.upload_max_bytes = librarian.uploads.max_bytes = 0
    assert (await c.post("/v1/uploads", content=b"x")).status_code == 404


async def test_an_upload_may_come_base64_encoded(librarian: Librarian) -> None:
    """busybox wget, which a small sandbox image has, sends a file as a string and stops
    at its first zero byte. So the bytes may travel as base64; what is kept, counted and
    hashed is the file."""
    c = over_http(librarian)
    sent = await c.post("/v1/uploads?encoding=base64", content=base64.encodebytes(PNG * 20))
    assert sent.status_code == 201, sent.text
    told = sent.json()
    assert told["bytes"] == len(PNG) * 20 and told["text"] is False
    assert told["sha256"] == hashlib.sha256(PNG * 20).hexdigest()
    # What a script with nothing to read JSON with needs is in headers too.
    assert sent.headers["x-librarian-upload"] == told["upload"]
    assert sent.headers["x-librarian-sha256"] == told["sha256"]
    assert sent.headers["x-librarian-text"] == "false"
    assert await librarian.uploads.content(told["upload"]) == PNG * 20
    text = await c.post("/v1/uploads?encoding=base64", content=base64.b64encode(TEXT))
    assert text.json()["text"] is True and text.headers["x-librarian-text"] == "true"
    bad = await c.post("/v1/uploads?encoding=base64", content=b"this is not base64 !!")
    assert bad.status_code == 400 and "is not base64" in bad.json()["error"]
    assert (await c.post("/v1/uploads?encoding=gzip", content=b"x")).status_code == 400
    # The limit is for the file, not for how it travelled.
    librarian.settings.files.upload_max_bytes = librarian.uploads.max_bytes = 100
    fits = await c.post("/v1/uploads?encoding=base64", content=base64.encodebytes(bytes(100)))
    assert fits.status_code == 201
    over = await c.post("/v1/uploads?encoding=base64", content=base64.encodebytes(bytes(101)))
    assert over.status_code == 413 and "100 bytes at most" in over.json()["error"]
    far = await c.post("/v1/uploads?encoding=base64", content=base64.encodebytes(bytes(5000)))
    assert far.status_code == 413


async def test_a_client_that_reads_only_a_success_is_still_told(
    librarian: Librarian, forge: Forge
) -> None:
    """busybox wget stops at the status line of an answer that is not a success: the
    script behind it never sees why something was refused. Every answer of these routes
    says its status in a header, and comes as HTTP 200 where that is asked for."""
    c = over_http(librarian)
    made = await c.post("/v1/uploads", content=TEXT)
    assert made.status_code == 201 and made.headers["x-librarian-http-status"] == "201"
    refused = await c.post("/v1/uploads", content=b"")
    assert refused.status_code == 400 and refused.headers["x-librarian-http-status"] == "400"
    same = await c.post("/v1/uploads?status=200", content=b"")
    assert same.status_code == 200 and same.headers["x-librarian-http-status"] == "400"
    assert same.json() == refused.json()
    plan = await c.post("/v1/plan?status=200", content="not json")
    assert plan.status_code == 200 and plan.headers["x-librarian-http-status"] == "400"
    assert plan.json() == {"error": "the plan has to be JSON"}
    raw = await c.post("/v1/raw?status=200", json={"api": "forge", "operation": "nope"})
    assert raw.status_code == 200 and raw.headers["x-librarian-http-status"] == "403"
    assert raw.json()["error"].startswith("refused: ")
    # A success is a success either way.
    again = await c.post("/v1/uploads?status=200", content=TEXT)
    assert again.status_code == 200 and again.headers["x-librarian-http-status"] == "201"
    # A caller librarian does not know is not answered by these routes at all.
    unknown = await c.post(
        "/v1/uploads?status=200", content=TEXT, headers={"Authorization": "Bearer wrong"}
    )
    assert unknown.status_code == 401


def test_what_an_upload_is_and_where_a_body_names_one() -> None:
    assert describe("a", None, b"one\ntwo\n").lines == 2
    assert describe("a", None, b"one\ntwo").lines == 2 and describe("a", None, b"x").text
    assert describe("a", None, PNG).text is False and describe("a", None, PNG).lines is None
    assert describe("a", None, b"nul\x00inside").text is False
    body = {
        "base": "ba5e",
        "tree": [{"path": "a.py", "content": {"$upload": "1" * 32}}, {"path": "b", "sha": "f00"}],
        "more": {"deep": [{"$upload": "2" * 32, "as": "base64"}]},
    }
    assert [where for where, _ in references(body)] == ["tree[0].content", "more.deep[0]"]
    assert references({"content": "plain"}) == [] and references(None) == []


# -- a write that names an upload --------------------------------------------------------------


async def test_a_write_carries_an_uploaded_file(librarian: Librarian, forge: Forge) -> None:
    upload = await put(librarian, TEXT)
    task = asyncio.create_task(librarian.write(blob({"$upload": upload}), AGENT))
    [approval] = await waiting(librarian)
    # What is kept and shown is the reference, completed with what it stands for.
    kept = approval.request.body
    assert kept == {
        "content": {
            "$upload": upload,
            "as": "text",
            "sha256": hashlib.sha256(TEXT).hexdigest(),
            "bytes": len(TEXT),
            "lines": 2,
        }
    }
    link = librarian.approvals.link(approval).removeprefix(librarian.settings.public_url)
    c = pages(librarian)
    page = " ".join(c.get(link).text.split())
    assert "<h3>Files this write carries</h3>" in page
    assert f"<td><code>content</code></td><td>{len(TEXT)} B, 2 lines</td>" in page
    # The approver reads the file itself, from the page of the write that carries it.
    read = f"{link.split('?')[0]}/uploads/{upload}?t={link.split('t=')[1]}"
    assert f"href='{read}'>read it</a>" in page
    shown = c.get(read)
    assert shown.status_code == 200 and shown.content == TEXT
    assert shown.headers["content-type"].startswith("text/plain")
    assert shown.headers["x-content-type-options"] == "nosniff"
    assert c.get(read.replace("t=", "t=x")).status_code != 200  # the page's token, or nothing
    other = await put(librarian, b"another file")
    assert c.get(read.replace(upload, other)).status_code == 404  # only what this write names
    # Approved, the API is sent the file's text where the reference stood.
    await librarian.approvals.approve(approval.id, "leads@x.test")
    outcome = await asyncio.wait_for(task, 5)
    assert outcome.result.ok and forge.received[0][1] == {"content": TEXT.decode()}
    # And what is kept of the write is still the reference, not the file.
    assert "def bill" not in approval.model_dump_json()
    assert c.get(read).status_code != 200  # decided: the page and its files are closed


async def test_a_file_that_is_not_text_goes_in_base64(librarian: Librarian, forge: Forge) -> None:
    upload = await put(librarian, PNG)
    with pytest.raises(UploadError, match='is not text; name it with "as": "base64"'):
        await librarian._start_write(blob({"$upload": upload}), AGENT)  # pyright: ignore[reportPrivateUsage]
    request = blob({"$upload": upload, "as": "base64"}, encoding="base64")
    task = asyncio.create_task(librarian.write(request, AGENT))
    [approval] = await waiting(librarian)
    page = " ".join(
        pages(librarian)
        .get(librarian.approvals.link(approval).removeprefix(librarian.settings.public_url))
        .text.split()
    )
    assert f"<td>{len(PNG)} B, sent base64-encoded</td>" in page
    await librarian.approvals.approve(approval.id, "leads@x.test")
    await asyncio.wait_for(task, 5)
    assert forge.received[0][1] == {
        "content": base64.b64encode(PNG).decode(),
        "encoding": "base64",
    }


async def test_only_a_reference_to_ones_own_upload_is_taken(
    librarian: Librarian, forge: Forge
) -> None:
    async def refused(upload: Any, caller: Caller = AGENT) -> str:
        with pytest.raises(UploadError) as told:
            await librarian._start_write(blob(upload), caller)  # pyright: ignore[reportPrivateUsage]
        return str(told.value)

    mine = await put(librarian, TEXT)
    assert "there is no upload" in await refused({"$upload": "0" * 32})
    other = AGENT.model_copy(update={"agent": "someone-else"})
    assert "no upload" in await refused({"$upload": mine}, other)  # another agent's
    for_kim = AGENT.model_copy(update={"principal": "kim@x.test"})
    assert "was made for someone else" in await refused({"$upload": mine}, for_kim)
    # A reference may say which file it means; then that has to be the file.
    right = hashlib.sha256(TEXT).hexdigest()
    for wrong in ({"sha256": "0" * 64}, {"bytes": len(TEXT) + 1}):
        assert "is not the file this reference says it is" in await refused(
            {"$upload": mine, **wrong}
        )
    await librarian._start_write(  # pyright: ignore[reportPrivateUsage]
        blob({"$upload": mine, "sha256": right, "bytes": len(TEXT)}), AGENT
    )
    await librarian.approvals.deny(librarian.approvals.pending()[0].id, "leads@x.test")
    # A reference is written one way; anything else is said, with how.
    for wrong in ({"$upload": "short"}, {"$upload": mine, "as": "hex"}, {"$upload": mine, "x": 1}):
        said = await refused(wrong)
        assert said.startswith("content: a reference to an upload is written"), said
    assert forge.received == [] and librarian.approvals.pending() == []


async def test_what_is_sent_is_what_was_approved(librarian: Librarian, forge: Forge) -> None:
    """The approval is for these bytes. If what is kept under that name is no longer
    them, nothing is sent."""
    upload = await put(librarian, TEXT)
    task = asyncio.create_task(librarian.write(blob({"$upload": upload}), AGENT))
    [approval] = await waiting(librarian)
    kept = librarian.uploads._kept[upload]  # pyright: ignore[reportPrivateUsage]
    librarian.uploads._kept[upload] = (kept[0], b"something else", kept[2])  # pyright: ignore[reportPrivateUsage]
    await librarian.approvals.approve(approval.id, "leads@x.test")
    with pytest.raises(WriteRefused, match="is not what this write was asked with"):
        await asyncio.wait_for(task, 5)
    assert forge.received == [] and approval.state is ApprovalState.FAILED


async def test_an_upload_is_kept_for_as_long_as_its_write_can_be_approved(
    librarian: Librarian, forge: Forge
) -> None:
    librarian.uploads.keep = timedelta(seconds=0.3)
    named, loose = await put(librarian, TEXT), await put(librarian, b"never used")
    task = asyncio.create_task(librarian.write(blob({"$upload": named}), AGENT))
    [approval] = await waiting(librarian)
    await asyncio.sleep(0.5)
    # Past its time an upload cannot be named, also while it has not been cleared away.
    assert await librarian.uploads.known(loose) is None
    with pytest.raises(UploadError, match="its time ran out"):
        await librarian._start_write(blob({"$upload": loose}), AGENT)  # pyright: ignore[reportPrivateUsage]
    assert await librarian.uploads.sweep() == 1  # the one no write names
    assert await librarian.uploads.known(loose) is None
    assert await librarian.uploads.known(named) is not None
    await librarian.approvals.approve(approval.id, "leads@x.test")
    assert (await asyncio.wait_for(task, 5)).result.ok
    # An upload whose time ran out before any write named it cannot be named any more.
    with pytest.raises(UploadError, match="its time ran out"):
        await librarian._start_write(blob({"$upload": loose}), AGENT)  # pyright: ignore[reportPrivateUsage]


async def test_an_upload_sent_without_asking_is_not_kept_for_a_day(
    librarian: Librarian, forge: Forge
) -> None:
    """An agent that writes all day under a grant uploads all day. What it sent is kept
    as long again as a new upload, not for as long as an approval could have waited:
    otherwise its uploads would add up to its limit before the day is over."""
    from tests.test_plans import granted

    await granted(librarian, "createBlob")
    upload = await put(librarian, TEXT)
    made = datetime.now(UTC)
    outcome = await asyncio.wait_for(librarian.write(blob({"$upload": upload}), AGENT), 5)
    assert outcome.how == "grant" and forge.received[0][1] == {"content": TEXT.decode()}
    until = librarian.uploads._kept[upload][2]  # pyright: ignore[reportPrivateUsage]
    assert until - made < librarian.uploads.keep + timedelta(minutes=1)
    # One that waits for a person is kept for as long as that person has.
    waits = await put(librarian, b"another file\n")
    request = WriteRequest(
        api="forge",
        operation="createTree",
        args=WHERE,
        body={"tree": [{"content": {"$upload": waits}}]},
    )
    task = asyncio.create_task(librarian.write(request, AGENT))
    [approval] = await waiting(librarian)
    until = librarian.uploads._kept[waits][2]  # pyright: ignore[reportPrivateUsage]
    assert until >= approval.expires_at
    await librarian.approvals.deny(approval.id, "leads@x.test")
    with pytest.raises(WriteRefused):
        await asyncio.wait_for(task, 5)


async def test_the_record_of_a_write_names_the_file_and_does_not_hold_it(
    librarian: Librarian, forge: Forge, audit: MemoryAuditSink
) -> None:
    from tests.test_plans import granted

    await granted(librarian, "createBlob")
    upload = await put(librarian, TEXT)
    await asyncio.wait_for(librarian.write(blob({"$upload": upload}), AGENT), 5)
    [write] = [event for event in audit.events if event.event == "write"]
    kept = json.loads(write.extra["body_excerpt"])
    assert kept["content"]["$upload"] == upload
    assert kept["content"]["sha256"] == hashlib.sha256(TEXT).hexdigest()
    assert "def bill" not in "".join(event.model_dump_json() for event in audit.events)
    # A body typed by hand is recorded as before: its beginning.
    typed = blob("x" * 5000)
    await asyncio.wait_for(librarian.write(typed, AGENT), 5)
    excerpt = [e for e in audit.events if e.event == "write"][1].extra["body_excerpt"]
    assert excerpt == json.dumps({"content": "x" * 5000})[:2000]


async def test_an_answer_written_like_a_reference_opens_no_file(
    librarian: Librarian, forge: Forge
) -> None:
    """A later step of a plan may take a value from what an earlier step answered. If an
    API answers with something written like a reference to an upload (another agent's,
    whose id and hash it somehow knows), that is sent on as the words it is. Only the
    uploads the plan itself named, bound when it was asked for, are ever opened."""
    from librarian import plans
    from tests.test_plans import granted

    await granted(librarian, "createTree", "createCommit")
    other = AGENT.model_copy(update={"agent": "someone-else"})
    theirs = await put(librarian, b"someone else's file", other)
    forged = {
        "$upload": theirs,
        "as": "text",
        "sha256": hashlib.sha256(b"someone else's file").hexdigest(),
        "bytes": 19,
    }
    forge.answers["/trees"] = {"sha": "7ree", "note": forged}
    mine = await put(librarian, TEXT)
    plan = {
        "api": "forge",
        "steps": [
            {
                "id": "tree",
                "operation": "createTree",
                "args": WHERE,
                "body": {"tree": [{"path": "a.py", "content": {"$upload": mine}}]},
            },
            {
                "id": "commit",
                "operation": "createCommit",
                "args": WHERE,
                "body": {
                    "message": {"$from": "tree.note"},
                    "tree": {"$from": "tree.sha"},
                    "files": [{"content": {"$upload": mine}}],
                },
            },
        ],
    }
    outcome = await asyncio.wait_for(librarian.plan(plans.parse(plan), AGENT), 5)
    assert outcome.how == "grant"
    _, commit, _ = forge.received[1]
    assert commit["message"] == forged  # the words, not the file they name
    assert commit["files"] == [{"content": TEXT.decode()}]  # the plan's own upload, opened
    assert "someone else's file" not in json.dumps([body for _, body, _ in forge.received])


async def test_one_write_carries_only_so_much(librarian: Librarian, forge: Forge) -> None:
    librarian.uploads.max_bytes = 10
    ids = [await put(librarian, b"0123456789") for _ in range(5)]
    body = {"tree": [{"path": f"f{n}", "content": {"$upload": i}} for n, i in enumerate(ids)]}
    request = WriteRequest(api="forge", operation="createTree", args=WHERE, body=body)
    with pytest.raises(UploadError, match="may carry 40 bytes of uploads at most"):
        await librarian._start_write(request, AGENT)  # pyright: ignore[reportPrivateUsage]


# -- a plan, sent by code ----------------------------------------------------------------------


def tree_plan(first: str, second: str) -> dict[str, Any]:
    return {
        "api": "forge",
        "reason": "Two files from the sandbox",
        "steps": [
            {
                "id": "tree",
                "operation": "createTree",
                "args": WHERE,
                "body": {
                    "base": "ba5e",
                    "tree": [
                        {"path": "src/billing.py", "content": {"$upload": first}},
                        {"path": "logo.png", "content": {"$upload": second, "as": "base64"}},
                    ],
                },
            },
            {
                "id": "commit",
                "operation": "createCommit",
                "args": WHERE,
                "body": {"message": "Billing", "tree": {"$from": "tree.sha"}, "parents": ["ba5e"]},
            },
        ],
    }


async def test_code_sends_the_plan_too(librarian: Librarian, forge: Forge) -> None:
    """The script uploads the files and sends the plan that names them: the model types
    neither a file nor an id."""
    c = over_http(librarian)
    first = (await c.post("/v1/uploads", content=TEXT)).json()["upload"]
    second = (await c.post("/v1/uploads", content=PNG)).json()["upload"]
    sent = await c.post("/v1/plan", content=json.dumps(tree_plan(first, second)))
    assert sent.status_code == 200, sent.text
    told = sent.json()
    assert told["status"] == "pending_approval" and sent.headers["x-librarian-status"] == (
        "pending_approval"
    )
    assert sent.headers["x-librarian-approval"] == told["approval"]
    [approval] = await waiting(librarian)
    assert approval.id == told["approval"] and approval.agent == AGENT.agent
    bound = approval.steps[0].shown()["body"]["tree"]
    assert bound[0]["content"]["bytes"] == len(TEXT) and bound[1]["content"]["as"] == "base64"
    page = " ".join(
        pages(librarian)
        .get(librarian.approvals.link(approval).removeprefix(librarian.settings.public_url))
        .text.split()
    )
    assert f"<td><code>tree[0].content</code></td><td>{len(TEXT)} B, 2 lines</td>" in page
    assert f"<td><code>tree[1].content</code></td><td>{len(PNG)} B, sent base64-encoded</td>" in (
        page
    )
    # Approved, librarian makes it: over this route nothing waits, as over MCP.
    await librarian.approvals.approve(approval.id, "leads@x.test")
    for _ in range(200):
        if approval.state is ApprovalState.EXECUTED:
            break
        await asyncio.sleep(0.02)
    assert approval.state is ApprovalState.EXECUTED
    assert forge.received[0][1]["tree"] == [
        {"path": "src/billing.py", "content": TEXT.decode()},
        {"path": "logo.png", "content": base64.b64encode(PNG).decode()},
    ]
    assert forge.received[1][1]["tree"] == "7ree"  # what the tree step answered

    # What cannot be a plan is said, in a line.
    assert (await c.post("/v1/plan", content="not json")).status_code == 400
    long = await c.post("/v1/plan", content=b'{"api": "forge", "x": "' + b"x" * 1_000_000 + b'"}')
    assert long.status_code == 413 and "upload what is large" in long.json()["error"]
    assert (await c.post("/v1/plan", content="[1]")).status_code == 400
    bad = await c.post("/v1/plan", content=json.dumps({"api": "forge", "steps": []}))
    assert bad.status_code == 400 and "invalid plan" in bad.json()["error"]
    gone = tree_plan("0" * 32, second)
    missing = await c.post("/v1/plan", content=json.dumps(gone))
    assert missing.status_code == 400 and "there is no upload" in missing.json()["error"]
    assert (
        await c.post("/v1/plan", content="{}", headers={"Authorization": ""})
    ).status_code == 401
    # An agent that may not write there is refused as it would be over a tool.
    other = over_http(librarian, "another-key", others_write=False)
    theirs = (await other.post("/v1/uploads", content=TEXT)).json()["upload"]
    refused = await other.post("/v1/plan", content=json.dumps(tree_plan(theirs, theirs)))
    assert refused.status_code == 403 and refused.json()["error"].startswith("refused: ")


async def test_a_plan_with_uploads_under_a_grant_needs_nobody(
    librarian: Librarian, forge: Forge
) -> None:
    from tests.test_plans import granted

    await granted(librarian, "createTree", "createCommit")
    first, second = await put(librarian, TEXT), await put(librarian, PNG)
    from librarian import plans

    outcome = await asyncio.wait_for(
        librarian.plan(plans.parse(tree_plan(first, second)), AGENT), 5
    )
    assert outcome.how == "grant"
    assert forge.received[0][1]["tree"][0] == {"path": "src/billing.py", "content": TEXT.decode()}


async def test_the_comparison_takes_a_named_files_size(
    librarian: Librarian, forge: Forge, router: Router
) -> None:
    """What is there now beside what the write puts there, where that is an upload."""
    from tests.test_compare import THERE, TREE, with_compare

    await librarian.registry.save(with_compare({**TREE, "gone": "sha"}))
    router.add(
        "GET",
        f"{FORGE_URL}/repos/acme/payments/trees/ba5e",
        lambda r: httpx.Response(200, json=THERE),
    )
    first, second = await put(librarian, TEXT), await put(librarian, PNG)
    from librarian import plans

    # As a push sends it: files by reference, and one the tree no longer has.
    plan = tree_plan(first, second)
    plan["steps"][0]["body"]["tree"].append({"path": "untouched.txt", "sha": None})
    task = asyncio.create_task(librarian.plan(plans.parse(plan), AGENT))
    [approval] = await waiting(librarian)
    page = " ".join(
        pages(librarian)
        .get(librarian.approvals.link(approval).removeprefix(librarian.settings.public_url))
        .text.split()
    )
    assert (
        f"<tr><td><code>src/billing.py</code></td><td>61,204 B</td><td>{len(TEXT)} B, 2 lines</td>"
        in page
    )
    assert f"<td><code>logo.png</code></td><td>not there</td><td>{len(PNG)} B</td>" in page
    assert "<td><code>untouched.txt</code></td><td>7 B</td><td>removed</td>" in page
    await librarian.approvals.deny(approval.id, "leads@x.test")
    with pytest.raises(LibrarianError):
        await asyncio.wait_for(task, 5)


# -- more than one replica ---------------------------------------------------------------------


@pytest.fixture(params=DATABASES)
async def replicas(
    request: pytest.FixtureRequest, tmp_path: Path, router: Router
) -> AsyncIterator[tuple[Librarian, Librarian]]:
    url: str = request.param or f"sqlite+aiosqlite:///{tmp_path}/state.db"
    if request.param:
        await emptied(url)
    pair = on_database(tmp_path, router, url), on_database(tmp_path, router, url)
    for one in pair:
        await one.start()
    await pair[0].registry.save(ApiEntry.model_validate(FORGE))
    await pair[0].secrets.put("forge/write", WRITE_KEY)
    await pair[1].registry.refresh_stored()
    yield pair
    for one in pair:
        await one.aclose()


async def test_the_database_keeps_an_upload_no_shorter_than_it_was_told(
    replicas: tuple[Librarian, Librarian],
) -> None:
    a, b = replicas
    upload = await put(a, TEXT)
    now = datetime.now(UTC)
    far, near = now + timedelta(hours=24), now + timedelta(minutes=5)
    body = {"content": {"$upload": upload}}
    await a.uploads.hold(body, far)  # a write that waits for a person names it
    await b.uploads.hold(body, near)  # and then one that does not
    assert a.state is not None
    found = await a.state.upload_meta(upload)
    assert found is not None and abs((found[1] - far).total_seconds()) < 1
    assert await b.uploads.sweep() == 0 and await b.uploads.known(upload) is not None


@pytest.mark.parametrize("database", DATABASES)
async def test_a_database_from_before_uploads_gets_their_table(
    database: str | None, tmp_path: Path, router: Router
) -> None:
    """An upgrade: the database was made by a version that knew no uploads."""
    from sqlalchemy import text

    url = database or f"sqlite+aiosqlite:///{tmp_path}/state.db"
    if database:
        await emptied(url)
    before = on_database(tmp_path, router, url)
    await before.start()
    assert before.state is not None
    async with before.state.engine.begin() as connection:
        await connection.execute(text("DROP TABLE librarian_uploads"))
    await before.aclose()
    after = on_database(tmp_path, router, url)
    await after.start()
    try:
        upload = await put(after, PNG)
        assert await after.uploads.content(upload) == PNG
    finally:
        await after.aclose()


async def test_an_upload_made_through_one_replica_is_sent_through_another(
    replicas: tuple[Librarian, Librarian], router: Router
) -> None:
    a, b = replicas
    api = Forge()
    for path in Forge.ANSWERS:
        router.add("POST", f"{FORGE_URL}/repos/acme/payments{path}", api.handle)
    upload = await put(a, TEXT)
    binary = await put(a, PNG)
    assert await b.uploads.content(binary) == PNG  # the bytes, as they were
    task = asyncio.create_task(b.write(blob({"$upload": upload}), AGENT))
    [asked] = await waiting(b)
    assert isinstance(asked, WriteApproval)
    [(_, bound)] = references(asked.request.body)
    assert bound["sha256"] == hashlib.sha256(TEXT).hexdigest()
    for _ in range(250):  # until it is stored: what its link, sent after that, stands for
        if await a.approvals.load(asked.id) is not None:
            break
        await asyncio.sleep(0.02)
    await a.approvals.approve(asked.id, "leads@x.test")  # decided through the other replica
    outcome = await asyncio.wait_for(task, 15)
    assert outcome.result.ok and api.received[0][1] == {"content": TEXT.decode()}
    # What an agent has waiting is one sum for all replicas, and time takes it from all.
    a.uploads.kept_bytes = b.uploads.kept_bytes = len(TEXT) + len(PNG) + 5
    with pytest.raises(UploadError, match="bytes of uploads waiting"):
        await b.uploads.put(AGENT, b"0123456789")
    assert await a.uploads.sweep() == 0
    a.uploads.kept_bytes = b.uploads.kept_bytes = 1000
    b.uploads.keep = timedelta(seconds=-1)
    late = await put(b, b"gone at once")
    assert await a.uploads.known(late) is None  # past its time, before anything cleared it
    assert await a.uploads.sweep() == 1 and await b.uploads.known(late) is None
