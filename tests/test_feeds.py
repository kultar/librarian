"""A feed: one API's reads for a while, for code that holds no identity.

A link brings one download to code that must not be the agent. A package manager in such
a sandbox asks a registry many things: an index that says where the packages are, then
each package. So the agent asks for a feed of that one API (`POST /v1/feeds`), and whoever
holds its address makes the API's reads through it (`GET /v1/feeds/<token>/<path>`): with
no key, for minutes, each as a read the agent itself makes.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import text, update

from librarian import feeds, files
from librarian.audit import MemoryAuditSink
from librarian.calls import Caller, Limits
from librarian.config import CallerKey, FileSettings
from librarian.console import _activity_rows  # pyright: ignore[reportPrivateUsage]
from librarian.registry.models import ApiEntry
from librarian.server import create_app
from librarian.service import Librarian
from librarian.state import feeds as feeds_table
from tests.conftest import Router
from tests.test_hostile_api import DATABASES, emptied, on_database
from tests.test_links import everything_in

KEY = "the-agents-key"
OTHER_KEY = "another-key"
READ_KEY = "r3gistry-read-key-0123456789"
REGISTRY_URL = "https://packages.example.test"
OWNER = [{"name": "owner", "in": "path"}]
ASKER = Caller(
    agent="tester",
    authenticated=True,
    principal="kim@x.test",
    principal_verified=True,
    apis=("packages",),
    via="actor-7",
)


def read(op_id: str, path: str, *more: dict[str, Any], **other: Any) -> dict[str, Any]:
    return {
        "id": op_id,
        "method": "GET",
        "path": path,
        "access": "read",
        "parameters": [*OWNER, *more],
        **other,
    }


# A package registry, as a person wrote its entry: the index, a package's versions, a
# package, a search; and beside them what a feed must never reach.
PACKAGES: dict[str, Any] = {
    "id": "packages",
    "name": "Package registry",
    "base_url": REGISTRY_URL,
    "status": "verified",
    "auth": {"type": "bearer", "secret_ref": "packages/read"},
    "operations": [
        read("index", "/{owner}/index.json"),
        read("versions", "/{owner}/download/{id}/index.json", {"name": "id", "in": "path"}),
        read(
            "package",
            "/{owner}/download/{id}/{version}/{file}",
            {"name": "id", "in": "path"},
            {"name": "version", "in": "path"},
            {"name": "file", "in": "path"},
        ),
        read("search", "/{owner}/query", {"name": "q", "in": "query"}),
        read("anything", "/{owner}/{rest}", {"name": "rest", "in": "path", "allow_slash": True}),
        {
            "id": "publish",
            "method": "PUT",
            "path": "/{owner}/publish",
            "access": "write",
            "writable": True,
            "accepts_body": True,
            "parameters": OWNER,
        },
        {**read("settings", "/{owner}/-/settings"), "access": "unknown"},
        {
            "id": "remove",
            "method": "DELETE",
            "path": "/{owner}/download/{id}/index.json",
            "access": "write",
            "parameters": [*OWNER, {"name": "id", "in": "path"}],
        },
    ],
}
INDEX = {
    "version": "3.0.0",
    "resources": [
        {"@id": f"{REGISTRY_URL}/acme/download", "@type": "PackageBaseAddress/3.0.0"},
        {"@id": f"{REGISTRY_URL}/acme/query", "@type": "SearchQueryService"},
        {"@id": "https://elsewhere.example.test/acme", "@type": "Other"},
    ],
}
PACKAGE = b"PK\x03\x04" + bytes(range(256)) * 6 + REGISTRY_URL.encode() + b"\x00tail"


def answers(router: Router) -> None:
    router.add("GET", f"{REGISTRY_URL}/acme/index.json", lambda r: httpx.Response(200, json=INDEX))
    router.add(
        "GET",
        f"{REGISTRY_URL}/acme/download/acme.core/index.json",
        lambda r: httpx.Response(200, json={"versions": ["1.0.0", "1.1.0"]}),
    )
    router.add(
        "GET",
        f"{REGISTRY_URL}/acme/download/acme.core/1.1.0/acme.core.1.1.0.nupkg",
        lambda r: httpx.Response(
            200, content=PACKAGE, headers={"content-type": "application/octet-stream"}
        ),
    )
    router.add(
        "GET",
        f"{REGISTRY_URL}/acme/query",
        lambda r: httpx.Response(200, json={"asked": dict(r.url.params)}),
    )


@pytest.fixture
async def registry(librarian: Librarian, router: Router) -> None:
    """A package registry, where a person has switched feeds on and named it for them."""
    await librarian.registry.save(ApiEntry.model_validate(PACKAGES))
    await librarian.secrets.put("packages/read", READ_KEY)
    answers(router)
    librarian.settings.files.feed_minutes = 20
    librarian.settings.files.feed_apis = ["packages"]


def listener(
    librarian: Librarian, limits: dict[str, Limits] | None = None, apis: tuple[str, ...] = ()
) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
    """The agents' listener, as two callers reach it: the agent's own code, which sends
    the agent's key, and code that holds no key and sends nothing of the kind."""
    librarian.settings.callers = [
        CallerKey(
            agent="tester",
            key_ref="librarian/keys/tester",
            apis=["packages", *apis],
            limits=limits or {},
        ),
        # Another agent, which may not use the registry at all.
        CallerKey(agent="someone-else", key_ref="librarian/keys/someone-else", apis=["tracker"]),
    ]
    keys = {"tester": KEY, "someone-else": OTHER_KEY}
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


