"""Writes without a person asked each time, with more than one replica.

Every replica has a memory of its own, and one database between them. What a person
decided through one replica has to hold on the others at once: a grant made, a grant
revoked, a cap on its uses. And a write that waits for a person waits once, whichever
replica was asked for it.

Each test starts two or more librarians on one database, as a deployment with
`replicaCount: 2` does. With LIBRARIAN_TEST_POSTGRES_URL they also run against a real
Postgres, where two replicas truly write at the same moment.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from librarian.approvals import (
    ApprovalError,
    ApprovalState,
    Grant,
    WriteApproval,
    _day_key,  # pyright: ignore[reportPrivateUsage]
)
from librarian.audit import MemoryAuditSink
from librarian.calls import Caller, WriteRequest
from librarian.config import GrantSettings, Settings, WriteSettings
from librarian.console import console_routes
from librarian.plans import PlanRequest
from librarian.policy import SharedRateLimiter
from librarian.secrets import FileSecretStore
from librarian.service import Librarian, WriteOutcome
from tests.conftest import BASE, TRACKER, RecordingNotifier, Router, write_entries
from tests.test_hostile_api import DATABASES, emptied

BOT = Caller(agent="notes-bot", owner="kim@x.test", write_apis=("tracker",))
KIM = "kim@x.test"
SIGNED_IN = {"X-Auth-Request-Email": "sam@x.test", "X-Auth-Request-Groups": "api-approvers"}
ISSUES = ("PAY-1", "PAY-2", "PAY-3")
# A grant as an operator declares it for an agent nobody sits at: two comments a day.
DECLARED = GrantSettings(
    agent="notes-bot", api="tracker", operation="addComment", max_uses_per_day=2
)

Replicas = Callable[..., Awaitable[Librarian]]


@pytest.fixture(params=DATABASES)
async def replica(
    request: pytest.FixtureRequest, tmp_path: Path, router: Router
) -> AsyncIterator[Replicas]:
    """One deployment: every call starts another replica of it on the same database."""
    url: str = request.param or f"sqlite+aiosqlite:///{tmp_path}/state.db"
    if request.param:
        await emptied(url)
    write_entries(tmp_path / "registry", TRACKER)
    await FileSecretStore(tmp_path / "secrets").put("tracker/write", "write-key")
    for key in ISSUES:
        router.add(
            "POST", f"{BASE}/v1/issues/{key}/comments", lambda r: httpx.Response(201, json={})
        )
    started: list[Librarian] = []

    async def another(*declared: GrantSettings) -> Librarian:
        settings = Settings(
            registry_dir=tmp_path / "registry",
            secrets_dir=tmp_path / "secrets",
            database_url=url,
            public_url="https://librarian.example.test",
            allow_private_networks=True,
            rate_limit_per_minute=100_000,
            # The limit on writes a minute is not what these tests are about.
            writes=WriteSettings(rate_limit_per_minute=100_000, grants=list(declared)),
        )
        settings.approvers.mode = "trusted_header"
        settings.approvers.group = "api-approvers"
        one = Librarian(
            settings,
            secrets_store=FileSecretStore(tmp_path / "secrets"),
            audit=MemoryAuditSink(),
            notifier=RecordingNotifier(),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(router)),
        )
        await one.start()
        started.append(one)
        return one

    yield another
    for one in started:
        await one.aclose()


def rounds(one: Librarian, few: int, many: int) -> int:
    """How often to try for a race: often on Postgres, where two replicas truly write at
    once; a few times on SQLite, which takes one write at a time and slowly."""
    return many if (one.settings.database_url or "").startswith("postgresql") else few


def comment(key: str = "PAY-1", text: str = "hello") -> WriteRequest:
    return WriteRequest(
        api="tracker", operation="addComment", args={"key": key}, body={"body": text}
    )


def sent(router: Router) -> list[str]:
    """The comments that reached the API, in order."""
    return [
        json.loads(request.content)["body"]
        for request in router.requests
        if request.method == "POST"
    ]


def ran(outcome: WriteOutcome | WriteApproval) -> bool:
    """Whether the write was made at once under a grant. Otherwise a person was asked."""
    if isinstance(outcome, WriteApproval):
        assert outcome.state is ApprovalState.PENDING
        return False
    assert outcome.how == "grant"
    return True


async def allow_similar(
    librarian: Librarian, request: WriteRequest | None = None, **how: Any
) -> str:
    """Ask for a write through this replica, and approve it there with "allow similar"."""
    asked = await librarian.request_write(request or comment(text="the first"), BOT)
    assert isinstance(asked, WriteApproval)
    how.setdefault("pin", [])
    approved = await librarian.approvals.approve(asked.id, KIM, remember=True, **how)
    assert approved.grant_id is not None
    await settled(librarian, asked.id)
    return approved.grant_id


async def settled(librarian: Librarian, approval_id: str) -> WriteApproval:
    """Wait until librarian has made a write it was asked for without waiting."""
    for _ in range(500):
        approval = await librarian.approvals.load(approval_id)
        assert approval is not None
        if approval.state not in (
            ApprovalState.PENDING,
            ApprovalState.APPROVED,
            ApprovalState.EXECUTING,
        ):
            return approval
        await asyncio.sleep(0.01)
    raise AssertionError("the write was never made")


def pages(librarian: Librarian) -> httpx.AsyncClient:
    """The console of one replica, as a signed-in approver's browser reaches it."""
    app = Starlette(routes=console_routes(librarian))
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://console", headers=SIGNED_IN
    )


