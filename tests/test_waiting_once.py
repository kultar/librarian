"""What waits on a person waits once, whichever replica was asked.

A person asked to sign in to an API, and the approvers asked for an API's key. Each
replica has a memory of its own and one database between them, so the request that waits
has to be found there: by the replica that was not asked first, by one that has just
restarted, and by two that are asked at the same moment (an agent's two calls, sent side
by side, go to two replicas).

Each test starts two or more librarians on one database. With LIBRARIAN_TEST_POSTGRES_URL
they also run against a real Postgres, where two replicas truly write at the same moment.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

import librarian.oauth as oauth
from librarian.audit import MemoryAuditSink
from librarian.calls import Caller, CallRequest
from librarian.config import Settings
from librarian.console import consent_routes
from librarian.credentials import CredentialRequest, RequestState
from librarian.notifiers import SlackNotifier
from librarian.oauth import ConsentRequest, ConsentState
from librarian.registry.models import ApiEntry
from librarian.secrets import FileSecretStore
from librarian.service import Librarian
from tests.conftest import TRACKER, RecordingNotifier, Router, write_entries
from tests.test_hostile_api import DATABASES, emptied
from tests.test_oauth import DRIVE, TOKEN_URL, Provider

KIM = Caller(agent="drive-bot", principal="kim@x.test", principal_verified=True)
BOT = Caller(agent="notes-bot")
Replicas = Callable[[], Awaitable[Librarian]]


@pytest.fixture(params=DATABASES)
async def replica(
    request: pytest.FixtureRequest, tmp_path: Path, router: Router
) -> AsyncIterator[Replicas]:
    """One deployment: every call starts another replica of it on the same database."""
    url: str = request.param or f"sqlite+aiosqlite:///{tmp_path}/state.db"
    if request.param:
        await emptied(url)
    write_entries(tmp_path / "registry", TRACKER, DRIVE)
    await FileSecretStore(tmp_path / "secrets").put("drive/oauth-client", "shh")
    provider = Provider()
    router.add("POST", TOKEN_URL, provider.token)
    router.add("GET", "https://drive.example.test/files", provider.files)
    started: list[Librarian] = []

    async def another() -> Librarian:
        settings = Settings(
            registry_dir=tmp_path / "registry",
            secrets_dir=tmp_path / "secrets",
            database_url=url,
            public_url="https://librarian.example.test",
            allow_private_networks=True,
        )
        one = Librarian(
            settings,
            secrets_store=FileSecretStore(tmp_path / "secrets"),
            audit=MemoryAuditSink(),
            notifier=RecordingNotifier(),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(router)),
        )
        await one.start()
        one.consents._client_factory = lambda: httpx.AsyncClient(  # pyright: ignore[reportPrivateUsage]
            transport=httpx.MockTransport(router)
        )
        started.append(one)
        return one

    yield another
    for one in started:
        await one.aclose()


def rounds(one: Librarian, few: int, many: int) -> int:
    """How often to try for a race: often on Postgres, where two replicas truly write at
    once; a few times on SQLite, which takes one write at a time and slowly."""
    return many if (one.settings.database_url or "").startswith("postgresql") else few


def drive(one: Librarian) -> ApiEntry:
    entry = one.registry.get("drive")
    assert entry is not None
    return entry


def person(name: str) -> Caller:
    return KIM.model_copy(update={"principal": f"{name}@x.test"})


def told(*replicas: Librarian, kind: str = "opened") -> int:
    """How many messages of this kind people were sent about sign-ins, through all of them."""
    return sum(
        1
        for one in replicas
        for sent, *_ in one.notifier.consents  # type: ignore[attr-defined]
        if sent == kind
    )


async def kept(one: Librarian, request: ConsentRequest) -> ConsentRequest:
    """The sign-in as the database has it."""
    assert one.state is not None
    data = await one.state.get_doc("consent", request.id)
    assert data is not None
    return ConsentRequest.model_validate_json(data)


def pages(one: Librarian) -> httpx.AsyncClient:
    """The sign-in pages of one replica, as the person's browser reaches them."""
    app = Starlette(routes=consent_routes(one))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pages")


async def came_back(one: Librarian, request: ConsentRequest, who: str) -> httpx.Response:
    """The provider sends the person back with a code, to whichever replica answers."""
    return await pages(one).get(
        "/oauth/callback",
        params={"code": f"code-{who}", "state": one.consents.state_for(request)},
    )


# -- a person asked to sign in -----------------------------------------------------------------