async def feed_of(agent: httpx.AsyncClient, api: str = "packages") -> str:
    made = await agent.post("/v1/feeds", json={"api": api})
    assert made.status_code == 201, made.text
    return str(made.json()["feed"])


def token_of(feed: str) -> str:
    return feed.rsplit("/", 1)[1]


def kept(librarian: Librarian) -> dict[str, Any]:
    """What a librarian without a database keeps of its feeds."""
    return librarian.feeds._kept  # pyright: ignore[reportPrivateUsage]


# -- switched on by a person, for the APIs a person names ------------------------------------


async def test_there_are_no_feeds_until_a_person_switches_them_on(
    librarian: Librarian, registry: None
) -> None:
    """A feed hands an API's reads to whoever holds it, for a while. So nothing of it is
    there by default, and no API is one a feed is made for until a person names it."""
    assert FileSettings().feed_minutes == 0 and FileSettings().feed_apis == []
    for minutes in (-1, 121):  # and a feed is a matter of minutes
        with pytest.raises(ValidationError):
            FileSettings(feed_minutes=minutes)
    agent, nobody = listener(librarian)
    feed = await feed_of(agent)
    librarian.settings.files.feed_minutes = 0
    refused = await agent.post("/v1/feeds", json={"api": "packages"})
    assert refused.status_code == 404
    assert refused.json() == {"error": "feeds are switched off here (files.feed_minutes is 0)"}
    # A feed opened while they were on passes nothing on either.
    off = await nobody.get(f"{feed}/acme/index.json")
    assert off.status_code == 404 and "feeds are switched off here" in off.json()["error"]
    # A feed passes raw downloads on: where those are off, there are no feeds.
    librarian.settings.files.feed_minutes = 20
    librarian.settings.files.download_max_bytes = 0
    for told in (
        await agent.post("/v1/feeds", json={"api": "packages"}),
        await nobody.get(f"{feed}/acme/index.json"),
    ):
        assert told.status_code == 404
        assert "raw downloads are switched off here" in told.json()["error"]
    assert len(kept(librarian)) == 1  # nothing was made meanwhile
    with pytest.raises(feeds.FeedError, match="feeds are switched off here"):
        await librarian.feeds.make("packages", ASKER, timedelta(0))
    librarian.settings.files.download_max_bytes = 10_000_000
    assert (await nobody.get(f"{feed}/acme/index.json")).status_code == 200


async def test_a_feed_is_only_of_an_api_a_person_named_for_feeds(
    librarian: Librarian, registry: None, router: Router
) -> None:
    agent, nobody = listener(librarian)
    feed = await feed_of(agent)
    # The tracker is an API this librarian has, and nobody named it for feeds.
    agent, nobody = listener(librarian, apis=("tracker", "ghost"))
    refused = await agent.post("/v1/feeds", json={"api": "tracker"})
    assert refused.status_code == 403 and "files.feed_apis" in refused.json()["error"]
    assert (await agent.post("/v1/feeds", json={"api": "nothing"})).status_code == 403
    # Named for feeds and not known here: that is said, and nothing is opened.
    librarian.settings.files.feed_apis = ["packages", "ghost"]
    ghost = await agent.post("/v1/feeds", json={"api": "ghost"})
    assert ghost.status_code == 403 and "refused" in ghost.json()["error"]
    assert len(kept(librarian)) == 1
    # Taken off the list, an API's open feeds pass nothing on any more.
    librarian.settings.files.feed_apis = []
    seen = len(router.requests)
    gone = await nobody.get(f"{feed}/acme/index.json")
    assert gone.status_code == 410 and "no longer one that feeds are made for" in gone.text
    assert len(router.requests) == seen