def form_token(librarian: Librarian) -> str:
    return librarian.approvals.page_token("console", SIGNED_IN["X-Auth-Request-Email"])


# -- a grant is one grant for all replicas ---------------------------------------------------


async def test_a_grant_made_through_one_replica_counts_on_the_other(
    replica: Replicas, router: Router
) -> None:
    a, b = await replica(), await replica()
    grant = await allow_similar(a)  # the approver's browser reached A; B was running already
    assert ran(await b.request_write(comment("PAY-2", "through B"), BOT))
    assert ran(await a.request_write(comment("PAY-3", "through A"), BOT))
    assert sent(router) == ["the first", "through B", "through A"]
    # Both know which grant it was, and how often it has been used.
    for one in (a, b):
        await one.approvals.refresh()
        assert [(g.id, g.uses) for g in one.approvals.grants()] == [(grant, 2)]


async def test_a_revoke_holds_on_every_replica_and_nothing_takes_it_back(
    replica: Replicas, router: Router
) -> None:
    a = await replica()
    grant = await allow_similar(a)
    b = await replica()  # started after: both have the grant from the start
    assert ran(await b.request_write(comment(text="while it holds"), BOT))

    await a.approvals.revoke_grant(grant, KIM)  # the kill switch, through A
    assert not ran(await b.request_write(comment(text="after, through B"), BOT))
    assert not ran(await a.request_write(comment(text="after, through A"), BOT))
    assert sent(router) == ["the first", "while it holds"]

    # B's own copy of the grant is from before the revoke. Nothing B does with the grant
    # puts that copy back: not being asked for it, and not an approver's change to it.
    with pytest.raises(ApprovalError, match="no longer active"):
        await b.approvals.adjust_grant(grant, KIM, days=None)
    with pytest.raises(ApprovalError, match="no longer active"):
        await b.approvals.set_grant_notices(grant, KIM, on=False)
    assert b.state is not None
    kept = json.loads(await b.state.get_doc("grant", grant) or "{}")
    assert kept["revoked"] is True
    assert await b.state.list_docs("grant", "active") == []

    c = await replica()  # and it is still revoked after every replica has restarted
    assert c.approvals.grants() == []
    assert not ran(await c.request_write(comment(text="after a restart"), BOT))
    assert len(sent(router)) == 2


async def test_a_revoke_wins_over_a_change_made_from_an_older_copy(replica: Replicas) -> None:
    """Two approvers at once, on two replicas: one revokes, one gives the grant more
    time from a page loaded before. The grant ends up revoked, whichever came first."""
    a, b = await replica(), await replica()
    grant = await allow_similar(a)
    await b.approvals.refresh()
    stale = next(g for g in b.approvals.grants() if g.id == grant)
    await a.approvals.revoke_grant(grant, KIM)
    stale.expires_at = None  # what B is about to write: "until revoked", still active
    with pytest.raises(ApprovalError, match="no longer active"):
        await b.approvals._change_grant(stale)  # pyright: ignore[reportPrivateUsage]
    assert not ran(await b.request_write(comment(text="after"), BOT))
    assert not ran(await a.request_write(comment(text="after"), BOT))


