"""The scripts that come with the skill, run as a sandbox runs them.

An agent's sandbox has a shell, tar and wget, and no way to call a tool. The scripts get a
repository's files through librarian, and send back what changed: the files as uploads,
then the plan that names them. Here they run against a librarian on a real port, in front
of a stand-in for GitHub's API.

They run on this machine, with its `sh` and its `wget`. With LIBRARIAN_TEST_SANDBOX_IMAGE
set to an image (`alpine:3.22`), they run in a container of it instead, which is what a
sandbox is: busybox for everything, and nothing of ours installed.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from librarian.approvals import ApprovalState
from librarian.registry.models import ApiEntry
from librarian.service import Librarian
from tests.conftest import Router
from tests.surfaces import KEYS, served

# Beside SKILL.md, not in a folder of their own: a platform that mounts a skill checks
# every entry of it, and takes files only (tests/test_listing.py).
SCRIPTS = Path(__file__).parent.parent / "skills" / "librarian"
API = "https://api.github.example.test"
REPO = f"{API}/repos/acme/payments"
COMMIT, TREE = "c0" * 20, "7e" * 20
LOGO = bytes([0x89, 0x50, 0x4E, 0x47, 0x00, 0x01, 0x02, 0xFF])
NEW_LOGO = LOGO + b"\x00more"
FILES = {
    "README.md": b"# payments\n",
    "src/billing.py": b"def bill(order):\n    return order.total\n",
    "docs/old.md": b"old\n",
    "logo.png": LOGO,
    "bin/run.sh": b"#!/bin/sh\necho run\n",
}
WHERE = [{"name": "owner", "in": "path"}, {"name": "repo", "in": "path"}]
ARGS = {"owner": "acme", "repo": "payments"}

IMAGE = os.environ.get("LIBRARIAN_TEST_SANDBOX_IMAGE", "")
DOCKER = shutil.which("docker") or "docker"

pytestmark = pytest.mark.skipif(
    not IMAGE and shutil.which("wget") is None, reason="the scripts need wget"
)


def operation(
    op_id: str, method: str, path: str, *more: dict[str, Any], **extra: Any
) -> dict[str, Any]:
    write = method != "GET"
    return {
        "id": op_id,
        "method": method,
        "path": f"/repos/{{owner}}/{{repo}}{path}",
        "access": "write" if write else "read",
        "writable": write,
        "accepts_body": write,
        "parameters": [*WHERE, *more],
        **extra,
    }


GITHUB: dict[str, Any] = {
    "id": "github",
    "name": "GitHub",
    "base_url": API,
    "status": "verified",
    "auth": {"type": "bearer", "secret_ref": "github/read"},
    "write_auth": {"type": "bearer", "secret_ref": "github/write"},
    "operations": [
        operation("repos_get-commit", "GET", "/commits/{ref}", {"name": "ref", "in": "path"}),
        operation(
            "repos_download-tarball-archive",
            "GET",
            "/tarball/{ref}",
            {"name": "ref", "in": "path"},
            redirect_hosts=["codeload.example.test"],
        ),
        operation("git_create-blob", "POST", "/git/blobs"),
        operation("git_create-tree", "POST", "/git/trees"),
        operation("git_create-commit", "POST", "/git/commits"),
        operation("git_create-ref", "POST", "/git/refs"),
        operation(
            "git_update-ref",
            "PATCH",
            "/git/refs/{ref}",
            {"name": "ref", "in": "path", "allow_slash": True},
        ),
        operation("pulls_create", "POST", "/pulls"),
        operation(
            "pulls_update", "PATCH", "/pulls/{pull_number}", {"name": "pull_number", "in": "path"}
        ),
        operation(
            "pulls_create-reply-for-review-comment",
            "POST",
            "/pulls/{pull_number}/comments/{comment_id}/replies",
            {"name": "pull_number", "in": "path"},
            {"name": "comment_id", "in": "path"},
        ),
        operation(
            "issues_create-comment",
            "POST",
            "/issues/{issue_number}/comments",
            {"name": "issue_number", "in": "path"},
        ),
    ],
}


def archive() -> bytes:
    """A repository's archive as GitHub makes it: everything under one folder."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, data in FILES.items():
            info = tarfile.TarInfo(f"acme-payments-c0c0c0c/{name}")
            info.size = len(data)
            info.mode = 0o755 if name == "bin/run.sh" else 0o644
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


