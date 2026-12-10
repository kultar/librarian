"""The operator console on the pages listener: what librarian knows, and the levers."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from librarian.audit import MemoryAuditSink
from librarian.calls import Caller
from librarian.console import console_routes
from librarian.registry.models import EntryStatus
from librarian.secrets import FileSecretStore
from librarian.service import Librarian
from tests.conftest import BASE, RecordPublisher, Router
from tests.test_web import themed
from tests.test_writes import KIM, comment

SIGNED_IN = {"X-Auth-Request-Email": "sam@x.test", "X-Auth-Request-Groups": "staff,api-approvers"}


def console(librarian: Librarian) -> TestClient:
    return TestClient(Starlette(routes=console_routes(librarian)))


async def test_console_needs_a_signed_in_person_unless_opened(librarian: Librarian) -> None:
    approvers = librarian.settings.approvers
    c = console(librarian)
    assert approvers.console == "signed_in" and approvers.mode == "token"
    denied = c.get("/")
    assert denied.status_code == 403 and "needs a signed-in person" in denied.text
    themed(denied)
    approvers.console = "open"
    assert c.get("/").status_code == 200  # a laptop
    approvers.console = "signed_in"
    approvers.mode = "trusted_header"
    approvers.group = "api-approvers"
    assert c.get("/").status_code == 403  # no identity header from the proxy
    assert c.get("/", headers={"X-Auth-Request-Email": "eve@x.test"}).status_code == 403
    assert c.get("/", headers=SIGNED_IN).status_code == 200
    assert c.get("/apis/tracker").status_code == 403  # every console page is guarded
    approvers.console = "off"
    assert c.get("/", headers=SIGNED_IN).status_code == 404


async def test_overview_shows_apis_and_what_waits_on_people(librarian: Librarian) -> None:
    librarian.settings.approvers.console = "open"
    entry = librarian.registry.get("tracker")
    assert entry is not None
    request = await librarian.broker.open(entry, Caller(agent="agent-a"), "missing")
    task = asyncio.create_task(librarian.write(comment(text="hi"), KIM))
    while not librarian.approvals.pending():
        await asyncio.sleep(0.01)
    page = console(librarian).get("/")
    themed(page)
    text = page.text
    assert "Issue Tracker" in text and "/apis/tracker" in text
    assert "weather" in text and "status" in text
    assert f"/credentials/{request.id}?t=" in text  # the one-time link approvers get
    assert "addComment" in text and "notes-bot" in text and "kim@x.test" in text
    assert "/approvals/" in text and "method post" in text
    assert "verified" in text and "provisional" in text
    task.cancel()


async def test_api_page_lists_operations_and_escapes(librarian: Librarian) -> None:
    librarian.settings.approvers.console = "open"
    entry = librarian.registry.get("tracker")
    assert entry is not None
    await librarian.registry.save(entry.model_copy(update={"notes": "<script>alert(1)</script>"}))
    c = console(librarian)
    page = c.get("/apis/tracker")
    themed(page)
    text = page.text
    assert "&lt;script&gt;" in text and "<script>" not in text
    assert "deleteIssue" in text and "method delete" in text and "method get" in text
    assert "tracker/readonly" in text and "tracker/write" in text  # references only
    assert "read (method)" in text or "read (reviewed)" in text
    assert "write" in text
    # What agents are told a body holds is there for the people who review the API.
    assert "Body: body, visibility?, mentions?" in text
    assert c.get("/apis/nope").status_code == 404


# -- actions -------------------------------------------------------------------------------


def token(librarian: Librarian, identity: str = "someone (console open)") -> str:
    return librarian.approvals.page_token("console", identity)


async def test_actions_need_the_persons_own_form_token(librarian: Librarian) -> None:
    librarian.settings.approvers.console = "open"
    c = console(librarian)
    forged = c.post("/apis/status/block")  # no token: another site's form
    assert forged.status_code == 403 and "not issued to you" in forged.text
    wrong = c.post("/apis/status/block", data={"t": token(librarian, "eve@x.test")})
    assert wrong.status_code == 403
    entry = librarian.registry.get("status")
    assert entry is not None and entry.status is not EntryStatus.BLOCKED  # nothing happened
    # signed-in mode binds the token to the identity the proxy asserts
    approvers = librarian.settings.approvers
    approvers.console, approvers.mode, approvers.group = "signed_in", "trusted_header", None
    sam = {"X-Auth-Request-Email": "sam@x.test"}
    page = c.get("/apis/status", headers=sam)
    assert token(librarian, "sam@x.test") in page.text
    assert token(librarian, "eve@x.test") not in page.text


async def test_block_unblock_and_forget(
    librarian: Librarian, audit: MemoryAuditSink, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    librarian.settings.approvers.console = "open"
    c = console(librarian)
    t = token(librarian)
    assert c.post("/apis/tracker/block", data={"t": t}).status_code == 200
    tracker = librarian.registry.get("tracker")
    assert tracker is not None and tracker.status is EntryStatus.BLOCKED
    assert audit.events[-1].event == "api_blocked" and audit.events[-1].principal
    assert "Unblock" in c.get("/apis/tracker").text
    assert c.post("/apis/tracker/unblock", data={"t": t}).status_code == 200
    tracker = librarian.registry.get("tracker")
    assert tracker is not None and tracker.status is EntryStatus.VERIFIED  # as it was
    # without a database the files are the registry: a file there is removed by hand
    refused = c.post("/apis/tracker/forget", data={"t": t})
    assert refused.status_code == 400 and "delete the file" in refused.text
    assert "Forget this API" not in c.get("/apis/tracker").text
    assert librarian.registry.get("tracker") is not None
    # a learned entry (overlay file) can
    from librarian import service as service_module
    from tests.test_openapi import SPEC

    async def fake_fetch(url: str, client: Any, *, net: Any) -> Any:
        return SPEC

    monkeypatch.setattr(service_module, "fetch_spec", fake_fetch)
    librarian.registry.overlay = tmp_path / "overlay"
    await librarian.onboard("learned", spec_url="https://x.example/spec.json")
    assert "Forget this API" in c.get("/apis/learned").text
    # forgetting also drops what was observed, denies what waited (its review too) and
    # takes an approved API's file out of the record
    record = RecordPublisher()
    librarian.publisher = record
    assert librarian.reviews.pending_for("learned") is not None
    assert c.post("/apis/learned/approve", data={"t": t}).status_code == 200
    assert "learned" in record.files
    learned = librarian.registry.get("learned")
    assert learned is not None
    await librarian.observations.suspend(learned, learned.operations[0], "gone")
    await librarian.broker.open(learned, Caller(agent="agent-a"), "missing")
    done = c.post("/apis/learned/forget", data={"t": t})
    assert done.status_code == 200 and "1 waiting" in done.text
    assert "removed from the record" in done.text
    assert librarian.registry.get("learned") is None
    assert not (tmp_path / "overlay" / "learned.yaml").exists()
    assert ("learned", learned.operations[0].id) not in librarian.observations._items  # pyright: ignore[reportPrivateUsage]
    assert librarian.broker.pending_for("learned") is None
    assert "learned" not in record.files and record.commits[-1][1].startswith("learned: forgot")
    event = next(ev for ev in reversed(audit.events) if ev.event == "api_forgotten")
    assert event.extra["recorded"] is True
    assert event.extra["cancelled"] == 1 and event.extra["observations"] == 1


async def test_invalidate_credential_overwrites_the_secret(
    librarian: Librarian, secrets_store: FileSecretStore, audit: MemoryAuditSink
) -> None:
    librarian.settings.approvers.console = "open"
    await secrets_store.put("tracker/readonly", "real-key")
    await secrets_store.put("tracker/write", "real-write-key")
    done = console(librarian).post("/apis/tracker/invalidate", data={"t": token(librarian)})
    assert done.status_code == 200 and "fresh key" in done.text
    assert await secrets_store.get("tracker/readonly") not in (None, "real-key")
    assert await secrets_store.get("tracker/write") not in (None, "real-write-key")
    assert "real-key" not in done.text
    assert audit.events[-1].event == "credential_invalidated"
    assert audit.events[-1].extra["refs"] == ["tracker/readonly", "tracker/write"]
    none = console(librarian).post("/apis/status/invalidate", data={"t": token(librarian)})
    assert none.status_code == 400 and "no credential" in none.text


async def test_relearn_from_a_given_source_and_recheck(
    librarian: Librarian, monkeypatch: pytest.MonkeyPatch
) -> None:
    from librarian import service as service_module
    from tests.test_openapi import SPEC

    async def fake_fetch(url: str, client: Any, *, net: Any) -> Any:
        assert url == "https://status.example.test/openapi.json"
        return SPEC

    monkeypatch.setattr(service_module, "fetch_spec", fake_fetch)
    librarian.settings.approvers.console = "open"
    c = console(librarian)
    t = token(librarian)
    assert "Re-learn from documentation" in c.get("/apis/status").text
    empty = c.post("/apis/status/relearn", data={"t": t, "base_url": "https://x"})
    assert empty.status_code == 400
    done = c.post(
        "/apis/status/relearn",
        data={
            "t": t,
            "spec_url": "https://status.example.test/openapi.json",
            "base_url": "https://status.example.test",
        },
    )
    assert done.status_code == 200 and "Re-learned" in done.text, done.text
    entry = librarian.registry.get("status")
    assert entry is not None and entry.source.kind == "openapi"
    assert len(entry.operations) == len(SPEC["paths"]) or entry.operations
    assert "Re-check now" in c.get("/apis/status").text
    report = c.post("/apis/status/recheck", data={"t": t})
    assert report.status_code == 200 and "Re-check:" in report.text
    # verified entries are not re-learned from the console
    assert "An approved API follows its source" in c.get("/apis/tracker").text
    refused = c.post("/apis/tracker/relearn", data={"t": t, "spec_url": "https://x/spec.json"})
    assert refused.status_code == 400


async def test_revoke_grant_and_clear_suspension(
    librarian: Librarian, audit: MemoryAuditSink
) -> None:
    from librarian.approvals import Grant

    librarian.settings.approvers.console = "open"
    librarian.approvals._grants["g1"] = Grant(  # pyright: ignore[reportPrivateUsage]
        id="g1",
        agent="triage-bot",
        api="tracker",
        operation="addComment",
        pinned_args={},
        created_by="kim@x.test",
        source="approval",
    )
    c = console(librarian)
    t = token(librarian)
    assert "/grants/g1/revoke" in c.get("/grants").text
    assert "1" in c.get("/").text and "standing grants" in c.get("/").text  # the tile
    assert c.post("/grants/g1/revoke", data={"t": t}).status_code == 200
    assert librarian.approvals._grants["g1"].revoked  # pyright: ignore[reportPrivateUsage]
    assert "/grants/g1/revoke" not in c.get("/grants").text
    assert "revoked" in c.get("/grants?all=1").text
    assert c.post("/grants/nope/revoke", data={"t": t}).status_code == 400
    tracker = librarian.registry.get("tracker")
    assert tracker is not None
    op = tracker.operation("listIssues")
    assert op is not None
    await librarian.observations.suspend(tracker, op, "kept answering 404")
    page = c.get("/apis/tracker").text
    assert "suspended: kept answering 404" in page and "/ops/listIssues/clear" in page
    assert c.post("/apis/tracker/ops/listIssues/clear", data={"t": t}).status_code == 200
    assert librarian.observations.suspended(tracker, op) is None
    assert audit.events[-1].event == "suspension_cleared"
    assert c.post("/apis/tracker/ops/nope/clear", data={"t": t}).status_code == 404


async def test_large_apis_are_grouped_searchable_and_flag_attention(librarian: Librarian) -> None:
    from librarian.registry.models import ApiEntry

    tags = ["repos", "issues", "pulls"]
    ops = [
        {
            "id": f"op{i}",
            "method": "POST" if i == 5 else "GET",
            "path": f"/{tags[i % 3]}/{i}",
            "access": "unknown" if i == 5 else "read",
            "tags": [tags[i % 3]],
            "summary": f"Operation number {i}",
        }
        for i in range(60)
    ]
    big = ApiEntry.model_validate(
        {"id": "big", "name": "Big API", "base_url": "https://big.example.test", "operations": ops}
    )
    await librarian.registry.save(big)
    librarian.settings.approvers.console = "open"
    c = console(librarian)
    page = c.get("/apis/big").text
    assert "<b>60 operations</b>" in page and "1 need review" in page
    # Groups of operations are plain <details>; the one under Authentication has a class.
    assert page.count("<details>") + page.count("<details open>") == 3
    assert "issues <span class=muted>(20)</span>" in page
    assert page.count("<details open") == 1  # only the group with the unknown operation
    assert "Needs attention" in page and page.index("op5") < page.index("<details")
    assert "name=q" in page
    found = c.get("/apis/big?q=issues").text
    assert "<details>" not in found and "<details open>" not in found
    assert "match" in found and "op1" in found and "op0" not in found
    none = c.get("/apis/big?q=zzzz").text
    assert "0 matches" in none
    small = c.get("/apis/tracker").text
    assert "<details>" not in small and "name=q" not in small  # few operations: one table
    listing = c.get("/apis?q=big").text
    assert "Big API" in listing and "Issue Tracker" not in listing
    assert "No API matches" in c.get("/apis?q=zzz").text


async def test_needs_review_operations_are_decided_in_the_console(
    librarian: Librarian, audit: MemoryAuditSink
) -> None:
    from librarian.registry.models import Access, ApiEntry, ReadBasis

    librarian.settings.approvers.console = "open"
    record = RecordPublisher()
    librarian.publisher = record
    ops = [
        {"id": "search", "method": "POST", "path": "/search", "access": "unknown"},
        {"id": "bulk", "method": "POST", "path": "/bulk", "access": "unknown"},
        {"id": "purge", "method": "POST", "path": "/purge", "access": "unknown"},
    ]
    learned = ApiEntry.model_validate(
        {
            "id": "learned",
            "name": "Learned",
            "base_url": "https://l.example.test",
            "operations": ops,
        }
    )
    await librarian.registry.save(learned)
    c = console(librarian)
    t = token(librarian)
    page = c.get("/apis/learned").text
    assert page.count("Decide</button>") == 3 and "exclude: agents may not call it" in page
    done = c.post("/apis/learned/ops/search/access", data={"t": t, "choice": "read"})
    assert done.status_code == 200 and "In effect now." in done.text
    assert (
        c.post("/apis/learned/ops/bulk/access", data={"t": t, "choice": "write"}).status_code == 200
    )
    assert (
        c.post("/apis/learned/ops/purge/access", data={"t": t, "choice": "exclude"}).status_code
        == 200
    )
    entry = librarian.registry.get("learned")
    assert entry is not None
    search, bulk, purge = (entry.operation(i) for i in ("search", "bulk", "purge"))
    assert search and search.access is Access.READ and search.read_basis is ReadBasis.REVIEWED
    assert bulk and bulk.access is Access.WRITE and bulk.writable
    assert purge and purge.access is Access.WRITE and not purge.writable
    assert "marked `search` as read" in entry.notes
    assert record.commits == []  # nobody approved the API yet: nothing to write down
    assert audit.events[-1].event == "operation_access_set" and audit.events[-1].detail == "exclude"
    assert "Decide</button>" not in c.get("/apis/learned").text  # nothing left to decide
    assert (
        c.post("/apis/learned/ops/search/access", data={"t": t, "choice": "maybe"}).status_code
        == 400
    )
    assert (
        c.post("/apis/learned/ops/nope/access", data={"t": t, "choice": "read"}).status_code == 400
    )
    # a decision on an approved entry is in effect at once too, and is written down
    tracker = librarian.registry.get("tracker")
    assert tracker is not None
    unknown = tracker.operations[0].model_copy(
        update={"id": "mystery", "access": Access.UNKNOWN, "method": "POST"}
    )
    await librarian.registry.save(
        tracker.model_copy(update={"operations": [*tracker.operations, unknown]})
    )
    done = c.post("/apis/tracker/ops/mystery/access", data={"t": t, "choice": "read"})
    assert done.status_code == 200
    assert "In effect now; being written to the record." in done.text
    tracker = librarian.registry.get("tracker")
    assert tracker is not None
    mystery = tracker.operation("mystery")
    assert mystery is not None and mystery.access is Access.READ
    api, message = record.commits[-1]
    assert api == "tracker" and message.startswith("tracker: mystery is read\n")
    assert "Decided by someone (console open) in librarian." in message
    assert record.files["tracker"].operation("mystery").access is Access.READ  # type: ignore[union-attr]


async def test_console_pages_have_navigation_and_scoping(librarian: Librarian) -> None:
    librarian.settings.approvers.console = "open"
    c = console(librarian)
    home = c.get("/").text
    for href, label in (
        ("/apis", "APIs"),
        ("/waiting", "Waiting"),
        ("/grants", "Grants"),
        ("/people", "People"),
    ):
        assert f"href='{href}'" in home and f">{label}</a>" in home
    assert "class=active>Overview" in home and "<a class=tile href='/apis'>" in home
    assert "Recently changed APIs" in home and "Your sign-ins" in home
    apis = c.get("/apis").text
    assert "class=active>APIs" in apis and "3 entries" in apis and "Issue Tracker" in apis
    waiting = c.get("/waiting").text
    assert "class=active>Waiting" in waiting and "Nothing is waiting on a person" in waiting
    people = c.get("/people").text
    assert "class=active>People" in people and "needs a database" in people
    me = c.get("/me").text
    assert "Your sign-ins" in me and "sign-in proxy" in me  # open console: nobody is identified
    detail = c.get("/apis/tracker").text
    assert (
        "class=crumbs" in detail and "href='#operations'" in detail and "href='#actions'" in detail
    )
    assert "class=grid2" in detail and "Danger" in detail
    for path in ("/apis", "/waiting", "/grants", "/people", "/me"):
        themed(c.get(path))


async def test_activity_pages_show_what_agents_did(tmp_path: Path, router: Router) -> None:
    from librarian.calls import CallRequest
    from librarian.config import Settings
    from tests.conftest import TRACKER, RecordingNotifier, write_entries

    write_entries(tmp_path / "registry", TRACKER)
    settings = Settings(
        registry_dir=tmp_path / "registry",
        secrets_dir=tmp_path / "secrets",
        database_url=f"sqlite+aiosqlite:///{tmp_path}/state.db",
        public_url="https://librarian.example.test",
        allow_private_networks=True,
        audit_file=tmp_path / "audit.jsonl",
    )
    librarian = Librarian(  # no audit sink given: JSONL plus the database copy
        settings,
        secrets_store=FileSecretStore(tmp_path / "secrets"),
        notifier=RecordingNotifier(),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(router)),
    )
    await librarian.start()
    librarian.settings.approvers.console = "open"
    await librarian.secrets.put("tracker/readonly", "k")
    router.add("GET", f"{BASE}/v1/me", lambda r: httpx.Response(200, json={}))
    caller = Caller(agent="agent-a", principal="kim@x.test")
    assert (
        await librarian.executor.execute(CallRequest(api="tracker", operation="whoami"), caller)
    ).ok
    with pytest.raises(Exception, match="unknown operation"):
        await librarian.executor.execute(CallRequest(api="tracker", operation="nope"), caller)
    router.add(
        "GET",
        f"{BASE}/v1/me",
        lambda r: httpx.Response(422, json={"message": "No <b>such</b> user"}),
    )
    refused = await librarian.executor.execute(
        CallRequest(api="tracker", operation="whoami"), caller
    )
    assert refused.status_code == 422
    c = console(librarian)
    overview = c.get("/")
    themed(overview)
    assert "Last 7 days" in overview.text and "Recent activity" in overview.text
    assert ">2</b><em>reads</em>" in overview.text and ">1</b><em>denied</em>" in overview.text
    page = c.get("/activity")
    themed(page)
    assert page.status_code == 200 and "Busiest APIs" in page.text
    assert "Read</td><td>agent-a <span class=muted>for kim@x.test</span>" in page.text
    assert "class=bad>Denied</td>" in page.text and "HTTP 200" in page.text
    # A call the API refused says why, in the API's words (as text: nothing in it is markup).
    assert "HTTP 422" in page.text
    assert "the API said: No &lt;b&gt;such&lt;/b&gt; user" in page.text
    assert "href='/activity'" in page.text  # the nav
    scoped = c.get("/activity?api=weather")
    assert "Nothing yet" in scoped.text and "Show all" in scoped.text
    api_page = c.get("/apis/tracker")
    assert "id=activity" in api_page.text and "whoami" in api_page.text
    assert "All activity for this API" in api_page.text
    await librarian.aclose()


async def test_activity_without_a_database_says_so(librarian: Librarian) -> None:
    librarian.settings.approvers.console = "open"
    c = console(librarian)
    assert "needs a database" in c.get("/activity").text
    assert "needs a database" in c.get("/").text
    assert "needs a database" in c.get("/apis/tracker").text