async def test_a_new_expiry_and_the_notices_reach_the_other_replica(
    replica: Replicas, router: Router
) -> None:
    a, b = await replica(), await replica()
    grant = await allow_similar(a, grant_days=None)  # until revoked
    await b.approvals.adjust_grant(grant, KIM, days=3)
    await b.approvals.set_grant_notices(grant, KIM, on=False)
    assert ran(await a.request_write(comment(text="quietly"), BOT))
    seen = a.approvals.grants()[0]
    assert seen.expires_at is not None and not seen.notify_owner
    assert isinstance(a.notifier, RecordingNotifier)
    assert "grant_used" not in [event for event, _ in a.notifier.write_events]
    # Changing a grant does not start its count again.
    await b.approvals.refresh()
    assert b.approvals.grants()[0].uses == 1


async def test_a_cap_on_uses_is_one_cap_for_all_replicas(replica: Replicas, router: Router) -> None:
    a, b = await replica(), await replica()
    await allow_similar(a, grant_uses=3)
    # Ten at once, five through each replica: three of them have a use of the grant.
    asked = await asyncio.gather(
        *((a if n % 2 else b).request_write(comment("PAY-2", f"write {n}"), BOT) for n in range(10))
    )
    assert sum(ran(outcome) for outcome in asked) == 3
    assert len(sent(router)) == 1 + 3
    # The same request never waits twice: seven writes were asked for, each a different one.
    assert len({outcome.id for outcome in asked if isinstance(outcome, WriteApproval)}) == 7
    for one in (a, b):
        assert not ran(await one.request_write(comment("PAY-3", "one more"), BOT))
        await one.approvals.refresh()
        assert one.approvals.grants() == []  # used up
        used_up = one.approvals.grants(include_inactive=True)[0]
        assert (used_up.uses, used_up.max_uses) == (3, 3)


async def test_a_cap_for_the_day_is_one_cap_and_spares_the_uses_in_all(
    replica: Replicas, router: Router
) -> None:
    a, b = await replica(), await replica()
    grant = await a.approvals.add_grant(
        Grant(
            agent="notes-bot",
            api="tracker",
            operation="addComment",
            created_by=KIM,
            max_uses=5,
            max_uses_per_day=2,
        )
    )
    assert ran(await a.request_write(comment(text="one"), BOT))
    assert ran(await b.request_write(comment(text="two"), BOT))
    for n in range(4):  # the day's two are gone, on either replica
        assert not ran(await (a, b)[n % 2].request_write(comment("PAY-2", f"more {n}"), BOT))
    assert sent(router) == ["one", "two"]
    await a.approvals.refresh()
    now = a.approvals.grants(include_inactive=True)[0]
    # Being refused for today did not use up the grant: three of its five are left.
    assert (now.id, now.uses, now.uses_today) == (grant.id, 2, 2)


async def both_see(a: Librarian, b: Librarian, grant_id: str) -> list[Grant]:
    """The grant as each of two replicas has just read it."""
    seen: list[Grant] = []
    for one in (a, b):
        await one.approvals.refresh_grants()
        seen.append(next(g for g in one.approvals.grants() if g.id == grant_id))
    return seen


async def take(a: Librarian, b: Librarian, seen: list[Grant], times: int) -> int:
    """Both replicas take uses of the grant at once, each going by what it read before
    any was taken. How many they got between them."""
    now = datetime.now(UTC)
    got = await asyncio.gather(
        *(
            (a, b)[n % 2].approvals._take_use(seen[n % 2].model_copy(), now)  # pyright: ignore[reportPrivateUsage]
            for n in range(times)
        )
    )
    return sum(got)


