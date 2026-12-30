"""MCP endpoint: librarian's skills as MCP tools, for MCP clients and gateways.

Served over Streamable HTTP at `/mcp` on the A2A listener, stateless with JSON
responses (no session affinity, so it works behind gateways such as LiteLLM and
across replicas). Callers authenticate exactly like A2A callers (per-agent bearer
keys, optional X-Principal-Token), and the same policy engine decides every call.

MCP tool calls should return promptly, so nothing here waits on a human unless the
agent asks for it:
- a missing credential returns `credential_pending` (approvers are notified);
- a write that needs approval returns `pending_approval`; the librarian runs it
  once approved, and `write_status` reports the outcome (and waits for it, a bounded
  time, when asked to with `wait_seconds`);
- a write on an operation nobody has enabled yet returns `write_not_enabled`
  (approvers are asked to enable it; `enable_status` says where it stands);
- `fetch` stops at its time budget and marks the answer `partial`, with the
  results it had.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any
from urllib.parse import urlsplit

import pydantic_core
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from librarian import __version__, plans
from librarian.approvals import WriteApproval
from librarian.audit import AuditEvent
from librarian.calls import ArgValue, Caller, CallRequest, CallResult, WriteRequest
from librarian.executor import PolicyDenied, via
from librarian.server_state import CALLER_STATE_KEY
from librarian.service import (
    ConsentPending,
    CredentialPending,
    Librarian,
    LibrarianError,
    WriteNotEnabled,
    WriteOutcome,
)
from librarian.shaping import LINE_CHARS, PART_BYTES, describe_text, largest_text, outline


def sent_bytes(answer: dict[str, Any]) -> int:
    """How large a tool result is on its way to the agent. An MCP server sends a
    structured answer twice: as structured content, and (for clients that only read
    text) as the same JSON, indented, in a text block."""
    text = pydantic_core.to_json(answer, fallback=str, indent=2).decode()
    return len(pydantic_core.to_json(answer, fallback=str)) + len(pydantic_core.to_json(text))


# How much larger a text can get on that way, at the worst: it is sent twice, and written
# as JSON once in the structured answer and twice in the text one. A control character is
# 6 bytes in the first and 7 in the second.
_WORST = 13
# What the rest of an answer takes, both times: where it came from, the part, warnings.
_ROOM = 6_000


def part_bytes(limit: int) -> int:
    """How much text one part of a text answer may hold, so that the tool result it
    comes in stays under `limit` bytes as sent, whatever the text is made of."""
    if not limit:
        return PART_BYTES
    return max(1, min(PART_BYTES, (limit - _ROOM) // _WORST))


# How much of a text an API refused a call with is handed over when the whole is too large.
BEGINS_CHARS = 2_000

# A host as it may be repeated to an agent: a name or an address, and a port.
_HOST = re.compile(r"(?:[A-Za-z0-9.-]{1,253}|\[[0-9A-Fa-f:.]{2,45}\])(?::[0-9]{1,5})?")
_PORT = re.compile(r":[0-9]{1,5}$")


def _first(value: str | None) -> str:
    """The first of the values a header holds (each proxy on the way adds its own)."""
    return (value or "").split(",")[0].strip()


def _same_service(name: str, known: str) -> bool:
    """Whether two host names are one Service: the same name, or the short name of it
    (`librarian.librarian.svc`) and the full one (`librarian.librarian.svc.cluster.local`)."""
    name, known = name.lower(), known.lower()
    return name == known or name.startswith(known + ".") or known.startswith(name + ".")


def _address(ctx: Context, librarian: Librarian, pages: int = 1) -> str | None:
    """Where code beside this agent reaches librarian (`/v1/raw`) to get the answer of
    a read of `pages` pages whole: the address this very request came to, as the agent's
    side wrote it. None where there is no such way.

    The name is the one thing known to work from where the agent is: it resolves there,
    and a platform that signs an agent's requests lets through and signs the ones to
    exactly that name. A name from the configuration can be right for other callers and
    wrong for this one: a sandbox on Agent Substrate has no search domains and is
    refused `<service>.<namespace>.svc`, the name a chart writes as `a2a_url`.

    What is in front may change the name on the way. A gateway that calls librarian by
    another name says the one it was called by in `X-Forwarded-Host` (with
    `X-Forwarded-Proto` and `X-Forwarded-Port`), and those are taken. One that passes the
    name on without its port (Agent Substrate's does) leaves the port to be found: where
    the address agents are told to connect to (`a2a_url`) names this same Service, its
    scheme and port are the ones."""
    if not librarian.settings.files.download_max_bytes:
        return None  # raw downloads are switched off here
    if pages > 1:
        return None  # a raw download is one answer, and this was several pages
    request: Any = ctx.request_context.request
    if request is None:
        return None  # not over HTTP: there is no such address
    return came_to(request, librarian)


def came_to(request: Any, librarian: Librarian) -> str | None:
    """The address a request came to, as its sender wrote it (see `_address`): also what
    a link made for that sender starts with (`/v1/links`). None where the request names
    librarian in a way that cannot be repeated."""
    forwarded = _first(request.headers.get("x-forwarded-host"))
    host = forwarded or str(request.url.netloc)
    if not _HOST.fullmatch(host):
        return None
    scheme = str(request.url.scheme)
    if forwarded and _first(request.headers.get("x-forwarded-proto")).lower() in ("http", "https"):
        scheme = _first(request.headers.get("x-forwarded-proto")).lower()
    if scheme not in ("http", "https"):
        return None
    name, _, port = host.rpartition(":") if _PORT.search(host) else (host, "", "")
    said = _first(request.headers.get("x-forwarded-port"))
    if not port and said.isdigit() and 0 < int(said[:6]) < 65536:
        port = str(int(said))
    known = urlsplit(librarian.settings.a2a_url or "")
    if known.hostname and known.scheme in ("http", "https") and _same_service(name, known.hostname):
        scheme = known.scheme
        port = port or (str(known.port) if known.port else "")
    usual = "443" if scheme == "https" else "80"
    return f"{scheme}://{name}" + (f":{port}" if port and port != usual else "")


def _download(address: str, request: CallRequest) -> dict[str, Any]:
    """How code gets the whole of an answer into a file: commands that need nothing but
    a shell and `wget` or `curl`, and the request they send.

    A command, not a description of one: told only what to send where, an agent with a
    shell and no script for it went to the API's own address instead, and then read the
    text a part at a time through its tools (a live run on kagent, 800,000 tokens).
    Where the sandbox is told its own address for librarian (`LIBRARIAN_URL`), that one
    counts; and its key, where agents have keys (a platform that signs an agent's
    requests puts the agent's token in place of the header, and only of one that is
    there)."""
    asked: dict[str, Any] = {"api": request.api, "operation": request.operation}
    if request.args:
        asked["args"] = request.args
    if request.body is not None:
        asked["body"] = request.body
    if request.accept:
        asked["accept"] = request.accept
    as_json = shlex.quote(json.dumps(asked, separators=(",", ":")))
    key = '"Authorization: Bearer ${LIBRARIAN_KEY:-set-by-the-platform}"'
    url = f'"${{LIBRARIAN_URL:-{address}}}/v1/raw"'
    # The names are chosen for the order they are read in where a client sorts them
    # (kagent does): the command first, and the one that most sandboxes can run.
    return {
        "command": f"wget -q -O FILE --header {key} --post-data {as_json} {url}",
        "or_with_curl": f"curl -fsS -o FILE -H {key} -d {as_json} {url}",
        "request": asked,
        "note": (
            "Where you have a shell, `command` keeps the whole answer in the file you "
            "name in place of FILE, as the bytes the API sent: search and read it there "
            "with your own tools. It asks librarian, as your tools do: the API's own "
            "address is not open to you. With the librarian skill, "
            "`sh download.sh '<request, as JSON>' FILE` does the same and says why when "
            "something is refused."
        ),
    }


def _too_large(
    answer: dict[str, Any],
    result: CallResult,
    request: CallRequest,
    size: int,
    limit: int,
    address: str | None,
) -> dict[str, Any]:
    """What an agent is told in place of an answer that would not have fitted: what is
    there, and the ways to get what it needs of it. Megabytes are no use to a model, and
    on the way to it a gateway or the MCP client would refuse them with an error that
    says nothing."""
    why = f"({size:,} bytes as sent; the limit is {limit:,})"
    whole = " To have all of it in a file, where you have a shell, see `download`."
    shaped: Any
    begins: str | None = None
    if not result.ok:
        # What an API answered a call it refused: `lines` and `find` leave that whole, so
        # they are not the way to it. Its beginning says what there is to say.
        shaped = outline(result.data)
        message = (
            f"The API answered HTTP {result.status_code}, and what it answered with is too "
            f"large for one tool result {why}."
        )
        if isinstance(result.data, str):
            begins = result.data[:BEGINS_CHARS]
            message += " `begins` is how it starts."
        if result.error:
            message += " `error` says what is known of the reason."
        address = None  # a refusal is not a file to keep
    elif result.part is not None:
        # Even the lines asked for do not fit: `mcp_max_result_bytes` is set very low.
        shaped = outline(result.data)
        message = (
            f"Even this part of the text is too large for one tool result here {why}. "
            "Ask for fewer lines." + (whole if address else "")
        )
    elif isinstance(result.data, str):
        text = describe_text(result.data)
        shaped = f"text of {text['bytes']:,} bytes in {text['lines']:,} lines"
        message = (
            f"The answer is one text of {text['bytes']:,} bytes in {text['lines']:,} lines: "
            f"too large to hand over whole {why}, and `select` does not apply to a text. "
            "Ask for the part you need: `lines: [1, 400]` gives those lines, and "
            '`find: "words"` gives the lines that contain them, each with its number.'
        )
        if result.truncated:
            message += (
                " Only its beginning was read: the API's answer is larger than librarian "
                "takes in for `execute`."
            )
        if text["longest_line"] > LINE_CHARS:
            message += (
                f" Its longest line has {text['longest_line']:,} characters, and of one "
                f"line the first {LINE_CHARS:,} are handed over: a text like this is read "
                "from a file."
            )
        message += whole if address else ""
    else:
        shaped = outline(result.data)
        message = (
            f"The answer is too large for one tool result {why}. Ask for less: name the "
            "fields you need in `select` (the outline shows what there is), narrow the "
            "request with the operation's arguments, or read fewer pages."
        )
        where, chars = largest_text(result.data)
        if where and chars * 2 > len(pydantic_core.to_json(result.data, fallback=str)):
            message += (
                f" Most of it is one text, `{where}` ({chars:,} characters): leave it out "
                "with `select`, or, where the API can give that text by itself (`accept`), "
                "ask for it that way and read it with `lines` and `find`."
            )
        message += whole if address else ""
    told = {**answer, "status": "too_large", "data": None, "outline": shaped, "message": message}
    told.pop("part", None)
    if begins is not None:
        told["begins"] = begins
    if address:
        told["download"] = _download(address, request)
    return told


INSTRUCTIONS = """\
librarian gives you read access to registered APIs (Jira, GitHub, internal services, ...)
and, where allowed, writes that a human approves.

Typical flow: `capabilities` (optionally with a query, or with `api` for one API's
operations, or with `api` and `operation` for all that one operation takes) to see which
APIs and operations exist -> `execute` to run a read operation
(use `select` to keep only the fields you need; an answer too large to hand over comes
back as `too_large` and says what is there and how to get it; `accept` asks the API for
another form than JSON, such as a file's text, which `lines` and `find` read a part at a
time) -> `write` to request a change, then
`write_status` until it is executed (with `wait_seconds` it waits for the decision, so
you need not ask again and again).
A change that takes several writes (create a blob, a tree, a commit, a branch, a pull
request) goes in one `write_plan`: a human approves all of it once.
`fetch` answers a plain-language request when a planner model is configured.
"""


def _caller(ctx: Context) -> Caller:
    request: Any = ctx.request_context.request
    caller = request.scope.get(CALLER_STATE_KEY) if request is not None else None
    return caller if isinstance(caller, Caller) else Caller()


def _write_outcome(outcome: WriteOutcome | WriteApproval, librarian: Librarian) -> dict[str, Any]:
    if isinstance(outcome, WriteApproval):
        what = (
            f"this plan of {len(outcome.steps)} writes on {outcome.api_name}"
            if outcome.steps
            else f"this {outcome.operation} on {outcome.api_name}"
        )
        wait = librarian.settings.mcp_max_wait_seconds
        # What to do next, in so many words. Told only that `write_status` can wait, a
        # small model ended its turn and asked its user whether it should (8 of 10 live
        # runs with only the tools, 1 in 5 on kagent with the skill).
        then = (
            f"Now call write_status with this approval id and wait_seconds {min(45, wait)}: "
            "it answers as soon as they have decided. Do that once before you answer; if "
            "it is still pending then, say that it waits for approval."
            if wait
            else "Call write_status with this approval id later to get the result."
        )
        return {
            "status": "pending_approval",
            "approval": outcome.id,
            "message": (
                f"A person has been asked to approve {what}; nothing is sent until they do. {then}"
            ),
            **{k: v for k, v in librarian.write_status(outcome).items() if k != "approval"},
        }
    return {
        "status": "executed",
        "how": outcome.how,  # approved | grant | auto | idempotent
        "message": outcome.message,
        "approval": outcome.approval_id,
        "grant": outcome.grant_id,
        "result": outcome.result.model_dump(mode="json"),
        **({"steps": outcome.steps} if outcome.steps is not None else {}),
    }


# The same answer over plain HTTP (`librarian.files`), for code that sends a plan itself.
write_answer = _write_outcome


def build_mcp(librarian: Librarian) -> MCPServer:
    server: MCPServer = MCPServer(name="librarian", instructions=INSTRUCTIONS, version=__version__)
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=True)

    @server.tool(annotations=read_only)
    async def capabilities(
        ctx: Context,
        query: str | None = None,
        api: str | None = None,
        operation: str | None = None,
    ) -> dict[str, Any]:
        """List the APIs you may use and their read operations, best matches first when a
        query is given (e.g. "jira issue comments"). With `api` (an API's id), that API
        alone: add a query to get its operations that fit. With `api` and `operation`,
        that one operation in full: what each argument is, and every field of its body
        with its type (`list of string`: give a list) and the values it takes. Ask this
        before a `write` whose body you would otherwise have to guess.

        In a list, each operation names its arguments (`args`; a trailing ? marks one
        that may be left out) and says when it takes a `body`: by the names of its first
        fields (`author.name` is a field inside another) where the answer has room for
        them, and always with `api`. `body: true` says only that it takes one.
        Where you may ask for changes, the operations that write are listed too
        (`write_operations`): use them with `write` or `write_plan`. `enabled: false`
        means nobody has allowed writes through that operation yet; asking for one asks
        the approvers to. An answer that would be too large is shortened and says so in
        `note`, with how to see what it left out."""
        limit = librarian.settings.mcp_max_result_bytes
        try:
            return librarian.capabilities(
                query,
                _caller(ctx),
                api=api,
                operation=operation,
                # What `capabilities_max_bytes` allows may still be more than a tool result
                # can hold (it is sent twice): the lists are cut to that as well.
                fits=(lambda answer: sent_bytes(answer) <= limit) if limit else None,
            )
        except PolicyDenied as exc:
            raise ToolError(f"refused: {exc.reason}") from exc
        except LibrarianError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(annotations=read_only)
    async def execute(
        ctx: Context,
        api: str,
        operation: str,
        args: dict[str, ArgValue] | None = None,
        select: list[str] | None = None,
        max_pages: int = 1,
        accept: str | None = None,
        lines: list[int] | None = None,
        find: str | None = None,
    ) -> dict[str, Any]:
        """Run one read operation. `select` keeps only these dotted paths (lists are
        traversed: ["issues.key", "issues.fields.summary"]). Returns the data plus
        provenance, or `credential_pending` if a human must first provide access. An
        answer too large for one tool result comes back as `too_large` with an `outline`
        of what is there instead of the data, and `message` says how to get what you
        need of it. `accept` asks the API for one other media type than JSON, where it
        has one: GitHub gives a file as text for "application/vnd.github.raw", where JSON
        holds it base64-encoded. The data is then that text. Leave it out otherwise.
        Of an answer that is text you can ask for a part: `lines: [first, last]` gives
        those lines, counted from 1 (`[first]` alone: as many as fit from there), and
        `find` gives the lines that contain that text, each with its number. `part` then
        says which lines you have and how many there are."""
        limit = librarian.settings.mcp_max_result_bytes
        caller = _caller(ctx)
        try:
            request = CallRequest(
                api=api,
                operation=operation,
                args=args or {},
                select=select or [],
                max_pages=max(1, min(max_pages, 20)),
                accept=accept,
                lines=lines or [],
                find=find,
                part_bytes=part_bytes(limit),
            )
            result = await librarian.execute(request, caller, wait_for_credential=False)
        except CredentialPending as pending:
            return {
                "status": "credential_pending",
                "credential_request": pending.request.id,
                "message": str(pending),
            }
        except ConsentPending as consent:
            return {
                "status": "consent_pending",
                "consent_request": consent.request.id,
                "principal": consent.request.principal,
                "message": str(consent),
            }
        except ValidationError as exc:
            raise ToolError(f"invalid request: {exc.errors()[0]['msg']}") from exc
        except PolicyDenied as exc:
            raise ToolError(f"refused: {exc.reason}") from exc
        except LibrarianError as exc:  # e.g. the API gave no answer: say so, in its words
            raise ToolError(str(exc)) from exc
        answer = {"status": "ok", **result.model_dump(mode="json")}
        if limit and (size := sent_bytes(answer)) > limit:
            # It was read and is not handed over: on record as that, with where it was
            # asked for, so that it can be found without comparing sizes.
            kind = "text" if isinstance(result.data, str) else "json"
            await librarian.audit.record(
                AuditEvent(
                    event="too_large",
                    caller=caller.agent,
                    principal=caller.principal,
                    api=result.provenance.api,
                    operation=result.provenance.operation,
                    status_code=result.status_code,
                    detail=(
                        f"the answer was not handed over: {size:,} bytes as sent, the "
                        f"limit is {limit:,} (mcp_max_result_bytes)"
                    ),
                    extra={
                        "sent_bytes": size,
                        "limit": limit,
                        "kind": kind,
                        "url": result.provenance.url,
                        **({"accept": request.accept} if request.accept else {}),
                        **via(caller),
                    },
                )
            )
            address = _address(ctx, librarian, request.max_pages)
            return _too_large(answer, result, request, size, limit, address)
        return answer

    if librarian.planner is not None:

        @server.tool(annotations=read_only)
        async def fetch(ctx: Context, intent: str) -> dict[str, Any]:
            """Answer a plain-language request ("open bugs assigned to the payments team")
            by planning policy-checked read calls. Slower than `execute`."""
            try:
                outcome = await librarian.fetch(intent, _caller(ctx))
            except LibrarianError as exc:
                raise ToolError(str(exc)) from exc
            return {
                "answer": outcome.answer.model_dump(mode="json"),
                "results": [r.model_dump(mode="json") for r in outcome.results],
                "proposed_writes": [w.model_dump(mode="json") for w in outcome.proposed_writes],
                "recipe": outcome.recipe,
                "partial": outcome.partial,
            }

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, open_world_hint=True
        )
    )
    async def write(
        ctx: Context,
        api: str,
        operation: str,
        args: dict[str, ArgValue] | None = None,
        body: dict[str, Any] | list[Any] | None = None,
        reason: str = "",
        idempotency_key: str | None = None,
        also_needs: list[str] | None = None,
    ) -> dict[str, Any]:
        """Request a change (e.g. add a comment). Give `body` as an object of the fields
        the operation takes, under the names `capabilities` gave you. Where it said only
        `body: true`, ask it with `api` and `operation` first: it names every field. Do
        not guess them. A file that code uploaded (`POST /v1/uploads`) is named where its
        content goes, `{"$upload": "<id>"}`, not typed. Runs at once under a standing grant;
        otherwise returns `pending_approval` and a human decides. Give a clear `reason`:
        the approver sees it. Use `idempotency_key` to make retries safe. If the
        operation is not enabled for writes yet, returns `write_not_enabled`: the
        approvers were asked to enable it; check `enable_status` and retry later. Name
        the other operations of the same API your flow will need in `also_needs`, so one
        approver action enables them all."""
        try:
            request = WriteRequest(
                api=api,
                operation=operation,
                args=args or {},
                body=body,
                reason=reason,
                idempotency_key=idempotency_key,
                also_needs=also_needs or [],
            )
            outcome = await librarian.request_write(request, _caller(ctx))
        except WriteNotEnabled as asked:
            return {
                "status": "write_not_enabled",
                "enable_request": asked.request.id,
                "operations": asked.request.operations,
                "message": str(asked),
            }
        except ValidationError as exc:
            raise ToolError(f"invalid request: {exc.errors()[0]['msg']}") from exc
        except PolicyDenied as exc:
            raise ToolError(f"refused: {exc.reason}") from exc
        except LibrarianError as exc:  # refused for another reason, or no answer
            raise ToolError(str(exc)) from exc
        return _write_outcome(outcome, librarian)

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, open_world_hint=True
        )
    )
    async def write_plan(
        ctx: Context,
        api: str,
        steps: list[dict[str, Any]],
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Request several writes on one API as one plan: a human sees all of them
        together and approves once, then librarian makes them in order. Each step is
        {"id": "blob", "operation": "...", "args": {...}, "body": {...}}; `id` is a short
        name of your choosing. What a `body` holds is told by `capabilities` with `api`
        and `operation`: ask it for each operation before you plan, and do not guess the
        fields. Where a later step needs what an earlier one returned,
        write {"$from": "<step id>.<field>"} as the value, in `args` or anywhere in
        `body` (e.g. {"sha": {"$from": "blob.sha"}}). Only writes go in a plan: read what
        you need first with `execute` and write the values in. A DELETE step must have
        all its values written out. The first step that fails ends the plan and what was
        made before it is not undone, so order the steps so that a partial result is
        harmless. Returns `pending_approval`; `write_status` with the approval id then
        shows every step and its result. Where a person has allowed writes like these
        before, nobody is asked: it returns `executed` with every step at once (`how`
        says why). Give a clear `reason`."""
        try:
            plan = plans.parse(
                {"api": api, "steps": steps, "reason": reason, "idempotency_key": idempotency_key}
            )
            outcome = await librarian.request_plan(plan, _caller(ctx))
        except WriteNotEnabled as asked:
            return {
                "status": "write_not_enabled",
                "enable_request": asked.request.id,
                "operations": asked.request.operations,
                "message": str(asked),
            }
        except PolicyDenied as exc:
            raise ToolError(f"refused: {exc.reason}") from exc
        except LibrarianError as exc:
            raise ToolError(str(exc)) from exc
        return _write_outcome(outcome, librarian)

    @server.tool(annotations=read_only)
    async def write_status(ctx: Context, approval: str, wait_seconds: int = 0) -> dict[str, Any]:
        """State of a write or a plan you requested: pending, approved, executing, executed
        (with the result), failed, denied or expired. For a plan, `steps` lists each step
        with what it answered and its state: waiting, being sent, made, failed, not sent,
        or unknown (it may or may not have reached the API: check before sending it
        again). `wait_seconds` waits that long (librarian caps it) for the write to end
        before answering: use it once, instead of asking again and again, when a person
        is likely to decide soon. Given an `enable_request` id instead, answers like
        `enable_status`."""
        found = await librarian.approvals.load(approval)
        if found is None or found.agent != _caller(ctx).agent:
            try:
                return await librarian.enable_status(approval, _caller(ctx))
            except LibrarianError:
                raise ToolError(f"no write approval {approval!r} for this agent") from None
        wait = min(wait_seconds, librarian.settings.mcp_max_wait_seconds)
        if wait > 0:
            found = await librarian.settled(found, wait)
        return librarian.write_status(found)

    @server.tool(annotations=read_only)
    async def enable_status(ctx: Context, enable_request: str) -> dict[str, Any]:
        """Where a `write_not_enabled` request stands: pending (approvers asked), enabled
        (decided; waiting for a write credential), live (in
        effect: retry the write), declined until a date, or expired."""
        try:
            return await librarian.enable_status(enable_request, _caller(ctx))
        except LibrarianError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True))
    async def onboard(
        ctx: Context,
        api: str,
        spec_url: str | None = None,
        base_url: str | None = None,
        docs_url: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Teach the librarian a new API: from its OpenAPI spec, by auto-discovery under
        base_url, or from documentation pages (docs_url + base_url) when it has no spec.
        The API becomes usable read-only at once; approvers are asked to approve it."""
        try:
            outcome = await librarian.onboard(
                api,
                spec_url=spec_url,
                base_url=base_url,
                docs_url=docs_url,
                name=name,
                caller=_caller(ctx),
            )
        except LibrarianError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "api": outcome.entry.id,
            "status": outcome.entry.status.value,
            "read_operations": outcome.read_operations,
            "needs_review": outcome.needs_review,
            "learned_from": outcome.entry.source.kind,
            "review": "approvers were asked to approve it" if outcome.review else None,
        }

    return server