async def test_a_person_is_asked_to_sign_in_once_whichever_replica_is_asked(
    replica: Replicas,
) -> None:
    a, b = await replica(), await replica()
    first = await a.consents.open(drive(a), KIM, "to list your files")
    second = await b.consents.open(drive(b), KIM, "to list your files")
    assert second.id == first.id
    assert told(a, b) == 1  # one message, with one link
    # The link is the same from either replica, and each says how many asked.
    assert b.consents.link(second) == a.consents.link(first)
    assert await a.consents.asked(first) == await b.consents.asked(second) == 2
    link = b.consents.link(second).removeprefix("https://librarian.example.test")
    page = await pages(b).get(link)
    assert page.status_code == 200 and "<dt>Asked for by</dt><dd>2 requests</dd>" in page.text
    # Someone else, or another API, is another sign-in.
    other = await b.consents.open(drive(b), person("bob"), "to list your files")
    assert other.id != first.id and told(a, b) == 2


async def test_two_replicas_asked_at_the_same_moment_ask_the_person_once(
    replica: Replicas,
) -> None:
    """An agent's two calls, sent side by side, reach two replicas at the same moment."""
    a, b = await replica(), await replica()
    for n in range(rounds(a, 4, 25)):
        who = person(f"p{n}")
        first, second = await asyncio.gather(
            a.consents.open(drive(a), who, "x"), b.consents.open(drive(b), who, "x")
        )
        assert first.id == second.id, f"round {n}: two sign-ins were opened"
        assert told(a, b) == n + 1, f"round {n}: the person got two messages"
        assert await a.consents.asked(first) == 2


async def test_signing_in_resumes_what_waits_through_the_other_replica(
    replica: Replicas,
) -> None:
    a, b = await replica(), await replica()
    asked_a = await a.consents.open(drive(a), KIM, "x")
    asked_b = await b.consents.open(drive(b), KIM, "x")
    waiting = asyncio.create_task(b.consents.wait(asked_b.id, max_wait=30))
    await asyncio.sleep(0.1)
    back = await came_back(a, asked_a, "kim")  # the person's browser reached replica A
    assert back.status_code == 200 and "Signed in to Drive" in back.text
    done = await asyncio.wait_for(waiting, oauth.POLL_SECONDS + 3)
    assert done.state is ConsentState.CONNECTED
    assert told(a, b, kind="closed") == 1
    # And the call that needed the sign-in goes out through B with the person's own token.
    result = await b.execute(CallRequest(api="drive", operation="listFiles"), KIM)
    assert result.ok and result.data == {"owner": "kim"}


async def test_a_replica_that_restarts_finds_the_sign_in_that_waits(replica: Replicas) -> None:
    a = await replica()
    first = await a.consents.open(drive(a), KIM, "x")
    await a.aclose()
    again = await replica()  # nothing in its memory
    second = await again.consents.open(drive(again), KIM, "x")
    assert second.id == first.id and told(a, again) == 1