async def test_two_replicas_that_both_see_a_use_left_cannot_both_take_it(
    replica: Replicas,
) -> None:
    """A replica looks whether a grant has a use left, and then takes one. In between
    another replica can take it. So looking decides nothing: taking does, and the
    database hands out each use once."""
    a, b = await replica(), await replica()
    assert a.state is not None

    def grant(**caps: Any) -> Grant:
        return Grant(
            agent="notes-bot", api="tracker", operation="addComment", created_by=KIM, **caps
        )

    in_all = await a.approvals.add_grant(grant(max_uses=3))
    seen = await both_see(a, b, in_all.id)
    assert [g.uses for g in seen] == [0, 0]
    assert await take(a, b, seen, 8) == 3

    # A cap for the day and one in all: the day's is what refuses, and a refusal for
    # today does not cost one of the uses in all.
    daily = await a.approvals.add_grant(grant(max_uses=5, max_uses_per_day=2))
    assert await take(a, b, await both_see(a, b, daily.id), 8) == 2
    assert await a.state.hits([f"grant:{daily.id}"]) == {f"grant:{daily.id}": (0, 2)}

    # Uses an older version counted in the grant's record come first.
    older = grant(id="from-0-24-0", max_uses=5, uses=3)
    await a.state.save_doc("grant", older.id, "active", older.model_dump_json())
    seen = await both_see(a, b, older.id)
    assert [g.uses for g in seen] == [3, 3]
    assert await take(a, b, seen, 8) == 2


async def test_uses_counted_by_an_older_version_still_count(
    replica: Replicas, router: Router
) -> None:
    """Before 0.24.1 a grant's uses were kept in the grant's own record. They are not
    lost: what is counted since comes on top."""
    a = await replica()
    assert a.state is not None
    older = Grant(
        id="from-0-24-0",
        agent="notes-bot",
        api="tracker",
        operation="addComment",
        created_by=KIM,
        max_uses=5,
        uses=3,
        uses_today=3,
        day="2026-12-01",
    )
    await a.state.save_doc("grant", older.id, "active", older.model_dump_json())
    b = await replica()
    assert [g.uses for g in b.approvals.grants()] == [3]
    # Two uses are left, however many ask at once and through whichever replica.
    asked = await asyncio.gather(
        *((a, b)[n % 2].request_write(comment("PAY-2", f"write {n}"), BOT) for n in range(6))
    )
    assert sum(ran(outcome) for outcome in asked) == 2
    assert len(sent(router)) == 2
    await a.approvals.refresh()
    assert [g.uses for g in a.approvals.grants(include_inactive=True)] == [5]
    with pytest.raises(ApprovalError, match="no longer active"):  # used up: nothing to change
        await b.approvals.adjust_grant(older.id, KIM, days=30)
    await a.approvals.revoke_grant(older.id, KIM)
    kept = json.loads(await a.state.get_doc("grant", older.id) or "{}")
    assert kept["uses"] == 3  # the record keeps what the older version counted, no more


async def test_using_a_grant_does_not_write_the_grant(replica: Replicas) -> None:
    """What undid a revoke: a replica saved its own copy of the grant each time it used
    it. A use now counts beside the grant and leaves its record alone."""
    a, b = await replica(), await replica()
    grant = await allow_similar(a, grant_uses=10)
    assert a.state is not None
    before = await a.state.get_doc("grant", grant)
    version = await a.state.docs_version("grant")
    for n in range(3):
        assert ran(await (a, b)[n % 2].request_write(comment(text=f"use {n}"), BOT))
    assert await a.state.get_doc("grant", grant) == before
    assert await a.state.docs_version("grant") == version


# -- a grant from the config file ------------------------------------------------------------


async def test_a_grant_from_the_config_file_is_revoked_for_all_replicas(
    replica: Replicas, router: Router
) -> None:
    a, b = await replica(DECLARED), await replica(DECLARED)
    assert ran(await a.request_write(comment(text="one"), BOT))

    # `librarian grants revoke config-0`: a process of its own, which then ends.
    cli = await replica(DECLARED)
    revoked = await cli.approvals.revoke_grant("config-0", "ops@x.test")
    assert revoked.source == "config"
    await cli.aclose()

    assert not ran(await a.request_write(comment(text="after, through A"), BOT))
    assert not ran(await b.request_write(comment(text="after, through B"), BOT))
    assert sent(router) == ["one"]
    for one in (a, b):
        await one.approvals.refresh()
        assert one.approvals.grants() == []
        assert [g.revoked for g in one.approvals.grants(include_inactive=True)] == [True]

    # A restart does not bring it back, as long as the config declares the same grant.
    c = await replica(DECLARED)
    assert not ran(await c.request_write(comment(text="after a restart"), BOT))
    # Nor does a change to the list around it: here it moves from first place to second.
    other = GrantSettings(agent="another-bot", api="tracker", operation="addComment")
    moved = await replica(other, DECLARED)
    assert [(g.id, g.agent, g.revoked) for g in moved.approvals.grants(include_inactive=True)] == [
        ("config-0", "another-bot", False),
        ("config-1", "notes-bot", True),
    ]
    assert not ran(await moved.request_write(comment(text="after it moved"), BOT))
    # Declared anew with other bounds, it is another grant, and that one was not revoked.
    narrower = DECLARED.model_copy(update={"pinned_args": {"key": "PAY-2"}})
    d = await replica(narrower)
    assert not ran(await d.request_write(comment("PAY-1", "outside it"), BOT))
    assert ran(await d.request_write(comment("PAY-2", "inside the new one"), BOT))


