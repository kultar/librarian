"""What is there now, beside what a write puts there.

An approval page shows a write as it will be sent. It cannot show what the write
replaces. An approved plan once replaced two files, of 2,000 and 45 lines, with one line
each: the page showed the new text word for word, and nothing said how much it took the
place of. Where the API's entry says how to read what is there (`compare` on the
operation), the page shows each thing's size now beside its size after.
"""

from __future__ import annotations

import asyncio
import base64
import re
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.testclient import TestClient

from librarian.audit import MemoryAuditSink
from librarian.calls import WriteRequest
from librarian.compare import MAX_ROWS, Compared, Row, read_args, rows
from librarian.console import console_routes
from librarian.drift import diff, proposed_update
from librarian.registry.models import ApiEntry, Comparison, Operation
from librarian.service import Librarian, LibrarianError
from librarian.web import approval_routes
from tests.conftest import Router
from tests.test_plans import (
    AGENT,
    FORGE,
    FORGE_URL,
    WHERE,
    WRITE_KEY,
    Forge,
    a_plan,
    op,
    waiting,
)

TREE: dict[str, Any] = {
    "read": "getTree",
    "args": {"owner": "{owner}", "repo": "{repo}", "sha": "{body.base}", "recursive": "1"},
    "items": "tree",
    "now": "tree",
    "key": "path",
    "size": "content",
    "size_now": "size",
}
COMPARE = Comparison.model_validate(TREE)
# What the plan that started this carried: a stand-in where a file's text should be.
FILES = [
    {"path": "src/billing.py", "content": "FILE:billing.py"},
    {"path": "docs/NEW.md", "content": "one\ntwo\n"},
    {"path": "kept.bin", "sha": {"$from": "blob.sha"}},
]
THERE = {
    "sha": "ba5e",
    "tree": [
        {"path": "src/billing.py", "type": "blob", "size": 61204},
        {"path": "kept.bin", "type": "blob", "size": 4096},
        {"path": "untouched.txt", "type": "blob", "size": 7},
    ],
}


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


# -- from a write and an answer to rows --------------------------------------------------------


def test_the_read_is_asked_with_what_the_write_says() -> None:
    body = {"base": "ba5e", "tree": FILES}
    assert read_args(COMPARE, {"owner": "acme", "repo": "payments"}, body) == {
        "owner": "acme",
        "repo": "payments",
        "sha": "ba5e",
        "recursive": "1",  # not in braces: the text itself
    }
    # What is not known yet cannot be asked for: a value an earlier step will supply, or
    # one the write does not give.
    for unknown in ({"base": {"$from": "commit.tree"}, "tree": []}, {"tree": []}, None):
        said = read_args(COMPARE, {"owner": "acme", "repo": "payments"}, unknown)
        assert (
            isinstance(said, str) and "`body.base`" in said and "not a value that is known" in said
        )
    assert "`owner`" in str(read_args(COMPARE, {"repo": "payments"}, body))


def test_each_thing_the_write_carries_gets_its_size_now_and_after() -> None:
    found = rows(COMPARE, {"base": "ba5e", "tree": FILES}, THERE)
    assert found == Compared(
        read="getTree",
        rows=[
            Row("src/billing.py", now=61204, after=15, lines=1),  # 2,000 lines become one
            Row("docs/NEW.md", now=None, after=8, lines=2),  # not there yet
            Row("kept.bin", now=4096, after=None),  # its text is not in this request
        ],
    )
    # A thing the write takes away is said to be that, where the entry says how to tell:
    # a file a tree no longer has is written with its id null.
    takes = Comparison.model_validate({**TREE, "gone": "sha"})
    files = [*FILES, {"path": "untouched.txt", "sha": None}, {"path": "docs/NEW.md", "mode": "x"}]
    found = rows(takes, {"base": "ba5e", "tree": files}, THERE)
    assert found.rows[2] == Row("kept.bin", now=4096, after=None)  # an id, not null: kept
    assert found.rows[3] == Row("untouched.txt", now=7, after=None, gone=True)
    assert found.rows[4] == Row("docs/NEW.md", now=None, after=None)  # no id at all: not said
    # Without the entry saying so nothing is taken for a removal.
    assert not any(row.gone for row in rows(COMPARE, {"tree": files}, THERE).rows)
    assert "gone" not in COMPARE.model_dump(mode="json") and takes.gone == "sha"
    # Many things: the first of them, and how many more there are.
    many = [{"path": f"f{n}", "content": "x"} for n in range(MAX_ROWS + 3)]
    cut = rows(COMPARE, {"tree": many}, THERE)
    assert len(cut.rows) == MAX_ROWS and cut.more == 3
    # A body or an answer in another form than the entry names: said, not guessed at.
    assert "body of this write" in rows(COMPARE, {"tree": "nope"}, THERE).note
    assert "read did not answer" in rows(COMPARE, {"tree": FILES}, ["a list"]).note
    assert rows(COMPARE, {"tree": []}, THERE).rows == []


