"""A read's answer as the bytes it came in, for code that keeps them in a file.

A model is handed an answer as text, shaped and cut to what it can take; an archive or an
image is not handed to it at all. Code beside the model (a script in the agent's sandbox)
needs the bytes themselves: a repository's archive to unpack, a file as it is. `/v1/raw`
runs a read under the agent's own rules and passes the answer on untouched.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from librarian import files
from librarian.audit import MemoryAuditSink
from librarian.calls import Caller, CallRequest
from librarian.config import CallerKey
from librarian.console import console_routes
from librarian.drift import diff, proposed_update
from librarian.executor import Download
from librarian.net import BlockedAddress, PinnedTarget
from librarian.policy import RateLimiter
from librarian.registry.models import ApiEntry, Operation
from librarian.server import create_app
from librarian.service import Librarian, LibrarianError
from tests.conftest import RecordingNotifier, Router
from tests.surfaces import served
from tests.test_plans import AGENT, FORGE, FORGE_URL, WHERE, WRITE_KEY, op

KEY = "the-agents-key"
READ_KEY = "r3ad-key-0123456789"
ARCHIVE = gzip.compress(b"payments/\x00src/billing.py\x00" + bytes(range(256)) * 8)
ARCHIVE_URL = f"{FORGE_URL}/repos/acme/payments/archive/main"
ELSEWHERE = "https://downloads.example.test/acme/payments/main.tar.gz"
REF = [{"name": "ref", "in": "path"}]


def forge_entry(**archive: Any) -> ApiEntry:
    reads = [
        {**op("getArchive", "GET", "/archive/{ref}", parameters=REF), **archive},
        op("getFile", "GET", "/files/{ref}", parameters=REF),
    ]
    return ApiEntry.model_validate({**FORGE, "operations": [*FORGE["operations"], *reads]})


@pytest.fixture
async def forge(librarian: Librarian, router: Router) -> None:
    await librarian.registry.save(forge_entry())
    await librarian.secrets.put("forge/readonly", READ_KEY)
    await librarian.secrets.put("forge/write", WRITE_KEY)
    router.add(
        "GET",
        ARCHIVE_URL,
        lambda r: httpx.Response(
            200, content=ARCHIVE, headers={"content-type": "application/gzip"}
        ),
    )


def over_http(librarian: Librarian) -> httpx.AsyncClient:
    """The agents' listener, as a script in the agent's sandbox reaches it."""
    librarian.settings.callers = [
        CallerKey(agent=AGENT.agent, key_ref="librarian/keys/release-notes", write_apis=["forge"])
    ]
    app = create_app(librarian, caller_keys={AGENT.agent: KEY})
    app.state.caller_keys.update({AGENT.agent: KEY})
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://librarian",
        headers={"Authorization": f"Bearer {KEY}"},
    )


def archive(ref: str = "main", operation: str = "getArchive", api: str = "forge") -> dict[str, Any]:
    return {"api": api, "operation": operation, "args": {**WHERE, "ref": ref}}


async def test_code_gets_a_reads_answer_as_the_bytes_it_came_in(
    librarian: Librarian, forge: None, audit: MemoryAuditSink
) -> None:
    c = over_http(librarian)
    got = await c.post("/v1/raw", json=archive())
    assert got.status_code == 200 and got.content == ARCHIVE  # not decoded, not cut
    assert got.headers["content-type"] == "application/gzip"
    assert got.headers["x-librarian-url"] == ARCHIVE_URL
    assert READ_KEY not in str(got.headers)
    [call] = [e for e in audit.events if e.event == "call"]
    assert (call.caller, call.operation, call.bytes) == (AGENT.agent, "getArchive", len(ARCHIVE))
    assert call.extra["raw"] is True
    # The same read through a tool is not handed to a model: it is said to be no text.
    told = await librarian.executor.execute(
        CallRequest(api="forge", operation="getArchive", args={**WHERE, "ref": "main"}), AGENT
    )
    assert told.data is None and told.error is not None


async def test_what_the_api_answers_is_what_code_gets(
    librarian: Librarian, forge: None, router: Router
) -> None:
    router.add(
        "GET",
        f"{FORGE_URL}/repos/acme/payments/archive/gone",
        lambda r: httpx.Response(404, json={"message": "Not Found"}),
    )
    c = over_http(librarian)
    missing = await c.post("/v1/raw", json=archive("gone"))
    assert missing.status_code == 404 and missing.json() == {"message": "Not Found"}


async def test_a_download_is_a_read_under_the_agents_own_rules(
    librarian: Librarian, forge: None, notifier: RecordingNotifier
) -> None:
    c = over_http(librarian)
    assert (
        await c.post("/v1/raw", json=archive(), headers={"Authorization": ""})
    ).status_code == 401
    unknown = await c.post("/v1/raw", json=archive(operation="nope"))
    assert unknown.status_code == 403 and unknown.json()["error"].startswith("refused: ")
    # A write is not a read, whatever route it is asked over.
    write = await c.post("/v1/raw", json={"api": "forge", "operation": "createBlob", "args": WHERE})
    assert write.status_code == 403 and write.json()["error"].startswith("refused: ")
    assert (await c.post("/v1/raw", content="not json")).status_code == 400
    assert (await c.post("/v1/raw", json={"operation": "getArchive"})).status_code == 400
    # A key nobody has added yet: the approvers are asked, and the script is told to come back.
    waiting = await c.post("/v1/raw", json={"api": "tracker", "operation": "whoami"})
    assert waiting.status_code == 409 and waiting.json()["status"] == "credential_pending"
    assert waiting.headers["x-librarian-status"] == "credential_pending"
    assert [kind for kind, _ in notifier.events] == ["opened"]
    # It counts against what the agent may read from the API in a minute.
    usual = librarian.policy.rate_limiter
    librarian.policy.rate_limiter = RateLimiter(1)
    assert (await c.post("/v1/raw", json=archive())).status_code == 200
    limited = await c.post("/v1/raw", json=archive())
    assert limited.status_code == 403 and "rate limit" in limited.json()["error"]
    librarian.policy.rate_limiter = usual
    # Switched off: there is no such thing here.
    librarian.settings.files.download_max_bytes = 0
    assert (await c.post("/v1/raw", json=archive())).status_code == 404


async def test_an_answer_is_passed_on_whole_or_not_at_all(
    librarian: Librarian, forge: None, router: Router
) -> None:
    librarian.settings.files.download_max_bytes = len(ARCHIVE) - 1
    c = over_http(librarian)
    large = await c.post("/v1/raw", json=archive())
    assert large.status_code == 403 and "larger than" in large.json()["error"]
    assert ARCHIVE[:20] not in large.content  # not the first part of it either
    # Bytes cannot be cleaned of a key: an answer that holds the one it was asked with
    # is not passed on.
    librarian.settings.files.download_max_bytes = 10_000_000
    router.add(
        "GET", ARCHIVE_URL, lambda r: httpx.Response(200, content=b"\x00key=" + READ_KEY.encode())
    )
    leaked = await c.post("/v1/raw", json=archive())
    assert leaked.status_code == 403 and "holds the credential" in leaked.json()["error"]
    assert READ_KEY.encode() not in leaked.content


async def test_a_download_the_api_sends_on_to_another_host(
    librarian: Librarian, forge: None, router: Router, audit: MemoryAuditSink
) -> None:
    """GitHub answers a repository's archive with a redirect to another host. That host
    is reached only where a person named it for the operation, and without the key."""
    seen: list[httpx.Request] = []

    def elsewhere(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=ARCHIVE, headers={"content-type": "application/gzip"})

    router.add("GET", ARCHIVE_URL, lambda r: httpx.Response(302, headers={"location": ELSEWHERE}))
    router.add("GET", ELSEWHERE, elsewhere)
    c = over_http(librarian)
    refused = await c.post("/v1/raw", json=archive())
    assert refused.status_code == 403 and seen == []
    assert (
        "sent this download on to downloads.example.test, which the operation does not"
        in (refused.json()["error"])
    )
    await librarian.set_redirect_hosts(
        "forge", "getArchive", ["Downloads.Example.Test"], "sam@x.test"
    )
    got = await c.post("/v1/raw", json=archive())
    assert got.status_code == 200 and got.content == ARCHIVE
    [there] = seen
    assert "authorization" not in there.headers  # the key stays with the API it is for
    assert got.headers["x-librarian-url"] == ELSEWHERE
    # Named for one operation, not for the API: another read is not sent on.
    router.add(
        "GET",
        f"{FORGE_URL}/repos/acme/payments/files/main",
        lambda r: httpx.Response(302, headers={"location": ELSEWHERE}),
    )
    other = await c.post("/v1/raw", json=archive(operation="getFile"))
    assert other.status_code == 403 and len(seen) == 1
    # Only over HTTPS on the usual port, and only to the host that was named.
    for location, why in (
        ("http://downloads.example.test/x", "in a way that is not followed"),
        ("https://downloads.example.test:8443/x", "in a way that is not followed"),
        ("https://evil.example.test/x", "evil.example.test, which the operation does not name"),
        ("https://downloads.example.test.evil.test/x", "which the operation does not name"),
    ):
        router.add(
            "GET", ARCHIVE_URL, lambda r, to=location: httpx.Response(302, headers={"location": to})
        )
        told = await c.post("/v1/raw", json=archive())
        assert told.status_code == 403 and why in told.json()["error"], location
    assert len(seen) == 1
    # And only for code: a tool call is never sent on to another host.
    router.add("GET", ARCHIVE_URL, lambda r: httpx.Response(302, headers={"location": ELSEWHERE}))
    told = await librarian.executor.execute(
        CallRequest(api="forge", operation="getArchive", args={**WHERE, "ref": "main"}), AGENT
    )
    assert told.status_code == 302 and len(seen) == 1
    [event] = [e for e in audit.events if e.event == "redirect_hosts_set"]
    assert (event.principal, event.detail) == ("sam@x.test", "downloads.example.test")


async def test_a_signed_link_is_used_and_not_told(
    librarian: Librarian, forge: None, router: Router, audit: MemoryAuditSink
) -> None:
    """For a private repository the redirect carries what lets its holder in: a token
    in the link, good for minutes. librarian uses it; the caller is told the host and
    the path, and the audit trail neither."""
    await librarian.registry.save(forge_entry(redirect_hosts=["downloads.example.test"]))
    seen: list[httpx.Request] = []

    def elsewhere(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=ARCHIVE)

    signed = ELSEWHERE + "?token=s1gned-l1nk-0123456789"
    router.add("GET", ARCHIVE_URL, lambda r: httpx.Response(302, headers={"location": signed}))
    router.add("GET", ELSEWHERE, elsewhere)
    c = over_http(librarian)
    got = await c.post("/v1/raw", json=archive())
    assert got.status_code == 200 and got.content == ARCHIVE
    assert seen[0].url.query == b"token=s1gned-l1nk-0123456789"
    assert got.headers["x-librarian-url"] == ELSEWHERE
    assert "s1gned" not in str(got.headers)
    assert "s1gned" not in "".join(event.model_dump_json() for event in audit.events)
    # The other host sends it on once more: that is where it ends.
    router.add("GET", ELSEWHERE, lambda r: httpx.Response(302, headers={"location": signed}))
    again = await c.post("/v1/raw", json=archive())
    assert again.status_code == 403
    assert "downloads.example.test sent this download on again" in again.json()["error"]
    assert "s1gned" not in again.text
    # What the other host refuses is its own answer, and nobody is asked for a key.
    router.add("GET", ELSEWHERE, lambda r: httpx.Response(401, text="link expired"))
    expired = await c.post("/v1/raw", json=archive())
    assert expired.status_code == 401 and expired.text == "link expired"
    assert expired.headers["x-librarian-url"] == ELSEWHERE
    assert librarian.broker.all() == []


async def test_a_key_the_api_refuses_is_asked_for_again(
    librarian: Librarian, forge: None, router: Router, notifier: RecordingNotifier
) -> None:
    """As for any read: HTTP 401 from the API means the key is gone or wrong, and the
    approvers are asked for a new one. The script is told to come back, not handed a 401
    it could take for librarian refusing its own key."""
    router.add(
        "GET", ARCHIVE_URL, lambda r: httpx.Response(401, json={"message": "Bad credentials"})
    )
    c = over_http(librarian)
    told = await c.post("/v1/raw", json=archive())
    assert told.status_code == 409 and told.json()["status"] == "credential_pending"
    assert "x-librarian-url" not in told.headers  # librarian's own answer, not the API's
    waiting = librarian.broker.pending_for("forge")
    assert waiting is not None and [kind for kind, _ in notifier.events] == ["opened"]


async def test_a_download_counts_as_the_operation_working(
    librarian: Librarian, forge: None, router: Router
) -> None:
    entry = librarian.registry.get("forge")
    assert entry is not None
    read = entry.operation("getArchive")
    assert read is not None and librarian.executor.observations.get(entry, read) is None
    router.add(
        "GET",
        ARCHIVE_URL,
        lambda r: httpx.Response(
            200, content=ARCHIVE, headers={"Sunset": "Sat, 01 Jan 2028 00:00:00 GMT"}
        ),
    )
    c = over_http(librarian)
    assert (await c.post("/v1/raw", json=archive())).status_code == 200
    seen = librarian.executor.observations.get(entry, read)
    assert seen is not None and seen.confirmed_at is not None
    assert seen.sunset == "Sat, 01 Jan 2028 00:00:00 GMT"  # what the API says of its future
    assert seen.shape is None  # bytes say nothing about the fields of an answer


async def test_what_only_makes_sense_for_an_answer_to_read_is_refused(
    librarian: Librarian, forge: None
) -> None:
    c = over_http(librarian)
    for more in ({"select": ["tree.sha"]}, {"max_pages": 3}):
        told = await c.post("/v1/raw", json={**archive(), **more})
        assert told.status_code == 400 and "do not apply here" in told.json()["error"], more
    large = await c.post("/v1/raw", content=b"{" + b" " * files.MAX_PLAN_BYTES + b"}")
    assert large.status_code == 413


async def test_only_so_many_downloads_are_held_at_a_time(
    librarian: Librarian, forge: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A download is held in memory while it is passed on. Two are held at a time; one
    more waits for its turn, and gives up after a while with a status that says so."""
    c = over_http(librarian)
    going: list[str] = []
    go = asyncio.Event()
    real = librarian.executor.download

    async def slow(request: CallRequest, caller: Caller, limit: int) -> Download:
        going.append(str(request.args["ref"]))
        await go.wait()
        return await real(request, caller, limit)

    monkeypatch.setattr(librarian.executor, "download", slow)
    held = [
        asyncio.create_task(c.post("/v1/raw", json=archive())) for _ in range(files.RAW_AT_ONCE)
    ]
    for _ in range(200):
        if len(going) == files.RAW_AT_ONCE:
            break
        await asyncio.sleep(0.01)
    assert len(going) == files.RAW_AT_ONCE
    monkeypatch.setattr(files, "RAW_WAIT_SECONDS", 0.1)
    # (with a time limit of the test's own: were a third let in, it would wait for ever)
    busy = await asyncio.wait_for(c.post("/v1/raw", json=archive()), 10)
    assert busy.status_code == 503 and busy.headers["retry-after"] == "10"
    assert len(going) == files.RAW_AT_ONCE  # it never reached the API
    monkeypatch.setattr(files, "RAW_WAIT_SECONDS", 30.0)
    waiting = asyncio.create_task(c.post("/v1/raw", json=archive()))
    await asyncio.sleep(0.1)
    assert not waiting.done() and len(going) == files.RAW_AT_ONCE
    go.set()
    for task in (*held, waiting):
        assert (await task).content == ARCHIVE
    # A place is given back by whatever ends a download: an answer, a refusal, no answer.
    monkeypatch.setattr(files, "RAW_WAIT_SECONDS", 0.1)
    for _ in range(files.RAW_AT_ONCE + 1):
        assert (await c.post("/v1/raw", json=archive(operation="nope"))).status_code == 403

    async def broken(request: CallRequest, caller: Caller, limit: int) -> Download:
        raise RuntimeError("something nobody expected")

    monkeypatch.setattr(librarian.executor, "download", broken)
    for _ in range(files.RAW_AT_ONCE + 1):
        with pytest.raises(RuntimeError):
            await c.post("/v1/raw", json=archive())
    monkeypatch.setattr(librarian.executor, "download", real)
    assert (await c.post("/v1/raw", json=archive())).status_code == 200