async def test_the_day_cap_of_a_config_grant_is_one_cap_for_all_replicas(
    replica: Replicas, router: Router
) -> None:
    a, b = await replica(DECLARED), await replica(DECLARED)
    assert ran(await a.request_write(comment(text="one"), BOT))
    assert ran(await b.request_write(comment(text="two"), BOT))
    assert not ran(await a.request_write(comment(text="three"), BOT))
    assert not ran(await b.request_write(comment(text="four"), BOT))
    c = await replica(DECLARED)  # nor does a replica that starts later get two of its own
    assert not ran(await c.request_write(comment("PAY-2", "five"), BOT))
    # The count is the grant's, wherever it stands in the config file.
    other = GrantSettings(agent="another-bot", api="tracker", operation="addComment")
    moved = await replica(other, DECLARED)
    assert [g.uses_today for g in moved.approvals.grants(include_inactive=True)] == [0, 2]
    assert not ran(await moved.request_write(comment("PAY-3", "six"), BOT))
    assert sent(router) == ["one", "two"]


async def test_a_new_day_starts_the_day_cap_again(replica: Replicas, router: Router) -> None:
    a = await replica(DECLARED)
    assert a.state is not None
    yesterday = datetime.now(UTC).date().toordinal() - 1
    key = _day_key(a.approvals.grants()[0])
    for _ in range(2):  # yesterday's two were used
        await a.state.count_hit(key, yesterday)
    b = await replica(DECLARED)
    assert [g.uses_today for g in b.approvals.grants()] == [0]
    assert ran(await a.request_write(comment(text="one"), BOT))
    assert ran(await b.request_write(comment(text="two"), BOT))
    assert not ran(await a.request_write(comment(text="three"), BOT))


# -- what the console shows ------------------------------------------------------------------


async def test_the_console_shows_what_any_replica_knows(replica: Replicas, router: Router) -> None:
    a, b = await replica(), await replica()
    grant = await allow_similar(a, pin=["key"])  # comments on PAY-1, and no other issue
    async with pages(b) as browser:  # the approver's browser reaches the other replica
        # Every page reads the database for itself. The first one B is asked for:
        listed = (await browser.get("/grants")).text
        assert f"/grants/{grant}/revoke" in listed and "notes-bot" in listed
        waiting = await a.request_write(comment("PAY-2", "still to decide"), BOT)
        assert isinstance(waiting, WriteApproval)
        assert f"/approvals/{waiting.id}?t=" in (await browser.get("/waiting")).text
        await allow_similar(a, comment("PAY-3", "another"), pin=["key"])
        overview = (await browser.get("/")).text
        assert ">2</b><em>standing grants</em>" in overview
        assert f"/approvals/{waiting.id}?t=" in overview
        # Revoked there, it is revoked where the agent's next call lands.
        done = await browser.post(f"/grants/{grant}/revoke", data={"t": form_token(b)})
        assert done.status_code == 200 and "Grant revoked" in done.text
    assert not ran(await a.request_write(comment("PAY-1", "after the revoke"), BOT))
    async with pages(a) as browser:
        assert f"/grants/{grant}/revoke" not in (await browser.get("/grants")).text
        assert "revoked" in (await browser.get("/grants?all=1")).text
        assert ">1</b><em>standing grants</em>" in (await browser.get("/")).text
    # Decided through A, the write is gone from B's waiting list.
    await a.approvals.deny(waiting.id, KIM)
    async with pages(b) as browser:
        assert f"/approvals/{waiting.id}" not in (await browser.get("/waiting")).text


