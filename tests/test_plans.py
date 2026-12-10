"""Plans: several writes on one API, shown to the approver together, approved once and
made in order. The example is the one that started it: a blob, a tree, a commit, a
branch and a pull request."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.testclient import TestClient

from librarian.approvals import (
    ApprovalError,
    ApprovalState,
    Grant,
    WriteApproval,
    fixable_args,
)
from librarian.audit import MemoryAuditSink
from librarian.calls import Caller, Limits, WriteRequest
from librarian.errors import ApiUnavailable
from librarian.executor import PolicyDenied
from librarian.notifiers import SlackNotifier, write_blocks, write_outcome_text, write_reply
from librarian.plans import (
    PlanError,
    PlannedStep,
    PlanRequest,
    PlanStep,
    Ref,
    parse,
    resolve,
    step_key,
)
from librarian.registry.models import ApiEntry
from librarian.secrets import FileSecretStore
from librarian.service import (
    Librarian,
    LibrarianError,
    WriteNotEnabled,
    WriteOutcome,
    WriteRefused,
)
from librarian.web import approval_routes
from tests.conftest import ANY_AGE, TRACKER, RecordingNotifier, Router, write_entries
from tests.surfaces import approve_the_write, mcp_at, served
from tests.test_hostile_api import DATABASES, emptied, on_database

FORGE_URL = "https://forge.example.test"
REPO = [{"name": "owner", "in": "path"}, {"name": "repo", "in": "path"}]
WRITE_KEY = "wr1te-key-9876543210"


def op(op_id: str, method: str, path: str, **more: Any) -> dict[str, Any]:
    write = method != "GET"
    return {
        "id": op_id,
        "method": method,
        "path": f"/repos/{{owner}}/{{repo}}{path}",
        "access": "write" if write else "read",
        "writable": write,
        "accepts_body": method in ("POST", "PATCH"),
        "summary": more.pop("summary", ""),
        "parameters": REPO + more.pop("parameters", []),
        **more,
    }


FORGE: dict[str, Any] = {
    "id": "forge",
    "name": "Forge",
    "base_url": FORGE_URL,
    "status": "verified",
    "auth": {"type": "bearer", "secret_ref": "forge/readonly"},
    "write_auth": {"type": "bearer", "secret_ref": "forge/write"},
    "operations": [
        op("getRepo", "GET", ""),
        op("createBlob", "POST", "/blobs", summary="Create a blob"),
        op("createTree", "POST", "/trees"),
        op("createCommit", "POST", "/commits"),
        op("createRef", "POST", "/refs"),
        op("createPull", "POST", "/pulls", summary="Open a pull request"),
        op(
            "labelPull",
            "POST",
            "/pulls/{number}/labels",
            parameters=[{"name": "number", "in": "path"}],
        ),
        op("deleteRef", "DELETE", "/refs/{ref}", parameters=[{"name": "ref", "in": "path"}]),
        {**op("archive", "POST", "/archive"), "writable": False},
        {**op("transfer", "POST", "/transfer"), "writable": False},
    ],
}
WHERE: dict[str, Any] = {"owner": "acme", "repo": "payments"}
AGENT = Caller(agent="release-notes", write_apis=("forge",), owner="leads@x.test")


def steps() -> list[dict[str, Any]]:
    """Five writes; each after the first needs what an earlier one answered."""
    return [
        {"id": "blob", "operation": "createBlob", "args": WHERE, "body": {"content": "notes"}},
        {
            "id": "tree",
            "operation": "createTree",
            "args": WHERE,
            "body": {"base": "ba5e", "tree": [{"path": "NOTES.md", "sha": {"$from": "blob.sha"}}]},
        },
        {
            "id": "commit",
            "operation": "createCommit",
            "args": WHERE,
            "body": {"message": "Notes", "tree": {"$from": "tree.sha"}, "parents": ["ba5e"]},
        },
        {
            "id": "branch",
            "operation": "createRef",
            "args": WHERE,
            "body": {"ref": "refs/heads/notes", "sha": {"$from": "commit.sha"}},
        },
        {
            "id": "pull",
            "operation": "createPull",
            "args": WHERE,
            "body": {"title": "Notes", "head": "notes", "base": "main"},
        },
    ]


def a_plan(**changes: Any) -> PlanRequest:
    return PlanRequest.model_validate(
        {"api": "forge", "steps": steps(), "reason": "Release notes for 2.4", **changes}
    )


class Forge:
    """Answers each write with an id, and remembers what it was sent."""

    ANSWERS: ClassVar[dict[str, dict[str, Any]]] = {
        "/blobs": {"sha": "b10b"},
        "/trees": {"sha": "7ree"},
        "/commits": {"sha": "c0mm17", "tree": {"sha": "7ree"}},
        "/refs": {"ref": "refs/heads/notes"},
        "/pulls": {"number": 12, "html_url": "https://forge.example.test/acme/payments/pull/12"},
        "/pulls/12/labels": {"labels": ["notes"]},
    }

    def __init__(self) -> None:
        self.received: list[tuple[str, Any, httpx.Request]] = []
        self.fail: dict[str, httpx.Response] = {}
        self.answers = dict(self.ANSWERS)

    def handle(self, request: httpx.Request) -> httpx.Response:
        what = request.url.path.removeprefix("/repos/acme/payments")
        self.received.append((what, json.loads(request.content or b"null"), request))
        if what in self.fail:
            return self.fail[what]
        return httpx.Response(201, json=self.answers[what])

    @property
    def order(self) -> list[str]:
        return [what for what, _, _ in self.received]


@pytest.fixture
async def forge(librarian: Librarian, forge_api: Forge) -> Forge:
    forge = forge_api
    await librarian.registry.save(ApiEntry.model_validate(FORGE))
    await librarian.secrets.put("forge/readonly", "r3ad-key-0123456789")
    await librarian.secrets.put("forge/write", WRITE_KEY)
    return forge


async def waiting(librarian: Librarian, count: int = 1) -> list[WriteApproval]:
    """The approvals waiting for a person, once there are `count` of them."""
    for _ in range(500):
        if len(librarian.approvals.pending()) >= count:
            break
        await asyncio.sleep(0.01)
    pending = librarian.approvals.pending()
    assert len(pending) == count, f"{len(pending)} approvals are waiting, not {count}"
    return pending


async def refused(librarian: Librarian, plan: PlanRequest, caller: Caller) -> None:
    """Ask for a plan that must be refused outright: it may not end up waiting for a person."""
    await asyncio.wait_for(librarian.plan(plan, caller), 5)


async def decided(librarian: Librarian, task: asyncio.Task[Any], *, approve: bool = True) -> Any:
    """Wait for the plan's approval to open, decide it, and return what the agent gets."""
    [approval] = await waiting(librarian)
    if approve:
        await librarian.approvals.approve(approval.id, "leads@x.test")
    else:
        await librarian.approvals.deny(approval.id, "leads@x.test")
    return await asyncio.wait_for(task, 5)


async def test_a_plan_is_one_approval_and_its_writes_are_made_in_order(
    librarian: Librarian, forge: Forge, notifier: RecordingNotifier, audit: MemoryAuditSink
) -> None:
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    [approval] = await waiting(librarian)
    assert forge.received == []  # nothing is sent before someone approves
    assert (approval.operation, len(approval.steps), approval.rememberable) == ("plan", 5, True)
    first = approval.steps[0]
    assert (first.method, first.path) == ("POST", "/repos/{owner}/{repo}/blobs")
    assert [kind for kind, _ in notifier.write_events] == ["opened"]  # one card, not five

    await librarian.approvals.approve(approval.id, "leads@x.test")
    outcome = await asyncio.wait_for(task, 5)
    assert forge.order == ["/blobs", "/trees", "/commits", "/refs", "/pulls"]
    # Each step was sent with what the step before it answered.
    assert forge.received[1][1]["tree"] == [{"path": "NOTES.md", "sha": "b10b"}]
    assert forge.received[2][1]["tree"] == "7ree"
    assert forge.received[3][1] == {"ref": "refs/heads/notes", "sha": "c0mm17"}
    assert all(r.headers["authorization"] == f"Bearer {WRITE_KEY}" for _, _, r in forge.received)

    assert outcome.how == "approved" and outcome.result.data["number"] == 12
    assert outcome.message == (
        "Approved by leads@x.test as one plan; all 5 writes were made, in order."
    )
    assert outcome.steps is not None
    assert [(s["id"], s["state"]) for s in outcome.steps] == [
        ("blob", "made"),
        ("tree", "made"),
        ("commit", "made"),
        ("branch", "made"),
        ("pull", "made"),
    ]
    assert outcome.steps[0]["result"]["data"] == {"sha": "b10b"}
    assert approval.state is ApprovalState.EXECUTED and approval.note == "done: 5 writes in order"
    status = librarian.write_status(approval)
    assert status["state"] == "executed" and len(status["steps"]) == 5
    assert [kind for kind, _ in notifier.write_events] == ["opened", "closed"]
    events = [event.event for event in audit.events]
    assert events.count("write_requested") == 1 and events.count("write") == 5
    # Each write says which approval it was made under, and which step of it it was.
    made = [event.extra for event in audit.events if event.event == "write"]
    assert [extra["step"] for extra in made] == ["blob", "tree", "commit", "branch", "pull"]
    assert {extra["approval"] for extra in made} == {approval.id}
    assert WRITE_KEY not in json.dumps(status) + "".join(e.model_dump_json() for e in audit.events)


async def test_a_denied_plan_sends_nothing(librarian: Librarian, forge: Forge) -> None:
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    with pytest.raises(WriteRefused, match="denied"):
        await decided(librarian, task, approve=False)
    assert forge.received == []


