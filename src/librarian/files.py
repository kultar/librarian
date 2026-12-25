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
from collections.abc import Awaitable, Callable
from typing import Any, cast

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from librarian import plans
from librarian.audit import AuditEvent
from librarian.calls import Caller, CallRequest
from librarian.errors import LibrarianError
from librarian.executor import PolicyDenied, via
from librarian.mcp_server import write_answer
from librarian.server_state import CALLER_STATE_KEY
from librarian.service import ConsentPending, CredentialPending, Librarian, WriteNotEnabled
from librarian.uploads import UploadError

log = logging.getLogger(__name__)

FILES_PREFIX = "/v1/"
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


def file_routes(librarian: Librarian) -> list[Route]:
    places = asyncio.Semaphore(RAW_AT_ONCE)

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
        try:
            async with asyncio.timeout(RAW_WAIT_SECONDS):
                await places.acquire()
        except TimeoutError:
            return JSONResponse(
                {"error": f"{RAW_AT_ONCE} downloads are being passed on already: try again"},
                status_code=503,
                headers={"Retry-After": "10"},
            )
        held = True
        try:
            got = await librarian.download(wanted, caller)
            answer = _Handed(
                got.data,
                done=places.release,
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
        except LibrarianError as exc:  # the API gave no answer, or downloads are off
            return _refused(502, str(exc))
        finally:
            if held:
                places.release()

    return [
        Route("/v1/uploads", _for_scripts(upload), methods=["POST"]),
        Route("/v1/plan", _for_scripts(plan), methods=["POST"]),
        Route("/v1/raw", _for_scripts(raw), methods=["POST"]),
    ]