async def test_a_caller_that_stops_reading_gives_its_place_back() -> None:
    """The answer goes out a piece at a time. A caller that takes them all gets the whole
    answer; one that stops is given up on when its time is up, with the answer left
    unfinished (the server then closes the connection) and the place free again."""
    content = bytes(range(256)) * 1000  # four pieces
    given_back: list[bool] = []
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def take(message: Any) -> None:
        sent.append(message)

    answer = files._Handed(content, done=lambda: given_back.append(True), status_code=200)  # pyright: ignore[reportPrivateUsage]
    await answer({"type": "http"}, receive, take)
    start, *pieces = sent
    assert start["type"] == "http.response.start" and start["status"] == 200
    assert (b"content-length", str(len(content)).encode()) in start["headers"]
    assert b"".join(piece["body"] for piece in pieces) == content and len(pieces) == 4
    assert [piece["more_body"] for piece in pieces] == [True, True, True, False]
    assert given_back == [True]

    async def stall(message: Any) -> None:
        sent.append(message)
        if len(sent) == 3:
            await asyncio.sleep(3600)

    sent.clear()
    stalled = files._Handed(content, done=lambda: given_back.append(True), status_code=200)  # pyright: ignore[reportPrivateUsage]
    assert stalled.seconds > 60  # a minute, and time for its size
    stalled.seconds = 0.05
    await asyncio.wait_for(stalled({"type": "http"}, receive, stall), 5)
    assert given_back == [True, True]
    assert sent[-1]["more_body"] is True  # never finished: the caller can tell
    # An answer with nothing in it is still an answer.
    sent.clear()
    await files._Handed(b"", done=lambda: None, status_code=204)({"type": "http"}, receive, take)  # pyright: ignore[reportPrivateUsage]
    assert [m.get("more_body") for m in sent] == [None, False] and sent[1]["body"] == b""