def test_one_thing_against_one() -> None:
    """A write that replaces one thing: its body is the thing, the answer what is there."""
    one = Comparison(
        read="getFile", args={"path": "{path}"}, size="content", encoding="base64", size_now="size"
    )
    body = {"message": "update", "content": base64.b64encode(b"x" * 300).decode()}
    assert rows(one, body, {"size": 61204, "sha": "f00"}).rows == [Row("", now=61204, after=300)]
    # The size now may be a text to measure, where the API answers with the text itself.
    text = Comparison(read="getNote", size="text", size_now="text")
    assert rows(text, {"text": "short"}, {"text": "a\nlonger\ntext\n"}).rows == [
        Row("", now=14, after=5, lines=1)
    ]
    assert rows(one, {"content": "not base64 !!"}, {"size": 3}).rows[0].after is None


def test_what_a_comparison_may_say() -> None:
    for wrong in (
        {**TREE, "key": None},  # two lists and nothing that names a thing in both
        {**TREE, "items": None, "now": None},
        {**TREE, "size": "a b"},
        {**TREE, "nonsense": 1},
        {k: v for k, v in TREE.items() if k != "read"},
    ):
        with pytest.raises(ValidationError):
            Comparison.model_validate(wrong)
    # An operation that has none is kept as before: a replica of an older version, which
    # does not know the field, still reads the entry.
    plain = Operation.model_validate(op("createTree", "POST", "/trees"))
    assert "compare" not in plain.model_dump(mode="json")
    with_it = plain.model_copy(update={"compare": COMPARE})
    kept = with_it.model_dump(mode="json")
    assert kept["compare"]["read"] == "getTree" and "encoding" not in kept["compare"]
    assert Operation.model_validate(kept).compare == COMPARE


# -- on the approval page ----------------------------------------------------------------------


def with_compare(compare: dict[str, Any] | None = TREE) -> ApiEntry:
    operations = [
        {**o, "compare": compare} if o["id"] == "createTree" and compare else o
        for o in FORGE["operations"]
    ]
    read = op(
        "getTree",
        "GET",
        "/trees/{sha}",
        parameters=[{"name": "sha", "in": "path"}, {"name": "recursive", "in": "query"}],
    )
    return ApiEntry.model_validate({**FORGE, "operations": [*operations, read]})


