"""A grant that covers the writes of a flow, and one given before the agent asks.

Until 0.25 a grant was one operation, and could only be made on the approval page of a
write that was waiting. An agent nobody sits at then tripped over each operation of its
flow in turn, each time with someone to find. A grant can now name several operations,
and an approver can give one from the console ahead of time.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.testclient import TestClient
from typer.testing import CliRunner

from librarian.approvals import ApprovalState, Grant, WriteApproval
from librarian.audit import MemoryAuditSink
from librarian.calls import Caller, WriteRequest
from librarian.console import console_routes
from librarian.registry.models import ApiEntry, EntryStatus
from librarian.secrets import FileSecretStore
from librarian.service import Librarian, LibrarianError, WriteOutcome
from tests.conftest import BASE, Router
from tests.test_web import themed

BOT = Caller(agent="triage-bot", owner="ops@x.test", write_apis=("tracker",))
SAM = "sam@x.test"
OPEN = "someone (console open)"


@pytest.fixture(autouse=True)
async def tracker(librarian: Librarian, secrets_store: FileSecretStore, router: Router) -> None:
    """The tracker with two writes enabled beside the DELETE: a comment, and a rename
    that takes another argument."""
    await secrets_store.put("tracker/write", "write-key")
    entry = librarian.registry.get("tracker")
    assert entry is not None
    operations = [
        op.model_copy(update={"writable": True}) if op.id == "renameProject" else op
        for op in entry.operations
    ]
    await librarian.registry.save(entry.model_copy(update={"operations": operations}))
    for key in ("PAY-1", "PAY-2"):
        router.add(
            "POST", f"{BASE}/v1/issues/{key}/comments", lambda r: httpx.Response(201, json={})
        )
    librarian.settings.approvers.console = "open"


def comment(key: str = "PAY-1", text: str = "hello") -> WriteRequest:
    return WriteRequest(
        api="tracker", operation="addComment", args={"key": key}, body={"body": text}
    )


async def asked(librarian: Librarian, request: WriteRequest, caller: Caller = BOT) -> bool:
    """Whether a person is asked about this write. Otherwise it ran under a grant."""
    outcome = await librarian.request_write(request, caller)
    if isinstance(outcome, WriteApproval):
        assert outcome.state is ApprovalState.PENDING
        await librarian.approvals.deny(outcome.id, SAM)  # leave nothing waiting
        return True
    assert isinstance(outcome, WriteOutcome) and outcome.how == "grant"
    return False


def console(librarian: Librarian) -> TestClient:
    return TestClient(Starlette(routes=console_routes(librarian)))


def form_token(librarian: Librarian) -> str:
    return librarian.approvals.page_token("console", OPEN)


# -- the grant itself ------------------------------------------------------------------------


def test_a_grant_names_the_operations_it_covers() -> None:
    now = datetime.now(UTC)
    flow = Grant(
        agent="triage-bot",
        api="tracker",
        operations=["addComment", "renameProject", "addComment"],
        created_by=SAM,
    )
    assert flow.operations == ["addComment", "renameProject"]
    assert flow.operation == "addComment"  # the first: all that an older replica reads
    assert flow.scope == "tracker: addComment, renameProject"
    assert flow.matches(comment(), BOT, now)
    rename = WriteRequest(api="tracker", operation="renameProject", args={"p": "PAY"})
    assert flow.matches(rename, BOT, now)
    assert not flow.matches(rename.model_copy(update={"operation": "deleteIssue"}), BOT, now)

    # A grant as 0.24 kept it: one operation, and nothing else said.
    older = Grant.model_validate_json(
        '{"id": "g", "agent": "triage-bot", "api": "tracker", "operation": "addComment", '
        '"created_by": "sam@x.test"}'
    )
    assert older.operations == ["addComment"] and older.scope == "tracker.addComment"
    assert older.matches(comment(), BOT, now) and not older.matches(rename, BOT, now)
    # And as it is kept now: both, so that either version reads it.
    kept = flow.model_dump(mode="json")
    assert (kept["operation"], kept["operations"]) == (
        "addComment",
        ["addComment", "renameProject"],
    )
    with pytest.raises(ValidationError, match="names the operations"):
        Grant(agent="a", api="tracker", created_by=SAM)


def test_a_pinned_argument_is_checked_in_the_operations_that_take_it() -> None:
    """The writes of a flow do not all take the same arguments. A grant holds each to
    its own: the issue of a comment says nothing about a write that has no issue."""
    now = datetime.now(UTC)
    rename = WriteRequest(api="tracker", operation="renameProject", args={"p": "PAY"})
    flow = Grant(
        agent="triage-bot",
        api="tracker",
        operations=["addComment", "renameProject"],
        pinned_args={"key": "PAY-1"},
        pinned_in={"key": ["addComment"]},
        created_by=SAM,
    )
    assert flow.matches(comment("PAY-1"), BOT, now) and not flow.matches(comment("PAY-2"), BOT, now)
    assert flow.matches(rename, BOT, now)
    assert flow.keeps() == [("key", "PAY-1", ["addComment"])]
    # Where nothing says so, a pinned argument is checked in every request: as in every
    # grant before 0.25, and as a replica of an older version reads this one. To it the
    # grant covers less, never more.
    assert not flow.model_copy(update={"pinned_in": {}}).matches(rename, BOT, now)
    kept = flow.model_dump(mode="json")
    older = Grant.model_validate(
        {name: kept[name] for name in kept if name not in ("operations", "pinned_in")}
    )
    assert older.matches(comment("PAY-1"), BOT, now)
    assert not older.matches(comment("PAY-2"), BOT, now) and not older.matches(rename, BOT, now)

    # What says nothing is not kept, and the argument is then checked everywhere: an
    # operation the grant does not cover, an argument it does not pin, all its operations.
    def said(where: dict[str, list[str]]) -> Grant:
        return Grant.model_validate({**kept, "pinned_in": where})

    for nothing in (
        {"key": ["deleteIssue"]},
        {"key": []},
        {"p": ["renameProject"]},
        {"key": ["renameProject", "addComment"]},
    ):
        assert said(nothing).pinned_in == {}, nothing
        assert not said(nothing).matches(rename, BOT, now), nothing
    assert said({"key": ["addComment", "deleteIssue"]}).pinned_in == {"key": ["addComment"]}


def test_in_force_is_not_the_same_as_having_uses_left() -> None:
    now = datetime.now(UTC)
    grant = Grant(agent="a", api="x", operation="o", created_by=SAM, max_uses=1, uses=1)
    assert grant.in_force(now) and not grant.usable(now)  # used up, but nobody took it back
    grant.expires_at = now - timedelta(seconds=1)
    assert not grant.in_force(now)
    grant.expires_at, grant.revoked = None, True
    assert not grant.in_force(now)


# -- given ahead of time -----------------------------------------------------------------------


async def test_a_grant_can_be_given_before_the_agent_asks(
    librarian: Librarian, router: Router, audit: MemoryAuditSink
) -> None:
    assert await asked(librarian, comment(text="before"))  # nothing is allowed yet
    grant = await librarian.allow_ahead(
        SAM,
        agent=" triage-bot ",
        api_id="tracker",
        operations=["addComment", "renameProject"],
        pinned={"key": "", "p": "  "},  # left empty: free
        days=30,
        uses_per_day=50,
    )
    assert (grant.agent, grant.api, grant.created_by) == ("triage-bot", "tracker", SAM)
    assert grant.operations == ["addComment", "renameProject"] and grant.pinned_args == {}
    assert (grant.max_uses, grant.max_uses_per_day, grant.source) == (None, 50, "approval")
    assert grant.expires_at is not None
    assert timedelta(days=29) < grant.expires_at - datetime.now(UTC) <= timedelta(days=30)
    made = [event for event in audit.events if event.event == "grant_created"]
    assert len(made) == 1 and made[0].caller == SAM
    assert made[0].detail == f"grant {grant.id} for triage-bot, given ahead of any request"
    assert made[0].extra["operations"] == ["addComment", "renameProject"]

    # The agent's first such write runs at once; so does one on another issue.
    assert not await asked(librarian, comment(text="first"))
    assert not await asked(librarian, comment("PAY-2", "second"))
    # Another agent's does not, nor a write the grant does not name.
    assert await asked(librarian, comment(), Caller(agent="other-bot", write_apis=("tracker",)))
    delete = WriteRequest(api="tracker", operation="deleteIssue", args={"key": "PAY-1"})
    assert await asked(librarian, delete)
    # Revoked, the agent asks again.
    await librarian.approvals.revoke_grant(grant.id, SAM)
    assert await asked(librarian, comment(text="after"))


async def test_a_grant_given_ahead_can_keep_an_argument_fixed(
    librarian: Librarian, router: Router, audit: MemoryAuditSink
) -> None:
    grant = await librarian.allow_ahead(
        SAM,
        agent="triage-bot",
        api_id="tracker",
        operations=["addComment"],
        pinned={"key": "PAY-1"},
    )
    assert grant.pinned_args == {"key": "PAY-1"}
    assert not await asked(librarian, comment("PAY-1"))
    assert await asked(librarian, comment("PAY-2"))
    # An argument is held in the writes that take it. The rename has no issue, and the
    # comment has no project: each is held to its own.
    await librarian.approvals.revoke_grant(grant.id, SAM)
    grant = await librarian.allow_ahead(
        SAM,
        agent="triage-bot",
        api_id="tracker",
        operations=["addComment", "renameProject"],
        pinned={"key": "PAY-1", "p": "PAY"},
    )
    assert grant.pinned_args == {"key": "PAY-1", "p": "PAY"}
    assert grant.pinned_in == {"key": ["addComment"], "p": ["renameProject"]}
    router.add("PUT", f"{BASE}/v1/projects/PAY", lambda r: httpx.Response(200, json={}))
    rename = WriteRequest(api="tracker", operation="renameProject", args={"p": "PAY"})
    assert not await asked(librarian, comment("PAY-1"))
    assert await asked(librarian, comment("PAY-2"))
    assert not await asked(librarian, rename)
    assert await asked(librarian, rename.model_copy(update={"args": {"p": "OPS"}}))
    made = [event for event in audit.events if event.event == "grant_created"]
    assert made[-1].extra["pinned_in"] == {"key": ["addComment"], "p": ["renameProject"]}
    # For one person only, when the agent acts for people.
    await librarian.approvals.revoke_grant(grant.id, SAM)
    await librarian.allow_ahead(
        SAM, agent="triage-bot", api_id="tracker", operations=["addComment"], principal="kim@x.test"
    )
    assert await asked(librarian, comment())  # for nobody in particular
    for_kim = BOT.model_copy(update={"principal": "kim@x.test"})
    assert not await asked(librarian, comment(), for_kim)


async def test_what_cannot_be_granted_ahead_is_refused_with_the_reason(
    librarian: Librarian, audit: MemoryAuditSink
) -> None:
    async def refused(**changes: Any) -> str:
        wanted: dict[str, Any] = {
            "agent": "triage-bot",
            "api_id": "tracker",
            "operations": ["addComment"],
            **changes,
        }
        with pytest.raises(LibrarianError) as told:
            await librarian.allow_ahead(SAM, **wanted)
        return str(told.value)

    assert "name the agent" in await refused(agent="  ")
    assert "name the agent" in await refused(agent="x" * 200)
    assert "unknown API 'nope'" in await refused(api_id="nope")
    assert "choose at least one operation" in await refused(operations=[])
    assert "has no operation 'nope'" in await refused(operations=["nope"])
    # A read, a write nobody enabled, and a DELETE: none can be covered by a grant.
    assert "getIssue is not enabled for writes" in await refused(operations=["getIssue"])
    told = await refused(operations=["addComment", "deleteIssue"])
    assert "deleteIssue is approved each time" in told and "no grant covers it" in told
    # An argument none of the chosen writes takes would hold nothing to anything.
    told = await refused(operations=["renameProject"], pinned={"key": "PAY-1"})
    assert "none of the chosen operations takes an argument 'key'" in told
    assert "a cap on uses is 1 or more" in await refused(uses=0)
    assert "a cap on uses is 1 or more" in await refused(uses_per_day=-3)
    assert "lasts at least a day" in await refused(days=0)
    librarian.approvals.max_grant_days = 30
    assert "at most 30 days" in await refused(days=None)  # until revoked is past the ceiling
    assert "at most 30 days" in await refused(days=31)
    librarian.approvals.max_grant_days = None

    # An API nobody has approved has no writes to grant.
    entry = librarian.registry.get("tracker")
    assert entry is not None
    await librarian.registry.save(entry.model_copy(update={"status": EntryStatus.PROVISIONAL}))
    assert "is not verified" in await refused()
    await librarian.registry.save(entry)
    # Where only the requester may approve a write, nobody else gives a grant either.
    librarian.approvals.approver_mode = "requester"
    assert "only the requester approves writes here" in await refused()

    assert librarian.approvals.grants(include_inactive=True) == []
    assert "grant_created" not in [event.event for event in audit.events]


async def test_a_grant_comes_after_the_agents_own_rules(librarian: Librarian) -> None:
    """A grant given ahead is no way around what the agent may ask for at all."""
    await librarian.allow_ahead(SAM, agent="reader", api_id="tracker", operations=["addComment"])
    reader = Caller(agent="reader", write_apis=())  # may not ask for writes on the tracker
    with pytest.raises(Exception, match="may not write to API 'tracker'"):
        await librarian.request_write(comment(), reader)


# -- the console -------------------------------------------------------------------------------


async def test_the_console_gives_a_grant_ahead_of_time(
    librarian: Librarian, router: Router
) -> None:
    c = console(librarian)
    # From the Grants page, and from the API's own page.
    assert "href='/grants/new'" in c.get("/grants").text
    assert "href='/grants/new?api=tracker'" in c.get("/apis/tracker").text

    choice = c.get("/grants/new")
    themed(choice)
    assert "href='/grants/new?api=tracker'" in choice.text and "2 writes enabled" in choice.text
    assert "api=weather" not in choice.text  # nothing there a grant could cover

    page = c.get("/grants/new?api=tracker")
    themed(page)
    form = page.text
    assert "Allow an agent to write to Issue Tracker" in form
    assert "name=op value='addComment'" in form and "name=op value='renameProject'" in form
    assert "value='deleteIssue'" not in form and "value='getIssue'" not in form
    assert "1 other write of this API cannot be ticked" in form
    assert "name='pin.key'" in form and "name='pin.p'" in form
    # No write takes both: the form says which one each argument is part of.
    assert "<code>key</code> <span class=muted>in addComment</span> <input name='pin.key'" in form
    assert "<code>p</code> <span class=muted>in renameProject</span> <input name='pin.p'" in form
    assert "name=max_uses_per_day" in form and "<option value=30 selected>" in form
    assert "<option value='triage-bot'>" not in form  # nobody by that name is known yet

    asked_for = {
        "t": form_token(librarian),
        "api": "tracker",
        "agent": "triage-bot",
        "op": ["addComment"],
        "pin.key": "PAY-1",
        "pin.p": "",
        "days": "90",
        "max_uses": "",
        "max_uses_per_day": "25",
    }
    done = c.post("/grants/new", data=asked_for)
    assert done.status_code == 200 and "Grant given" in done.text
    assert "triage-bot may make these writes without asking" in done.text
    [grant] = librarian.approvals.grants()
    assert (grant.agent, grant.operations, grant.created_by) == ("triage-bot", ["addComment"], OPEN)
    assert (grant.pinned_args, grant.max_uses, grant.max_uses_per_day) == (
        {"key": "PAY-1"},
        None,
        25,
    )
    assert grant.expires_at is not None and grant.expires_at - datetime.now(UTC) > timedelta(
        days=89
    )
    assert not await asked(librarian, comment("PAY-1"))
    assert await asked(librarian, comment("PAY-2"))

    listed = c.get("/grants").text
    assert "<code>tracker.addComment</code>" in listed and f"/grants/{grant.id}/revoke" in listed
    assert "1/25 today" in listed
    # The agent is known by name now: offered the next time.
    assert "<option value='triage-bot'>" in c.get("/grants/new?api=tracker").text


async def test_a_grant_for_a_flow_is_one_line_and_one_revoke(librarian: Librarian) -> None:
    c = console(librarian)
    given = c.post(
        "/grants/new",
        data={
            "t": form_token(librarian),
            "api": "tracker",
            "agent": "triage-bot",
            "op": ["addComment", "renameProject"],
            "pin.key": "PAY-1",
            "days": "never",
        },
    )
    assert given.status_code == 200, given.text
    assert "until it is revoked" in given.text
    assert "tracker: <code>addComment</code>, <code>renameProject</code>" in given.text
    [grant] = librarian.approvals.grants()
    assert grant.expires_at is None
    listed = c.get("/grants").text
    assert "tracker: <code>addComment</code>, <code>renameProject</code>" in listed
    # What it keeps fixed, and in which of its writes.
    assert "<code>key</code> = &quot;PAY-1&quot; <span class=muted>in addComment</span>" in listed
    assert listed.count("/revoke") == 1
    revoked = c.post(f"/grants/{grant.id}/revoke", data={"t": form_token(librarian)})
    assert "must ask again for tracker: <code>addComment</code>" in revoked.text
    assert await asked(librarian, comment())


async def test_a_form_that_cannot_be_granted_comes_back_with_what_was_typed(
    librarian: Librarian,
) -> None:
    c = console(librarian)
    typed = {
        "t": form_token(librarian),
        "api": "tracker",
        "agent": "<b>bot</b>",
        "op": ["renameProject"],
        "pin.key": "PAY-1",
        "days": "30",
    }
    back = c.post("/grants/new", data=typed)
    themed(back)
    assert back.status_code == 400
    assert "none of the chosen operations takes an argument &#x27;key&#x27;" in back.text
    assert "value='&lt;b&gt;bot&lt;/b&gt;'" in back.text and "<b>bot</b>" not in back.text
    assert "value='PAY-1'" in back.text
    assert "name=op value='renameProject' checked" in back.text
    for wrong, said in (
        ({"max_uses": "0"}, "a cap on uses is a whole number, 1 or more"),
        ({"days": "custom", "days_custom": ""}, "choose how long the grant lasts"),
        ({"agent": ""}, "name the agent"),
        ({"op": []}, "choose at least one operation"),
    ):
        again = c.post("/grants/new", data={**typed, "pin.key": "", **wrong})
        assert again.status_code == 400 and said in again.text, wrong
    assert librarian.approvals.grants(include_inactive=True) == []


async def test_giving_a_grant_needs_the_persons_own_form_token(librarian: Librarian) -> None:
    c = console(librarian)
    wanted = {"api": "tracker", "agent": "triage-bot", "op": ["addComment"], "days": "30"}
    assert c.post("/grants/new", data=wanted).status_code == 403
    assert c.post("/grants/new", data={**wanted, "t": "0" * 40}).status_code == 403
    librarian.settings.approvers.console = "signed_in"
    assert c.get("/grants/new").status_code == 403
    assert c.post("/grants/new", data={**wanted, "t": form_token(librarian)}).status_code == 403
    assert librarian.approvals.grants(include_inactive=True) == []


async def test_where_only_the_requester_approves_the_console_gives_no_grant(
    librarian: Librarian,
) -> None:
    librarian.approvals.approver_mode = "requester"
    c = console(librarian)
    page = c.get("/grants/new?api=tracker").text
    assert "Only the requester approves writes here" in page and "<form" not in page
    refused = c.post(
        "/grants/new",
        data={"t": form_token(librarian), "api": "tracker", "agent": "bot", "op": ["addComment"]},
    )
    assert refused.status_code == 400 and librarian.approvals.grants() == []


async def test_an_api_with_nothing_to_grant_is_not_offered(librarian: Librarian) -> None:
    entry = librarian.registry.get("tracker")
    assert entry is not None
    closed = [op.model_copy(update={"writable": False}) for op in entry.operations]
    await librarian.registry.save(
        ApiEntry.model_validate({**entry.model_dump(), "operations": closed})
    )
    c = console(librarian)
    assert "No API has a write enabled that a grant could cover" in c.get("/grants/new").text
    assert "href='/grants/new?api=tracker'" not in c.get("/apis/tracker").text
    # Asked for by its address, the form is not shown either: the choice of an API is.
    assert "Choose the API" in c.get("/grants/new?api=tracker").text


# -- the command line ----------------------------------------------------------------------------


def test_the_cli_lists_what_a_grant_covers(tmp_path: Any, router: Router) -> None:
    from librarian.cli import app
    from tests.test_state import replica

    async def given() -> str:
        one = replica(tmp_path, router)
        await one.start()
        grant = await one.approvals.add_grant(
            Grant(
                agent="triage-bot",
                api="tracker",
                operations=["addComment", "renameProject"],
                pinned_args={"key": "PAY-1"},
                pinned_in={"key": ["addComment"]},
                created_by=SAM,
                max_uses_per_day=9,
            )
        )
        await one.aclose()
        return grant.id

    grant_id = asyncio.run(given())
    config = tmp_path / "librarian.yaml"
    config.write_text(
        f"registry_dir: {tmp_path}/registry\nsecrets_dir: {tmp_path}/secrets\n"
        f"database_url: sqlite+aiosqlite:///{tmp_path}/state.db\n",
        "utf-8",
    )
    runner = CliRunner()
    listed = runner.invoke(app, ["grants", "list", "--config", str(config)])
    assert listed.exit_code == 0, listed.output
    assert f"{grant_id}  active   triage-bot → tracker: addComment, renameProject" in listed.output
    assert "pinned={'key': 'PAY-1'} [key in addComment] (0/9 today" in listed.output
    revoked = runner.invoke(app, ["grants", "revoke", grant_id, "--config", str(config)])
    assert f"revoked {grant_id}: triage-bot → tracker: addComment, renameProject" in revoked.output