def test_what_a_plan_may_say() -> None:
    def changed(index: int, **change: Any) -> list[dict[str, Any]]:
        new = steps()
        new[index] = {**new[index], **change}
        return new

    for bad, why in (
        ({"steps": []}, "at least 1"),
        ({"steps": steps() * 5}, "at most 20"),
        ({"steps": changed(1, id="blob")}, "two steps are called 'blob'"),
        # A step can only take a value from one that runs before it.
        ({"steps": changed(0, body={"x": {"$from": "tree.sha"}})}, "no step before it"),
        ({"steps": changed(1, args={**WHERE, "repo": {"$from": "tree.name"}})}, "no step before"),
        ({"steps": changed(1, body={"x": {"$from": "blob"}})}, "is not a reference"),
        ({"steps": changed(1, body={"x": {"$from": "blob..sha"}})}, "is not a reference"),
        ({"steps": changed(1, id="Tree 1")}, "String should match"),
        ({"steps": changed(1, colour="blue")}, "Extra inputs"),
    ):
        with pytest.raises(ValidationError, match=why):
            a_plan(**bad)
    plan = a_plan()
    assert plan.steps[1].references() == [Ref.model_validate({"$from": "blob.sha"})]
    # An object with other keys beside "$from" is just data.
    plain = a_plan(steps=changed(0, body={"x": {"$from": "nothing.here", "and": 1}}))
    assert plain.steps[0].references() == []


async def test_every_step_is_checked_before_anyone_is_asked(
    librarian: Librarian, forge: Forge, notifier: RecordingNotifier
) -> None:
    def with_step(index: int, **change: Any) -> PlanRequest:
        new = steps()
        new[index] = {**new[index], **change}
        return a_plan(steps=new)

    for plan, why in (
        (with_step(2, operation="nope"), r"step 3 \(commit\): unknown operation 'nope'"),
        (with_step(2, operation="getRepo"), r"step 3 \(commit\): operation 'getRepo' is not"),
        (with_step(1, args={"owner": "acme"}), r"step 2 \(tree\): missing required argument"),
        (with_step(1, args={**WHERE, "extra": 1}), r"step 2 \(tree\): unknown arguments"),
        (a_plan(api="weather"), "may not write to API 'weather'"),
    ):
        with pytest.raises(PolicyDenied, match=why):
            await refused(librarian, plan, AGENT)
    assert librarian.approvals.pending() == [] and notifier.write_events == []
    assert forge.received == []


async def test_operations_nobody_enabled_yet_are_asked_for_together(
    librarian: Librarian, forge: Forge, notifier: RecordingNotifier
) -> None:
    new = steps()
    new[3] = {"id": "archive", "operation": "archive", "args": WHERE}
    new[4] = {"id": "transfer", "operation": "transfer", "args": WHERE}
    with pytest.raises(WriteNotEnabled) as asked:
        await refused(librarian, a_plan(steps=new), AGENT)
    assert sorted(asked.value.request.operations) == ["archive", "transfer"]  # one request
    assert librarian.approvals.pending() == [] and forge.received == []


async def test_a_step_that_fails_ends_the_plan_and_says_what_was_made(
    librarian: Librarian, forge: Forge
) -> None:
    forge.fail["/commits"] = httpx.Response(422, json={"message": "tree is not valid"})
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    outcome = await decided(librarian, task)
    assert forge.order == ["/blobs", "/trees", "/commits"]  # the last two were never sent
    assert outcome.result.status_code == 422
    assert [(s["id"], s["state"]) for s in outcome.steps] == [
        ("blob", "made"),
        ("tree", "made"),
        ("commit", "failed"),
        ("branch", "not sent"),
        ("pull", "not sent"),
    ]
    # Why, in the API's own words: this sentence is all a person gets to read.
    assert outcome.message == (
        "Plan stopped: step 3 of 5 (commit) did not succeed: HTTP 422. The API said: tree is "
        "not valid. The steps before it were made and are not undone: blob, tree."
    )
    approval = next(iter(librarian.approvals._approvals.values()))  # pyright: ignore[reportPrivateUsage]
    assert approval.state is ApprovalState.FAILED and "blob, tree" in (approval.note or "")
    assert f"Plan stopped: {librarian.write_status(approval)['note']}" == outcome.message
    assert len(approval.step_results) == 3


async def test_an_api_that_stops_answering_mid_plan_is_reported_with_what_is_known(
    librarian: Librarian, forge: Forge, router: Router
) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed")

    router.add("POST", f"{FORGE_URL}/repos/acme/payments/trees", down)
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    with pytest.raises(ApiUnavailable) as gone:
        await decided(librarian, task)
    assert not gone.value.sent
    assert str(gone.value) == (
        "plan stopped: step 2 of 5 (tree) got no answer from Forge: it could not be reached. "
        "It was not sent. The steps before it were made and are not undone: blob."
    )
    assert forge.order == ["/blobs"]
    approval = next(iter(librarian.approvals._approvals.values()))  # pyright: ignore[reportPrivateUsage]
    assert approval.state is ApprovalState.FAILED
    states = [s["state"] for s in librarian.write_status(approval)["steps"]]
    assert states == ["made", "not sent", "not sent", "not sent", "not sent"]


async def test_a_step_that_may_have_arrived_is_said_to_be_unknown(
    librarian: Librarian, forge: Forge, router: Router
) -> None:
    """Sent, and then no answer: nobody can tell whether the API made it."""

    def silent(request: httpx.Request) -> httpx.Response:
        forge.received.append(("/commits", None, request))
        raise httpx.ReadTimeout("timed out")

    router.add("POST", f"{FORGE_URL}/repos/acme/payments/commits", silent)
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    with pytest.raises(ApiUnavailable) as gone:
        await decided(librarian, task)
    assert gone.value.sent
    assert str(gone.value) == (
        "plan stopped: step 3 of 5 (commit) got no answer from Forge: it did not answer in "
        "time. It may have reached Forge: check before sending it again. The steps before it "
        "were made and are not undone: blob, tree."
    )
    assert forge.order == ["/blobs", "/trees", "/commits"]  # and nothing after it
    approval = next(iter(librarian.approvals._approvals.values()))  # pyright: ignore[reportPrivateUsage]
    states = [s["state"] for s in librarian.write_status(approval)["steps"]]
    assert states == ["made", "made", "unknown", "not sent", "not sent"]


async def test_a_step_is_not_sent_when_what_it_needs_did_not_come_back(
    librarian: Librarian, forge: Forge
) -> None:
    forge.answers["/blobs"] = {"id": "b10b"}  # not under `sha`, as the plan expects
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    with pytest.raises(WriteRefused) as stopped:
        await decided(librarian, task)
    assert str(stopped.value) == (
        "plan stopped: step 2 of 5 (tree) could not be prepared: what step 'blob' answered "
        "has no 'sha' (needed for 'blob.sha'). The steps before it were made and are not "
        "undone: blob."
    )
    assert forge.order == ["/blobs"]


async def test_a_body_taken_whole_from_an_earlier_step_has_to_be_one(
    librarian: Librarian, forge: Forge
) -> None:
    whole = [steps()[0], {**steps()[1], "body": {"$from": "blob.sha"}}]
    task = asyncio.create_task(librarian.plan(a_plan(steps=whole), AGENT))
    with pytest.raises(WriteRefused) as stopped:
        await decided(librarian, task)
    assert str(stopped.value) == (
        "plan stopped: step 2 of 2 (tree) could not be prepared: the request body has to be "
        "an object or a list, not a string. The steps before it were made and are not undone: "
        "blob."
    )
    assert forge.order == ["/blobs"]
    approval = next(iter(librarian.approvals._approvals.values()))  # pyright: ignore[reportPrivateUsage]
    assert approval.state is ApprovalState.FAILED  # and not left "executing"


def test_what_a_step_becomes_once_the_steps_before_it_have_answered() -> None:
    step = PlanStep.model_validate(
        {
            "id": "label",
            "operation": "labelPull",
            "args": {"number": {"$from": "pull.number"}, "names": {"$from": "pull.labels"}},
            "body": {"head": {"$from": "pull.head"}, "first": {"$from": "pull.labels.0"}},
        }
    )
    answered = {"pull": {"number": 12, "labels": ["a", "b"], "head": {"ref": "notes"}}}
    request = resolve(step, "forge", answered, "key:label")
    assert request.args == {"number": 12, "names": ["a", "b"]}
    assert request.body == {"head": {"ref": "notes"}, "first": "a"}
    assert (request.api, request.operation, request.idempotency_key) == (
        "forge",
        "labelPull",
        "key:label",
    )
    for answer, why in (
        ({"number": None, "labels": []}, "'pull.number' is nothing"),
        ({"number": {"a": 1}, "labels": []}, "'pull.number' is an object"),
        ({"number": 1, "labels": [1, "a"]}, "'pull.labels' is a list"),
        ({"number": 1}, "has no 'labels'"),
        ({"number": 1, "labels": []}, "has no 'head'"),
        (
            {"number": 1, "labels": [], "head": 1},
            r"has no 'labels.0' \(needed for 'pull.labels.0'\)",
        ),
    ):
        with pytest.raises(PlanError, match=why):
            resolve(step, "forge", {"pull": answer})
    with pytest.raises(PlanError, match="step 'pull' gave no answer"):
        resolve(step, "forge", {})


def test_no_two_steps_of_a_plan_are_sent_with_the_same_key() -> None:
    """An API that honours the key would answer the second with what it answered the first."""
    assert step_key(None, "blob") is None
    assert step_key("release-2.4", "blob") == "release-2.4:blob"
    for key in ("k" * 120, "k" * 128):  # as long as a key may be
        keys = {step_key(key, step) for step in ("blob", "tree", "commit", "tree-2")}
        assert len(keys) == 4 and all(k is not None and len(k) <= 128 for k in keys)


def test_what_is_wrong_with_a_plan_is_said_in_one_line() -> None:
    def changed(index: int, **change: Any) -> dict[str, Any]:
        new = steps()
        new[index] = {**new[index], **change}
        return {"api": "forge", "steps": new}

    for bad, said in (
        (
            {"api": "forge", "steps": [{"id": "x", "operation": ""}]},
            "invalid plan: steps.0.operation: String should have at least 1 character",
        ),
        (
            {"api": "forge", "steps": steps()[1:]},
            "invalid plan: step 'tree' refers to 'blob.sha', and no step before it is called "
            "'blob'",
        ),
        (
            changed(1, args={**WHERE, "repo": {"$from": "blob"}}),
            "invalid plan: steps.1.args.repo.$from: 'blob' is not a reference: write "
            "<step>.<field>, e.g. blob.sha",
        ),
        (
            changed(1, args={**WHERE, "repo": {"from": "blob.sha"}}),
            "invalid plan: steps.1.args.repo.$from: Field required",
        ),
        ({"steps": steps()}, "invalid plan: api: Field required"),
    ):
        with pytest.raises(LibrarianError) as refused:
            parse(bad)
        assert str(refused.value) == said
    assert parse({"api": "forge", "steps": steps()}) == a_plan(reason="")