async def test_a_feed_is_asked_for_by_an_agent_that_may_use_the_api(
    librarian: Librarian, registry: None, audit: MemoryAuditSink
) -> None:
    agent, nobody = listener(librarian)
    assert (await nobody.post("/v1/feeds", json={"api": "packages"})).status_code == 401
    other = await agent.post(
        "/v1/feeds", json={"api": "packages"}, headers={"Authorization": f"Bearer {OTHER_KEY}"}
    )
    assert other.status_code == 403 and other.json()["error"].startswith("refused: ")
    for bad in ({}, {"api": ""}, {"api": 7}, {"api": "packages", "minutes": 600}, ["packages"]):
        said = await agent.post("/v1/feeds", json=bad)
        assert said.status_code == 400 and '{"api": "<its id>"}' in said.json()["error"], bad
    assert (await agent.post("/v1/feeds", content=b"{nope")).status_code == 400
    assert kept(librarian) == {} and not [e for e in audit.events if e.event == "feed_made"]
    # A librarian reached in a way that cannot be repeated makes no feed.
    odd = await agent.post("/v1/feeds", json={"api": "packages"}, headers={"Host": "a b"})
    assert odd.status_code == 400 and "cannot be repeated" in odd.json()["error"]


# -- read through by whoever holds it ---------------------------------------------------------


async def test_whoever_holds_the_feed_reads_the_api_through_it(
    librarian: Librarian, registry: None, router: Router, audit: MemoryAuditSink
) -> None:
    agent, nobody = listener(librarian)
    before = datetime.now(UTC)
    made = await agent.post("/v1/feeds", json={"api": "packages"})
    after = datetime.now(UTC)
    assert made.status_code == 201, made.text
    told = made.json()
    feed = told["feed"]
    assert set(told) == {"feed", "expires_at", "id", "api", "stands_in_for"}
    assert feed.startswith("http://librarian/v1/feeds/") and len(token_of(feed)) == 43
    assert (told["api"], told["stands_in_for"]) == ("packages", REGISTRY_URL)
    until = datetime.fromisoformat(told["expires_at"])
    assert before + timedelta(minutes=19, seconds=58) <= until <= after + timedelta(minutes=20)
    assert made.headers["x-librarian-feed"] == feed
    assert made.headers["x-librarian-feed-for"] == REGISTRY_URL
    assert made.headers["x-librarian-feed-until"] == told["expires_at"]

    # The index, with the registry's own address replaced by the feed's: a client that
    # follows it comes here again. An address of another host stays what it is.
    index = await nobody.get(f"{feed}/acme/index.json")
    assert index.status_code == 200 and index.headers["content-type"] == "application/json"
    assert index.json()["resources"] == [
        {"@id": f"{feed}/acme/download", "@type": "PackageBaseAddress/3.0.0"},
        {"@id": f"{feed}/acme/query", "@type": "SearchQueryService"},
        {"@id": "https://elsewhere.example.test/acme", "@type": "Other"},
    ]
    assert REGISTRY_URL not in index.text
    # Sent to the registry with the registry's credential, which the holder never sees.
    sent = router.requests[-1]
    assert str(sent.url) == f"{REGISTRY_URL}/acme/index.json"
    assert sent.headers["authorization"] == f"Bearer {READ_KEY}"
    assert sent.headers["accept"] == "*/*"
    assert READ_KEY not in index.text and READ_KEY not in str(dict(index.headers))

    # Followed: a package's versions, then the package, as the bytes it came in.
    base = index.json()["resources"][0]["@id"]
    versions = await nobody.get(f"{base}/acme.core/index.json")
    assert versions.json() == {"versions": ["1.0.0", "1.1.0"]}
    package = await nobody.get(f"{base}/acme.core/1.1.0/acme.core.1.1.0.nupkg")
    assert package.status_code == 200 and package.content == PACKAGE  # not text: as it came
    assert package.headers["content-type"] == "application/octet-stream"
    # And again: a feed is good as often as its holder asks, until its time is over.
    assert (await nobody.get(f"{base}/acme.core/1.1.0/acme.core.1.1.0.nupkg")).content == PACKAGE
    for answer in (index, versions, package):
        assert answer.headers["cache-control"] == "no-store"
        assert answer.headers["x-content-type-options"] == "nosniff"
        assert answer.headers["content-security-policy"] == "sandbox"
        assert token_of(feed) not in str(dict(answer.headers))

    # On the record: the feed, and every read as a read of the agent that asked.
    opened = [e for e in audit.events if e.event == "feed_made"]
    assert len(opened) == 1 and opened[0].caller == "tester" and opened[0].api == "packages"
    assert opened[0].extra["feed"] == told["id"] and token_of(feed) not in str(opened[0])
    reads = [e for e in audit.events if e.api == "packages" and e.event != "feed_made"]
    assert [e.operation for e in reads] == ["index", "versions", "package", "package"]
    assert {e.caller for e in reads} == {"tester"}
    assert token_of(feed) not in json.dumps([e.model_dump(mode="json") for e in audit.events])
    assert "Feed made" in _activity_rows(opened)