async def test_a_caller_that_stops_reading_a_real_connection_holds_no_place(
    librarian: Librarian, forge: None, router: Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same, with the server and a socket: as many callers as there are places ask
    for a large download and never read it. When their time is up the places are free,
    and a caller that does read gets its download."""
    big = bytes(30_000_000)  # more than the buffers between a server and a socket take
    router.add("GET", ARCHIVE_URL, lambda r: httpx.Response(200, content=big))

    def soon(size: int) -> float:
        return 0.5

    monkeypatch.setattr(files, "_send_seconds", soon)
    monkeypatch.setattr(files, "RAW_WAIT_SECONDS", 20.0)
    ask = json.dumps(archive()).encode()
    head = (
        b"POST /v1/raw HTTP/1.1\r\nHost: librarian\r\nAuthorization: Bearer key-a\r\n"
        b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(ask)
    )
    async with served(librarian, ("forge",)) as base:
        port = int(base.rsplit(":", 1)[1])
        stalled: list[asyncio.StreamWriter] = []
        for _ in range(files.RAW_AT_ONCE):
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(head + ask)
            await writer.drain()
            stalled.append(writer)  # and nothing is ever read from it
        async with httpx.AsyncClient(
            base_url=base, headers={"Authorization": "Bearer key-a"}, timeout=60
        ) as reads:
            got = await reads.post("/v1/raw", json=archive())
        assert got.status_code == 200 and len(got.content) == len(big)
        for writer in stalled:
            writer.close()


async def test_the_other_host_has_to_be_a_public_address(
    librarian: Librarian, forge: None, router: Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside a laptop, where the other host really is has to be looked at: an entry
    that names a host does not vouch for the address the name resolves to."""
    await librarian.registry.save(forge_entry(redirect_hosts=["downloads.example.test"]))
    router.add("GET", ARCHIVE_URL, lambda r: httpx.Response(302, headers={"location": ELSEWHERE}))
    librarian.executor.net = librarian.executor.net.__class__(allow_private=False)
    sent: list[httpx.Request] = []

    def there(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=ARCHIVE)

    librarian.executor._pinned_client_factory = lambda: httpx.AsyncClient(  # pyright: ignore[reportPrivateUsage]
        transport=httpx.MockTransport(there)
    )

    async def private(url: str, net: Any) -> PinnedTarget:
        raise BlockedAddress("downloads.example.test resolves to 10.0.0.7, a private address")

    monkeypatch.setattr("librarian.executor.pin", private)
    c = over_http(librarian)
    refused = await c.post("/v1/raw", json=archive())
    assert refused.status_code == 403 and "an address that is refused" in refused.json()["error"]
    assert sent == []

    async def public(url: str, net: Any) -> PinnedTarget:
        return PinnedTarget(
            "https://203.0.113.7/acme/payments/main.tar.gz",
            "downloads.example.test",
            {"sni_hostname": "downloads.example.test"},
        )

    monkeypatch.setattr("librarian.executor.pin", public)
    got = await c.post("/v1/raw", json=archive())
    assert got.status_code == 200 and got.content == ARCHIVE
    [request] = sent
    assert request.url.host == "203.0.113.7" and request.headers["host"] == "downloads.example.test"
    assert "authorization" not in request.headers


async def test_a_person_names_where_a_download_may_come_from(
    librarian: Librarian, forge: None
) -> None:
    async def refused(op_id: str, hosts: list[str]) -> str:
        with pytest.raises(LibrarianError) as told:
            await librarian.set_redirect_hosts("forge", op_id, hosts, "sam@x.test")
        return str(told.value)

    assert "createBlob is not a read" in await refused("createBlob", ["downloads.example.test"])
    assert "has no operation 'nope'" in await refused("nope", ["downloads.example.test"])
    for wrong in ("https://downloads.example.test", "localhost", "a b", "downloads.example.test/x"):
        assert "is not a host name" in await refused("getArchive", [wrong]), wrong
    # On the console: found by searching for the operation, set, shown, and taken back.
    librarian.settings.approvers.console = "open"
    c = TestClient(Starlette(routes=console_routes(librarian)))
    token = librarian.approvals.page_token("console", "someone (console open)")
    found = c.get("/apis/forge?q=archive").text
    assert "href='/apis/forge/redirects/getArchive'>where a download may come from</a>" in found
    form = c.get("/apis/forge/redirects/getArchive")
    assert form.status_code == 200 and "codeload.github.com" in form.text
    assert c.get("/apis/forge/redirects/createBlob").status_code == 404
    bad = c.post("/apis/forge/redirects/getArchive", data={"t": token, "hosts": "not a host!"})
    assert bad.status_code == 400 and "is not a host name" in bad.text
    saved = c.post(
        "/apis/forge/redirects/getArchive", data={"t": token, "hosts": "downloads.example.test"}
    )
    assert saved.status_code == 200
    entry = librarian.registry.get("forge")
    assert entry is not None
    read = entry.operation("getArchive")
    assert read is not None and read.redirect_hosts == ["downloads.example.test"]
    assert (
        "a download may come from <code>downloads.example.test</code>" in c.get("/apis/forge").text
    )
    assert (
        c.post("/apis/forge/redirects/getArchive", data={"hosts": "x.example.test"}).status_code
        == 403
    )
    c.post("/apis/forge/redirects/getArchive", data={"t": token, "hosts": ""})
    entry = librarian.registry.get("forge")
    assert entry is not None
    read = entry.operation("getArchive")
    assert read is not None and read.redirect_hosts == []
    # What a person named stays when the entry is updated from the API's description.
    await librarian.set_redirect_hosts("forge", "getArchive", ["downloads.example.test"], "sam")
    current = librarian.registry.get("forge")
    assert current is not None
    described = current.model_dump(mode="json", by_alias=True)
    for operation in described["operations"]:
        operation.pop("redirect_hosts", None)  # a description knows nothing of it
        if operation["id"] == "getArchive":  # and says something new about the operation
            operation["parameters"].append({"name": "format", "in": "query"})
    fresh = ApiEntry.model_validate(described)
    updated = proposed_update(current, fresh, diff(current, fresh)).operation("getArchive")
    assert updated is not None and updated.redirect_hosts == ["downloads.example.test"]
    assert "format" in [parameter.name for parameter in updated.parameters]
    # An operation that names none is kept as before, for versions that do not know the field.
    plain = Operation.model_validate(op("getArchive", "GET", "/archive/{ref}", parameters=REF))
    assert "redirect_hosts" not in plain.model_dump(mode="json")