async def test_a_key_the_api_sends_back_is_not_kept_or_passed_on(
    librarian: Librarian, forge: Forge
) -> None:
    forge.answers["/blobs"] = {"sha": WRITE_KEY, "note": f"made with {WRITE_KEY}"}
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    outcome = await decided(librarian, task)
    approval = next(iter(librarian.approvals._approvals.values()))  # pyright: ignore[reportPrivateUsage]
    assert WRITE_KEY not in approval.model_dump_json() + json.dumps(outcome.steps)
    # What the next step was given in its place is what the agent was shown.
    assert forge.received[1][1]["tree"] == [{"path": "NOTES.md", "sha": "[redacted]"}]


async def test_what_the_api_said_is_quoted_without_a_key_in_it(
    librarian: Librarian, forge: Forge
) -> None:
    """The reason a step was refused goes to the channel in the API's words. Those words
    are the API's to choose: a key in them, ours or anyone's, is not passed on."""
    forge.fail["/trees"] = httpx.Response(
        422,
        json={"message": f"Bad credentials {WRITE_KEY}\nfor ghp_{'a' * 30}: " + "x" * 400},
    )
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    outcome = await decided(librarian, task)
    approval = next(iter(librarian.approvals._approvals.values()))  # pyright: ignore[reportPrivateUsage]
    told = outcome.message + (approval.note or "") + write_reply(approval)
    assert WRITE_KEY not in told and "ghp_" not in told and "\n" not in told
    assert "did not succeed: HTTP 422. The API said: Bad credentials [redacted] for" in told
    assert len(approval.note or "") < 400  # cut short: a line, not the API's whole answer


async def test_a_step_is_checked_again_with_the_values_it_was_filled_with(
    librarian: Librarian, forge: Forge
) -> None:
    """What comes back from an API is not trusted to be a safe argument."""
    forge.answers["/pulls"] = {"number": "12/../../admin"}
    new = [
        steps()[4],
        {
            "id": "label",
            "operation": "labelPull",
            "args": {**WHERE, "number": {"$from": "pull.number"}},
            "body": {"labels": ["notes"]},
        },
    ]
    task = asyncio.create_task(librarian.plan(a_plan(steps=new), AGENT))
    with pytest.raises(WriteRefused, match=r"step 2 of 2 \(label\) is no longer allowed: path arg"):
        await decided(librarian, task)
    assert forge.order == ["/pulls"]

    # With an answer that is a safe value, the same plan goes through.
    forge.answers["/pulls"] = {"number": 12}
    task = asyncio.create_task(librarian.plan(a_plan(steps=new), AGENT))
    outcome = await decided(librarian, task)
    assert forge.order[-1] == "/pulls/12/labels" and outcome.result.ok


async def test_an_operation_disabled_after_approval_is_not_sent(
    librarian: Librarian, forge: Forge
) -> None:
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    [approval] = await waiting(librarian)
    entry = librarian.registry.get("forge")
    assert entry is not None
    operations = [
        o.model_copy(update={"writable": False}) if o.id == "createRef" else o
        for o in entry.operations
    ]
    await librarian.registry.save(entry.model_copy(update={"operations": operations}))
    await librarian.approvals.approve(approval.id, "leads@x.test")
    with pytest.raises(WriteRefused, match=r"step 4 of 5 \(branch\) is no longer allowed"):
        await asyncio.wait_for(task, 5)
    assert forge.order == ["/blobs", "/trees", "/commits"]


async def test_limits_hold_inside_a_plan(librarian: Librarian, forge: Forge) -> None:
    limited = AGENT.model_copy(
        update={"limits": {"forge": Limits(arguments={"repo": ("payments",)})}}
    )
    outside = steps()
    outside[4] = {**outside[4], "args": {"owner": "acme", "repo": "vault"}}
    with pytest.raises(PolicyDenied, match=r"step 5 \(pull\): .*repo='vault' is outside"):
        await refused(librarian, a_plan(steps=outside), limited)
    # A limited argument has to be in the plan for the approver to see, not filled in later.
    later = steps()
    later[1] = {**later[1], "args": {"owner": "acme", "repo": {"$from": "blob.sha"}}}
    with pytest.raises(PolicyDenied, match="'repo' must be given in the plan itself"):
        await refused(librarian, a_plan(steps=later), limited)
    assert librarian.approvals.pending() == [] and forge.received == []


async def test_a_delete_has_to_say_what_it_deletes(
    librarian: Librarian, forge: Forge, router: Router
) -> None:
    """The approver sees what a plan removes: none of it may come from an earlier step."""
    removed: list[str] = []

    def delete(request: httpx.Request) -> httpx.Response:
        removed.append(request.url.path)
        return httpx.Response(204)

    router.add("DELETE", f"{FORGE_URL}/repos/acme/payments/refs/old-notes", delete)
    undo: dict[str, Any] = {"id": "undo", "operation": "deleteRef"}
    for taken in (
        {"args": {**WHERE, "ref": {"$from": "blob.sha"}}},
        {"args": {**WHERE, "ref": "old-notes"}, "body": {"reason": {"$from": "blob.sha"}}},
    ):
        with pytest.raises(PolicyDenied, match=r"step 2 \(undo\): .* is a DELETE: what it deletes"):
            await refused(librarian, a_plan(steps=[steps()[0], {**undo, **taken}]), AGENT)
    assert librarian.approvals.pending() == [] and forge.received == []
    # Written out, it is put to a person like any other step, and made when they approve.
    plain = a_plan(steps=[steps()[0], {**undo, "args": {**WHERE, "ref": "old-notes"}}])
    task = asyncio.create_task(librarian.plan(plain, AGENT))
    outcome = await decided(librarian, task)
    assert [s["state"] for s in outcome.steps] == ["made", "made"]
    assert removed == ["/repos/acme/payments/refs/old-notes"]


async def test_the_same_plan_is_not_run_twice(librarian: Librarian, forge: Forge) -> None:
    plan = a_plan(idempotency_key="release-2.4")
    first = asyncio.create_task(librarian.plan(plan, AGENT))
    await waiting(librarian)
    # Asked again while it waits: the same approval, not a second one.
    second = asyncio.create_task(librarian.plan(plan, AGENT))
    await asyncio.sleep(0.05)
    assert len(librarian.approvals.pending()) == 1
    outcome = await decided(librarian, first)
    with pytest.raises(WriteRefused, match=r"plan execut|plan is already being run"):
        await asyncio.wait_for(second, 5)  # one of the two runs it; the other is told so
    assert len(forge.received) == 5
    # Each step goes out with its own key, made from the plan's, so the API can tell too.
    assert [r.headers["idempotency-key"] for _, _, r in forge.received][:2] == [
        "release-2.4:blob",
        "release-2.4:tree",
    ]
    again = await librarian.plan(plan, AGENT)
    assert again.how == "idempotent" and again.approval_id == outcome.approval_id
    assert [s["state"] for s in again.steps or []] == ["made"] * 5
    assert len(forge.received) == 5  # nothing was sent again


async def test_an_approval_is_for_exactly_the_plan_that_was_shown(
    librarian: Librarian, forge: Forge
) -> None:
    shown = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    other = steps()
    other[4] = {**other[4], "body": {"title": "Notes", "head": "notes", "base": "release"}}
    changed = asyncio.create_task(librarian.plan(a_plan(steps=other), AGENT))
    first, second = await waiting(librarian, 2)  # a plan changed anywhere is another plan
    assert first.steps[4].body == {"title": "Notes", "head": "notes", "base": "main"}
    await librarian.approvals.approve(first.id, "leads@x.test")
    await asyncio.wait_for(shown, 5)
    assert len(forge.received) == 5 and forge.received[4][1]["base"] == "main"
    assert second.state is ApprovalState.PENDING  # the other still waits for its own decision
    await librarian.approvals.deny(second.id, "leads@x.test")
    with pytest.raises(WriteRefused, match="plan denied"):
        await asyncio.wait_for(changed, 5)
    assert len(forge.received) == 5


async def test_a_plan_counts_as_that_many_writes(librarian: Librarian, forge: Forge) -> None:
    from librarian.policy import RateLimiter

    # More writes than an agent may make in a minute: waiting would not help, so it is told
    # what would, and none of the minute is used up.
    librarian.policy.write_rate_limiter = RateLimiter(4)
    with pytest.raises(PolicyDenied, match=r"a plan of 5 writes is more than .* \(4, `writes.rate"):
        await refused(librarian, a_plan(), AGENT)
    two = a_plan(steps=[steps()[0], {**steps()[0], "id": "again"}])
    asked = asyncio.create_task(librarian.plan(two, AGENT))
    await waiting(librarian)  # ...there is still room for a plan of two (and then two more)
    # A plan that fits by itself, when the minute is already partly used: it counts as five.
    librarian.policy.write_rate_limiter = RateLimiter(8)
    first = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    await waiting(librarian, 2)
    other = steps()
    other[0] = {**other[0], "body": {"content": "other notes"}}
    with pytest.raises(PolicyDenied, match=r"rate limit exceeded .*a plan of 5 writes counts as 5"):
        await refused(librarian, a_plan(steps=other), AGENT)
    assert len(librarian.approvals.pending()) == 2 and forge.received == []
    for task in (asked, first):
        task.cancel()


def page_client(librarian: Librarian) -> TestClient:
    return TestClient(
        Starlette(routes=approval_routes(librarian.approvals, librarian.settings.approvers))
    )