async def test_a_sign_in_waiting_on_one_replica_is_listed_by_the_other(replica: Replicas) -> None:
    a, b = await replica(), await replica()
    entry = a.registry.get("tracker")
    assert entry is not None
    person = Caller(agent="notes-bot", principal="kim@x.test")
    asked = await a.consents.open(entry, person, "to read your issues")
    # Listed without its link: only the person asked can use that.
    row = "waiting for the person"
    async with pages(b) as browser:
        listed = (await browser.get("/waiting")).text
        assert row in listed and "kim@x.test" in listed
    await a.consents.deny(asked)
    async with pages(b) as browser:
        assert row not in (await browser.get("/waiting")).text


async def test_forgetting_an_api_denies_what_waits_through_other_replicas(
    replica: Replicas,
) -> None:
    a, b = await replica(), await replica()
    waiting = await a.request_write(comment(text="for an API about to go"), BOT)
    assert isinstance(waiting, WriteApproval)
    report = await b.forget("tracker", KIM)
    assert report.cancelled == 1
    assert (await settled(a, waiting.id)).state is ApprovalState.DENIED


# -- one approval for one request ------------------------------------------------------------


async def test_a_write_asked_for_through_two_replicas_waits_once(replica: Replicas) -> None:
    a, b = await replica(), await replica()
    first = await a.request_write(comment(), BOT)
    again = await b.request_write(comment(), BOT)  # the agent's retry lands on the other one
    assert isinstance(first, WriteApproval) and isinstance(again, WriteApproval)
    assert again.id == first.id
    assert a.state is not None
    assert len(await a.state.list_docs("approval", "pending")) == 1
    for one in (a, b):  # one card was posted, by the replica that was asked first
        assert isinstance(one.notifier, RecordingNotifier)
    assert len(a.notifier.write_links) + len(b.notifier.write_links) == 1  # type: ignore[union-attr]

    # Once it is decided, the same write asked for again is a new request.
    await b.approvals.deny(first.id, KIM)
    later = await a.request_write(comment(), BOT)
    assert isinstance(later, WriteApproval) and later.id != first.id
    same = await b.request_write(comment(), BOT)
    assert isinstance(same, WriteApproval) and same.id == later.id
    # A different write is a different request.
    other = await b.request_write(comment(text="something else"), BOT)
    assert isinstance(other, WriteApproval) and other.id != later.id


async def test_two_replicas_asked_at_the_same_moment_open_one_approval(replica: Replicas) -> None:
    a, b = await replica(), await replica()
    assert a.state is not None
    tries = rounds(a, 3, 12)
    for round_ in range(tries):
        request = comment(text=f"round {round_}")
        asked = await asyncio.gather(
            a.request_write(request, BOT),
            b.request_write(request, BOT),
            a.request_write(request, BOT),
            b.request_write(request, BOT),
        )
        assert all(isinstance(outcome, WriteApproval) for outcome in asked)
        assert len({outcome.id for outcome in asked if isinstance(outcome, WriteApproval)}) == 1
        assert len(await a.state.list_docs("approval", "pending")) == round_ + 1
    cards = [link for one in (a, b) for link in one.notifier.write_links]  # type: ignore[union-attr]
    assert len(cards) == tries


async def test_two_decisions_at_the_same_moment_are_one_decision(
    replica: Replicas, router: Router
) -> None:
    """Two approvers, two replicas, one request: one approves while the other denies.
    One of the two is the decision, the other is told the request is no longer pending,
    and what was sent to the API is what the record says."""
    a, b = await replica(), await replica()
    for round_ in range(8):
        text = f"round {round_}"
        asked = await a.request_write(comment(text=text), BOT)
        assert isinstance(asked, WriteApproval)
        approve = a.approvals.approve(asked.id, KIM, remember=True, pin=["key"])
        deny = b.approvals.deny(asked.id, "sam@x.test")
        # Either may be the first to get there: in turn.
        first, second = (approve, deny) if round_ % 2 else (deny, approve)
        decisions = await asyncio.gather(first, second, return_exceptions=True)
        refused = [d for d in decisions if isinstance(d, LookupError)]
        assert len(refused) == 1, decisions
        approved = isinstance(decisions[0 if round_ % 2 else 1], WriteApproval)
        final = await settled(a, asked.id)
        assert final.state is (ApprovalState.EXECUTED if approved else ApprovalState.DENIED)
        assert (text in sent(router)) == approved
        assert final.decided_by == (KIM if approved else "sam@x.test")
        # "Allow similar" left a grant behind only where the approval was this approver's.
        await b.approvals.refresh_grants()
        grants = b.approvals.grants()
        assert [g.id for g in grants] == ([final.grant_id] if approved else [])
        for grant in grants:
            await b.approvals.revoke_grant(grant.id, KIM)