async def test_a_link_that_ran_out_is_replaced_and_the_person_is_asked_again(
    replica: Replicas, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sign-in nobody used is over after half an hour. Until now a request that came
    later joined it all the same: no new message, and a link that no longer worked."""
    monkeypatch.setattr(oauth, "CONSENT_LIFETIME", timedelta(seconds=1))
    a, b = await replica(), await replica()
    old = await a.consents.open(drive(a), KIM, "x")
    token = a.consents.token_for(old)
    await asyncio.sleep(1.2)
    assert not a.consents.check_token(old, token)
    assert a.consents.pending() == []  # nothing a person could act on: not on the console
    # Asked again without waiting, as a tool call over MCP is: through either replica.
    new = await b.consents.open(drive(b), KIM, "x")
    assert new.id != old.id and told(a, b) == 2
    assert (await kept(a, old)).state is ConsentState.EXPIRED
    assert b.consents.check_token(new, b.consents.token_for(new))
    # Whoever asks now joins the new one.
    for one in (a, b, a):
        assert (await one.consents.open(drive(one), KIM, "x")).id == new.id
    # The old one ended without a message of its own: the new link says it all.
    assert told(a, b) == 2 and told(a, b, kind="closed") == 0


async def test_the_first_outcome_of_a_sign_in_stands(replica: Replicas) -> None:
    """Two replicas each have the request as waiting. What one of them makes of it must
    not be replaced by what the other makes of it a moment later."""
    a, b = await replica(), await replica()
    for n, (first, then) in enumerate(
        [
            (ConsentState.DENIED, ConsentState.CONNECTED),
            (ConsentState.CONNECTED, ConsentState.EXPIRED),
        ]
    ):
        who = person(f"q{n}")
        on_a = await a.consents.open(drive(a), who, "x")
        on_b = await b.consents.open(drive(b), who, "x")
        assert on_a is not on_b and on_b.state is ConsentState.PENDING
        assert await a.consents._close(on_a, first, "first")  # pyright: ignore[reportPrivateUsage]
        assert not await b.consents._close(on_b, then, "later")  # pyright: ignore[reportPrivateUsage]
        assert (await kept(b, on_b)).state is first
        assert on_b.state is first and on_b.note == "first"  # B's copy learned of it
        assert told(a, b, kind="closed") == n + 1  # told once
        resolved = [e for one in (a, b) for e in one.audit.events if e.event == "consent_resolved"]  # type: ignore[attr-defined]
        assert len(resolved) == n + 1


async def test_a_finished_sign_in_is_not_put_back_by_a_replica_that_joins_late(
    replica: Replicas,
) -> None:
    a, b = await replica(), await replica()
    on_a = await a.consents.open(drive(a), KIM, "x")
    on_b = await b.consents.open(drive(b), KIM, "x")
    await a.consents.deny(on_a)  # the person said no, through A
    assert on_b.state is ConsentState.PENDING  # B has not heard
    later = await b.consents.open(drive(b), KIM, "x")
    assert later.id != on_a.id  # asked afresh
    assert (await kept(a, on_a)).state is ConsentState.DENIED  # and the answer was not undone
    assert told(a, b) == 2


async def test_signing_in_ends_every_request_that_waited_for_it(replica: Replicas) -> None:
    """While a replica of an older version runs beside this one, it opens a sign-in of
    its own. The person signs in once: both requests are done with."""
    a, b = await replica(), await replica()
    asked = await a.consents.open(drive(a), KIM, "x")
    older = ConsentRequest(
        api="drive",
        api_name="Drive",
        host="drive.example.test",
        principal="Kim@x.test",
        agent="drive-bot",
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    assert b.state is not None
    await b.state.save_doc("consent", older.id, "pending", older.model_dump_json())
    assert await b.consents.load(older.id) is not None
    bob = await b.consents.open(drive(b), person("bob"), "x")  # someone else waits as well
    waiting = asyncio.create_task(b.consents.wait(older.id, max_wait=30))
    await asyncio.sleep(0.1)
    assert (await came_back(a, asked, "kim")).status_code == 200
    done = await asyncio.wait_for(waiting, oauth.POLL_SECONDS + 3)
    assert done.state is ConsentState.CONNECTED and done.note == "signed in with another link"
    assert told(a, b, kind="closed") == 1  # the person hears of it once
    # Someone else's sign-in to the same API is not touched.
    assert (await kept(a, bob)).state is ConsentState.PENDING
    assert (await came_back(a, asked, "kim")).status_code != 200  # used already


async def test_a_sign_in_that_an_older_replica_opened_is_joined(replica: Replicas) -> None:
    """A replica of an older version keeps no record of which sign-in waits. While an
    upgrade rolls out, the newer one finds that sign-in among those that wait."""
    a = await replica()
    older = ConsentRequest(
        api="drive",
        api_name="Drive",
        host="drive.example.test",
        principal="kim@x.test",
        agent="drive-bot",
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    over = older.model_copy(
        update={"id": "0" * 32, "expires_at": datetime.now(UTC) - timedelta(minutes=1)}
    )
    assert a.state is not None
    for request in (over, older):
        await a.state.save_doc("consent", request.id, "pending", request.model_dump_json())
    joined = await a.consents.open(drive(a), KIM, "x")
    assert joined.id == older.id and told(a) == 0  # no second message
    # One of that person's whose time is over is not joined, whoever opened it.
    assert (await a.consents.open(drive(a), person("bob"), "x")).id not in (older.id, over.id)


async def test_what_the_person_is_told_when_a_sign_in_ends() -> None:
    posted: list[str] = []

    def slack(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("users.lookupByEmail"):
            return httpx.Response(200, json={"ok": True, "user": {"id": "U1"}})
        posted.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True, "channel": "D1", "ts": "1.2"})

    channel = SlackNotifier(
        "a-token-for-tests",
        "#writes",
        client=httpx.AsyncClient(transport=httpx.MockTransport(slack)),
    )
    request = ConsentRequest(
        api="drive",
        api_name="Drive",
        host="drive.example.test",
        principal="kim@x.test",
        agent="drive-bot",
        expires_at=datetime.now(UTC),
    )
    for state in (ConsentState.CONNECTED, ConsentState.DENIED, ConsentState.EXPIRED):
        request.state = state
        await channel.consent_closed(request)
    assert posted == [
        ":white_check_mark: Signed in to Drive; your agent carries on.",
        ":no_entry: Not signed in to Drive. Your agent was told.",
        ":hourglass: The sign-in link for Drive ran out. You get a new one the next time "
        "your agent needs it.",
    ]


# -- the approvers asked for a key -------------------------------------------------------------


def api(n: int, one: Librarian) -> ApiEntry:
    """Another API that needs a key (a copy of the tracker's entry under its own name)."""
    entry = one.registry.get("tracker")
    assert entry is not None
    data: dict[str, Any] = entry.model_dump(mode="json", by_alias=True)
    data["id"] = f"tracker{n}"
    data["auth"] = {**data["auth"], "secret_ref": f"tracker{n}/readonly"}
    return ApiEntry.model_validate(data)


def cards(*replicas: Librarian) -> int:
    """How many cards the approvers were sent about keys, through all of them."""
    return sum(
        1
        for one in replicas
        for sent, *_ in one.notifier.events  # type: ignore[attr-defined]
        if sent == "opened"
    )


async def stored(one: Librarian, request: CredentialRequest) -> CredentialRequest:
    assert one.state is not None
    found = await one.state.get_request(request.id)
    assert found is not None
    return found


async def test_a_key_is_asked_for_once_whichever_replica_is_asked(replica: Replicas) -> None:
    a, b = await replica(), await replica()
    first = await a.broker.open(api(0, a), BOT, "missing")
    second = await b.broker.open(api(0, b), BOT, "missing")
    assert second.id == first.id and cards(a, b) == 1
    # And at the same moment: an agent's two first calls to an API, sent side by side.
    for n in range(1, 1 + rounds(a, 4, 25)):
        first, second = await asyncio.gather(
            a.broker.open(api(n, a), BOT, "missing"), b.broker.open(api(n, b), BOT, "missing")
        )
        assert first.id == second.id, f"round {n}: two requests were opened"
        assert cards(a, b) == n + 1, f"round {n}: the approvers got two cards"


async def test_a_write_key_is_asked_for_once_whichever_replica_is_asked(
    replica: Replicas,
) -> None:
    a, b = await replica(), await replica()

    def ask(one: Librarian, n: int) -> Any:
        entry = api(n, one)
        auth = entry.auth.model_copy(update={"secret_ref": f"tracker{n}/write"})
        return one.broker.open_write(
            entry,
            auth,
            by="sam@x.test",
            reason="writes",
            scopes=[],
            create_url=None,
            instructions="",
        )

    for n in range(rounds(a, 3, 15)):
        first, second = await asyncio.gather(ask(a, n), ask(b, n))
        assert first.id == second.id and first.purpose == "write"
        assert cards(a, b) == n + 1
    # A key for reading the same API is another request.
    read = await a.broker.open(api(0, a), BOT, "missing")
    assert read.id != (await ask(b, 0)).id


async def test_a_key_request_that_ended_is_not_put_back_by_a_replica_that_joins_late(
    replica: Replicas,
) -> None:
    a, b = await replica(), await replica()
    tracker = a.registry.get("tracker")
    assert tracker is not None
    on_a = await a.broker.open(tracker, BOT, "missing")
    on_b = await b.broker.open(tracker, BOT, "missing")
    assert on_a.id == on_b.id and on_a is not on_b
    await a.broker.deny(on_a.id, "sam@x.test")  # an approver said no, through A
    assert on_b.state is RequestState.PENDING  # B has not heard
    later = await b.broker.open(tracker, BOT, "missing")
    assert (await stored(a, on_a)).state is RequestState.DENIED  # the answer was not undone
    assert later.id != on_a.id  # and the approvers are asked afresh


async def test_a_key_request_whose_time_is_over_is_not_joined(replica: Replicas) -> None:
    a, b = await replica(), await replica()
    a.broker.expire_after = b.broker.expire_after = timedelta(seconds=1)
    old = await a.broker.open(api(0, a), BOT, "missing")
    await asyncio.sleep(1.2)
    new = await b.broker.open(api(0, b), BOT, "missing")
    assert new.id != old.id and cards(a, b) == 2
    assert (await stored(a, old)).state is RequestState.EXPIRED
    assert (await a.broker.open(api(0, a), BOT, "missing")).id == new.id