async def test_the_approver_sees_every_write_as_it_will_be_sent(
    librarian: Librarian, forge: Forge
) -> None:
    labelled = [
        *steps(),
        {
            "id": "label",
            "operation": "labelPull",
            "args": {**WHERE, "number": {"$from": "pull.number"}},
            "body": {"labels": ["notes"]},
        },
    ]
    task = asyncio.create_task(librarian.plan(a_plan(steps=labelled), AGENT))
    [approval] = await waiting(librarian)
    link = librarian.approvals.link(approval).removeprefix(librarian.settings.public_url)
    c = page_client(librarian)
    page = c.get(link).text
    assert "Approve a plan for Forge" in page and "wants to make 6 writes" in page
    assert "Release notes for 2.4" in page
    # Each request where it will go, with the arguments the plan gives put in...
    for number, path in enumerate(("blobs", "trees", "commits", "refs", "pulls"), start=1):
        heading = (
            f"{number}. <span class='method post'>POST</span><code>/repos/acme/payments/{path}"
        )
        assert heading in page
    assert "&quot;content&quot;: &quot;notes&quot;" in page  # ...its body as it will be sent...
    # ...and what is not known yet: marked in a body, said in words for an argument.
    assert "<span class=from>{&quot;$from&quot;: &quot;blob.sha&quot;}</span>" in page
    assert "<code>/repos/acme/payments/pulls/{number}/labels</code>" in page
    assert "<code>number</code> from step <code>pull</code>" in page
    assert page.index("is not known yet") < page.index("1. <span class='method post'>")
    assert "Open a pull request" in page
    # It can be approved as it stands, or with plans like it allowed from now on. What
    # such a grant can keep fixed is what every step gives, written out: not `number`,
    # which one step has and which is not known yet.
    assert "Approve and allow similar plans" in page
    assert "name=pin value='owner' checked" in page and "name=pin value='repo' checked" in page
    assert "name=pin value='number'" not in page
    token = link.split("t=")[1]
    assert forge.received == []
    done = c.post(link.split("?")[0], data={"t": token, "action": "once"})
    assert done.status_code == 200 and "The 6 writes are being made now, in order." in done.text
    outcome = await asyncio.wait_for(task, 5)
    assert len(forge.received) == 6 and outcome.result.data == {"labels": ["notes"]}


async def test_the_card_and_the_reply_describe_the_plan(librarian: Librarian, forge: Forge) -> None:
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    [approval] = await waiting(librarian)
    card = json.dumps(write_blocks(approval, "https://x.test/approvals/1?t=2", []))
    assert "Plan approval needed: Forge" in card
    assert "*Plan:* 5 writes, in order" in card and "1. `createBlob` POST /repos/" in card
    assert "Review plan" in card and "approve it and allow plans like it" in card
    await librarian.approvals.approve(approval.id, "leads@x.test")
    await asyncio.wait_for(task, 5)
    assert write_reply(approval) == (
        ":white_check_mark: Done: all 5 writes of the plan were made on Forge, in order."
    )
    assert write_outcome_text(approval) == (
        ":white_check_mark: Forge plan of 5 writes executed by leads@x.test · "
        "done: 5 writes in order"
    )
    # And when it stops part of the way, the thread says where and what stays made.
    forge.fail["/refs"] = httpx.Response(409, json={"message": "Reference already exists"})
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    partial = await decided(librarian, task)
    stopped = await librarian.approvals.load(partial.approval_id)
    assert stopped is not None
    assert write_reply(stopped) == (
        ":x: Approved by leads@x.test, but the plan stopped: step 4 of 5 (branch) did not "
        "succeed: HTTP 409. The API said: Reference already exists. The steps before it were "
        "made and are not undone: blob, tree, commit."
    )


# -- more than one replica, and a database between them ----------------------------------
#
# What follows is about what is kept: how far a plan got, who is running it, what another
# replica makes of it. SQLite takes anything; the same runs against a real Postgres when
# LIBRARIAN_TEST_POSTGRES_URL names a database that may be emptied.

Replicas = Callable[[], Awaitable[Librarian]]


@pytest.fixture(params=DATABASES)
async def replicas(
    request: pytest.FixtureRequest, tmp_path: Path, router: Router, forge_api: Forge
) -> AsyncIterator[Replicas]:
    """One deployment: every call starts another replica of it on the same database."""
    url: str = request.param or f"sqlite+aiosqlite:///{tmp_path}/state.db"
    if request.param:
        await emptied(url)
    write_entries(tmp_path / "registry", TRACKER, FORGE)
    await FileSecretStore(tmp_path / "secrets").put("forge/write", WRITE_KEY)
    started: list[Librarian] = []

    async def another() -> Librarian:
        replica = on_database(tmp_path, router, url)
        await replica.start()
        started.append(replica)
        return replica

    yield another
    for replica in started:
        await gone(replica)


@pytest.fixture
def forge_api(router: Router) -> Forge:
    """The API itself, for tests that bring their own librarians."""
    forge = Forge()
    for path in Forge.ANSWERS:
        router.add("POST", f"{FORGE_URL}/repos/acme/payments{path}", forge.handle)
    return forge


async def gone(replica: Librarian) -> None:
    """Stop a replica as a stopped process is stopped: what it was doing in the
    background ends with it, unfinished."""
    await replica.aclose()


async def claimed_plan(librarian: Librarian) -> WriteApproval:
    approval = await librarian._start_plan(a_plan(), AGENT)  # pyright: ignore[reportPrivateUsage]
    assert isinstance(approval, WriteApproval)
    await librarian.approvals.approve(approval.id, "leads@x.test")
    assert await librarian.approvals.claim(approval)
    return approval


async def test_a_plan_a_stopped_replica_left_open_says_how_far_it_got(
    replicas: Replicas, forge_api: Forge
) -> None:
    first = await replicas()
    approval = await claimed_plan(first)
    approval.step_results += [{"ok": True, "status_code": 201}] * 2  # two steps answered...
    assert await first.approvals.progress(approval)
    await gone(first)  # ...and the replica is stopped

    second = await replicas()
    assert await second.approvals.close_interrupted(ANY_AGE) == 1
    closed = await second.approvals.load(approval.id)
    assert closed is not None and closed.state is ApprovalState.FAILED
    assert closed.note == (
        "interrupted: librarian stopped during this plan. Of its 5 steps, 2 had answered "
        "(blob, tree); step 3 (commit) may or may not have reached Forge, and nothing is "
        "undone. Check before sending anything again."
    )
    states = [s["state"] for s in second.write_status(closed)["steps"]]
    assert states == ["made", "made", "unknown", "not sent", "not sent"]
    assert forge_api.received == []  # librarian did not carry on by itself


@pytest.mark.parametrize(
    ("answered", "state", "note"),
    [
        (
            [True] * 5,
            ApprovalState.EXECUTED,
            "done: 5 writes in order (librarian stopped before it could record the end)",
        ),
        (
            [True, True, False],
            ApprovalState.FAILED,
            "step 3 of 5 (commit) did not succeed, and librarian stopped before it could "
            "record the end. The steps before it were made and are not undone: blob, tree.",
        ),
        (
            [False],
            ApprovalState.FAILED,
            "step 1 of 5 (blob) did not succeed, and librarian stopped before it could record "
            "the end. No step was made before it.",
        ),
        (
            [],
            ApprovalState.FAILED,
            "interrupted: librarian stopped during this plan. Of its 5 steps, 0 had answered "
            "(none); step 1 (blob) may or may not have reached Forge, and nothing is undone. "
            "Check before sending anything again.",
        ),
    ],
)
async def test_a_plan_left_open_ends_as_what_was_recorded_says(
    replicas: Replicas, answered: list[bool], state: ApprovalState, note: str
) -> None:
    first, second = await replicas(), await replicas()
    approval = await claimed_plan(first)
    approval.step_results += [{"ok": ok, "status_code": 201 if ok else 422} for ok in answered]
    assert await first.approvals.progress(approval)
    assert await second.approvals.close_interrupted(ANY_AGE) == 1
    closed = await second.approvals.load(approval.id)
    assert closed is not None and (closed.state, closed.note) == (state, note)


async def test_a_plan_at_work_is_not_taken_for_interrupted(replicas: Replicas) -> None:
    """A plan takes as long as all its steps: each one recorded restarts the clock."""
    first, second = await replicas(), await replicas()
    approval = await claimed_plan(first)
    long_ago = datetime.now(UTC) - timedelta(minutes=40)
    approval.claimed_at = long_ago  # taken 40 minutes ago, and a step has just answered
    approval.step_results.append({"ok": True, "status_code": 201})
    assert await first.approvals.progress(approval)
    assert await second.approvals.close_interrupted() == 0
    approval.progressed_at = long_ago  # nothing heard of it for 40 minutes
    await first.approvals._save(approval)  # pyright: ignore[reportPrivateUsage]
    assert await second.approvals.close_interrupted() == 1
    # By the record it is closed now: the replica that had it is told so, and stops.
    assert not await first.approvals.progress(approval)