class GitHub:
    """What the scripts need of GitHub, and what it was sent."""

    def __init__(self, router: Router) -> None:
        self.sent: list[tuple[str, str, Any]] = []
        commit = {"sha": COMMIT, "node_id": "x", "commit": {"message": "m", "tree": {"sha": TREE}}}
        router.add(
            "GET",
            f"{REPO}/commits/main",
            # as GitHub answers: indented, a key to a line
            lambda r: httpx.Response(200, text=json.dumps(commit, indent=2)),
        )
        there = "https://codeload.example.test/acme/payments/legacy.tar.gz/" + COMMIT
        router.add(
            "GET",
            f"{REPO}/tarball/{COMMIT}",
            lambda r: httpx.Response(302, headers={"location": there}),
        )
        router.add("GET", there, lambda r: httpx.Response(200, content=archive()))
        for method, path, sha in (
            ("POST", "/git/blobs", "b1" * 20),
            ("POST", "/git/trees", "7f" * 20),
            ("POST", "/git/commits", "c1" * 20),
            ("POST", "/git/refs", ""),
            ("PATCH", "/git/refs/heads/agent/billing", ""),
            ("POST", "/pulls", ""),
            ("PATCH", "/pulls/7", ""),
            ("POST", "/pulls/7/comments/55/replies", ""),
            ("POST", "/issues/7/comments", ""),
        ):
            router.add(method, REPO + path, lambda r, sha=sha: self.take(r, sha))

    def take(self, request: httpx.Request, sha: str) -> httpx.Response:
        path = request.url.path.removeprefix("/repos/acme/payments")
        self.sent.append((request.method, path, json.loads(request.content)))
        return httpx.Response(201 if request.method == "POST" else 200, json={"sha": sha})


