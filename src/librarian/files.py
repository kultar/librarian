"""Plain HTTP for code beside an agent.

An agent's model talks to librarian through tools. A script in the agent's sandbox has no
tool call, and it is the script that has the files: what it downloaded, what it built.
These routes let it hand them over, and send the plan that uses them, with nothing but an
HTTP client. They sit on the agents' listener and are authenticated exactly as the tools
are (the agent's key, or the token its platform attaches), so a script's request is the
agent's request: the same rules, limits, approvals and audit record.

    POST /v1/uploads   the bytes of one file  ->  {"upload": "<id>", "bytes": ..., "sha256": ...}
    POST /v1/plan      what `write_plan` takes, as JSON  ->  what `write_plan` answers
    POST /v1/raw       what `execute` takes, as JSON  ->  the API's answer as the bytes it came in
    POST /v1/links     what `execute` takes, as JSON  ->  a link to that answer, good once

    POST /v1/feeds     {"api": ...}  ->  an address that stands in for that API, for minutes

Two more routes ask for no identity, because the address they are reached by is the
permission:

    GET  /v1/links/<token>   ->  what `/v1/raw` would answer the agent that asked for the link
    GET  /v1/feeds/<token>/<a path of the API>   ->  what the API answers to that read

They are for code that must hold no identity of its own. The agent asks for a link to one
read and hands it over; whoever holds it collects that answer once (`librarian.links`).
Or, for code that has to ask one API many things, as a package manager asks a registry,
it asks for a feed of that API: whoever holds it makes the API's reads through it until
its time is over (`librarian.feeds`).

Two things are there for the least of HTTP clients, busybox `wget`, which is what a small
sandbox image has. It sends a file as a string, and stops at the file's first zero byte:
so an upload may come base64-encoded (`?encoding=base64`), and its answer says the
SHA-256 of what arrived. And it reads nothing of an answer that is not a success: so
every answer says its status in a header, and comes as HTTP 200 where that is asked for
(`?status=200`), with the reason where a body is always read.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, cast
from urllib.parse import quote

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from librarian import plans
from librarian.audit import AuditEvent
from librarian.calls import Caller, CallRequest
from librarian.errors import LibrarianError
from librarian.executor import Download, PolicyDenied, via
from librarian.feeds import FeedError
from librarian.links import Link, LinkError
from librarian.mcp_server import came_to, write_answer
from librarian.server_state import CALLER_STATE_KEY
from librarian.service import ConsentPending, CredentialPending, Librarian, WriteNotEnabled
from librarian.uploads import UploadError

log = logging.getLogger(__name__)

FILES_PREFIX = "/v1/"
LINK_PREFIX = FILES_PREFIX + "links/"
FEED_PREFIX = FILES_PREFIX + "feeds/"
# An answer that comes through a feed has the API's own address replaced by the feed's,
# where it is text that a client reads addresses out of, and no longer than this. A
# package is passed on as it came.
FEED_REWRITE_BYTES = 5_000_000
_ADDRESSES_IN = ("json", "xml", "text/")
# A feed's reads have places of their own, so that a package manager's many small
# requests do not hold up the download of an archive by link, nor the other way round.
FEED_AT_ONCE = 4
MAX_PLAN_BYTES = 1_000_000
# A raw download is held in memory from the API's first byte until the caller has its
# last. So that this stays a known amount (about twice `files.download_max_bytes` for
# each), only so many are held at a time; one more waits for its turn, for a while.
RAW_AT_ONCE = 2
RAW_WAIT_SECONDS = 60.0


def _send_seconds(size: int) -> float:
    """How long a caller has to take an answer of this size: a minute, and four seconds
    for every megabyte. One that takes longer is holding a place others wait for."""
    return 60.0 + size / 250_000


class _Handed(Response):
    """An answer that gives its place back once it has been handed over, or could not be.

    It is sent a piece at a time, so that a caller that stops reading holds one piece in
    the server's buffer and not the whole answer, and only until its time is up."""

    PIECE = 64 * 1024

    def __init__(self, content: bytes, *, done: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(content, **kwargs)
        self._done = done
        self.seconds = _send_seconds(len(content))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        whole = memoryview(bytes(self.body))
        try:
            async with asyncio.timeout(self.seconds):
                await send(
                    {
                        "type": "http.response.start",
                        "status": self.status_code,
                        "headers": self.raw_headers,
                    }
                )
                sent = 0
                while True:
                    piece = whole[sent : sent + self.PIECE]
                    sent += len(piece)
                    more = sent < len(whole)
                    await send(
                        {"type": "http.response.body", "body": bytes(piece), "more_body": more}
                    )
                    if not more:
                        break
        except TimeoutError:
            # Returning with the answer unfinished makes the server close the connection,
            # which is how the caller learns that what it has is not all of it.
            log.warning(
                "a raw download of %s bytes was not taken within %.0f seconds: given up",
                len(whole),
                self.seconds,
            )
        finally:
            self._done()


STATUS_HEADER = "X-Librarian-Http-Status"
# Said with every answer of librarian's own to a link's collection, once the link is used.
USED_UP = "used up: a link is good for one collection, whatever comes of it. Ask for a new one."
_LINK = re.compile(re.escape(LINK_PREFIX) + r"[^\s\"?/]+")
_FEED = re.compile(re.escape(FEED_PREFIX) + r"[^\s\"?/]+")


def _no_tokens(said: str) -> str:
    return _FEED.sub(FEED_PREFIX + "[feed]", _LINK.sub(LINK_PREFIX + "[link]", said))


class _NoLinkTokens(logging.Filter):
    """Keeps the token of a link or a feed out of the server's access log, which writes
    down the path of every request: the line says that a link was asked for, or what
    was read through a feed, and not which link or which feed."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _no_tokens(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                _no_tokens(arg) if isinstance(arg, str) else arg for arg in record.args
            )
        return True


_NO_LINK_TOKENS = _NoLinkTokens()


def _refused(status: int, why: str) -> Response:
    return JSONResponse({"error": why}, status_code=status)


def _for_scripts(
    handler: Callable[[Request], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Every answer of these routes says its status in a header as well, and comes as
    HTTP 200 where the caller asked for that (`?status=200`): a client that reads
    nothing of an answer that is not a success still gets the reason."""

    async def answered(request: Request) -> Response:
        response = await handler(request)
        response.headers[STATUS_HEADER] = str(response.status_code)
        if request.query_params.get("status") == "200":
            response.status_code = 200
        return response

    return answered


def _for_one(
    handler: Callable[[Request], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """What a link is answered with is for the one request that collected it: nothing
    on the way (a proxy, a browser) may keep the answer to hand it out again."""

    async def answered(request: Request) -> Response:
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    return answered


def _caller(request: Request) -> Caller | None:
    caller = request.scope.get(CALLER_STATE_KEY)
    return caller if isinstance(caller, Caller) else None


async def _body(request: Request, limit: int) -> bytes | None:
    """The request's body, or None when it is larger than `limit`."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return None
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            return None
    return bytes(data)


def _used_up(answer: Response) -> tuple[Response, str]:
    """An answer of librarian's own to a link's collection, with it said that the link
    is used up; and the reason the answer gives, for the record."""
    told: dict[str, Any] = json.loads(bytes(answer.body))
    again = JSONResponse({**told, "link": USED_UP}, status_code=answer.status_code)
    for name, value in answer.headers.items():
        if name not in ("content-length", "content-type"):
            again.headers[name] = value
    return again, str(told.get("error") or told.get("message") or "")


def file_routes(librarian: Librarian) -> list[Route]:
    places = asyncio.Semaphore(RAW_AT_ONCE)
    feed_places = asyncio.Semaphore(FEED_AT_ONCE)
    logging.getLogger("uvicorn.access").addFilter(_NO_LINK_TOKENS)

    async def upload(request: Request) -> Response:
        caller = _caller(request)
        if caller is None:
            return _refused(401, "unauthorized")
        limit = librarian.settings.files.upload_max_bytes
        if limit <= 0:
            return _refused(404, "uploads are switched off here (files.upload_max_bytes is 0)")
        encoding = request.query_params.get("encoding", "")
        if encoding not in ("", "base64"):
            return _refused(400, "`encoding` is base64, or left out for the bytes as they are")
        # base64 is a third longer, and a line break every 76 characters longer again
        room = limit if not encoding else limit * 4 // 3 + limit // 50 + 1024
        data = await _body(request, room)
        if data is not None and encoding:
            try:
                data = base64.b64decode(b"".join(data.split()), validate=True)
            except (binascii.Error, ValueError):
                return _refused(400, "the body is not base64, as `encoding=base64` says it is")
        if data is None or len(data) > limit:
            return _refused(413, f"an upload may be {limit:,} bytes at most")
        try:
            kept, until = await librarian.uploads.put(caller, data)
        except UploadError as exc:
            return _refused(400, str(exc))
        await librarian.audit.record(
            AuditEvent(
                event="upload",
                caller=caller.agent,
                principal=caller.principal,
                bytes=kept.bytes,
                detail="text" if kept.text else "not text",
                extra={"upload": kept.id, "sha256": kept.sha256, **via(caller)},
            )
        )
        return JSONResponse(
            {
                "upload": kept.id,
                "bytes": kept.bytes,
                "sha256": kept.sha256,
                "text": kept.text,
                "kept_until": until.isoformat(),
            },
            status_code=201,
            # In headers too, for a script that has nothing to read JSON with.
            headers={
                "X-Librarian-Upload": kept.id,
                "X-Librarian-Sha256": kept.sha256,
                "X-Librarian-Text": "true" if kept.text else "false",
            },
        )

    async def plan(request: Request) -> Response:
        caller = _caller(request)
        if caller is None:
            return _refused(401, "unauthorized")
        raw = await _body(request, MAX_PLAN_BYTES)
        if raw is None:
            return _refused(
                413,
                f"a plan may be {MAX_PLAN_BYTES:,} bytes at most: upload what is large and "
                'name it with {"$upload": "<id>"}',
            )
        try:
            payload: Any = json.loads(raw)
        except ValueError:
            return _refused(400, "the plan has to be JSON")
        if not isinstance(payload, dict):
            return _refused(400, 'the plan has to be a JSON object: {"api": ..., "steps": [...]}')
        try:
            wanted = plans.parse(cast(dict[str, Any], payload))
            outcome = await librarian.request_plan(wanted, caller)
        except WriteNotEnabled as asked:
            return JSONResponse(
                {
                    "status": "write_not_enabled",
                    "enable_request": asked.request.id,
                    "operations": asked.request.operations,
                    "message": str(asked),
                },
                status_code=409,
                headers={"X-Librarian-Status": "write_not_enabled"},
            )
        except PolicyDenied as exc:
            return _refused(403, f"refused: {exc.reason}")
        except ValidationError as exc:
            return _refused(400, f"invalid plan: {exc.errors()[0]['msg']}")
        except LibrarianError as exc:
            return _refused(400, str(exc))
        answer = write_answer(outcome, librarian)
        headers = {"X-Librarian-Status": str(answer.get("status", ""))}
        if answer.get("approval"):
            headers["X-Librarian-Approval"] = str(answer["approval"])
        return JSONResponse(answer, headers=headers)

    async def raw(request: Request) -> Response:
        """Run a read and pass its answer on as it came: for a file a script keeps (a
        repository's archive, one file as text), which no model has to read."""
        caller = _caller(request)
        if caller is None:
            return _refused(401, "unauthorized")
        if librarian.settings.files.download_max_bytes <= 0:
            return _refused(404, "raw downloads are switched off here (files.download_max_bytes)")
        wanted = await asked_for(request)
        if isinstance(wanted, Response):
            return wanted
        return await passed_on(wanted, caller)

    async def asked_for(request: Request) -> CallRequest | Response:
        """The read a request asks for, as `/v1/raw` and `/v1/links` take it; or the
        answer that says why it is not one."""
        asked = await _body(request, MAX_PLAN_BYTES)
        if asked is None:
            return _refused(413, "the request is too large for what `execute` takes")
        try:
            payload: Any = json.loads(asked)
            wanted = CallRequest.model_validate(payload)
        except ValidationError as exc:
            return _refused(400, f"invalid request: {exc.errors()[0]['msg']}")
        except ValueError:
            return _refused(
                400, 'send what `execute` takes, as JSON: {"api": ..., "operation": ...}'
            )
        if wanted.select or wanted.max_pages != 1 or wanted.lines or wanted.find:
            return _refused(
                400,
                "`select`, `max_pages`, `lines` and `find` do not apply here: a raw download "
                "is one answer, as it came. Use `execute` for an answer to read.",
            )
        return wanted

    async def passed_on(
        wanted: CallRequest,
        caller: Caller,
        claim: Callable[[], Awaitable[None]] | None = None,
        *,
        among: asyncio.Semaphore = places,
        told: Callable[[Download], bytes] | None = None,
    ) -> Response:
        """Run this read as this caller and pass its answer on, in one of the places
        there are (`among`). `claim` is run once a place is had and before anything is
        sent: a link is used up there, and what it refuses with is the answer. `told`
        makes what is passed on of the API's answer, where that is not the answer as it
        came."""
        try:
            async with asyncio.timeout(RAW_WAIT_SECONDS):
                await among.acquire()
        except TimeoutError:
            return JSONResponse(
                {"error": "as many downloads are being passed on as there are places: try again"},
                status_code=503,
                headers={"Retry-After": "10"},
            )
        held = True
        try:
            if claim is not None:
                await claim()
            got = await librarian.download(wanted, caller)
            answer = _Handed(
                got.data if told is None else told(got),
                done=among.release,
                status_code=got.status_code,
                media_type=got.content_type or "application/octet-stream",
                # Only an answer that is the API's has this header: a status without it
                # is librarian's own.
                headers={"X-Librarian-Url": got.url, "X-Content-Type-Options": "nosniff"},
            )
            held = False  # the answer gives the place back, once it has been sent
            return answer
        except (CredentialPending, ConsentPending) as pending:
            status = (
                "consent_pending" if isinstance(pending, ConsentPending) else "credential_pending"
            )
            return JSONResponse(
                {"status": status, "message": str(pending)},
                status_code=409,
                headers={"X-Librarian-Status": status},
            )
        except PolicyDenied as exc:
            return _refused(403, f"refused: {exc.reason}")
        except LinkError as exc:  # the link was used a moment ago, or its time is over
            return _refused(exc.status, str(exc))
        except LibrarianError as exc:  # the API gave no answer, or downloads are off
            return _refused(502, str(exc))
        finally:
            if held:
                among.release()

    async def link(request: Request) -> Response:
        """Make a link to one read: whoever holds it collects that read's answer once,
        as `/v1/raw` would give it to the caller that asks here."""
        caller = _caller(request)
        if caller is None:
            return _refused(401, "unauthorized")
        off = librarian.no_links()
        if off:
            return _refused(404, off)
        wanted = await asked_for(request)
        if isinstance(wanted, Response):
            return wanted
        address = came_to(request, librarian)
        if address is None:
            return _refused(
                400,
                "a link starts with the address this request came to, and that one cannot "
                "be repeated: reach librarian by a host name, and a port where it has one",
            )
        try:
            token, made = await librarian.link(wanted, caller)
        except PolicyDenied as exc:
            return _refused(403, f"refused: {exc.reason}")
        except LinkError as exc:
            return _refused(exc.status, str(exc))
        until = made.expires_at.isoformat(timespec="seconds")
        await librarian.audit.record(
            AuditEvent(
                event="link_made",
                caller=caller.agent,
                principal=caller.principal,
                api=wanted.api,
                operation=wanted.operation,
                detail=f"good for one collection, until {until}",
                extra={"link": made.id, "until": until, **via(caller)},
            )
        )
        where = f"{address}{LINK_PREFIX}{token}"
        return JSONResponse(
            {
                "link": where,
                "expires_at": until,
                "id": made.id,
                "command": f"wget -q -O FILE '{where}'",
                "or_with_curl": f"curl -fsS -o FILE '{where}'",
            },
            status_code=201,
            # In headers too, for a script that has nothing to read JSON with.
            headers={"X-Librarian-Link": where, "X-Librarian-Link-Until": until},
        )

    async def collect(request: Request) -> Response:
        """Hand a link's download to whoever holds the link. Nobody is asked who they
        are: the link is the permission, and the read is made as the caller that asked
        for it, under that caller's rules and on its record."""
        if request.method != "GET":  # a HEAD, which a route for GET takes too
            return Response(status_code=405, headers={"Allow": "GET"})
        off = librarian.no_links()
        if off:
            return _refused(404, off)
        token = str(request.path_params["token"])
        taken: list[Link] = []

        async def claim() -> None:
            taken.append(await librarian.links.take(token))

        async def on_record(status: int, size: int | None, got: str = "") -> None:
            """That the link was collected, on the record of the agent that asked for
            it. Who collected it is not known, and nothing is said of them."""
            made = taken[0]
            await librarian.audit.record(
                AuditEvent(
                    event="link_collected",
                    caller=made.caller.agent,
                    principal=made.caller.principal,
                    api=made.request.api,
                    operation=made.request.operation,
                    status_code=status,
                    bytes=size,
                    detail="collected by whoever held the link" + got,
                    extra={"link": made.id, **via(made.caller)},
                )
            )

        try:
            asked = await librarian.links.known(token)
        except LinkError as exc:
            return _refused(exc.status, str(exc))
        try:
            answer = await passed_on(asked.request, asked.caller, claim)
        except Exception:
            if taken:  # used up all the same: the record says so, the log says why
                await on_record(500, None, ", who got no download: librarian failed")
            raise
        if not taken:
            return answer  # no place was free, or another collection got there first
        if isinstance(answer, _Handed):
            # Opened in a browser, a link is a file to keep and never a page: what an API
            # answered must not run as a page of librarian's own address.
            answer.headers["Content-Disposition"] = "attachment"
            answer.headers["Content-Security-Policy"] = "sandbox"
            await on_record(answer.status_code, len(answer.body))
        else:
            answer, why = _used_up(answer)
            await on_record(answer.status_code, None, f", who got no download: {why}")
        return answer

    async def feed(request: Request) -> Response:
        """Open a feed of one API: whoever holds its address makes that API's reads
        through it until its time is over, each as the caller that asks here."""
        caller = _caller(request)
        if caller is None:
            return _refused(401, "unauthorized")
        off = librarian.no_feeds()
        if off:
            return _refused(404, off)
        asked = await _body(request, MAX_PLAN_BYTES)
        try:
            payload: Any = json.loads(asked or b"")
        except ValueError:
            payload = None
        api = cast(dict[str, Any], payload).get("api") if isinstance(payload, dict) else None
        if not isinstance(api, str) or not api or len(cast(dict[str, Any], payload)) != 1:
            return _refused(400, 'send the API to open a feed of, as JSON: {"api": "<its id>"}')
        address = came_to(request, librarian)
        if address is None:
            return _refused(
                400,
                "a feed starts with the address this request came to, and that one cannot "
                "be repeated: reach librarian by a host name, and a port where it has one",
            )
        try:
            token, made, entry = await librarian.feed(api, caller)
        except PolicyDenied as exc:
            return _refused(403, f"refused: {exc.reason}")
        except FeedError as exc:
            return _refused(exc.status, str(exc))
        until = made.expires_at.isoformat(timespec="seconds")
        await librarian.audit.record(
            AuditEvent(
                event="feed_made",
                caller=caller.agent,
                principal=caller.principal,
                api=api,
                detail=f"good for this API's reads, until {until}",
                extra={"feed": made.id, "until": until, **via(caller)},
            )
        )
        where = f"{address}{FEED_PREFIX}{token}"
        return JSONResponse(
            {
                "feed": where,
                "expires_at": until,
                "id": made.id,
                "api": api,
                # What a client is to be told in the API's place: an address under the
                # API's own is the same address under the feed's.
                "stands_in_for": entry.base_url,
            },
            status_code=201,
            # In headers too, for a script that has nothing to read JSON with.
            headers={
                "X-Librarian-Feed": where,
                "X-Librarian-Feed-Until": until,
                "X-Librarian-Feed-For": entry.base_url,
            },
        )

    async def through(request: Request) -> Response:
        """Pass one read of a feed's API on to whoever holds the feed. Nobody is asked
        who they are: the feed is the permission, and the read is made as the caller that
        asked for it, under that caller's rules and on its record, as any read of its
        own is."""
        if request.method != "GET":  # a HEAD, which a route for GET takes too
            return Response(status_code=405, headers={"Allow": "GET"})
        off = librarian.no_feeds()
        if off:
            return _refused(404, off)
        token = str(request.path_params["token"])
        # The path as it was sent, so that what an operation leaves to a parameter is
        # decoded once and a slash that was sent encoded stays inside its part.
        sent = request.scope.get("raw_path")
        whole = sent.decode("latin-1") if isinstance(sent, bytes) else quote(request.url.path)
        parts = whole.split("?", 1)[0].split("/", 4)
        try:
            opened = await librarian.feeds.known(token)
            wanted, entry = await librarian.feed_read(
                opened, "/" + (parts[4] if len(parts) == 5 else ""), request.query_params
            )
        except FeedError as exc:
            return _refused(exc.status, str(exc))
        address = came_to(request, librarian)

        def told(got: Download) -> bytes:
            """The API's answer, with the API's own address replaced by this feed's
            where a client reads addresses out of it: so a registry's index leads here."""
            kind = got.content_type.lower()
            if (
                address is None
                or len(got.data) > FEED_REWRITE_BYTES
                or not any(mark in kind for mark in _ADDRESSES_IN)
            ):
                return got.data
            mine = f"{address}{FEED_PREFIX}{token}"
            return got.data.replace(entry.base_url.encode(), mine.encode())

        answer = await passed_on(wanted, opened.caller, among=feed_places, told=told)
        if isinstance(answer, _Handed):
            # As with a link: what an API answered must never run as a page of
            # librarian's own address.
            answer.headers["Content-Security-Policy"] = "sandbox"
            # Where the answer was read from is the API's address and holds no token:
            # what is left out is the feed's own, which a header would repeat.
        return answer

    return [
        Route("/v1/uploads", _for_scripts(upload), methods=["POST"]),
        Route("/v1/plan", _for_scripts(plan), methods=["POST"]),
        Route("/v1/raw", _for_scripts(raw), methods=["POST"]),
        Route("/v1/links", _for_scripts(link), methods=["POST"]),
        Route(LINK_PREFIX + "{token}", _for_scripts(_for_one(collect)), methods=["GET"]),
        Route("/v1/feeds", _for_scripts(feed), methods=["POST"]),
        Route(FEED_PREFIX + "{token}/{rest:path}", _for_one(through), methods=["GET"]),
    ]