async def test_a_plan_closed_as_interrupted_sends_nothing_more(
    replicas: Replicas, forge_api: Forge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replica that did not answer for so long that its plan was closed (and someone may
    have acted on that) does not carry on with the plan when it comes back."""
    first, second = await replicas(), await replicas()
    send = first.executor.execute_write

    async def and_meanwhile(entry: Any, op: Any, request: Any, caller: Any, **more: Any) -> Any:
        result = await send(entry, op, request, caller, **more)
        if op.id == "createTree":
            assert await second.approvals.close_interrupted(ANY_AGE) == 1
        return result

    monkeypatch.setattr(first.executor, "execute_write", and_meanwhile)
    approval = await first._start_plan(a_plan(), AGENT)  # pyright: ignore[reportPrivateUsage]
    assert isinstance(approval, WriteApproval)
    await first.approvals.approve(approval.id, "leads@x.test")
    with pytest.raises(WriteRefused) as stopped:
        await first._run_approved(approval, AGENT)  # pyright: ignore[reportPrivateUsage]
    assert str(stopped.value) == (
        "plan stopped: step 2 of 5 (tree) was made, and nothing after it was sent: meanwhile "
        "the plan had been closed as interrupted, because librarian did not answer for too "
        "long. The steps before it were made and are not undone: blob."
    )
    assert forge_api.order == ["/blobs", "/trees"]
    # The record now says what the replica that made the writes knows.
    kept = await second.approvals.load(approval.id)
    assert kept is not None and kept.state is ApprovalState.FAILED
    states = [s["state"] for s in second.write_status(kept)["steps"]]
    assert states == ["made", "made", "not sent", "not sent", "not sent"]


async def test_asking_how_a_plan_stands_does_not_take_back_what_it_has_recorded(
    replicas: Replicas, forge_api: Forge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`write_status`, an approver reloading the page, a repeat with the same key: each
    reads the approval from the database. On the replica that is making the plan, that
    is behind what the replica knows; an answer that arrives a moment late must not
    replace it, or a step that was made drops out of the record."""
    only = await replicas()
    approval = await only._start_plan(a_plan(), AGENT)  # pyright: ignore[reportPrivateUsage]
    assert isinstance(approval, WriteApproval)
    store = only.approvals.store
    assert store is not None
    read = store.get_doc
    late: list[str | None] = []
    send = only.executor.execute_write

    async def answered_late(kind: str, doc_id: str) -> str | None:
        return late[0]

    async def and_meanwhile(entry: Any, op: Any, request: Any, caller: Any, **more: Any) -> Any:
        if op.id == "createTree":
            late.append(await read("approval", approval.id))  # read now: one step recorded...
        if op.id == "createRef":
            monkeypatch.setattr(store, "get_doc", answered_late)  # ...answered two steps on
            asked = await only.approvals.load(approval.id)
            monkeypatch.setattr(store, "get_doc", read)
            assert asked is not None and len(asked.step_results) == 3
        return await send(entry, op, request, caller, **more)

    monkeypatch.setattr(only.executor, "execute_write", and_meanwhile)
    await only.approvals.approve(approval.id, "leads@x.test")
    outcome = await only._run_approved(approval, AGENT)  # pyright: ignore[reportPrivateUsage]
    assert outcome.steps is not None and [s["state"] for s in outcome.steps] == ["made"] * 5
    kept = await (await replicas()).approvals.load(approval.id)  # as another replica reads it
    assert kept is not None and kept.state is ApprovalState.EXECUTED
    assert [result["data"] for result in kept.step_results] == [
        {"sha": "b10b"},
        {"sha": "7ree"},
        {"sha": "c0mm17", "tree": {"sha": "7ree"}},
        {"ref": "refs/heads/notes"},
        Forge.ANSWERS["/pulls"],
    ]
    # Once it has ended, reading it back works as before.
    assert (await only.approvals.load(approval.id)) is approval


async def test_a_plan_approved_after_a_restart_is_still_made(
    replicas: Replicas, forge_api: Forge
) -> None:
    """Asked for without waiting (as over MCP), so librarian makes it by itself once it is
    approved: also when it was restarted in between and knows the agent only by name."""
    first = await replicas()
    pending = await first.request_plan(a_plan(), AGENT)
    assert isinstance(pending, WriteApproval)
    await gone(first)

    second = await replicas()
    await second.approvals.approve(pending.id, "leads@x.test")
    done = pending
    for _ in range(300):
        done = await second.approvals.load(pending.id) or done
        if done.state in (ApprovalState.EXECUTED, ApprovalState.FAILED):
            break
        await asyncio.sleep(0.02)
    assert done.state is ApprovalState.EXECUTED, done.note
    assert forge_api.order == ["/blobs", "/trees", "/commits", "/refs", "/pulls"]
    # What every step answered was kept, and reads back as it was.
    assert [result["data"] for result in done.step_results][:2] == [
        {"sha": "b10b"},
        {"sha": "7ree"},
    ]


async def test_a_step_that_cannot_be_recorded_ends_the_plan(
    librarian: Librarian, forge: Forge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing more is sent without a record of what was sent so far."""
    record = librarian.approvals.progress

    async def database_gone(approval: WriteApproval) -> bool:
        if len(approval.step_results) == 2:
            raise RuntimeError("the database is gone")
        return await record(approval)

    monkeypatch.setattr(librarian.approvals, "progress", database_gone)
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    with pytest.raises(WriteRefused) as stopped:
        await decided(librarian, task)
    assert re.fullmatch(
        r"plan stopped: step 2 of 5 \(tree\) was made, and nothing after it was sent: "
        r"librarian could not record it \(RuntimeError at test_plans\.py:\d+\)\. The steps "
        r"before it were made and are not undone: blob\.",
        str(stopped.value),
    ), str(stopped.value)
    assert forge.order == ["/blobs", "/trees"]
    approval = next(iter(librarian.approvals._approvals.values()))  # pyright: ignore[reportPrivateUsage]
    assert approval.state is ApprovalState.FAILED
    states = [s["state"] for s in librarian.write_status(approval)["steps"]]
    assert states == ["made", "made", "not sent", "not sent", "not sent"]


async def test_a_step_that_fails_inside_librarian_still_ends_the_plan(
    librarian: Librarian, forge: Forge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Something nobody thought of, in the middle of sending: the plan is not left
    "executing", and the step is not said to be unsent."""
    send = librarian.executor.execute_write

    async def breaks(entry: Any, op: Any, request: Any, caller: Any, **more: Any) -> Any:
        if op.id == "createCommit":
            raise KeyError("something nobody thought of")
        return await send(entry, op, request, caller, **more)

    monkeypatch.setattr(librarian.executor, "execute_write", breaks)
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    with pytest.raises(WriteRefused) as stopped:
        await decided(librarian, task)
    assert re.fullmatch(
        r"plan stopped: step 3 of 5 \(commit\) failed inside librarian \(KeyError at "
        r"test_plans\.py:\d+\)\. It may have reached Forge: check before sending it again\. "
        r"The steps before it were made and are not undone: blob, tree\.",
        str(stopped.value),
    ), str(stopped.value)
    assert "nobody thought of" not in str(stopped.value)  # the message could hold anything
    approval = next(iter(librarian.approvals._approvals.values()))  # pyright: ignore[reportPrivateUsage]
    assert approval.state is ApprovalState.FAILED
    states = [s["state"] for s in librarian.write_status(approval)["steps"]]
    assert states == ["made", "made", "unknown", "not sent", "not sent"]
    assert forge.order == ["/blobs", "/trees"]


def test_how_long_a_write_may_take_before_it_counts_as_interrupted(tmp_path: Path) -> None:
    """Far longer than one request may take, also where requests are allowed to be slow."""
    from librarian.config import Settings

    def after(**settings: Any) -> timedelta:
        return Librarian(
            Settings(registry_dir=tmp_path, secrets_dir=tmp_path, database_url=None, **settings)
        ).approvals.interrupted_after

    assert after() == timedelta(minutes=15)
    assert after(request_timeout_seconds=300) == timedelta(minutes=50)


async def test_a_plan_over_mcp(librarian: Librarian, forge: Forge) -> None:
    """A plan through MCP, against the app served for real."""
    async with served(librarian, write_apis=("tracker", "forge")) as base:
        async with mcp_at(base) as session:
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert "write_plan" in tools
            asked = await session.call_tool(
                "write_plan", {"api": "forge", "steps": steps(), "reason": "Notes for 2.4"}
            )
            pending: dict[str, Any] = asked.structured_content or {}
            assert pending["status"] == "pending_approval", asked.content
            assert "plan of 5 writes on Forge" in pending["message"]
            assert [s["state"] for s in pending["steps"]] == ["waiting"] * 5
            await approve_the_write(librarian)
            status: dict[str, Any] = {}
            for _ in range(200):
                polled = await session.call_tool("write_status", {"approval": pending["approval"]})
                status = polled.structured_content or {}
                if status["state"] == "executed":
                    break
                await asyncio.sleep(0.02)
            assert [s["state"] for s in status["steps"]] == ["made"] * 5
            assert status["result"]["data"]["number"] == 12
            wrong = await session.call_tool(
                "write_plan", {"api": "forge", "steps": [{"id": "x", "operation": ""}]}
            )
            said = " ".join(getattr(part, "text", "") for part in wrong.content)
            assert wrong.is_error and "invalid plan: steps.0.operation" in said
        assert forge.order == ["/blobs", "/trees", "/commits", "/refs", "/pulls"]


async def test_a_plan_over_a2a(librarian: Librarian, forge: Forge) -> None:
    from a2a.helpers.proto_helpers import new_data_part
    from a2a.types import GetTaskRequest, TaskState

    from librarian.config import CallerKey
    from librarian.server import create_app
    from tests.test_server import KEYS, a2a_client, send

    librarian.settings.callers = [
        CallerKey(
            agent="agent-a",
            key_ref="librarian/callers/agent-a",
            write_apis=["forge"],
            owner="leads@x.test",
        )
    ]
    app = create_app(librarian, caller_keys=KEYS)
    app.state.caller_keys.update(KEYS)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=librarian.settings.public_url,
        headers={"Authorization": "Bearer key-a"},
    ) as http:
        command = {"skill": "plan", "api": "forge", "steps": steps(), "reason": "Notes"}
        outcome = await send(librarian, http, [new_data_part(command)])
        assert outcome.final == TaskState.TASK_STATE_AUTH_REQUIRED
        assert any("A plan of 5 writes to Forge is waiting" in text for text in outcome.texts)
        [approval] = librarian.approvals.pending()
        await librarian.approvals.approve(approval.id, "leads@x.test")
        client = await a2a_client(librarian, http)
        task = await client.get_task(GetTaskRequest(id=outcome.task_id))
        for _ in range(200):
            if task.status.state == TaskState.TASK_STATE_COMPLETED:
                break
            await asyncio.sleep(0.02)
            task = await client.get_task(GetTaskRequest(id=outcome.task_id))
        assert task.status.state == TaskState.TASK_STATE_COMPLETED
        from a2a.helpers.proto_helpers import get_data_parts

        data = [d for a in task.artifacts for d in get_data_parts(a.parts)][-1]
        assert data["how"] == "approved" and [s["state"] for s in data["steps"]] == ["made"] * 5
        wrong = await send(
            librarian,
            http,
            [new_data_part({"skill": "plan", "api": "forge", "steps": steps()[1:]})],
        )
        assert wrong.final == TaskState.TASK_STATE_FAILED
        assert any("invalid plan: step 'tree' refers to 'blob.sha'" in text for text in wrong.texts)
        card = (await http.get("/.well-known/agent-card.json")).json()
        assert "plan" in {skill["id"] for skill in card["skills"]}
    assert forge.order == ["/blobs", "/trees", "/commits", "/refs", "/pulls"]


# -- a plan nobody has to be asked about ---------------------------------------------------
#
# A plan asks a person exactly when one of its writes would, sent alone. Where a grant or
# automatic approval covers every step it is made at once; where one step is outside, the
# whole plan waits, as any plan does.

FLOW = ["createBlob", "createTree", "createCommit", "createRef", "createPull"]


async def granted(librarian: Librarian, *operations: str, **more: Any) -> Grant:
    """A grant for the release-notes agent on the forge: these operations (the whole
    flow, when none is named), in one repository unless `pinned_args` says otherwise."""
    # These tests ask for more writes in a minute than an agent gets by default, and
    # are not about that limit.
    librarian.policy.write_rate_limiter.per_minute = 1000
    more.setdefault("pinned_args", dict(WHERE))
    return await librarian.approvals.add_grant(
        Grant(
            agent="release-notes",
            api="forge",
            operations=list(operations) or FLOW,
            created_by="leads@x.test",
            **more,
        )
    )


async def asks(librarian: Librarian, plan: PlanRequest, caller: Caller = AGENT) -> WriteApproval:
    """Ask for a plan that has to wait for a person: the approval it waits on."""
    asked = await librarian._start_plan(plan, caller)  # pyright: ignore[reportPrivateUsage]
    assert isinstance(asked, WriteApproval), "the plan ran with nobody asked"
    assert asked.state is ApprovalState.PENDING
    return asked


def blobs(count: int) -> list[dict[str, Any]]:
    return [
        {"id": f"blob{n}", "operation": "createBlob", "args": WHERE, "body": {"content": str(n)}}
        for n in range(count)
    ]


async def automatic(librarian: Librarian, cap: int, *operations: str) -> None:
    """An approver chose automatic approval for these operations of the forge."""
    librarian.policy.write_rate_limiter.per_minute = 1000  # as in `granted`
    entry = librarian.registry.get("forge")
    assert entry is not None
    chosen = [
        op.model_copy(update={"approval": "auto", "auto_limit_per_day": cap})
        if op.id in operations
        else op
        for op in entry.operations
    ]
    await librarian.registry.save(entry.model_copy(update={"operations": chosen}))


async def test_a_plan_whose_writes_are_all_allowed_needs_nobody(
    librarian: Librarian, forge: Forge, notifier: RecordingNotifier, audit: MemoryAuditSink
) -> None:
    grant = await granted(librarian)
    outcome = await asyncio.wait_for(librarian.plan(a_plan(), AGENT), 5)
    assert forge.order == ["/blobs", "/trees", "/commits", "/refs", "/pulls"]
    assert forge.received[3][1] == {"ref": "refs/heads/notes", "sha": "c0mm17"}
    assert (outcome.how, outcome.grant_id) == ("grant", grant.id)
    assert outcome.message == (
        "Nobody had to be asked: a person allowed writes like these before. "
        "All 5 writes were made, in order."
    )
    assert outcome.steps is not None and [s["state"] for s in outcome.steps] == ["made"] * 5

    # No card and nothing waiting; one notice for the plan, not one for each write.
    assert [kind for kind, _ in notifier.write_events] == ["closed", "grant_used"]
    assert librarian.approvals.pending() == []
    # It is on record as an approved plan is: found by `write_status`, each step with
    # what allowed it, each write with the plan and the step it was.
    assert outcome.approval_id is not None
    record = await librarian.approvals.load(outcome.approval_id)
    assert record is not None
    assert (record.state, record.ran_under, record.decided_by) == (
        ApprovalState.EXECUTED,
        "grant",
        None,
    )
    assert [step.allowed_by for step in record.steps] == [f"grant:{grant.id}"] * 5
    assert librarian.write_status(record)["state"] == "executed"
    events = [event.event for event in audit.events]
    assert events.count("plan_allowed") == 1 and events.count("write") == 5
    assert "write_requested" not in events
    made = [event.extra for event in audit.events if event.event == "write"]
    assert [extra["step"] for extra in made] == ["blob", "tree", "commit", "branch", "pull"]
    assert {extra["approval"] for extra in made} == {record.id}
    # Each write is a use of the grant.
    assert librarian.approvals.grants()[0].uses == 5

    # Over MCP, where a plan otherwise answers "pending": made within the one call.
    again = await librarian.request_plan(a_plan(reason="Release notes for 2.5"), AGENT)
    assert isinstance(again, WriteOutcome) and again.how == "grant"
    assert len(forge.received) == 10 and librarian.approvals.grants()[0].uses == 10


async def test_the_channel_is_told_once_about_a_plan_under_a_grant(
    librarian: Librarian, forge: Forge
) -> None:
    """One message for the plan, after it ran: what it was, and how it ended."""
    posted: list[str] = []

    def slack(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True, "channel": "C1", "ts": "1.2"})

    channel = SlackNotifier(
        "a-token-for-tests",
        "#writes",
        client=httpx.AsyncClient(transport=httpx.MockTransport(slack)),
    )
    librarian.notifier = librarian.approvals.notifier = channel
    await granted(librarian)
    await asyncio.wait_for(librarian.plan(a_plan(), AGENT), 5)
    assert posted == [
        ":robot_face: `release-notes` ran a plan of 5 writes (`createBlob`, `createTree`, "
        "`createCommit`, `createRef`, `createPull`) on Forge under a standing grant (use 5). "
        "All were made, in order."
    ]
    # A plan that stops part of the way is told as that.
    forge.fail["/refs"] = httpx.Response(409, json={"message": "Reference already exists"})
    stopped = await asyncio.wait_for(librarian.plan(a_plan(reason="once more"), AGENT), 5)
    assert stopped.message.startswith("Plan stopped: step 4 of 5 (branch) did not succeed")
    # Under a grant nobody saw the plan beforehand: this message is where a person learns
    # that it stopped, why (in the API's words) and what was made before that.
    assert len(posted) == 2 and posted[1].endswith(
        "(use 10). It stopped: step 4 of 5 (branch) did not succeed: HTTP 409. The API said: "
        "Reference already exists. The steps before it were made and are not undone: blob, "
        "tree, commit."
    )
    # A write sent alone under the same grant is named by what it was, not by the first
    # of the grant's operations.
    pull = WriteRequest(api="forge", operation="createPull", args=WHERE, body={"title": "More"})
    await asyncio.wait_for(librarian.write(pull, AGENT), 5)
    assert posted[2].startswith(
        ":robot_face: `release-notes` ran `createPull` on Forge under a standing grant (use 11)."
    )