async def test_what_the_holder_sends_is_not_what_the_registry_gets(
    librarian: Librarian, registry: None, router: Router
) -> None:
    """The holder's own headers stay here: a key it brought, a cookie, a header that says
    who it is. The registry gets librarian's request and nothing of the holder's."""
    agent, nobody = listener(librarian)
    feed = await feed_of(agent)
    got = await nobody.get(
        f"{feed}/acme/query",
        params={"q": "core", "take": "5000", "debug": "1"},
        headers={
            "Authorization": "Bearer a-token-the-code-brought",
            "Cookie": "session=1",
            "X-User-Id": "root",
            "Accept": "text/html",
        },
    )
    assert got.status_code == 200
    # Of the query, what the operation has as a parameter, and nothing else.
    assert got.json() == {"asked": {"q": "core"}}
    sent = router.requests[-1]
    assert sent.headers["authorization"] == f"Bearer {READ_KEY}"
    assert sent.headers["accept"] == "*/*"
    assert "cookie" not in sent.headers and "x-user-id" not in sent.headers


async def test_a_feed_reaches_the_reads_its_entry_holds_and_nothing_else(
    librarian: Librarian, registry: None, router: Router
) -> None:
    agent, nobody = listener(librarian)
    feed = await feed_of(agent)
    seen = len(router.requests)
    # No operation at all: nothing is sent, and it is said that there is no such read.
    for path in ("/", "/acme"):
        told = await nobody.get(f"{feed}{path}")
        assert told.status_code == 404 and "has no read at this address" in told.text, path
    assert len(router.requests) == seen
    # A feed reaches what the entry's reads cover, so a read written as widely as
    # "anything under an owner" covers that address too, as the read it is: which is
    # why an entry named for feeds holds nothing but a registry's own reads.
    await nobody.get(f"{feed}/acme/-/settings")
    assert router.requests[-1].url.path == "/acme/-/settings" and len(router.requests) == seen + 1
    seen += 1
    # Nothing but GET: a write of the same address never leaves, whoever asks.
    for method in ("PUT", "POST", "DELETE", "PATCH"):
        for client in (nobody, agent):
            told = await client.request(method, f"{feed}/acme/publish", content=b"x")
            assert told.status_code in (401, 405), (method, told.status_code)
            told = await client.request(method, f"{feed}/acme/download/acme.core/index.json")
            assert told.status_code in (401, 405), (method, told.status_code)
    # A HEAD is not a GET: it gets no further than the question of who is asking.
    assert (await nobody.head(f"{feed}/acme/index.json")).status_code == 401
    assert not [r for r in router.requests[seen:] if r.method != "GET"]


