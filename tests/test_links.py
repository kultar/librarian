"""A link to one raw download, for code that holds no identity.

Code beside an agent gets a read's bytes from `/v1/raw`, as the agent. Code that runs
what nobody has reviewed (a sandbox for the tests of a pull request) must not be the
agent: it may not ask librarian for anything. But it needs one thing brought to it. So
the agent asks for a link to that one read (`POST /v1/links`), and whoever holds the link
collects the answer (`GET /v1/links/<token>`): once, within minutes, with no key, as a
read the agent itself makes.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import MetaData, select, text, update
from sqlalchemy.engine import Connection

from librarian import files, links, server
from librarian.audit import MemoryAuditSink
from librarian.calls import Caller, CallRequest, Limits
from librarian.config import CallerKey, FileSettings
from librarian.console import _activity_rows  # pyright: ignore[reportPrivateUsage]
from librarian.executor import Download
from librarian.policy import RateLimiter
from librarian.registry.models import ApiEntry
from librarian.server import create_app
from librarian.service import Librarian
from librarian.state import links as links_table
from tests.conftest import RecordingNotifier, Router
from tests.surfaces import KEYS, served
from tests.test_downloads import ARCHIVE, ARCHIVE_URL, READ_KEY, archive, forge_entry
from tests.test_hostile_api import DATABASES, emptied, on_database
from tests.test_plans import AGENT, FORGE, FORGE_URL, WHERE

KEY = "the-agents-key"
OTHER_KEY = "another-key"
# An agent with everything a caller can have: whom it acts for, how that was proven, what
# it may use and what it may do there.
ASKER = Caller(
    agent="release-notes",
    authenticated=True,
    principal="kim@x.test",
    principal_verified=True,
    apis=("forge", "tracker"),
    limits={"forge": Limits(arguments={"repo": ("payments",)}, allow_without=("whoami",))},
    via="actor-7",
    claimed_for="kim",
)


def answers(router: Router) -> None:
    """The forge answers a read with a repository's archive."""
    router.add(
        "GET",
        ARCHIVE_URL,
        lambda r: httpx.Response(
            200, content=ARCHIVE, headers={"content-type": "application/gzip"}
        ),
    )


@pytest.fixture
async def forge(librarian: Librarian, router: Router) -> None:
    """The forge of the download tests, where a person has switched links on."""
    await librarian.registry.save(forge_entry())
    await librarian.secrets.put("forge/readonly", READ_KEY)
    answers(router)
    librarian.settings.files.link_minutes = 5


def listener(librarian: Librarian) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
    """The agents' listener, as two callers reach it: the agent's own code, which sends
    the agent's key, and code that holds no key and sends nothing of the kind."""
    librarian.settings.callers = [
        CallerKey(
            agent=AGENT.agent,
            key_ref="librarian/keys/release-notes",
            # What it may do inside the forge: this one repository.
            limits={"forge": Limits(arguments={"repo": ("payments",)})},
        ),
        # Another agent, which may not use the forge at all.
        CallerKey(agent="someone-else", key_ref="librarian/keys/someone-else", apis=["tracker"]),
    ]
    keys = {AGENT.agent: KEY, "someone-else": OTHER_KEY}
    app = create_app(librarian, caller_keys=keys)
    app.state.caller_keys.update(keys)
    transport = httpx.ASGITransport(app=app)
    return (
        httpx.AsyncClient(
            transport=transport,
            base_url="http://librarian",
            headers={"Authorization": f"Bearer {KEY}"},
        ),
        httpx.AsyncClient(transport=transport, base_url="http://librarian"),
    )


async def link_to(agent: httpx.AsyncClient, ask: dict[str, Any] | None = None) -> str:
    made = await agent.post("/v1/links", json=archive() if ask is None else ask)
    assert made.status_code == 201, made.text
    return str(made.json()["link"])


def token_of(link: str) -> str:
    return link.rsplit("/", 1)[1]


def kept(librarian: Librarian) -> dict[str, Any]:
    """What a librarian without a database keeps of its links."""
    return librarian.links._kept  # pyright: ignore[reportPrivateUsage]


# -- switched on by a person -----------------------------------------------------------------