async def test_one_write_outside_the_grants_and_the_whole_plan_waits(
    librarian: Librarian, forge: Forge
) -> None:
    grant = await granted(librarian, *FLOW[:4])  # everything but opening the pull request
    asked = await asks(librarian, a_plan())
    assert forge.received == [] and len(asked.steps) == 5
    assert all(not step.allowed_by for step in asked.steps)
    assert librarian.approvals.grants()[0].uses == 0  # no use is taken for a plan that waits
    await librarian.approvals.deny(asked.id, "leads@x.test")

    # A grant for another repository, or another agent's, covers none of it.
    await librarian.approvals.revoke_grant(grant.id, "leads@x.test")
    await granted(librarian, pinned_args={"owner": "acme", "repo": "website"})
    await librarian.approvals.add_grant(
        Grant(agent="someone-else", api="forge", operations=FLOW, created_by="leads@x.test")
    )
    await asks(librarian, a_plan())
    assert forge.received == []


async def test_what_a_grant_keeps_fixed_has_to_be_written_in_the_plan(
    librarian: Librarian, forge: Forge
) -> None:
    """Labelling is allowed for pull request 12. A plan that takes the number from the
    step that opens the pull request will get 12, but nobody can know that yet."""
    await granted(librarian)
    await granted(librarian, "labelPull", pinned_args={**WHERE, "number": "12"})
    label: dict[str, Any] = {
        "id": "label",
        "operation": "labelPull",
        "args": {**WHERE, "number": {"$from": "pull.number"}},
        "body": {"labels": ["notes"]},
    }
    await asks(librarian, a_plan(steps=[*steps(), label]))
    assert forge.received == []
    label["args"] = {**WHERE, "number": 12}  # written out, it is covered
    outcome = await asyncio.wait_for(librarian.plan(a_plan(steps=[*steps(), label]), AGENT), 5)
    assert outcome.how == "grant" and len(forge.received) == 6


async def test_a_delete_is_asked_about_each_time_whatever_is_granted(
    librarian: Librarian, forge: Forge
) -> None:
    # No approval page makes such a grant. A config file can declare one.
    await granted(librarian, *FLOW, "deleteRef")
    tidy = {"id": "tidy", "operation": "deleteRef", "args": {**WHERE, "ref": "notes"}}
    asked = await asks(librarian, a_plan(steps=[*steps(), tidy]))
    assert not asked.rememberable and forge.received == []
    with pytest.raises(ApprovalError, match="can only be approved as it is"):
        await librarian.approvals.approve(asked.id, "leads@x.test", remember=True)
    link = librarian.approvals.link(asked).removeprefix(librarian.settings.public_url)
    page = page_client(librarian).get(link).text
    assert "allow similar" not in page and "can only be approved as it stands" in page
    # Sent alone it waits too: no grant covers a DELETE, wherever the grant comes from.
    alone = await librarian._start_write(  # pyright: ignore[reportPrivateUsage]
        WriteRequest(api="forge", operation="deleteRef", args={**WHERE, "ref": "notes"}), AGENT
    )
    assert isinstance(alone, WriteApproval) and forge.received == []