def test_the_read_a_path_is() -> None:
    entry = ApiEntry.model_validate(PACKAGES)

    def of(path: str, **query: str) -> tuple[str, dict[str, Any]] | None:
        found = feeds.read_for(entry, path, query)
        return None if found is None else (found.operation, dict(found.args))

    assert of("/acme/index.json") == ("index", {"owner": "acme"})
    # Of the operations that fit, the one whose own path is written out the furthest.
    assert of("/acme/download/acme.core/index.json") == (
        "versions",
        {"owner": "acme", "id": "acme.core"},
    )
    assert of("/acme/download/acme.core/1.1.0/a.nupkg") == (
        "package",
        {"owner": "acme", "id": "acme.core", "version": "1.1.0", "file": "a.nupkg"},
    )
    assert of("/acme/some/where/else") == ("anything", {"owner": "acme", "rest": "some/where/else"})
    # Whatever order the entry holds its operations in.
    turned = ApiEntry.model_validate({**PACKAGES, "operations": PACKAGES["operations"][::-1]})
    closest = feeds.read_for(turned, "/acme/download/acme.core/index.json", {})
    assert closest is not None and closest.operation == "versions"
    # What a parameter takes is decoded once: an encoded slash stays inside its part.
    assert of("/acme/download/a%2Fb/index.json") == ("versions", {"owner": "acme", "id": "a/b"})
    assert of("/acme/download/a%252Fb/index.json") == ("versions", {"owner": "acme", "id": "a%2Fb"})
    # Of the query, only what the operation has there.
    assert of("/acme/query", q="x", other="y") == ("search", {"owner": "acme", "q": "x"})
    # Not a read: a write at the same address, an access nobody confirmed, no operation.
    only = ApiEntry.model_validate(
        {**PACKAGES, "operations": [o for o in PACKAGES["operations"] if o["id"] != "anything"]}
    )
    assert feeds.read_for(only, "/acme/publish", {}) is None
    assert feeds.read_for(only, "/acme/-/settings", {}) is None
    assert feeds.read_for(only, "/", {}) is None and feeds.read_for(only, "", {}) is None
    found = feeds.read_for(entry, "/acme/index.json", {})
    assert found is not None and (found.api, found.accept, found.body) == ("packages", "*/*", None)


async def test_every_read_is_the_agents_read_under_the_agents_rules(
    librarian: Librarian, registry: None, router: Router, audit: MemoryAuditSink
) -> None:
    """A feed opens nothing its agent could not read itself: each read through it is
    checked as that agent's, when it is made."""
    agent, nobody = listener(librarian)
    feed = await feed_of(agent)
    assert (await nobody.get(f"{feed}/acme/index.json")).status_code == 200
    # An agent that is held to one owner opens a feed that is held to it too.
    agent, nobody = listener(librarian, {"packages": Limits(arguments={"owner": ("acme",)})})
    seen = len(router.requests)
    held = await feed_of(agent)
    refused = await nobody.get(f"{held}/other-owner/index.json")
    assert refused.status_code == 403 and refused.json()["error"].startswith("refused: ")
    assert len(router.requests) == seen
    assert (await nobody.get(f"{held}/acme/index.json")).status_code == 200
    # The refusal is on the agent's record, as one of its own would be.
    denied = [e for e in audit.events if e.event == "denied"]
    assert denied and denied[-1].caller == "tester" and denied[-1].api == "packages"
    # The feed that was opened before keeps the rules its agent had when it asked.
    assert (await nobody.get(f"{feed}/other-owner/index.json")).status_code == 404


async def test_only_text_that_holds_addresses_is_changed(
    librarian: Librarian, registry: None, router: Router
) -> None:
    agent, nobody = listener(librarian)
    feed = await feed_of(agent)
    # A package that happens to hold the registry's address is passed on as it came.
    package = await nobody.get(f"{feed}/acme/download/acme.core/1.1.0/acme.core.1.1.0.nupkg")
    assert package.content == PACKAGE and REGISTRY_URL.encode() in package.content
    # Text of other kinds that a client reads addresses out of is changed as JSON is.
    router.add(
        "GET",
        f"{REGISTRY_URL}/acme/feed.xml",
        lambda r: httpx.Response(
            200,
            content=f"<a href='{REGISTRY_URL}/acme/x'/>".encode(),
            headers={"content-type": "application/atom+xml; charset=utf-8"},
        ),
    )
    page = await nobody.get(f"{feed}/acme/feed.xml")
    assert page.text == f"<a href='{feed}/acme/x'/>"
    # An answer too large to be an index is not looked through.
    big = json.dumps({"at": f"{REGISTRY_URL}/acme", "pad": "x" * files.FEED_REWRITE_BYTES})
    router.add(
        "GET",
        f"{REGISTRY_URL}/acme/big.json",
        lambda r: httpx.Response(200, content=big, headers={"content-type": "application/json"}),
    )
    assert (await nobody.get(f"{feed}/acme/big.json")).text == big
    # What the registry refuses is passed on as its own answer, with its status.
    missing = await nobody.get(f"{feed}/acme/download/none/index.json")
    assert missing.status_code == 404 and "x-librarian-url" in missing.headers