async def _run(
    *argv: str, stdin: bytes | None = None, env: dict[str, str] | None = None
) -> tuple[int, bytes]:
    process = await asyncio.create_subprocess_exec(
        *argv,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await asyncio.wait_for(process.communicate(stdin), 120)
    return process.returncode or 0, out


class Sandbox:
    """Where the scripts run, and the files they work on: a folder here, or a container."""

    def __init__(self, folder: Path, base: str) -> None:
        self.folder = folder
        self.base = base
        self.container = ""
        self.key = KEYS["agent-a"]

    @property
    def work(self) -> str:
        return "/work" if self.container else str(self.folder)

    @property
    def scripts(self) -> str:
        return "/skills/librarian" if self.container else str(SCRIPTS)

    async def start(self) -> None:
        if not IMAGE:
            return
        code, out = await _run(
            DOCKER, "run", "-d", "--rm", "--add-host", "host.docker.internal:host-gateway",
            "--entrypoint", "sleep", IMAGE, "900",
        )  # fmt: skip
        assert code == 0, out.decode()
        self.container = out.decode().split()[-1]
        self.base = self.base.replace("127.0.0.1", "host.docker.internal")
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w") as tar:
            tar.add(SCRIPTS, arcname="librarian")
        code, out = await self.sh(
            "mkdir -p /skills /work && tar -xf - -C /skills", packed.getvalue()
        )
        assert code == 0, out.decode()
        # A port opened a moment ago is not always reachable from a container at once
        # (Docker Desktop passes it on through the host): wait until it is.
        reach = (
            'for n in $(seq 1 40); do wget -q -T 2 -O /dev/null "$1/healthz" && exit 0; '
            "sleep 0.5; done; exit 1"
        )
        code, out = await self.sh(reach, None, self.base)
        assert code == 0, f"the container cannot reach {self.base}: {out.decode()}"

    async def stop(self) -> None:
        if self.container:
            await _run(DOCKER, "rm", "-f", self.container)

    async def sh(self, command: str, stdin: bytes | None = None, *args: str) -> tuple[int, bytes]:
        """Run a line of shell where the files are."""
        if self.container:
            return await _run(
                DOCKER, "exec", "-i", self.container, "sh", "-c", command, "sh", *args, stdin=stdin
            )
        return await _run("sh", "-c", command, "sh", *args, stdin=stdin)

    async def script(self, name: str, *args: str, key: str | None = None) -> tuple[int, str]:
        """Run one of the skill's scripts as an agent would."""
        env = {"LIBRARIAN_URL": self.base, "LIBRARIAN_KEY": self.key if key is None else key}
        if self.container:
            given = [word for name_, value in env.items() for word in ("-e", f"{name_}={value}")]
            argv = [DOCKER, "exec", *given, self.container, "sh", f"{self.scripts}/{name}", *args]
            code, out = await _run(*argv)
        else:
            code, out = await _run("sh", f"{self.scripts}/{name}", *args, env={**os.environ, **env})
        return code, out.decode()

    async def write(self, path: str, data: bytes) -> None:
        code, out = await self.sh(
            'mkdir -p "$(dirname "$1")" && cat > "$1"', data, f"{self.work}/{path}"
        )
        assert code == 0, out.decode()

    async def read(self, path: str) -> bytes:
        code, out = await self.sh('cat "$1"', None, f"{self.work}/{path}")
        assert code == 0, out.decode()
        return out

    async def does(self, test: str, path: str) -> bool:
        code, _ = await self.sh(f'test {test} "$1"', None, f"{self.work}/{path}")
        return code == 0

    async def remove(self, path: str) -> None:
        code, out = await self.sh('rm "$1"', None, f"{self.work}/{path}")
        assert code == 0, out.decode()


@pytest.fixture
async def github(librarian: Librarian, router: Router) -> GitHub:
    await librarian.registry.save(ApiEntry.model_validate(GITHUB))
    await librarian.secrets.put("github/read", "r3ad-key-0123456789")
    await librarian.secrets.put("github/write", "wr1te-key-9876543210")
    return GitHub(router)


@pytest.fixture
async def box(librarian: Librarian, github: GitHub, tmp_path: Path) -> AsyncIterator[Sandbox]:
    """A sandbox in front of a served librarian whose one agent may write to GitHub."""
    async with served(librarian, ("github",), host="0.0.0.0" if IMAGE else "127.0.0.1") as base:  # noqa: S104
        sandbox = Sandbox(tmp_path, base)
        await sandbox.start()
        try:
            yield sandbox
        finally:
            await sandbox.stop()


async def done(approval: Any) -> None:
    for _ in range(400):
        if approval.state in (ApprovalState.EXECUTED, ApprovalState.FAILED):
            break
        await asyncio.sleep(0.02)


async def test_a_sandbox_gets_a_repository_and_sends_back_what_changed(
    librarian: Librarian, github: GitHub, box: Sandbox
) -> None:
    code, said = await box.script(
        "github-snapshot.sh", "acme", "payments", "main", f"{box.work}/payments"
    )
    assert code == 0, said
    assert f"acme/payments at main (commit {COMMIT}) is in" in said and "5 files" in said
    for name, data in FILES.items():
        assert await box.read(f"payments/{name}") == data, name
    assert await box.does("-x", "payments/bin/run.sh")
    assert f"tree={TREE}" in (await box.read("payments/.librarian/base")).decode()

    # Nothing changed yet: there is nothing to send, and the script says so.
    code, said = await box.script(
        "github-push.sh", f"{box.work}/payments", "agent/billing", "Nothing"
    )
    assert code != 0 and "nothing changed" in said

    # The agent edits files in place: one changed, one replaced by other bytes (with a
    # zero byte among them), one deleted, one new (with a space and a quote in its name).
    billing = b"def bill(order):\n    return order.total + order.tax\n"
    await box.write("payments/src/billing.py", billing)
    await box.write("payments/logo.png", NEW_LOGO)
    await box.remove("payments/docs/old.md")
    await box.write('payments/notes/a "new" file.md', b"# New\n")
    message = 'Billing: add "tax"\n\nThe total did not include it.'
    code, said = await box.script(
        "github-push.sh", f"{box.work}/payments", "agent/billing", message
    )
    assert code == 0, said
    assert "4 files sent as one plan for acme/payments, branch agent/billing: pending_approval" in (
        said
    )
    [approval] = librarian.approvals.pending()
    assert f"approval {approval.id}" in said and approval.agent == "agent-a"
    assert [step.operation for step in approval.steps] == [
        "git_create-blob",
        "git_create-tree",
        "git_create-commit",
        "git_update-ref",
    ]
    assert approval.request.reason == message
    # What the approver is shown names files, not their text.
    assert "order.tax" not in approval.model_dump_json()
    await librarian.approvals.approve(approval.id, "leads@x.test")
    await done(approval)
    assert approval.state is ApprovalState.EXECUTED, approval.note
    blob, tree, commit, ref = github.sent
    # The file with a zero byte in it arrived whole, whatever sent it.
    assert blob == (
        "POST",
        "/git/blobs",
        {"content": base64.b64encode(NEW_LOGO).decode(), "encoding": "base64"},
    )
    assert tree[1] == "/git/trees" and tree[2]["base_tree"] == TREE
    entries = {entry["path"]: entry for entry in tree[2]["tree"]}
    assert set(entries) == {"src/billing.py", "logo.png", "docs/old.md", 'notes/a "new" file.md'}
    assert entries["src/billing.py"] == {
        "path": "src/billing.py",
        "mode": "100644",
        "type": "blob",
        "content": billing.decode(),
    }
    assert entries["logo.png"]["sha"] == "b1" * 20 and "content" not in entries["logo.png"]
    assert entries["docs/old.md"]["sha"] is None  # how a tree says a file is gone
    assert entries['notes/a "new" file.md']["content"] == "# New\n"
    assert commit[2] == {"message": message, "tree": "7f" * 20, "parents": [COMMIT]}
    assert ref == ("PATCH", "/git/refs/heads/agent/billing", {"sha": "c1" * 20, "force": False})


async def test_a_new_branch_an_executable_and_what_is_not_sent(
    librarian: Librarian, github: GitHub, box: Sandbox
) -> None:
    work = f"{box.work}/payments"
    code, said = await box.script("github-snapshot.sh", "acme", "payments", "main", work)
    assert code == 0, said
    await box.write("payments/bin/run.sh", b"#!/bin/sh\necho ran\n")
    code, said = await box.script("github-push.sh", work, "agent/run", "Run says ran", "new")
    assert code == 0, said
    [approval] = librarian.approvals.pending()
    last = approval.steps[-1]
    assert last.operation == "git_create-ref"
    assert last.shown()["body"] == {"ref": "refs/heads/agent/run", "sha": {"$from": "commit.sha"}}
    [entry] = approval.steps[0].shown()["body"]["tree"]
    assert (entry["path"], entry["mode"]) == ("bin/run.sh", "100755")  # still executable
    # The reference says which file it means: the hash the script took of it here.
    assert entry["content"]["sha256"] == hashlib.sha256(b"#!/bin/sh\necho ran\n").hexdigest()
    await librarian.approvals.deny(approval.id, "leads@x.test")
    # A folder that the snapshot script did not make is not something to push from.
    code, said = await box.script("github-push.sh", box.work, "x", "y")
    assert code != 0 and "was not made by github-snapshot.sh" in said
    # A build's output in the folder is taken for the mistake it is.
    code, _ = await box.sh('for n in 1 2 3 4 5 6; do echo "$n" > "$1/out$n.o"; done', None, work)
    assert code == 0
    code, said = await box.script("github-push.sh", work, "agent/run", "Oops")
    assert code == 0 and "7 files sent" in said  # six and the edit: under the limit
    await librarian.approvals.deny(librarian.approvals.pending()[0].id, "leads@x.test")
    code, _ = await box.sh('for n in $(seq 1 120); do echo "$n" > "$1/more$n.o"; done', None, work)
    assert code == 0
    code, said = await box.script("github-push.sh", work, "agent/run", "Oops")
    assert code != 0 and "127 files changed, more than 100" in said
    assert librarian.approvals.pending() == []


PULL_TEXT = (
    '## What changed\n\nThe total now includes "tax" (see `order.tax`).\n\n'
    "- a path: C:\\temp\\x\n- a tab:\there\n- \u00e9t\u00e9, 100% done\n"
)


async def test_a_push_opens_its_pull_request_in_the_same_plan(
    librarian: Librarian, github: GitHub, box: Sandbox
) -> None:
    work = f"{box.work}/payments"
    code, said = await box.script("github-snapshot.sh", "acme", "payments", "main", work)
    assert code == 0, said
    await box.write("payments/src/billing.py", b"def bill(order):\n    return order.total * 2\n")
    # What the pull request says is a file beside the repository, not in it.
    await box.write("pull.md", PULL_TEXT.encode())
    title = 'Billing: "double" it'
    code, said = await box.script(
        "github-push.sh", work, "agent/double", "Double it", "new",
        "--open-pull-request", title, "--body", f"{box.work}/pull.md",
    )  # fmt: skip
    assert code == 0, said
    assert (
        "1 files sent as one plan for acme/payments, branch agent/double, "
        "with a pull request for main: pending_approval"
    ) in said
    # One approval for the push and its pull request: nobody is asked twice.
    [approval] = librarian.approvals.pending()
    assert [step.operation for step in approval.steps] == [
        "git_create-tree",
        "git_create-commit",
        "git_create-ref",
        "pulls_create",
    ]
    await librarian.approvals.approve(approval.id, "leads@x.test")
    await done(approval)
    assert approval.state is ApprovalState.EXECUTED, approval.note
    assert github.sent[-2][:2] == ("POST", "/git/refs")
    # The branch it is for is the one the snapshot was taken at; the text arrived as it
    # was written, quotes, backslashes and all (but for the file's last line break).
    assert github.sent[-1] == (
        "POST",
        "/pulls",
        {
            "title": title,
            "head": "agent/double",
            "base": "main",
            "body": PULL_TEXT.rstrip("\n"),
            "draft": False,
        },
    )

    # As a draft, for another branch, and with no text at all.
    code, said = await box.script(
        "github-push.sh", work, "agent/draft", "Double it", "new",
        "--draft", "--open-pull-request", "Draft", "--base", "release/1.x",
    )  # fmt: skip
    assert code == 0 and "with a pull request for release/1.x" in said, said
    [approval] = librarian.approvals.pending()
    assert approval.steps[-1].shown()["body"] == {
        "title": "Draft",
        "head": "agent/draft",
        "base": "release/1.x",
        "draft": True,
    }
    await librarian.approvals.deny(approval.id, "leads@x.test")


async def test_a_push_brings_its_pull_request_up_to_date_and_answers_the_review(
    librarian: Librarian, github: GitHub, box: Sandbox
) -> None:
    work = f"{box.work}/payments"
    code, said = await box.script("github-snapshot.sh", "acme", "payments", "main", work)
    assert code == 0, said
    await box.write("payments/src/billing.py", b"def bill(order):\n    return order.total + 1\n")
    await box.write("pull.md", b"Now with the fix.\n")
    # More steps of the same plan, written as `write_plan` takes them, one to a line or not.
    replies = [
        {
            "id": "reply",
            "operation": "pulls_create-reply-for-review-comment",
            "args": {**ARGS, "pull_number": 7, "comment_id": 55},
            "body": {"body": 'Fixed: it said "total]" before.'},
        },
        {
            "id": "note",
            "operation": "issues_create-comment",
            "args": {**ARGS, "issue_number": 7},
            "body": {"body": "One push, [1] of 1."},
        },
    ]
    await box.write("replies.json", ("\n \n" + json.dumps(replies, indent=2) + "\n\n").encode())
    # The files are named from where the script is called, as a person would name them.
    code, out = await box.sh(
        'cd "$1" && LIBRARIAN_URL="$2" LIBRARIAN_KEY="$3" sh "$4/github-push.sh" payments '
        "agent/billing Fix --update-pull-request 7 --body pull.md --then ./replies.json",
        None, box.work, box.base, box.key, box.scripts,
    )  # fmt: skip
    said = out.decode()
    assert code == 0, said
    assert (
        "1 files sent as one plan for acme/payments, branch agent/billing, "
        "with the text of pull request 7, and more steps: pending_approval"
    ) in said
    [approval] = librarian.approvals.pending()
    assert [step.operation for step in approval.steps] == [
        "git_create-tree",
        "git_create-commit",
        "git_update-ref",
        "pulls_update",
        "pulls_create-reply-for-review-comment",
        "issues_create-comment",
    ]
    await librarian.approvals.approve(approval.id, "leads@x.test")
    await done(approval)
    assert approval.state is ApprovalState.EXECUTED, approval.note
    assert github.sent[-4][:2] == ("PATCH", "/git/refs/heads/agent/billing")
    assert github.sent[-3:] == [
        ("PATCH", "/pulls/7", {"body": "Now with the fix."}),
        ("POST", "/pulls/7/comments/55/replies", {"body": 'Fixed: it said "total]" before.'}),
        ("POST", "/issues/7/comments", {"body": "One push, [1] of 1."}),
    ]

    # A list with nothing in it adds nothing.
    await box.write("none.json", b" [ ]\n")
    code, said = await box.script(
        "github-push.sh", work, "agent/billing", "Fix", "--then", f"{box.work}/none.json"
    )
    assert code == 0 and "branch agent/billing: pending_approval" in said, said
    [approval] = librarian.approvals.pending()
    assert approval.steps[-1].operation == "git_update-ref"
    await librarian.approvals.deny(approval.id, "leads@x.test")


async def test_a_pull_request_that_cannot_be_is_said_before_anything_is_sent(
    librarian: Librarian, github: GitHub, box: Sandbox
) -> None:
    work = f"{box.work}/payments"
    code, said = await box.script("github-snapshot.sh", "acme", "payments", "main", work)
    assert code == 0, said
    await box.write("payments/src/billing.py", b"def bill(order):\n    return 0\n")
    await box.write("pull.md", b"Text.\n")
    await box.write("payments/notes/pull.md", b"Text, in the wrong place.\n")
    await box.write("steps.json", b'{"id": "one", "operation": "issues_create-comment"}\n')
    text, steps = f"{box.work}/pull.md", f"{box.work}/steps.json"
    refused = [
        (["--open-pull-request", "T", "--update-pull-request", "7", "--body", text], "not both"),
        (["--update-pull-request", "7"], "give it with --body FILE"),
        (["--update-pull-request", "seven", "--body", text], "the pull request's number"),
        (["--update-pull-request", "7", "--body", text, "--draft"], "that is opened"),
        (["--update-pull-request", "7", "--body", text, "--base", "main"], "that is opened"),
        (["--body", text], "go with --open-pull-request or --update-pull-request"),
        (["--draft"], "go with --open-pull-request or --update-pull-request"),
        (["--open-pull-request"], "--open-pull-request needs a value"),
        (["--open-pull-request", ""], "--open-pull-request needs a value"),
        (["--open-pull-request", "T", "--body"], "--body needs a value"),
        (["--pull-request", "T"], "is not something this takes"),
        # `new` goes fourth, before the rest.
        (["--open-pull-request", "T", "new"], "is not something this takes"),
        (["--open-pull-request", "T", "--body", f"{box.work}/nowhere.md"], "is not a file"),
        (["--then", f"{box.work}/nowhere.json"], "is not a file"),
        (["--open-pull-request", "T", "--body", f"{work}/notes/pull.md"], "keep it elsewhere"),
        (["--then", steps], "does not hold a JSON list of steps"),
        (["--open-pull-request", "T", "--base", ""], "--base needs a value"),
    ]

    async def push(*words: str) -> tuple[int, str]:
        return await box.script("github-push.sh", work, "agent/x", "Edit", *words)

    for words, why in refused:
        code, said = await push(*words)
        assert code != 0 and why in said, (words, said)
    # The branch that is pushed cannot be the one its pull request is for.
    code, said = await box.script(
        "github-push.sh", work, "main", "Edit", "--open-pull-request", "T"
    )
    assert code != 0 and "say which branch the pull request is for" in said, said
    # A snapshot taken at a commit names no branch: the pull request's has to be said.
    code, _ = await box.sh('sed -i "s/^ref=.*/ref=$2/" "$1/.librarian/base"', None, work, COMMIT)
    assert code == 0
    code, said = await push("--open-pull-request", "T")
    assert code != 0 and "say which branch the pull request is for: --base BRANCH" in said, said
    code, _ = await box.sh(
        'sed -i "s/^ref=.*/ref=$2/" "$1/.librarian/base"', None, work, COMMIT[:7]
    )
    assert code == 0
    code, said = await push("--open-pull-request", "T")
    assert code != 0 and "say which branch the pull request is for: --base BRANCH" in said, said
    # Nothing was uploaded for any of these, and nobody was asked anything.
    assert librarian.approvals.pending() == [] and github.sent == []
    # A branch by its full name is that branch.
    code, _ = await box.sh(
        'sed -i "s|^ref=.*|ref=refs/heads/main|" "$1/.librarian/base"', None, work
    )
    assert code == 0
    code, said = await push("new", "--open-pull-request", "T")
    assert code == 0 and "with a pull request for main" in said, said
    [approval] = librarian.approvals.pending()
    assert approval.steps[-1].shown()["body"]["base"] == "main"
    await librarian.approvals.deny(approval.id, "leads@x.test")


async def test_a_script_is_told_why(librarian: Librarian, github: GitHub, box: Sandbox) -> None:
    """What librarian or the API refuses reaches the script in words, also with a wget
    that reads nothing of an answer that is not a success."""
    work = f"{box.work}/payments"
    # A branch that is not there: GitHub's own answer, and its status.
    code, said = await box.script("github-snapshot.sh", "acme", "payments", "nope", f"{box.work}/x")
    assert code != 0 and "the commit of nope could not be read (HTTP 404)" in said
    assert "no route" in said  # what the API said
    # A key librarian does not know.
    code, said = await box.script(
        "github-snapshot.sh", "acme", "payments", "main", f"{box.work}/y", key="wrong"
    )
    assert code != 0 and "(HTTP 401): librarian does not know who is asking" in said
    # A download the API sends on to a host nobody named for it.
    await librarian.set_redirect_hosts("github", "repos_download-tarball-archive", [], "sam@x.test")
    code, said = await box.script("github-snapshot.sh", "acme", "payments", "main", f"{box.work}/z")
    assert code != 0 and "the archive could not be downloaded (HTTP 403)" in said
    assert "codeload.example.test, which the operation does not name" in said
    await librarian.set_redirect_hosts(
        "github", "repos_download-tarball-archive", ["codeload.example.test"], "sam@x.test"
    )
    code, said = await box.script("github-snapshot.sh", "acme", "payments", "main", work)
    assert code == 0, said
    # More writes than the agent may make in a minute: refused, in librarian's words.
    await box.write("payments/README.md", b"# payments, edited\n")
    limit = librarian.policy.write_rate_limiter.per_minute
    librarian.policy.write_rate_limiter.per_minute = 2
    code, said = await box.script("github-push.sh", work, "agent/x", "Edit")
    assert code != 0 and "the plan was not taken (HTTP 403)" in said
    assert "a plan of 3 writes is more than" in said
    librarian.policy.write_rate_limiter.per_minute = limit
    # A file larger than an upload may be.
    librarian.uploads.max_bytes = librarian.settings.files.upload_max_bytes = 2000
    await box.write("payments/big.bin", bytes(range(256)) * 10)
    code, said = await box.script("github-push.sh", work, "agent/x", "Edit")
    assert code != 0 and "big.bin could not be uploaded (HTTP 413)" in said
    assert "2,000 bytes at most" in said
    assert librarian.approvals.pending() == [] and github.sent == []


async def test_any_file_goes_up_and_any_answer_comes_down(
    librarian: Librarian,
    github: GitHub,
    router: Router,
    box: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two scripts that are not about a repository: a file for any write to name,
    and any read's answer into a file."""
    await box.write("notes.md", b"# Notes\nwith two lines\n")
    code, said = await box.script("upload.sh", f"{box.work}/notes.md")
    assert code == 0, said
    named = json.loads(said)
    assert set(named) == {"$upload"}
    kept = await librarian.uploads.known(named["$upload"])
    assert kept is not None and (kept.agent, kept.text, kept.lines) == ("agent-a", True, 2)
    assert await librarian.uploads.content(named["$upload"]) == b"# Notes\nwith two lines\n"
    # A file that is not text is named the way it has to go in.
    picture = bytes(range(256)) * 40  # every byte there is, zero among them
    await box.write("logo.png", picture)
    code, said = await box.script("upload.sh", f"{box.work}/logo.png")
    assert code == 0, said
    named = json.loads(said)
    assert named["as"] == "base64"
    assert await librarian.uploads.content(named["$upload"]) == picture
    code, said = await box.script("upload.sh", f"{box.work}/not-there")
    assert code != 0 and "usage: upload.sh FILE" in said

    # What arrived is checked against the file: if librarian says it got something
    # else (a client or a proxy on the way that changed it), the upload is not used.
    real = librarian.uploads.put

    async def another_file(caller: Any, data: bytes) -> Any:
        return await real(caller, data[:-1])

    monkeypatch.setattr(librarian.uploads, "put", another_file)
    code, said = await box.script("upload.sh", f"{box.work}/logo.png")
    assert code != 0 and "what librarian received is not the file that was sent" in said
    monkeypatch.setattr(librarian.uploads, "put", real)

    # Down: the API's bytes as they came, into a file.
    router.add("GET", f"{REPO}/commits/logo", lambda r: httpx.Response(200, content=picture))
    ask = json.dumps(
        {"api": "github", "operation": "repos_get-commit", "args": {**ARGS, "ref": "logo"}}
    )
    code, said = await box.script("download.sh", ask, f"{box.work}/got.png")
    assert code == 0, said
    assert f"{len(picture)} bytes in {box.work}/got.png, from {REPO}/commits/logo" in said
    assert await box.read("got.png") == picture
    # What is refused is said, and no file is left behind that looks like a download.
    ask = json.dumps({"api": "github", "operation": "git_create-blob", "args": ARGS})
    code, said = await box.script("download.sh", ask, f"{box.work}/no.bin")
    assert code != 0 and "nothing was downloaded (HTTP 403)" in said and "is not a read" in said
    assert not await box.does("-e", "no.bin")


async def test_a_link_is_asked_for_with_the_key_and_collected_without_one(
    librarian: Librarian, github: GitHub, router: Router, box: Sandbox
) -> None:
    """The agent's side asks for a link with the skill's script. The other side has no
    key and none of the skill: one `wget` with the link, once."""
    librarian.settings.files.link_minutes = 5
    picture = bytes(range(256)) * 40  # every byte there is, zero among them
    router.add("GET", f"{REPO}/commits/logo", lambda r: httpx.Response(200, content=picture))
    ask = json.dumps(
        {"api": "github", "operation": "repos_get-commit", "args": {**ARGS, "ref": "logo"}}
    )
    code, said = await box.script("link.sh", ask)
    assert code == 0, said
    link, good = said.splitlines()
    assert link.startswith(f"{box.base}/v1/links/")
    assert re.fullmatch(r"good for one collection until 20\d\d-\d\d-\d\dT[0-9:+]+", good), good
    collect = 'wget -q -O "$2" "$1"'  # as the command librarian gives, and nothing else
    code, out = await box.sh(collect, None, link, f"{box.work}/got.png")
    assert code == 0, out.decode()
    assert await box.read("got.png") == picture
    # Once: the same command again gets nothing, and asked why, it is told.
    code, _ = await box.sh(collect, None, link, f"{box.work}/again.png")
    assert code != 0 and not await box.does("-s", "again.png")
    code, out = await box.sh('wget -q -O - "$1?status=200"', None, link)
    assert code == 0 and "this link was used already" in out.decode()
    # What librarian refuses to make a link for is said in its words.
    code, said = await box.script(
        "link.sh", json.dumps({"api": "github", "operation": "git_create-blob", "args": ARGS})
    )
    assert code != 0 and "no link was made (HTTP 403)" in said and "is not a read" in said
    code, said = await box.script("link.sh", ask, key="wrong")
    assert code != 0 and "(HTTP 401): librarian does not know who is asking" in said
    librarian.settings.files.link_minutes = 0
    code, said = await box.script("link.sh", ask)
    assert code != 0 and "no link was made (HTTP 404)" in said
    assert "links are switched off here" in said
    code, said = await box.script("link.sh")
    assert code != 0 and "usage: link.sh REQUEST" in said


async def test_a_feed_is_asked_for_with_the_key_and_read_through_without_one(
    librarian: Librarian, github: GitHub, router: Router, box: Sandbox
) -> None:
    """The agent's side asks for a feed of one API with the skill's script. The other
    side has no key and none of the skill: it reads that API at the feed's address."""
    librarian.settings.files.feed_minutes = 20
    librarian.settings.files.feed_apis = ["github"]
    picture = bytes(range(256)) * 40  # every byte there is, zero among them
    router.add("GET", f"{REPO}/commits/logo", lambda r: httpx.Response(200, content=picture))
    code, said = await box.script("feed.sh", "github")
    assert code == 0, said
    feed, stands, good = said.splitlines()
    assert feed.startswith(f"{box.base}/v1/feeds/")
    assert stands == f"in place of {API}"
    assert re.fullmatch(r"good until 20\d\d-\d\d-\d\dT[0-9:+]+", good), good
    read = 'wget -q -O "$2" "$1"'  # a path of the API, at the feed's address
    where = f"{feed}/repos/{ARGS['owner']}/{ARGS['repo']}/commits/logo"
    for name in ("got.png", "again.png"):  # as often as it is asked, while its time lasts
        code, out = await box.sh(read, None, where, f"{box.work}/{name}")
        assert code == 0, out.decode()
        assert await box.read(name) == picture
    # What librarian refuses to open a feed of is said in its words.
    code, said = await box.script("feed.sh", "tracker")
    assert code != 0 and "no feed was opened (HTTP 403)" in said and "files.feed_apis" in said
    code, said = await box.script("feed.sh", "github", key="wrong")
    assert code != 0 and "(HTTP 401): librarian does not know who is asking" in said
    librarian.settings.files.feed_minutes = 0
    code, said = await box.script("feed.sh", "github")
    assert code != 0 and "no feed was opened (HTTP 404)" in said
    assert "feeds are switched off here" in said
    for wrong in ([], ['{"api":"github"}'], ["git hub"]):
        code, said = await box.script("feed.sh", *wrong)
        assert code != 0 and ("usage: feed.sh API" in said or "API is the API's id" in said)


@pytest.mark.skipif(bool(IMAGE), reason="looks at what a script sends, on this machine")
async def test_without_a_key_the_header_is_there_for_the_platform_to_replace(
    tmp_path: Path,
) -> None:
    """On Agent Substrate an agent has no key: the platform's gateway puts the agent's
    token in place of the `Authorization` header a request carries, and leaves a request
    without one as it is. So the scripts send the header either way."""
    seen: list[bytes] = []

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        seen.append(head)
        length = re.search(rb"(?i)content-length: (\d+)", head)
        size = int(length.group(1)) if length is not None else 0
        await reader.readexactly(size)
        body = b'{"upload": "' + b"a" * 32 + b'"}'
        said = (
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
            f"Content-Length: {len(body)}\r\nX-Librarian-Http-Status: 201\r\n"
            f"X-Librarian-Upload: {'a' * 32}\r\nX-Librarian-Text: true\r\n"
            f"X-Librarian-Sha256: {hashlib.sha256(b'a note').hexdigest()}\r\n\r\n"
        )
        writer.write(said.encode() + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    (tmp_path / "note.md").write_bytes(b"a note")
    async with server:
        for key, sent in (("", b"Bearer set-by-the-platform"), ("the-key", b"Bearer the-key")):
            env = {**os.environ, "LIBRARIAN_URL": f"http://127.0.0.1:{port}", "LIBRARIAN_KEY": key}
            code, out = await _run(
                "sh", str(SCRIPTS / "upload.sh"), str(tmp_path / "note.md"), env=env
            )
            assert code == 0, out.decode()
            assert json.loads(out) == {"$upload": "a" * 32}
            head = seen.pop()
            assert head.startswith(b"POST /v1/uploads?encoding=base64&status=200 HTTP/1.1")
            assert re.search(rb"(?i)\r\nauthorization: " + re.escape(sent) + rb"\r\n", head), head


def busybox_sends_files() -> bool | None:
    """Whether this machine's busybox has a wget that can send a file (None: no busybox)."""
    busybox = shutil.which("busybox")
    if busybox is None:
        return None
    import subprocess

    # busybox as found on the PATH, asked for its own help: nothing here comes from outside
    said = subprocess.run([busybox, "wget", "--help"], capture_output=True, text=True)  # noqa: S603
    return "--post-file" in said.stdout + said.stderr


@pytest.mark.skipif(
    bool(IMAGE) or busybox_sends_files() is not False, reason="needs a busybox with an old wget"
)
async def test_a_wget_that_cannot_send_a_file_is_said_at_once(tmp_path: Path) -> None:
    """busybox before 1.31 has no --post-file. The scripts say so before doing anything."""
    code, out = await _run(
        "busybox", "sh", str(SCRIPTS / "github-snapshot.sh"), "a", "b", "main", str(tmp_path / "x"),
        env={**os.environ, "LIBRARIAN_URL": "http://127.0.0.1:9"},
    )  # fmt: skip
    assert code != 0 and "this wget cannot send a file (--post-file)" in out.decode()
    assert not (tmp_path / "x").exists()