async def test_automatic_approval_counts_for_each_step_of_a_plan(
    librarian: Librarian, forge: Forge, audit: MemoryAuditSink
) -> None:
    await automatic(librarian, 2, *FLOW)
    outcome = await asyncio.wait_for(librarian.plan(a_plan(), AGENT), 5)
    assert (outcome.how, outcome.grant_id) == ("auto", None) and len(forge.received) == 5
    assert outcome.message == (
        "Nobody had to be asked: an approver chose automatic approval for these operations. "
        "All 5 writes were made, in order."
    )
    counted = [event for event in audit.events if event.event == "write_auto"]
    assert len(counted) == 5 and counted[0].detail == "auto-approved (1 of 2 today), in a plan"

    # Each of the five has had one of its two for today. A plan that would take an
    # operation past its cap waits for a person, and counts nothing.
    await asks(librarian, a_plan(steps=blobs(2)))
    assert len([event for event in audit.events if event.event == "write_auto"]) == 5
    one_more = await asyncio.wait_for(librarian.plan(a_plan(steps=blobs(1)), AGENT), 5)
    assert one_more.how == "auto" and len(forge.received) == 6
    await asks(librarian, a_plan(steps=blobs(1), reason="a third today"))


async def test_a_grant_and_automatic_approval_can_cover_a_plan_between_them(
    librarian: Librarian, forge: Forge
) -> None:
    grant = await granted(librarian, *FLOW[:4])
    await automatic(librarian, 10, "createPull")
    outcome = await asyncio.wait_for(librarian.plan(a_plan(), AGENT), 5)
    assert (outcome.how, outcome.grant_id) == ("grant", grant.id) and len(forge.received) == 5
    assert outcome.approval_id is not None
    record = await librarian.approvals.load(outcome.approval_id)
    assert record is not None
    assert [step.allowed_by for step in record.steps] == [f"grant:{grant.id}"] * 4 + ["auto"]


async def test_a_plan_needs_a_use_of_the_grant_for_each_of_its_writes(
    librarian: Librarian, forge: Forge
) -> None:
    grant = await granted(librarian, max_uses=7)
    assert (await asyncio.wait_for(librarian.plan(a_plan(), AGENT), 5)).how == "grant"
    # Two uses are left and the next plan needs five: it waits, and takes none.
    await asks(librarian, a_plan(reason="Release notes for 2.5"))
    assert librarian.approvals.grants()[0].uses == 5 and len(forge.received) == 5
    # A cap for the day is counted the same way.
    await librarian.approvals.revoke_grant(grant.id, "leads@x.test")
    await granted(librarian, max_uses_per_day=4)
    await asks(librarian, a_plan(reason="Release notes for 2.6"))
    assert librarian.approvals.grants()[0].uses_today == 0 and len(forge.received) == 5
    # Two writes fit into the day, twice.
    for round_ in range(2):
        fits = await asyncio.wait_for(librarian.plan(a_plan(steps=blobs(2)), AGENT), 5)
        assert fits.how == "grant" and len(forge.received) == 7 + 2 * round_
    await asks(librarian, a_plan(steps=blobs(1)))


async def test_a_plan_that_takes_a_grants_last_uses_is_still_made_in_full(
    librarian: Librarian, forge: Forge
) -> None:
    """Its uses are taken before the first write is sent, so by then the grant is used
    up. That is not the grant being taken back: every step is still sent."""
    await granted(librarian, max_uses=5)
    outcome = await asyncio.wait_for(librarian.plan(a_plan(), AGENT), 5)
    assert outcome.how == "grant" and len(forge.received) == 5
    assert librarian.approvals.grants() == []  # nothing left of it
    await asks(librarian, a_plan(reason="Release notes for 2.5"))