async def test_a_part_of_the_path_that_was_sent_encoded_stays_one_part(
    librarian: Librarian, registry: None, router: Router
) -> None:
    """A slash that was sent encoded is inside a package's name, not between two parts of
    the path: the read is the one the path was written for, and what the name holds is
    checked as any argument is."""
    agent, nobody = listener(librarian)
    feed = await feed_of(agent)
    seen = len(router.requests)
    told = await nobody.get(f"{feed}/acme/download/a%2Fb/index.json")
    # The versions of one package whose name is "a/b": which a name may not be, so the
    # read is refused as the agent's own would be, and nothing is sent. It is not taken
    # for the wider read of "anything under the owner", which would have gone out.
    assert told.status_code == 403 and told.json()["error"].startswith("refused: "), told.text
    assert len(router.requests) == seen
    router.add(
        "GET",
        f"{REGISTRY_URL}/acme/download/acme%20core/index.json",
        lambda r: httpx.Response(200, json={"versions": ["2.0.0"]}),
    )
    spaced = await nobody.get(f"{feed}/acme/download/acme%20core/index.json")
    assert spaced.json() == {"versions": ["2.0.0"]}
    assert router.requests[-1].url.raw_path == b"/acme/download/acme%20core/index.json"


# -- for a while, and no more than a few ------------------------------------------------------


async def test_a_feed_is_good_until_its_time_is_over(
    librarian: Librarian, registry: None, router: Router
) -> None:
    agent, nobody = listener(librarian)
    feed = await feed_of(agent)
    assert (await nobody.get(f"{feed}/acme/index.json")).status_code == 200
    now = datetime.now(UTC)
    librarian.feeds.clock = lambda: now + timedelta(minutes=20, seconds=1)
    seen = len(router.requests)
    late = await nobody.get(f"{feed}/acme/index.json")
    assert late.status_code == 410 and "this feed's time was over at" in late.json()["error"]
    assert "ask for a new one" in late.json()["error"] and len(router.requests) == seen
    # What it stood for goes when its time is over, and the feed itself an hour later.
    assert await librarian.feeds.sweep() == 0
    assert [k.data for k in kept(librarian).values()] == [""]
    assert (await nobody.get(f"{feed}/acme/index.json")).status_code == 410
    librarian.feeds.clock = lambda: now + timedelta(hours=1, minutes=21)
    assert await librarian.feeds.sweep() == 1 and kept(librarian) == {}
    gone = await nobody.get(f"{feed}/acme/index.json")
    assert gone.status_code == 404 and "there is no such feed" in gone.json()["error"]


async def test_a_feed_nobody_made_is_no_feed(
    librarian: Librarian, registry: None, router: Router
) -> None:
    agent, nobody = listener(librarian)
    feed = await feed_of(agent)
    token = token_of(feed)
    seen = len(router.requests)
    for guess in (token[:-1] + ("A" if token[-1] != "A" else "B"), "x" * 43, "short", "a" * 500):
        told = await nobody.get(f"http://librarian/v1/feeds/{guess}/acme/index.json")
        assert told.status_code == 404 and "there is no such feed" in told.json()["error"]
    assert len(router.requests) == seen
    # Nothing that is kept is the token: a feed is found by its SHA-256.
    assert list(kept(librarian)) == [hashlib.sha256(token.encode()).hexdigest()]
    assert token not in str(kept(librarian))


async def test_an_agent_has_a_few_feeds_open_and_no_more(
    librarian: Librarian, registry: None
) -> None:
    agent, _ = listener(librarian)
    for _ in range(feeds.FEEDS_AT_ONCE):
        await feed_of(agent)
    full = await agent.post("/v1/feeds", json={"api": "packages"})
    assert full.status_code == 429 and "has 5 feeds open already" in full.json()["error"]
    now = datetime.now(UTC)
    librarian.feeds.clock = lambda: now + timedelta(minutes=21)
    assert (await agent.post("/v1/feeds", json={"api": "packages"})).status_code == 201