async def test_there_are_no_links_until_a_person_switches_them_on(
    librarian: Librarian, forge: None
) -> None:
    """A link hands a read to whoever holds it, which is more than an agent's key allows
    by itself. So nothing of it is there by default."""
    assert FileSettings().link_minutes == 0
    for minutes in (-1, 61):  # and a link is a matter of minutes
        with pytest.raises(ValidationError):
            FileSettings(link_minutes=minutes)
    agent, nobody = listener(librarian)
    link = await link_to(agent)
    librarian.settings.files.link_minutes = 0
    refused = await agent.post("/v1/links", json=archive())
    assert refused.status_code == 404
    assert refused.json() == {"error": "links are switched off here (files.link_minutes is 0)"}
    # A link made while they were on is not collected either, and is not used up by that.
    off = await nobody.get(link)
    assert off.status_code == 404 and "links are switched off here" in off.json()["error"]
    assert (await nobody.get("/v1/links/anything")).status_code == 404
    # A link is a raw download: where those are off, there are no links.
    librarian.settings.files.link_minutes = 5
    librarian.settings.files.download_max_bytes = 0
    for told in (await agent.post("/v1/links", json=archive()), await nobody.get(link)):
        assert told.status_code == 404
        assert "raw downloads are switched off here" in told.json()["error"]
    assert len(kept(librarian)) == 1  # nothing was made meanwhile
    with pytest.raises(links.LinkError, match="links are switched off here"):
        await librarian.links.make(CallRequest(**archive()), AGENT, timedelta(0))
    librarian.settings.files.download_max_bytes = 10_000_000
    assert (await nobody.get(link)).content == ARCHIVE


# -- made by an agent, collected by whoever holds it -----------------------------------------


async def test_whoever_holds_the_link_gets_what_the_agent_would_have(
    librarian: Librarian, forge: None, router: Router, audit: MemoryAuditSink
) -> None:
    agent, nobody = listener(librarian)
    raw = await agent.post("/v1/raw", json=archive())
    assert raw.status_code == 200
    before = datetime.now(UTC)
    made = await agent.post("/v1/links", json=archive())
    after = datetime.now(UTC)
    assert made.status_code == 201, made.text
    told = made.json()
    link = told["link"]
    assert set(told) == {"link", "expires_at", "id", "command", "or_with_curl"}
    assert link.startswith("http://librarian/v1/links/") and len(token_of(link)) == 43
    assert told["command"] == f"wget -q -O FILE '{link}'"
    assert told["or_with_curl"] == f"curl -fsS -o FILE '{link}'"
    # What a script with nothing to read JSON with needs is in headers too.
    assert made.headers["x-librarian-link"] == link
    assert made.headers["x-librarian-link-until"] == told["expires_at"]
    until = datetime.fromisoformat(told["expires_at"])  # five minutes on, to the second
    assert before + timedelta(minutes=5, seconds=-1) < until <= after + timedelta(minutes=5)
    assert len(router.requests) == 1  # asking for a link reads nothing

    got = await nobody.get(link)  # no key, no header of any kind
    assert got.status_code == 200 and got.content == ARCHIVE == raw.content
    # The same answer, header for header. A link's says more, for what may be on the way.
    assert {name: got.headers[name] for name in raw.headers} == dict(raw.headers)
    assert set(got.headers) - set(raw.headers) == {
        "cache-control",
        "content-disposition",
        "content-security-policy",
    }
    assert got.headers["x-librarian-url"] == ARCHIVE_URL
    # The read was made with the credential librarian holds for the agent, not sent on.
    assert [r.headers["authorization"] for r in router.requests] == [f"Bearer {READ_KEY}"] * 2
    assert READ_KEY not in str(got.headers)

    # On record: that the agent asked, and that its link was collected. The read is the
    # agent's own. Who collected it is not known, and nothing is made up about them.
    asked, read, collected = audit.events[1:]
    assert (asked.event, asked.caller, asked.api, asked.operation) == (
        "link_made",
        AGENT.agent,
        "forge",
        "getArchive",
    )
    assert asked.extra == {"link": told["id"], "until": told["expires_at"]}
    assert told["expires_at"] in (asked.detail or "")
    assert (read.event, read.caller, read.extra["raw"]) == ("call", AGENT.agent, True)
    assert (collected.event, collected.caller, collected.api, collected.operation) == (
        "link_collected",
        AGENT.agent,
        "forge",
        "getArchive",
    )
    assert (collected.status_code, collected.bytes) == (200, len(ARCHIVE))
    assert collected.extra == {"link": told["id"]}
    assert collected.detail == "collected by whoever held the link"
    # The Activity page gives both a name.
    shown = _activity_rows([asked, collected])
    assert "<td>Link made</td>" in shown and "<td>Link collected</td>" in shown