async def test_a_copy_a_moment_old_does_not_replace_what_was_written_since(
    replica: Replicas,
) -> None:
    """A replica notes on an approval that librarian itself is to make the write (its
    caller does not wait). The copy it has may be from before another replica wrote
    where the card was posted, or the decision."""
    a, b = await replica(), await replica()
    entry = a.registry.get("tracker")
    assert entry is not None and a.state is not None
    op = entry.operation("addComment")
    assert op is not None

    async def kept(approval_id: str) -> dict[str, Any]:
        assert a.state is not None
        return json.loads(await a.state.get_doc("approval", approval_id) or "{}")

    # Asked for through A by a caller that waits; B has it from before the card was noted.
    noted = await a.approvals.open(entry, op, comment(text="with a card"), BOT)
    older = await b.approvals.load(noted.id)
    assert older is not None and not older.detached
    older = older.model_copy()  # what B had in hand a moment ago
    noted.notifier_ref = {"channel": "C1", "ts": "1.2"}
    await a.approvals._save_notifier_ref(noted)  # pyright: ignore[reportPrivateUsage]
    await b.approvals.mark_detached(older)
    now = await kept(noted.id)
    assert now["detached"] is True and now["notifier_ref"] == {"channel": "C1", "ts": "1.2"}

    # And one that was decided since: the decision stays.
    asked = await a.approvals.open(entry, op, comment(text="about to be denied"), BOT)
    older = await b.approvals.load(asked.id)
    assert older is not None
    older = older.model_copy()
    await a.approvals.deny(asked.id, KIM)
    await b.approvals.mark_detached(older)
    assert (await kept(asked.id))["state"] == "denied"
    assert [json.loads(d)["id"] for d in await a.state.list_docs("approval", "pending")] == [
        noted.id
    ]


async def test_counting_from_two_replicas_at_once_loses_nothing(replica: Replicas) -> None:
    """The store itself: what is counted for all replicas together (a grant's uses, the
    day's automatic writes, calls a minute) is counted once each, also when the very
    first counts of a key arrive together."""
    a, b = await replica(), await replica()
    assert a.state is not None and b.state is not None
    stores = (a.state, b.state)

    async def hit(key: str, n: int, apart: float) -> int:
        await asyncio.sleep(apart * n)
        return await stores[n % 2].count_hit(key, 0)

    # A count used to be lost when one replica opened a key between two statements of
    # another: with the hits a fraction of a millisecond apart, in nearly every round
    # (measured on Postgres: 57 of 60 at 0.2 ms, 1 of 60 when they start together).
    for round_ in range(rounds(a, 3, 60)):
        apart = (0.0002, 0.0005, 0.001)[round_ % 3]
        counted = await asyncio.gather(*(hit(f"grant:round-{round_}", n, apart) for n in range(12)))
        assert sorted(counted) == list(range(1, 13)), round_
    # A new window for a key starts at one, whoever opens it, and replaces the old one.
    await a.state.count_hit("auto:tracker:addComment", 100)
    counted = await asyncio.gather(
        *((a.state, b.state)[n % 2].count_hit("auto:tracker:addComment", 101) for n in range(8))
    )
    assert sorted(counted) == [1, 2, 3, 4, 5, 6, 7, 8]
    assert await a.state.hits(["auto:tracker:addComment"]) == {"auto:tracker:addComment": (101, 8)}


async def test_saving_one_document_from_two_replicas_at_once(replica: Replicas) -> None:
    """The store itself: the same document saved by several replicas at the same moment
    is saved, and holds what one of them wrote."""
    a, b = await replica(), await replica()
    assert a.state is not None and b.state is not None
    for round_ in range(20):
        await asyncio.gather(
            *(
                (a.state, b.state)[n % 2].save_doc("test-doc", f"doc-{round_}", "s", f"by {n}")
                for n in range(6)
            )
        )
        assert (await a.state.get_doc("test-doc", f"doc-{round_}") or "").startswith("by ")
    assert len(await b.state.list_docs("test-doc")) == 20