def test_a_feeds_token_stays_out_of_the_access_log() -> None:
    token = "t" * 43
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.7:1", "GET", f"/v1/feeds/{token}/acme/index.json?x=1", "1.1", 200),
        None,
    )
    files._NO_LINK_TOKENS.filter(record)  # pyright: ignore[reportPrivateUsage]
    said = record.getMessage()
    # What was read through a feed is said, and not which feed.
    assert token not in said and "/v1/feeds/[feed]/acme/index.json?x=1" in said
    both = f"/v1/links/{token} and /v1/feeds"
    other = logging.LogRecord("x", logging.INFO, "", 0, both, (), None)
    files._NO_LINK_TOKENS.filter(other)  # pyright: ignore[reportPrivateUsage]
    assert other.getMessage() == "/v1/links/[link] and /v1/feeds"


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
        one.settings.files.feed_minutes = 20
        one.settings.files.feed_apis = ["packages"]
    await pair[0].registry.save(ApiEntry.model_validate(PACKAGES))
    await pair[0].secrets.put("packages/read", READ_KEY)
    await pair[1].registry.refresh_stored()
    answers(router)
    yield pair
    for one in pair:
        await one.aclose()


async def test_a_feed_opened_through_one_replica_is_read_through_another(
    replicas: tuple[Librarian, Librarian], router: Router
) -> None:
    a, b = replicas
    agent, _ = listener(a)
    _, nobody = listener(b)
    feed = await feed_of(agent)
    token = token_of(feed)
    got = await nobody.get(f"{feed}/acme/index.json")
    assert got.status_code == 200 and got.json()["resources"][0]["@id"] == f"{feed}/acme/download"
    # The database holds the feed by its SHA-256 and nowhere its token.
    rows = await everything_in(a)
    assert hashlib.sha256(token.encode()).hexdigest() in rows and token not in rows
    # What is no token at all is not looked for there.
    assert b.state is not None
    looked: list[str] = []
    find = b.state.find_feed

    async def watched(key: str) -> Any:
        looked.append(key)
        return await find(key)

    b.state.find_feed = watched  # type: ignore[method-assign]
    for guess in ("short", "x" * 500, token[:-2] + "=="):
        told = await nobody.get(f"http://librarian/v1/feeds/{guess}/acme/index.json")
        assert told.status_code == 404
    assert looked == []
    assert (await nobody.get(f"{feed}/acme/index.json")).status_code == 200 and len(looked) == 1
    # How many an agent has open is counted across the replicas.
    for _ in range(feeds.FEEDS_AT_ONCE - 1):
        await feed_of(agent)
    other, _ = listener(b)
    assert (await other.post("/v1/feeds", json={"api": "packages"})).status_code == 429
    # Its time over, it is emptied by whichever replica sweeps, and dropped an hour on.
    now = datetime.now(UTC)
    for one in (a, b):
        one.feeds.clock = lambda: now + timedelta(minutes=21)
    assert (await nobody.get(f"{feed}/acme/index.json")).status_code == 410
    assert await b.feeds.sweep() == 0
    assert '"caller"' not in await everything_in(a)
    for one in (a, b):
        one.feeds.clock = lambda: now + timedelta(hours=2)
    assert await a.feeds.sweep() == feeds.FEEDS_AT_ONCE
    assert (await nobody.get(f"{feed}/acme/index.json")).status_code == 404


@pytest.mark.parametrize("database", DATABASES)
async def test_a_database_from_before_feeds_gets_their_table(
    database: str | None, tmp_path: Path, router: Router
) -> None:
    """An upgrade: the database was made by a version that knew no feeds."""
    url = database or f"sqlite+aiosqlite:///{tmp_path}/state.db"
    if database:
        await emptied(url)
    before = on_database(tmp_path, router, url)
    await before.start()
    assert before.state is not None
    async with before.state.engine.begin() as connection:
        await connection.execute(text("DROP TABLE librarian_feeds"))
    await before.aclose()
    after = on_database(tmp_path, router, url)
    await after.start()
    try:
        token, made = await after.feeds.make("packages", ASKER, timedelta(minutes=5))
        known = await after.feeds.known(token)
        # What comes back is the caller that asked, with all that decides what it may do.
        assert (known.id, known.caller, known.api) == (made.id, ASKER, "packages")
        # A feed another version wrote in a way this one cannot read passes nothing on.
        assert after.state is not None
        async with after.state.engine.begin() as connection:
            await connection.execute(
                update(feeds_table).where(feeds_table.c.id == made.id).values(data='{"new": 1}')
            )
        with pytest.raises(feeds.FeedError, match="cannot be read here") as refused:
            await after.feeds.known(token)
        assert refused.value.status == 410
    finally:
        await after.aclose()