async def test_an_agent_has_to_ask_and_the_collector_does_not(
    librarian: Librarian, forge: None, audit: MemoryAuditSink
) -> None:
    agent, nobody = listener(librarian)
    # Only an agent librarian knows may ask for a link.
    assert (await nobody.post("/v1/links", json=archive())).status_code == 401
    wrong = await nobody.post("/v1/links", json=archive(), headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401 and kept(librarian) == {}
    # Whoever holds one collects it, whatever the request says of who sends it: a
    # platform in front may put a header there, and its value may be anything.
    for said in (
        {},
        {"Authorization": "Bearer nope"},
        {"Authorization": "nonsense"},
        {"Authorization": f"Bearer {OTHER_KEY}"},  # an agent that may not read the forge
        {"X-Principal-Token": "not.a.token"},
    ):
        got = await nobody.get(await link_to(agent), headers=said)
        assert got.status_code == 200 and got.content == ARCHIVE, said
    # Each of them was the asking agent's read, and none the header's.
    reads = [e for e in audit.events if e.event in ("call", "link_collected")]
    assert len(reads) == 10 and {e.caller for e in reads} == {AGENT.agent}
    # Only a GET collects, and only a GET goes without a key: nothing else uses a link up.
    link = await link_to(agent)
    assert (await nobody.head(link)).status_code == 401
    head = await agent.head(link)
    assert head.status_code == 405 and head.headers["allow"] == "GET"
    assert (await nobody.post(link)).status_code == 401
    assert (await agent.post(link)).status_code == 405
    assert (await nobody.get(link)).status_code == 200


async def test_what_cannot_be_downloaded_gets_no_link(
    librarian: Librarian, forge: None, router: Router, audit: MemoryAuditSink
) -> None:
    """Asking for a link is checked as the download itself would be, as far as that can
    be known before anything is sent: a link that could never be collected is not made."""
    agent, _ = listener(librarian)
    write = await agent.post(
        "/v1/links", json={"api": "forge", "operation": "createBlob", "args": WHERE}
    )
    assert write.status_code == 403 and "is not a read" in write.json()["error"]
    unknown = await agent.post("/v1/links", json=archive(operation="nope"))
    assert unknown.status_code == 403 and unknown.json()["error"].startswith("refused: ")
    nowhere = await agent.post("/v1/links", json=archive(api="nope"))
    assert nowhere.status_code == 403 and "unknown API" in nowhere.json()["error"]
    missing = await agent.post(
        "/v1/links", json={"api": "forge", "operation": "getArchive", "args": WHERE}
    )
    assert missing.status_code == 403 and "missing required argument" in missing.json()["error"]
    for more in ({"select": ["tree.sha"]}, {"max_pages": 3}, {"lines": [1, 40]}, {"find": "def"}):
        told = await agent.post("/v1/links", json={**archive(), **more})
        assert told.status_code == 400 and "do not apply here" in told.json()["error"], more
    assert (await agent.post("/v1/links", content="not json")).status_code == 400
    assert (await agent.post("/v1/links", json={"operation": "getArchive"})).status_code == 400
    # What is kept of a link is no larger than what `/v1/raw` takes.
    large = await agent.post("/v1/links", content=b"{" + b" " * files.MAX_PLAN_BYTES + b"}")
    assert large.status_code == 413
    # An agent's own rules count when it asks: one that may not use the API gets no link,
    # and one that may use it for one repository gets none for another.
    other = await agent.post(
        "/v1/links", json=archive(), headers={"Authorization": f"Bearer {OTHER_KEY}"}
    )
    assert other.status_code == 403 and "is not allowed to use API" in other.json()["error"]
    elsewhere = {**archive(), "args": {"owner": "acme", "repo": "payroll", "ref": "main"}}
    outside = await agent.post("/v1/links", json=elsewhere)
    assert outside.status_code == 403 and "is limited on API 'forge'" in outside.json()["error"]
    # Nothing was made, nothing was sent, and each refusal by the rules is on record.
    assert kept(librarian) == {} and router.requests == []
    assert [e.event for e in audit.events] == ["denied"] * 6
    assert {e.caller for e in audit.events} == {AGENT.agent, "someone-else"}


async def test_a_link_names_the_address_the_agent_reached_librarian_at(
    librarian: Librarian, forge: None
) -> None:
    """The code that collects is near the agent, and the name the agent used is the one
    known to work from there. Only a host is repeated: a link is pasted into a shell."""
    agent, nobody = listener(librarian)
    there = {"X-Forwarded-Host": "gateway.agents.example:3000", "X-Forwarded-Proto": "https"}
    made = await agent.post("/v1/links", json=archive(), headers=there)
    link = made.json()["link"]
    assert link.startswith("https://gateway.agents.example:3000/v1/links/")
    assert (await nobody.get("/v1/links/" + token_of(link))).content == ARCHIVE
    for odd in ("a;rm -rf x", "$(id)", "a'b", "a b"):
        refused = await agent.post("/v1/links", json=archive(), headers={"X-Forwarded-Host": odd})
        assert refused.status_code == 400, odd
        assert "cannot be repeated" in refused.json()["error"]
    assert len(kept(librarian)) == 1


# -- once, and for minutes -------------------------------------------------------------------


async def test_a_link_is_good_once(librarian: Librarian, forge: None, router: Router) -> None:
    agent, nobody = listener(librarian)
    link = await link_to(agent)
    assert (await nobody.get(link)).status_code == 200
    again = await nobody.get(link)
    assert again.status_code == 410
    assert again.json() == {
        "error": "this link was used already, and a link is good for one collection: "
        "ask for a new one"
    }
    assert "x-librarian-url" not in again.headers and ARCHIVE[:20] not in again.content
    assert len(router.requests) == 1  # the second reached no API
    # The agent's key does not change that: used is used.
    assert (await agent.get(link)).status_code == 410
    # A token nobody made is not a link, whatever it looks like.
    for unknown in ("x" * 43, token_of(link)[:-1] + "!", "short", "x" * 500):
        told = await nobody.get(f"/v1/links/{unknown}")
        assert told.status_code == 404 and "there is no such link" in told.json()["error"]
    # Nothing else is under that address for a caller without a key.
    assert (await nobody.get("/v1/links/", follow_redirects=True)).status_code == 401
    assert (await nobody.get(f"{link}/more")).status_code == 404


async def test_of_collections_at_the_same_moment_one_gets_the_download(
    librarian: Librarian, forge: None, router: Router, audit: MemoryAuditSink
) -> None:
    agent, nobody = listener(librarian)
    link = await link_to(agent)
    got = await asyncio.gather(*(nobody.get(link) for _ in range(8)))
    assert sorted(g.status_code for g in got) == [200] + [410] * 7
    assert len(router.requests) == 1
    assert [e.event for e in audit.events].count("link_collected") == 1
    assert all("used already" in g.json()["error"] for g in got if g.status_code == 410)
    # Using a link up is what decides, not having looked at it first: asked twice, with
    # nothing looking in between, it says yes once. And never for a link past its time.
    now = datetime.now(UTC)
    use = librarian.links._use  # pyright: ignore[reportPrivateUsage]
    key = hashlib.sha256(token_of(await link_to(agent)).encode()).hexdigest()
    assert [await use(key, now), await use(key, now)] == [True, False]
    key = hashlib.sha256(token_of(await link_to(agent)).encode()).hexdigest()
    assert not await use(key, now + timedelta(minutes=6)) and await use(key, now)


async def test_a_link_is_good_for_minutes(
    librarian: Librarian, forge: None, router: Router
) -> None:
    agent, nobody = listener(librarian)
    made = datetime.now(UTC)

    def at(**later: float) -> None:
        librarian.links.clock = lambda: made + timedelta(**later)

    at()
    link, other = await link_to(agent), await link_to(agent)
    at(minutes=4, seconds=59)
    assert (await nobody.get(other)).status_code == 200  # a second before its time is over
    newer = await link_to(agent)  # made later, so it is good for longer
    at(minutes=5)
    late = await nobody.get(link)
    assert late.status_code == 410 and "this link's time was over at " in late.json()["error"]
    assert "ask for a new one" in late.json()["error"] and len(router.requests) == 1
    assert (await nobody.get(newer)).status_code == 200
    # What a link stood for is forgotten when its time is over, and the link an hour
    # later: until then it is said to have run out, after that never to have been.
    assert await librarian.links.sweep() == 0
    assert [one.data for one in kept(librarian).values()] == ["", "", ""]
    assert (await nobody.get(link)).status_code == 410
    at(minutes=5, hours=1)
    assert await librarian.links.sweep() == 2  # the third was made a second short of five
    assert (await nobody.get(link)).status_code == 404
    assert (await nobody.get(other)).status_code == 404
    assert (await nobody.get(newer)).status_code == 410  # used, and still known as that


async def test_housekeeping_forgets_links(
    librarian: Librarian, forge: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _ = listener(librarian)
    await link_to(agent)
    now = datetime.now(UTC)
    librarian.links.clock = lambda: now + links.REMEMBERED + timedelta(minutes=6)
    real = asyncio.sleep
    ticks = 0

    async def no_time(seconds: float) -> None:
        """Four turns of the housekeeping at once (the fourth sweeps), and then no more."""
        nonlocal ticks
        ticks += 1
        await real(0 if ticks <= 4 else 3600)

    monkeypatch.setattr("asyncio.sleep", no_time)
    keeping = asyncio.create_task(server._sweep_forever(librarian))  # pyright: ignore[reportPrivateUsage]
    try:
        for _ in range(2000):
            if not kept(librarian):
                break
            await real(0.005)
    finally:
        keeping.cancel()
        await asyncio.gather(keeping, return_exceptions=True)
    assert kept(librarian) == {}


async def test_an_agent_has_only_so_many_links_waiting(librarian: Librarian, forge: None) -> None:
    agent, nobody = listener(librarian)
    made = [await link_to(agent) for _ in range(links.LINKS_AT_ONCE)]
    full = await agent.post("/v1/links", json=archive())
    assert full.status_code == 429
    assert f"{AGENT.agent} has 20 links waiting to be collected already" in full.json()["error"]
    # Another agent has its own allowance.
    other = await agent.post(
        "/v1/links",
        json={"api": "tracker", "operation": "whoami"},
        headers={"Authorization": f"Bearer {OTHER_KEY}"},
    )
    assert other.status_code == 201, other.text
    # A link that was collected has given its place back, and so has one past its time.
    assert (await nobody.get(made[0])).status_code == 200
    assert (await agent.post("/v1/links", json=archive())).status_code == 201
    assert (await agent.post("/v1/links", json=archive())).status_code == 429
    now = datetime.now(UTC)
    librarian.links.clock = lambda: now + timedelta(minutes=6)
    for _ in range(links.LINKS_AT_ONCE):
        assert (await agent.post("/v1/links", json=archive())).status_code == 201
    assert (await agent.post("/v1/links", json=archive())).status_code == 429


# -- the read is the agent's own -------------------------------------------------------------


async def test_the_read_is_made_under_the_asking_agents_rules(
    librarian: Librarian, forge: None, router: Router, audit: MemoryAuditSink
) -> None:
    """A link is a read the agent makes later. What was allowed when it asked is checked
    again when the read is made, and what refuses the agent refuses the link."""
    agent, nobody = listener(librarian)
    links_made = [await link_to(agent) for _ in range(4)]
    # It counts against what the agent may read from the API in a minute.
    usual = librarian.policy.rate_limiter
    librarian.policy.rate_limiter = RateLimiter(1)
    assert (await nobody.get(links_made[0])).status_code == 200
    limited = await nobody.get(links_made[1])
    assert limited.status_code == 403 and "rate limit" in limited.json()["error"]
    librarian.policy.rate_limiter = usual
    # A link is used up by its first collection, whatever came of it: the answer says so.
    assert limited.json()["link"] == files.USED_UP
    assert (await nobody.get(links_made[1])).status_code == 410
    # The operation went meanwhile (an approver took it out, the API was blocked).
    await librarian.registry.save(ApiEntry.model_validate(FORGE))
    gone = await nobody.get(links_made[2])
    assert gone.status_code == 403 and "unknown operation" in gone.json()["error"]
    assert gone.json()["link"] == files.USED_UP
    await librarian.registry.save(forge_entry())
    # An answer too large to pass on is refused whole, as it is for the agent.
    librarian.settings.files.download_max_bytes = len(ARCHIVE) - 1
    large = await nobody.get(links_made[3])
    assert large.status_code == 403 and "larger than" in large.json()["error"]
    assert ARCHIVE[:20] not in large.content
    # Each of these is on the agent's record, with why nothing was handed over.
    failed = [e for e in audit.events if e.event == "link_collected"][1:]
    assert [e.status_code for e in failed] == [403, 403, 403]
    assert all(e.caller == AGENT.agent and e.bytes is None for e in failed)
    assert "who got no download: refused: rate limit exceeded" in (failed[0].detail or "")
    assert "<td class=bad>Link collected</td>" in _activity_rows([failed[0]])


async def test_what_the_api_answers_is_passed_on_as_for_the_agent(
    librarian: Librarian, forge: None, router: Router, notifier: RecordingNotifier
) -> None:
    agent, nobody = listener(librarian)
    # The API's own refusal is its answer, and the collector gets it as the agent would.
    router.add(
        "GET",
        f"{FORGE_URL}/repos/acme/payments/archive/gone",
        lambda r: httpx.Response(404, json={"message": "Not Found"}),
    )
    missing = await nobody.get(await link_to(agent, archive("gone")))
    assert missing.status_code == 404 and missing.json() == {"message": "Not Found"}
    assert "x-librarian-url" in missing.headers
    # An answer that holds the key it was asked with is not passed on.
    router.add(
        "GET", ARCHIVE_URL, lambda r: httpx.Response(200, content=b"\x00key=" + READ_KEY.encode())
    )
    leaked = await nobody.get(await link_to(agent))
    assert leaked.status_code == 403 and "holds the credential" in leaked.json()["error"]
    assert READ_KEY.encode() not in leaked.content
    # A key the API refuses: the approvers are asked, as for any read. The collector is
    # told to come back, and that this link will not do for it.
    router.add("GET", ARCHIVE_URL, lambda r: httpx.Response(401, json={"message": "Bad"}))
    waiting = await nobody.get(await link_to(agent))
    assert waiting.status_code == 409 and waiting.json()["status"] == "credential_pending"
    assert waiting.headers["x-librarian-status"] == "credential_pending"
    assert waiting.json()["link"] == files.USED_UP
    assert [kind for kind, _ in notifier.events] == ["opened"]

    # No answer at all.
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed")

    router.add("GET", ARCHIVE_URL, unreachable)
    await librarian.secrets.put("forge/readonly", READ_KEY)
    silent = await nobody.get(await link_to(agent))
    assert silent.status_code == 502 and "Forge" in silent.json()["error"]
    assert silent.json()["link"] == files.USED_UP


async def test_a_client_that_reads_only_a_success_is_still_told(
    librarian: Librarian, forge: None
) -> None:
    """busybox wget reads nothing of an answer that is not a success. As on the other
    routes, every answer says its status in a header, and comes as HTTP 200 where asked."""
    agent, nobody = listener(librarian)
    made = await agent.post("/v1/links?status=200", json=archive())
    assert made.status_code == 200 and made.headers["x-librarian-http-status"] == "201"
    link = made.json()["link"]
    refused = await agent.post("/v1/links?status=200", json=archive(operation="nope"))
    assert refused.status_code == 200 and refused.headers["x-librarian-http-status"] == "403"
    assert refused.json()["error"].startswith("refused: ")
    got = await nobody.get(f"{link}?status=200")
    assert got.status_code == 200 and got.headers["x-librarian-http-status"] == "200"
    assert got.content == ARCHIVE
    again = await nobody.get(f"{link}?status=200")
    assert again.status_code == 200 and again.headers["x-librarian-http-status"] == "410"
    assert "used already" in again.json()["error"]
    unknown = await nobody.get(f"/v1/links/{'x' * 43}?status=200")
    assert unknown.status_code == 200 and unknown.headers["x-librarian-http-status"] == "404"


async def test_a_link_waits_for_a_place_like_any_download(
    librarian: Librarian, forge: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A download is held in memory while it is passed on, two at a time. A link's waits
    for its turn with the others, and one that found no place is not used up by that."""
    agent, nobody = listener(librarian)
    link = await link_to(agent)
    going: list[str] = []
    go = asyncio.Event()
    real = librarian.executor.download

    async def slow(request: CallRequest, caller: Caller, limit: int) -> Download:
        going.append(caller.agent)
        await go.wait()
        return await real(request, caller, limit)

    monkeypatch.setattr(librarian.executor, "download", slow)
    held = [
        asyncio.create_task(agent.post("/v1/raw", json=archive())) for _ in range(files.RAW_AT_ONCE)
    ]
    for _ in range(200):
        if len(going) == files.RAW_AT_ONCE:
            break
        await asyncio.sleep(0.01)
    assert len(going) == files.RAW_AT_ONCE
    monkeypatch.setattr(files, "RAW_WAIT_SECONDS", 0.1)
    busy = await asyncio.wait_for(nobody.get(link), 10)
    assert busy.status_code == 503 and busy.headers["retry-after"] == "10"
    assert "link" not in busy.json() and len(going) == files.RAW_AT_ONCE
    monkeypatch.setattr(files, "RAW_WAIT_SECONDS", 30.0)
    waiting = asyncio.create_task(nobody.get(link))
    await asyncio.sleep(0.1)
    assert not waiting.done() and len(going) == files.RAW_AT_ONCE
    go.set()
    for task in (*held, waiting):
        assert (await task).content == ARCHIVE
    # A place is given back by whatever ends a collection: a link that was used, a refusal.
    monkeypatch.setattr(files, "RAW_WAIT_SECONDS", 0.1)
    for _ in range(files.RAW_AT_ONCE + 1):
        assert (await nobody.get(link)).status_code == 410
    librarian.settings.files.download_max_bytes = len(ARCHIVE) - 1
    for _ in range(files.RAW_AT_ONCE + 1):
        assert (await nobody.get(await link_to(agent))).status_code == 403
    librarian.settings.files.download_max_bytes = 10_000_000
    assert (await nobody.get(await link_to(agent))).status_code == 200


async def test_a_link_librarian_failed_on_is_used_up_and_on_record(
    librarian: Librarian, forge: None, audit: MemoryAuditSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, nobody = listener(librarian)

    async def broken(request: CallRequest, caller: Caller, limit: int) -> Download:
        raise RuntimeError("something nobody expected")

    real = librarian.executor.download
    monkeypatch.setattr(librarian.executor, "download", broken)
    monkeypatch.setattr(files, "RAW_WAIT_SECONDS", 0.1)
    made = [await link_to(agent) for _ in range(files.RAW_AT_ONCE + 1)]
    for link in made:  # (one more than there are places: each gave its place back)
        with pytest.raises(RuntimeError):
            await nobody.get(link)
    monkeypatch.setattr(librarian.executor, "download", real)
    assert (await nobody.get(made[0])).status_code == 410
    failed = [e for e in audit.events if e.event == "link_collected"]
    assert [e.status_code for e in failed] == [500] * len(made)
    assert all(e.caller == AGENT.agent and "librarian failed" in (e.detail or "") for e in failed)


async def test_in_a_browser_a_link_is_a_file_and_never_a_page(
    librarian: Librarian, forge: None, router: Router
) -> None:
    """A link can be opened where `/v1/raw` cannot: in a browser, by a person it was
    handed to. What an API answered must not run there as a page of librarian's own
    address, which may also serve the console."""
    page = b"<script>fetch('/approvals')</script>"
    router.add(
        "GET",
        ARCHIVE_URL,
        lambda r: httpx.Response(200, content=page, headers={"content-type": "text/html"}),
    )
    agent, nobody = listener(librarian)
    got = await nobody.get(await link_to(agent))
    assert got.status_code == 200 and got.content == page
    assert got.headers["content-disposition"] == "attachment"
    assert got.headers["content-security-policy"] == "sandbox"
    assert got.headers["x-content-type-options"] == "nosniff"
    # And nothing on the way keeps what a link answered, to hand it out a second time:
    # not the download, and not a refusal either.
    link = await link_to(agent)
    told = [await nobody.get(link), await nobody.get(link), await nobody.get("/v1/links/nope")]
    assert [t.status_code for t in told] == [200, 410, 404]
    assert [t.headers["cache-control"] for t in told] == ["no-store"] * 3


# -- the token is told once and kept nowhere -------------------------------------------------


async def test_the_token_is_told_to_the_agent_and_kept_nowhere(
    librarian: Librarian, forge: None, audit: MemoryAuditSink, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="librarian")  # librarian's own, not the client's
    agent, nobody = listener(librarian)
    made = await agent.post("/v1/links", json=archive())
    link, link_id = made.json()["link"], made.json()["id"]
    token = token_of(link)
    # Kept by the token's SHA-256, which says nothing of the token.
    [(key, one)] = kept(librarian).items()
    assert key == hashlib.sha256(token.encode()).hexdigest()
    assert token not in repr(one) and link_id in one.data
    # The id the record names a link by has nothing of the token either.
    assert link_id not in token and link_id not in key and token[:8] not in link_id
    told = [await nobody.get(link), await nobody.get(link)]  # collected, and refused
    librarian.settings.files.download_max_bytes = len(ARCHIVE) - 1
    failed = await link_to(agent)
    told.append(await nobody.get(failed))  # collected, with nothing to hand over
    late = await link_to(agent)
    now = datetime.now(UTC)
    librarian.links.clock = lambda: now + timedelta(minutes=6)
    told.append(await nobody.get(late))  # past its time
    assert [t.status_code for t in told] == [200, 410, 403, 410]
    assert {e.event for e in audit.events} == {"link_made", "call", "link_collected"}
    places = {
        "the audit trail": "".join(event.model_dump_json() for event in audit.events),
        "the log": caplog.text,
        "what is kept": repr(kept(librarian)),
        "what a collector is told": "".join(t.text + str(t.headers) for t in told[1:]),
        "the Activity page": _activity_rows(audit.events),
    }
    for place, held in places.items():
        for one_link in (link, failed, late):
            assert token_of(one_link) not in held, f"{place} holds a link's token"
            assert token_of(one_link)[:12] not in held, f"{place} holds the start of a token"
    assert places["the audit trail"].count(link_id) == 2  # named by its id, both times


async def test_the_servers_own_log_does_not_name_the_link(
    librarian: Librarian, forge: None
) -> None:
    """The server writes down the address of every request it answers, and a link's
    address is the link. The line says that a link was asked for, and not which."""
    lines: list[str] = []

    class Kept(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    access, handler = logging.getLogger("uvicorn.access"), Kept()
    async with served(librarian, ("forge",)) as base:
        level = access.level
        access.addHandler(handler)
        access.setLevel(logging.INFO)  # as `librarian serve` runs it
        try:
            async with httpx.AsyncClient(base_url=base) as http:
                key = {"Authorization": f"Bearer {KEYS['agent-a']}"}
                made = await http.post("/v1/links", json=archive(), headers=key)
                link = made.json()["link"]
                assert link.startswith(f"{base}/v1/links/")
                assert (await http.get(f"{link}?status=200")).content == ARCHIVE
                assert (await http.get(link)).status_code == 410
        finally:
            access.removeHandler(handler)
            access.setLevel(level)
    said = "\n".join(lines)
    assert said.count('"GET /v1/links/[link]') == 2 and "/v1/links/[link]?status=200" in said
    assert token_of(link) not in said and token_of(link)[:12] not in said


# -- more than one replica -------------------------------------------------------------------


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
        one.settings.files.link_minutes = 5
    await pair[0].registry.save(forge_entry())
    await pair[0].secrets.put("forge/readonly", READ_KEY)
    await pair[1].registry.refresh_stored()
    answers(router)
    yield pair
    for one in pair:
        await one.aclose()


async def everything_in(librarian: Librarian) -> str:
    """Every row of every table of the database, as text."""

    def tables(connection: Connection) -> list[Any]:
        metadata = MetaData()
        metadata.reflect(bind=connection)
        return list(metadata.tables.values())

    assert librarian.state is not None
    rows: list[str] = []
    async with librarian.state.engine.connect() as connection:
        for table in await connection.run_sync(tables):
            rows += [repr(tuple(row)) for row in await connection.execute(select(table))]
    return "\n".join(rows)


async def test_a_link_made_through_one_replica_is_collected_through_another(
    replicas: tuple[Librarian, Librarian], router: Router, tmp_path: Path
) -> None:
    a, b = replicas
    agent, _ = listener(a)
    _, nobody = listener(b)
    made = await agent.post("/v1/links", json=archive())
    link, link_id = made.json()["link"], made.json()["id"]
    token = token_of(link)
    # The database holds the link by its id and the token's SHA-256, and not the token.
    stored = await everything_in(a)
    assert link_id in stored and hashlib.sha256(token.encode()).hexdigest() in stored
    assert token not in stored and token[:12] not in stored
    got = await nobody.get(link)
    assert got.status_code == 200 and got.content == ARCHIVE
    assert [r.headers["authorization"] for r in router.requests] == [f"Bearer {READ_KEY}"]
    # Used on one replica is used on the other, and what it stood for is gone from both.
    for _, anyone in (listener(a), listener(b)):
        assert (await anyone.get(link)).status_code == 410
    assert a.state is not None
    found = await a.state.find_link(hashlib.sha256(token.encode()).hexdigest())
    assert found is not None and found[0] == "" and found[2] is not None
    # The record of both replicas names the agent, and nowhere the token.
    record = (tmp_path / "audit.jsonl").read_text("utf-8")
    assert record.count('"event": "link_made"') == 1
    assert record.count('"event": "link_collected"') == 1
    assert record.count(f'"caller": "{AGENT.agent}"') == 3  # asked, read, collected
    assert token not in record and token not in await everything_in(b)
    # What an agent has waiting is one number for all replicas, and time takes from it.
    for _ in range(links.LINKS_AT_ONCE):
        assert (await agent.post("/v1/links", json=archive())).status_code == 201
    for one in (a, b):
        full = await listener(one)[0].post("/v1/links", json=archive())
        assert full.status_code == 429, full.text
    now = datetime.now(UTC)
    b.links.clock = lambda: now + timedelta(minutes=6)
    assert (await listener(b)[0].post("/v1/links", json=archive())).status_code == 201
    assert await b.links.sweep() == 0  # emptied, and still known for an hour
    assert a.state is not None
    assert await a.state.live_links(AGENT.agent, now + timedelta(minutes=6)) == 1
    b.links.clock = lambda: now + timedelta(minutes=6) + links.REMEMBERED
    assert await b.links.sweep() == links.LINKS_AT_ONCE + 1
    assert (await listener(a)[1].get(link)).status_code == 404


async def test_two_replicas_asked_at_the_same_moment_hand_a_link_out_once(
    replicas: tuple[Librarian, Librarian], router: Router
) -> None:
    """Looking whether a link is still good decides nothing: using it up does, and the
    database lets one of two do that."""
    a, b = replicas
    agent, first = listener(a)
    _, second = listener(b)
    for _ in range(5):
        link = await link_to(agent)
        router.requests.clear()
        got = await asyncio.gather(*(one.get(link) for one in (first, second) * 4))
        assert sorted(g.status_code for g in got) == [200] + [410] * 7
        assert len(router.requests) == 1
    # The store itself, with nothing in front of it to keep two apart.
    assert a.state is not None and b.state is not None
    for _ in range(20):
        link = await link_to(agent)
        key = hashlib.sha256(token_of(link).encode()).hexdigest()
        now = datetime.now(UTC)
        took = await asyncio.gather(
            *(one.use_link(key, now) for one in (a.state, b.state, a.state, b.state))
        )
        assert sorted(took) == [False, False, False, True]
    # Nor does it let a link past its time be used, whoever looked at it a moment before.
    key = hashlib.sha256(token_of(await link_to(agent)).encode()).hexdigest()
    now = datetime.now(UTC)
    assert not await b.state.use_link(key, now + timedelta(minutes=6))
    assert await b.state.use_link(key, now) and not await a.state.use_link(key, now)


@pytest.mark.parametrize("database", DATABASES)
async def test_a_database_from_before_links_gets_their_table(
    database: str | None, tmp_path: Path, router: Router
) -> None:
    """An upgrade: the database was made by a version that knew no links."""
    url = database or f"sqlite+aiosqlite:///{tmp_path}/state.db"
    if database:
        await emptied(url)
    before = on_database(tmp_path, router, url)
    await before.start()
    assert before.state is not None
    async with before.state.engine.begin() as connection:
        await connection.execute(text("DROP TABLE librarian_links"))
    await before.aclose()
    after = on_database(tmp_path, router, url)
    await after.start()
    try:
        request = CallRequest(api="tracker", operation="whoami")
        token, made = await after.links.make(request, ASKER, timedelta(minutes=5))
        taken = await after.links.take(token)
        # What comes back is the caller that asked, with all that decides what it may do.
        assert (taken.id, taken.caller, taken.request) == (made.id, ASKER, request)
        # A link another version wrote in a way this one cannot read is not handed out.
        token, made = await after.links.make(request, ASKER, timedelta(minutes=5))
        assert after.state is not None
        async with after.state.engine.begin() as connection:
            await connection.execute(
                update(links_table).where(links_table.c.id == made.id).values(data='{"new": 1}')
            )
        with pytest.raises(links.LinkError, match="cannot be read here") as refused:
            await after.links.take(token)
        assert refused.value.status == 410
    finally:
        await after.aclose()