async def test_a_plan_asked_for_through_two_replicas_waits_once(replica: Replicas) -> None:
    a, b = await replica(), await replica()
    plan = PlanRequest.model_validate(
        {
            "api": "tracker",
            "steps": [
                {"id": "one", "operation": "addComment", "args": {"key": "PAY-1"}, "body": {}},
                {"id": "two", "operation": "addComment", "args": {"key": "PAY-2"}, "body": {}},
            ],
        }
    )
    first, again = await asyncio.gather(a.request_plan(plan, BOT), b.request_plan(plan, BOT))
    assert isinstance(first, WriteApproval) and isinstance(again, WriteApproval)
    assert first.id == again.id and len(first.steps) == 2


async def test_a_place_left_behind_by_a_stopped_replica_is_taken_over(replica: Replicas) -> None:
    """A replica that stopped between taking the place for a request and saving its
    approval leaves a place nobody waits in. The next to ask takes it."""
    a = await replica()
    assert a.state is not None
    request = comment(text="asked while a replica died")
    gone = "0" * 32  # the approval that was never saved
    await a.state.create_doc_if_absent("approval-open", request.fingerprint(BOT), gone[:16], gone)
    started = time.monotonic()
    asked = await a.request_write(request, BOT)
    assert isinstance(asked, WriteApproval) and asked.id != gone
    assert time.monotonic() - started < 5
    assert await a.state.get_doc("approval-open", request.fingerprint(BOT)) == asked.id


# -- the day's cap of automatic approval -----------------------------------------------------


async def test_tidying_up_a_rate_limit_leaves_the_counts_by_the_day(replica: Replicas) -> None:
    """The limit on calls a minute, the day's automatic writes and a grant's uses are
    counted in one table. Every 500th call a replica counts, it drops the minutes that
    have passed: those, and nothing else."""
    a = await replica()
    assert a.state is not None
    day = int(time.time() // 86400)
    for _ in range(3):
        await a.state.count_hit("auto:tracker:addComment", day)
        await a.state.count_hit("grant:abc", 0)
        await a.state.count_hit("grant-day:abc", day)
    limiter = SharedRateLimiter(100_000, a.state, "read")
    gone = "read:an agent that left:tracker"
    assert await limiter.allow("an agent that left", "tracker", now=time.time() - 3600)
    assert gone in await a.state.hits([gone])
    limiter._hits = 498  # pyright: ignore[reportPrivateUsage]
    for _ in range(3):  # the second of these is the 500th call this replica counts
        assert await limiter.allow("reader", "tracker")
    assert await a.state.hits([gone]) == {}  # the minutes that have passed are dropped
    assert await a.state.hits(["auto:tracker:addComment", "grant:abc", "grant-day:abc"]) == {
        "auto:tracker:addComment": (day, 3),
        "grant:abc": (0, 3),
        "grant-day:abc": (day, 3),
    }


async def test_the_day_cap_of_automatic_approval_holds_on_a_busy_deployment(
    replica: Replicas, router: Router
) -> None:
    a, b = await replica(), await replica()
    entry = a.registry.get("tracker")
    assert entry is not None
    operations = [
        op.model_copy(update={"approval": "auto", "auto_limit_per_day": 2})
        if op.id == "addComment"
        else op
        for op in entry.operations
    ]
    await a.registry.save(entry.model_copy(update={"operations": operations}))
    await b.registry.refresh_stored(force=True)

    def automatic(outcome: WriteOutcome | WriteApproval) -> bool:
        return isinstance(outcome, WriteOutcome) and outcome.how == "auto"

    assert automatic(await a.request_write(comment(text="one"), BOT))
    assert automatic(await b.request_write(comment(text="two"), BOT))
    # Any agent's reads, enough of them for a replica to tidy up its rate limits.
    reader = Caller(agent="reader")
    assert isinstance(a.policy.rate_limiter, SharedRateLimiter)
    a.policy.rate_limiter._hits = 498  # pyright: ignore[reportPrivateUsage]
    for _ in range(3):  # the second of these is the 500th call this replica counts
        assert await a.policy.rate_limited(reader, entry) is None
    assert not automatic(await a.request_write(comment(text="three"), BOT))
    assert not automatic(await b.request_write(comment(text="four"), BOT))
    assert sent(router) == ["one", "two"]