class Trees:
    """The API's side of the read: what it was asked, and what it answers."""

    def __init__(self, router: Router) -> None:
        self.asked: list[httpx.Request] = []
        self.answer = httpx.Response(200, json=THERE)
        router.add("GET", f"{FORGE_URL}/repos/acme/payments/trees/ba5e", self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        return self.answer


@pytest.fixture
async def trees(librarian: Librarian, forge: Forge, router: Router) -> Trees:
    await librarian.registry.save(with_compare())
    return Trees(router)


def pages(librarian: Librarian) -> TestClient:
    return TestClient(
        Starlette(
            routes=approval_routes(
                librarian.approvals,
                librarian.settings.approvers,
                librarian.as_form,
                librarian.compared,
            )
        )
    )


def tree_plan(base: Any = "ba5e") -> Any:
    return a_plan(
        steps=[
            {"id": "blob", "operation": "createBlob", "args": WHERE, "body": {"content": "x"}},
            {
                "id": "tree",
                "operation": "createTree",
                "args": WHERE,
                "body": {"base": base, "tree": FILES},
            },
        ]
    )


async def page_of(librarian: Librarian, plan: Any) -> str:
    """Ask for a plan and open its approval page."""
    task = asyncio.create_task(librarian.plan(plan, AGENT))
    [approval] = await waiting(librarian)
    link = librarian.approvals.link(approval).removeprefix(librarian.settings.public_url)
    text = pages(librarian).get(link).text
    await librarian.approvals.deny(approval.id, "leads@x.test")
    with pytest.raises(LibrarianError):
        await asyncio.wait_for(task, 5)
    return " ".join(text.split())


async def test_the_approver_sees_what_a_step_replaces(
    librarian: Librarian, trees: Trees, audit: MemoryAuditSink
) -> None:
    task = asyncio.create_task(librarian.plan(tree_plan(), AGENT))
    [approval] = await waiting(librarian)
    link = librarian.approvals.link(approval).removeprefix(librarian.settings.public_url)
    c = pages(librarian)
    page = " ".join(c.get(link).text.split())
    assert "<h3>What is there now</h3>" in page and "Read with <code>getTree</code>" in page
    for row in (
        "<tr><td><code>src/billing.py</code></td><td>61,204 B</td><td>15 B, 1 line</td></tr>",
        "<tr><td><code>docs/NEW.md</code></td><td>not there</td><td>8 B, 2 lines</td></tr>",
        "<tr><td><code>kept.bin</code></td><td>4,096 B</td>"
        "<td>its content is not in this request</td></tr>",
    ):
        assert row in page
    assert page.count("What is there now") == 1  # under the step that has it, not the other
    # It was read as a read, with the key for reading, by librarian itself.
    [asked] = trees.asked
    assert asked.method == "GET" and asked.url.params["recursive"] == "1"
    assert asked.headers["authorization"] == "Bearer r3ad-key-0123456789"
    calls = [event for event in audit.events if event.event == "call"]
    assert [(event.caller, event.operation) for event in calls] == [("librarian", "getTree")]
    # Looking again within the minute does not read again.
    assert "61,204 B" in c.get(link).text and len(trees.asked) == 1
    # And the agent is told nothing of it: its plan is still only waiting.
    await librarian.approvals.deny(approval.id, "leads@x.test")
    with pytest.raises(LibrarianError):
        await asyncio.wait_for(task, 5)
    assert "61204" not in str(librarian.write_status(approval))


async def test_a_single_write_is_compared_too(librarian: Librarian, trees: Trees) -> None:
    write = WriteRequest(
        api="forge", operation="createTree", args=WHERE, body={"base": "ba5e", "tree": FILES}
    )
    task = asyncio.create_task(librarian.write(write, AGENT))
    [approval] = await waiting(librarian)
    link = librarian.approvals.link(approval).removeprefix(librarian.settings.public_url)
    page = " ".join(pages(librarian).get(link).text.split())
    assert "<td><code>src/billing.py</code></td><td>61,204 B</td><td>15 B, 1 line</td>" in page
    await librarian.approvals.deny(approval.id, "leads@x.test")
    with pytest.raises(LibrarianError):
        await asyncio.wait_for(task, 5)


async def test_the_page_is_shown_whatever_becomes_of_the_read(
    librarian: Librarian, trees: Trees
) -> None:
    # What the read needs is not known before the plan runs.
    page = await page_of(librarian, tree_plan(base={"$from": "blob.sha"}))
    assert "Nothing could be compared: `body.base` of this write is not a value" in page
    assert "Approve this plan" in page and trees.asked == []
    # The API refuses the read: its words, and the page all the same.
    trees.answer = httpx.Response(404, json={"message": "Not Found"})
    page = await page_of(librarian, tree_plan())
    assert "Nothing could be compared: it could not be read: HTTP 404. The API said: Not Found" in (
        page
    )
    assert "Approve this plan" in page
    # The answer is too large and was cut short. Half a list would say "not there" of
    # things that are there, so nothing is compared, and that is said.
    trees.answer = httpx.Response(200, json=THERE)
    librarian.executor.max_response_bytes = 60
    page = await page_of(librarian, tree_plan())
    assert "Nothing could be compared: the answer was too large to take in" in page
    assert "Approve this plan" in page and "61,204 B" not in page and "not there" not in page


async def test_a_read_that_hangs_or_a_comparison_that_fails_does_not_keep_the_page(
    librarian: Librarian, trees: Trees, router: Router, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slowly(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.5)
        return httpx.Response(200, json=THERE)

    router.add("GET", f"{FORGE_URL}/repos/acme/payments/trees/ba5e", slowly)  # type: ignore[arg-type]
    monkeypatch.setattr("librarian.service.COMPARE_SECONDS", 0.2)
    page = await page_of(librarian, tree_plan())
    assert "Nothing could be compared: Forge did not answer the read in time" in page
    assert "Approve this plan" in page

    # Whatever goes wrong in comparing, the approver gets the page.
    async def broken(approval: Any) -> dict[str, Compared]:
        raise RuntimeError("no")

    task = asyncio.create_task(librarian.plan(tree_plan(), AGENT))
    [approval] = await waiting(librarian)
    link = librarian.approvals.link(approval).removeprefix(librarian.settings.public_url)
    routes = approval_routes(
        librarian.approvals, librarian.settings.approvers, librarian.as_form, broken
    )
    shown = TestClient(Starlette(routes=routes)).get(link)
    assert shown.status_code == 200 and "Approve this plan" in shown.text
    assert "What is there now" not in shown.text
    await librarian.approvals.deny(approval.id, "leads@x.test")
    with pytest.raises(LibrarianError):
        await asyncio.wait_for(task, 5)


async def test_a_long_plan_is_compared_for_its_first_writes_only(
    librarian: Librarian, trees: Trees
) -> None:
    """Each comparison is a read when the page is opened: a plan cannot make it many."""
    many = a_plan(
        steps=[
            {
                "id": f"tree{n}",
                "operation": "createTree",
                "args": WHERE,
                "body": {"base": "ba5e", "tree": FILES[:2]},
            }
            for n in range(7)
        ]
    )
    page = await page_of(librarian, many)
    assert page.count("<h3>What is there now</h3>") == 5 and len(trees.asked) == 5


async def test_opening_a_page_only_ever_reads(
    librarian: Librarian,
    forge: Forge,
    router: Router,
) -> None:
    """An entry is a file someone wrote. If its `compare` names a write, nothing is sent."""
    await librarian.registry.save(with_compare({**TREE, "read": "createBlob", "args": {}}))
    page = await page_of(librarian, tree_plan())
    assert "Nothing could be compared: `createBlob` is not a read operation of Forge" in page
    assert forge.received == []  # nothing reached the API: not the plan, not a "read"


# -- a person says how to compare --------------------------------------------------------------


async def test_a_person_sets_how_a_write_is_compared(
    librarian: Librarian,
    forge: Forge,
    router: Router,
    audit: MemoryAuditSink,
) -> None:
    await librarian.registry.save(with_compare(None))  # the read exists; nothing is compared
    trees = Trees(router)
    assert "What is there now" not in await page_of(librarian, tree_plan())
    await librarian.set_compare("forge", "createTree", COMPARE, "sam@x.test")
    entry = librarian.registry.get("forge")
    assert entry is not None
    tree = entry.operation("createTree")
    assert tree is not None and tree.compare == COMPARE
    assert "sam@x.test set what approvers are shown for `createTree`" in entry.notes
    [event] = [e for e in audit.events if e.event == "compare_set"]
    assert (event.principal, event.operation, event.detail) == (
        "sam@x.test",
        "createTree",
        "getTree",
    )
    assert "61,204 B" in await page_of(librarian, tree_plan()) and len(trees.asked) == 1

    async def refused(op_id: str, compare: Comparison | None, api: str = "forge") -> str:
        with pytest.raises(LibrarianError) as told:
            await librarian.set_compare(api, op_id, compare, "sam@x.test")
        return str(told.value)

    assert "unknown API" in await refused("createTree", COMPARE, api="nope")
    assert "has no operation 'nope'" in await refused("nope", COMPARE)
    assert "getTree is not a write" in await refused("getTree", COMPARE)
    other = COMPARE.model_copy(update={"read": "nope"})
    assert "has no operation 'nope'" in await refused("createTree", other)
    # Only a read is ever made when a page is opened.
    writes = COMPARE.model_copy(update={"read": "createBlob", "args": {}})
    assert "createBlob is not a read operation" in await refused("createTree", writes)
    wrong = COMPARE.model_copy(update={"args": {"branch": "main"}})
    assert "getTree takes no argument 'branch'" in await refused("createTree", wrong)
    # Taken back: the page shows the request only.
    await librarian.set_compare("forge", "createTree", None, "sam@x.test")
    assert "What is there now" not in await page_of(librarian, tree_plan())


async def test_the_console_form_that_sets_it(
    librarian: Librarian,
    forge: Forge,
    router: Router,
) -> None:
    await librarian.registry.save(with_compare(None))
    librarian.settings.approvers.console = "open"
    c = TestClient(Starlette(routes=console_routes(librarian)))
    token = librarian.approvals.page_token("console", "someone (console open)")
    listed = c.get("/apis/forge").text
    assert "href='/apis/forge/compare/createTree'>what approvers see</a>" in listed
    assert "/apis/forge/compare/getTree" not in listed  # a read has no approval page
    form = c.get("/apis/forge/compare/createTree")
    assert form.status_code == 200 and "What approvers see for createTree" in form.text
    assert "read: git_get-tree" in form.text  # the example
    assert c.get("/apis/forge/compare/getTree").status_code == 404
    typed = (
        'read: getTree\nargs: {owner: "{owner}", repo: "{repo}", sha: "{body.base}", '
        'recursive: "1"}\nitems: tree\nnow: tree\nkey: path\nsize: content\nsize_now: size\n'
    )
    saved = c.post("/apis/forge/compare/createTree", data={"t": token, "compare": typed})
    assert saved.status_code == 200 and "read with <code>getTree</code>" in saved.text
    entry = librarian.registry.get("forge")
    assert entry is not None
    tree = entry.operation("createTree")
    assert tree is not None and tree.compare == COMPARE
    assert (
        "approvers also see what is there now (<code>getTree</code>)" in c.get("/apis/forge").text
    )
    again = c.get("/apis/forge/compare/createTree").text
    assert "read: getTree" in again and "Stop comparing" in again
    # What cannot be saved comes back with what was typed and what is wrong with it.
    for wrong, said in (
        ("read: [", "this is not YAML"),
        ("just words", "write the fields one to a line"),
        (typed + "nonsense: 1\n", "nonsense"),
        (typed.replace("getTree", "createBlob"), "createBlob is not a read operation"),
    ):
        back = c.post("/apis/forge/compare/createTree", data={"t": token, "compare": wrong})
        assert back.status_code == 400 and said in back.text, wrong
        assert re.sub(r"\s+", " ", wrong.strip())[:20] in re.sub(r"\s+", " ", back.text)
    assert c.post("/apis/forge/compare/createTree", data={"compare": typed}).status_code == 403
    removed = c.post("/apis/forge/compare/createTree", data={"t": token, "action": "remove"})
    assert removed.status_code == 200 and "show the request only" in removed.text
    entry = librarian.registry.get("forge")
    assert entry is not None
    tree = entry.operation("createTree")
    assert tree is not None and tree.compare is None


def test_the_comparison_in_the_format_reference_is_one_librarian_reads() -> None:
    """A person copies it from docs/registry.md into an entry, or into the console's form."""
    from pathlib import Path

    import yaml

    reference = (Path(__file__).parent.parent / "docs" / "registry.md").read_text("utf-8")
    blocks = re.findall(r"```yaml\n(.*?)```", reference, flags=re.S)
    [described] = [
        operation
        for block in blocks
        if "compare:" in block
        for operation in (yaml.safe_load(block) or {}).get("operations", [])
        if "compare" in operation
    ]
    tree = Operation.model_validate(described)
    assert tree.id == "git_create-tree" and tree.compare is not None
    assert tree.compare.read == "git_get-tree" and tree.compare.key == "path"
    assert tree.compare.args == {
        "owner": "{owner}",
        "repo": "{repo}",
        "tree_sha": "{body.base_tree}",
        "recursive": "1",
    }


def test_an_update_of_the_entry_keeps_what_a_person_set() -> None:
    current = with_compare()
    data = current.model_dump(mode="json", by_alias=True)
    for operation in data["operations"]:
        operation.pop("compare", None)
        if operation["id"] == "createTree":  # the API's description of it changed
            operation["parameters"].append({"name": "dry_run", "in": "query"})
    fresh = ApiEntry.model_validate(data)
    updated = proposed_update(current, fresh, diff(current, fresh))
    tree = updated.operation("createTree")
    assert tree is not None and tree.compare == COMPARE
    assert "dry_run" in [parameter.name for parameter in tree.parameters]