async def test_a_use_taken_by_someone_else_meanwhile_makes_the_plan_wait(
    librarian: Librarian, forge: Forge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Looking whether a grant has room for the plan and taking its uses are two moments.
    A write on another replica can take the last use in between: then the plan is not
    made on the uses it did get, it waits for a person, whole."""
    await granted(librarian, max_uses=5)
    take = librarian.approvals.take_use
    taken = 0

    async def but_the_third_is_gone(grant: Grant) -> bool:
        nonlocal taken
        taken += 1
        return taken < 3 and await take(grant)

    monkeypatch.setattr(librarian.approvals, "take_use", but_the_third_is_gone)
    asked = await asks(librarian, a_plan())
    assert forge.received == [] and taken == 3
    assert all(not step.allowed_by for step in asked.steps)


async def test_two_plans_at_once_cannot_both_run_on_uses_enough_for_one(
    replicas: Replicas, forge_api: Forge
) -> None:
    a, b = await replicas(), await replicas()
    for one in (a, b):
        one.policy.write_rate_limiter.per_minute = 1000
    await a.approvals.add_grant(
        Grant(
            agent="release-notes",
            api="forge",
            operations=FLOW,
            pinned_args=dict(WHERE),
            created_by="leads@x.test",
            max_uses=7,
        )
    )
    # Each needs five of the seven, and each sees seven when it looks.
    first, second = await asyncio.gather(
        a.request_plan(a_plan(reason="through A"), AGENT),
        b.request_plan(a_plan(reason="through B"), AGENT),
    )
    ran = [outcome for outcome in (first, second) if isinstance(outcome, WriteOutcome)]
    assert len(ran) <= 1 and len(forge_api.received) == 5 * len(ran)
    await a.approvals.refresh()
    assert all(g.uses <= 7 for g in a.approvals.grants(include_inactive=True))
    for outcome in (first, second):  # what did not run waits for a person, whole
        if isinstance(outcome, WriteApproval):
            assert outcome.state is ApprovalState.PENDING
            assert all(not step.allowed_by for step in outcome.steps)


async def test_yesterdays_automatic_writes_do_not_count_against_todays_plan(
    replicas: Replicas, forge_api: Forge
) -> None:
    a = await replicas()
    assert a.state is not None
    await automatic(a, 1, *FLOW)
    yesterday = int(datetime.now(UTC).timestamp() // 86400) - 1
    for name in FLOW:
        await a.state.count_hit(f"auto:forge:{name}", yesterday)  # the cap of one, used
    outcome = await asyncio.wait_for(a.plan(a_plan(), AGENT), 10)
    assert outcome.how == "auto" and len(forge_api.received) == 5
    await asks(a, a_plan(reason="a second today"))  # today's one each is gone now


async def test_revoking_a_grant_stops_a_plan_that_is_under_way(
    librarian: Librarian, forge: Forge, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant = await granted(librarian)
    send = librarian.executor.execute_write

    async def and_then_revoke(*args: Any, **kwargs: Any) -> Any:
        result = await send(*args, **kwargs)
        if len(forge.received) == 2:  # the tree has just been made
            await librarian.approvals.revoke_grant(grant.id, "leads@x.test")
        return result

    monkeypatch.setattr(librarian.executor, "execute_write", and_then_revoke)
    with pytest.raises(WriteRefused) as stopped:
        await asyncio.wait_for(librarian.plan(a_plan(), AGENT), 5)
    assert forge.order == ["/blobs", "/trees"]
    assert str(stopped.value) == (
        "plan stopped: step 3 of 5 (commit) is no longer allowed without asking: the grant "
        "it ran under was revoked or has expired. The steps before it were made and are "
        "not undone: blob, tree."
    )
    [record] = [a for a in librarian.approvals._approvals.values() if a.steps]  # pyright: ignore[reportPrivateUsage]
    assert record.state is ApprovalState.FAILED
    assert [step["state"] for step in librarian.write_status(record)["steps"]] == [
        "made",
        "made",
        "not sent",
        "not sent",
        "not sent",
    ]


async def test_requiring_approval_again_stops_a_plan_that_is_under_way(
    librarian: Librarian, forge: Forge, monkeypatch: pytest.MonkeyPatch
) -> None:
    await automatic(librarian, 10, *FLOW)
    send = librarian.executor.execute_write

    async def and_then_require_approval(*args: Any, **kwargs: Any) -> Any:
        result = await send(*args, **kwargs)
        if len(forge.received) == 1:  # the approver's one click, after the first write
            entry = librarian.registry.get("forge")
            assert entry is not None
            each = [op.model_copy(update={"approval": "each"}) for op in entry.operations]
            await librarian.registry.save(entry.model_copy(update={"operations": each}))
        return result

    monkeypatch.setattr(librarian.executor, "execute_write", and_then_require_approval)
    with pytest.raises(WriteRefused) as stopped:
        await asyncio.wait_for(librarian.plan(a_plan(), AGENT), 5)
    assert forge.order == ["/blobs"]
    assert str(stopped.value).startswith(
        "plan stopped: step 2 of 5 (tree) is no longer allowed without asking: approval is "
        "required again for this operation. The steps before it were made"
    )


async def test_a_plan_nobody_approved_is_kept_as_an_approved_one_is(
    replicas: Replicas, forge_api: Forge
) -> None:
    a, b = await replicas(), await replicas()
    assert a.state is not None
    grant = await a.approvals.add_grant(
        Grant(
            agent="release-notes",
            api="forge",
            operations=FLOW,
            pinned_args=dict(WHERE),
            created_by="leads@x.test",
            max_uses=12,
        )
    )
    # Allowed through one replica, asked for through the other: made at once.
    outcome = await asyncio.wait_for(b.plan(a_plan(idempotency_key="notes-2.4"), AGENT), 10)
    assert outcome.how == "grant" and len(forge_api.received) == 5
    assert outcome.approval_id is not None
    kept = json.loads(await a.state.get_doc("approval", outcome.approval_id) or "{}")
    assert (kept["state"], kept["ran_under"], kept["grant_id"]) == ("executed", "grant", grant.id)
    assert [step["allowed_by"] for step in kept["steps"]] == [f"grant:{grant.id}"] * 5
    assert len(kept["step_results"]) == 5
    # Asked for again with the same key, through either replica, it is not made again.
    again = await asyncio.wait_for(a.plan(a_plan(idempotency_key="notes-2.4"), AGENT), 10)
    assert again.how == "idempotent" and len(forge_api.received) == 5
    # Its five uses are counted once, for both replicas.
    for one in (a, b):
        await one.approvals.refresh()
        assert [g.uses for g in one.approvals.grants()] == [5]

    # Revoked through one replica, the next plan through the other waits for a person.
    await a.approvals.revoke_grant(grant.id, "leads@x.test")
    asked = await asks(b, a_plan(reason="Release notes for 2.5"))
    assert len(forge_api.received) == 5
    # A plan a person is asked about is kept without the field that says what allowed a
    # step: a replica of a version before 0.25 would refuse a step that has it.
    waiting_one = json.loads(await a.state.get_doc("approval", asked.id) or "{}")
    assert all("allowed_by" not in step for step in waiting_one["steps"])
    assert PlannedStep.model_validate(waiting_one["steps"][0]).allowed_by == ""


# -- approving a plan, and plans like it from now on --------------------------------------


def test_what_a_grant_for_plans_like_this_one_can_keep_fixed() -> None:
    def planned(*found: dict[str, Any]) -> list[PlannedStep]:
        return [PlannedStep.model_validate(step) for step in found]

    assert fixable_args(planned(*steps())) == {
        "owner": ("acme", FLOW),
        "repo": ("payments", FLOW),
    }
    # An argument only one of the writes takes can be kept as well, in that write: the
    # pull request a label goes on, the branch that a flow moves.
    label = {"id": "label", "operation": "labelPull", "args": {**WHERE, "number": 12}}
    found = fixable_args(planned(*steps(), label))
    assert found["number"] == ("12", ["labelPull"])
    assert found["owner"] == ("acme", [*FLOW, "labelPull"])
    # Not one that a step takes from an earlier step's answer,
    later = {**label, "args": {**WHERE, "number": {"$from": "pull.number"}}}
    assert set(fixable_args(planned(*steps(), later))) == {"owner", "repo"}
    assert set(fixable_args(planned(*steps(), label, {**later, "id": "again"}))) == {
        "owner",
        "repo",
    }
    # or that two steps give different values for,
    elsewhere = {"id": "other", "operation": "createBlob", "args": {**WHERE, "repo": "website"}}
    assert set(fixable_args(planned(*steps(), elsewhere))) == {"owner"}
    second = {**label, "id": "second", "args": {**WHERE, "number": 13}}
    assert "number" not in fixable_args(planned(*steps(), label, second))
    # or that one step of an operation gives and another step of it leaves out.
    bare = {**label, "id": "bare", "args": WHERE}
    assert "number" not in fixable_args(planned(*steps(), label, bare))
    assert fixable_args([]) == {}


async def test_approving_a_plan_can_allow_plans_like_it(librarian: Librarian, forge: Forge) -> None:
    librarian.policy.write_rate_limiter.per_minute = 1000  # as in `granted`
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    [approval] = await waiting(librarian)
    link = librarian.approvals.link(approval).removeprefix(librarian.settings.public_url)
    c = page_client(librarian)
    page = c.get(link).text
    offered = page[page.index("Approve and allow similar plans") :]
    assert all(f"<code>{name}</code>" in offered for name in FLOW)
    assert "one at a time or as a plan" in offered and "name=max_uses_per_day" in offered
    done = c.post(
        link.split("?")[0],
        data={
            "t": link.split("t=")[1],
            "action": "grant",
            "pin": ["owner", "repo"],
            "days": "30",
            "max_uses_per_day": "20",
        },
    )
    assert done.status_code == 200 and "Plans like it are now allowed by a grant." in done.text
    outcome = await asyncio.wait_for(task, 5)
    assert outcome.how == "approved" and len(forge.received) == 5  # this one, a person approved

    [grant] = librarian.approvals.grants()
    assert grant.operations == FLOW and grant.operation == "createBlob"
    assert grant.pinned_args == {"owner": "acme", "repo": "payments"}
    assert grant.pinned_in == {}  # every write of the plan takes both
    assert (grant.max_uses, grant.max_uses_per_day, grant.uses) == (None, 20, 0)
    assert grant.expires_at is not None
    assert timedelta(days=29) < grant.expires_at - datetime.now(UTC) <= timedelta(days=30)
    assert (approval.decision, approval.grant_id) == ("grant", grant.id)
    assert write_reply(approval).endswith("in order. Plans like it are now allowed by a grant.")

    # The next plan like it: other content, the same kinds of write, the same repository.
    other = steps()
    other[0]["body"] = {"content": "other notes"}
    again = await asyncio.wait_for(librarian.plan(a_plan(steps=other), AGENT), 5)
    assert again.how == "grant" and len(forge.received) == 10
    # One of those writes sent alone, too.
    pull = WriteRequest(api="forge", operation="createPull", args=WHERE, body={"title": "More"})
    assert (await asyncio.wait_for(librarian.write(pull, AGENT), 5)).how == "grant"
    # In another repository, or a kind of write the plan did not have: a person is asked.
    elsewhere = {"owner": "acme", "repo": "website"}
    there = await librarian._start_write(  # pyright: ignore[reportPrivateUsage]
        pull.model_copy(update={"args": elsewhere}), AGENT
    )
    label = await librarian._start_write(  # pyright: ignore[reportPrivateUsage]
        WriteRequest(api="forge", operation="labelPull", args={**WHERE, "number": 12}, body={}),
        AGENT,
    )
    assert isinstance(there, WriteApproval) and isinstance(label, WriteApproval)
    assert len(forge.received) == 11


async def test_plans_like_it_are_about_the_same_pull_request_unless_the_approver_says_otherwise(
    librarian: Librarian, forge: Forge, router: Router, audit: MemoryAuditSink
) -> None:
    """A plan's last write often has an argument the others lack: the branch it moves,
    the pull request it changes. A grant for plans like it keeps that fixed too, in that
    write. Otherwise approving one push to one branch would allow pushes to all of them."""
    librarian.policy.write_rate_limiter.per_minute = 1000  # as in `granted`
    label = {
        "id": "label",
        "operation": "labelPull",
        "args": {**WHERE, "number": 12},
        "body": {"labels": ["notes"]},
    }
    flow = [*steps(), label]
    task = asyncio.create_task(librarian.plan(a_plan(steps=flow), AGENT))
    [approval] = await waiting(librarian)
    link = librarian.approvals.link(approval).removeprefix(librarian.settings.public_url)
    c = page_client(librarian)
    page = c.get(link).text
    offered = page[page.index("Approve and allow similar plans") :]
    # Offered and ticked: what every write takes, and what one write takes, with where.
    assert "name=pin value='owner' checked> keep <code>owner</code> = &quot;acme&quot;</label>" in (
        offered
    )
    assert (
        "name=pin value='number' checked> keep <code>number</code> = &quot;12&quot; "
        "<span class=muted>in <code>labelPull</code></span></label>"
    ) in offered
    assert "is held in the writes that take it. Unchecked" in " ".join(offered.split())
    done = c.post(
        link.split("?")[0],
        data={
            "t": link.split("t=")[1],
            "action": "grant",
            "pin": ["owner", "repo", "number"],
            "days": "7",
        },
    )
    assert done.status_code == 200, done.text
    await asyncio.wait_for(task, 5)
    [grant] = librarian.approvals.grants()
    assert grant.pinned_args == {"owner": "acme", "repo": "payments", "number": "12"}
    assert grant.pinned_in == {"number": ["labelPull"]}
    [made] = [event for event in audit.events if event.event == "grant_created"]
    assert made.extra["pinned_in"] == {"number": ["labelPull"]}

    # The same plan again needs nobody: the five writes that have no pull request are
    # not held to one.
    again = await asyncio.wait_for(librarian.plan(a_plan(steps=flow), AGENT), 5)
    assert again.how == "grant" and len(forge.received) == 12
    # Another pull request: a person is asked, for the plan and for that write alone.
    other = {**label, "args": {**WHERE, "number": 13}}
    asked = await asks(librarian, a_plan(steps=[*steps(), other]))
    await librarian.approvals.deny(asked.id, "leads@x.test")

    def labelling(number: int) -> WriteRequest:
        return WriteRequest(
            api="forge", operation="labelPull", args={**WHERE, "number": number}, body={}
        )

    alone = await librarian._start_write(labelling(13), AGENT)  # pyright: ignore[reportPrivateUsage]
    assert isinstance(alone, WriteApproval) and len(forge.received) == 12
    await librarian.approvals.deny(alone.id, "leads@x.test")
    assert (await asyncio.wait_for(librarian.write(labelling(12), AGENT), 5)).how == "grant"

    # Left unticked, the pull request is free: the approver's choice, said on the page.
    await librarian.approvals.revoke_grant(grant.id, "leads@x.test")
    approval = await asks(librarian, a_plan(steps=flow))
    await librarian.approvals.approve(
        approval.id, "leads@x.test", remember=True, pin=["owner", "repo"]
    )
    router.add("POST", f"{FORGE_URL}/repos/acme/payments/pulls/13/labels", forge.handle)
    forge.answers["/pulls/13/labels"] = {"labels": ["notes"]}
    assert (await asyncio.wait_for(librarian.write(labelling(13), AGENT), 5)).how == "grant"


async def test_arguments_left_unticked_are_free_in_plans_like_it(
    librarian: Librarian, forge: Forge
) -> None:
    librarian.policy.write_rate_limiter.per_minute = 1000  # as in `granted`
    task = asyncio.create_task(librarian.plan(a_plan(), AGENT))
    [approval] = await waiting(librarian)
    # Kept fixed: the organisation. Not the repository, and nothing the plan did not give.
    await librarian.approvals.approve(
        approval.id, "leads@x.test", remember=True, pin=["owner", "number", "nonsense"]
    )
    await asyncio.wait_for(task, 5)
    [grant] = librarian.approvals.grants()
    assert grant.pinned_args == {"owner": "acme"}
    await librarian.approvals.revoke_grant(grant.id, "leads@x.test")

    # A plan across two repositories: the repository cannot be kept fixed, even if asked
    # for, because no one value of it would cover every step.
    forge.answers["/blobs"] = {"sha": "b10b"}
    across = [
        *steps(),
        {"id": "other", "operation": "createPull", "args": {"owner": "acme", "repo": "website"}},
    ]
    asked = await asks(librarian, a_plan(steps=across))
    await librarian.approvals.approve(
        asked.id, "leads@x.test", remember=True, pin=["owner", "repo"]
    )
    [grant] = librarian.approvals.grants()
    assert grant.pinned_args == {"owner": "acme"} and grant.operations == FLOW
