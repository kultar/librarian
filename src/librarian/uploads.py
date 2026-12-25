"""Files that code hands to librarian, so that a model does not have to type them.

A write carries its content in its body, and until now the only way to send a body was
a tool call whose arguments a model writes. For a file that means the model types the
file: it shortens, it paraphrases, and once it wrote a stand-in where two thousand lines
should have been. It also rules out anything binary or large.

Code beside the model (a script in the agent's sandbox) can upload the bytes instead, by
plain HTTP and under the agent's own identity. The body of a write then names the upload
where the content goes:

    {"path": "src/billing.py", "content": {"$upload": "<id>"}}
    {"content": {"$upload": "<id>", "as": "base64"}, "encoding": "base64"}

When the write is asked for, each such reference is bound: the upload has to be this
agent's and still kept, and the reference is completed with the upload's size and SHA-256.
That is what the approver is shown and what the approval is for. Just before the write is
sent, the reference is replaced by the bytes, and the bytes are checked against that
hash: what was approved is what is sent.
"""

from __future__ import annotations

import base64
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from librarian.calls import Caller
from librarian.errors import LibrarianError

UPLOAD_KEY = "$upload"
# One write may carry this many times the largest single upload, all its uploads together.
REQUEST_UPLOADS = 4


class UploadError(LibrarianError):
    """An upload was refused, or a reference to one cannot be used."""


class Upload(BaseModel):
    """What is known of an upload beside its bytes."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    agent: str
    principal: str | None = None
    sha256: str
    bytes: int
    # Whether the bytes are text (UTF-8, no NUL), and then how many lines.
    text: bool
    lines: int | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class UploadRef(BaseModel):
    """A reference to an upload in a body, as the caller writes it and as it is kept."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(alias=UPLOAD_KEY, pattern=r"^[0-9a-f]{32}$")
    # How the bytes go into the body: as the text they are, or base64-encoded.
    form: Literal["text", "base64"] = Field(default="text", alias="as")
    # Filled in when the write is asked for: what the approval is for.
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    bytes: int | None = Field(default=None, ge=0)
    lines: int | None = Field(default=None, ge=0)


class UploadStore(Protocol):
    async def save_upload(
        self, upload_id: str, agent: str, meta: str, data: bytes, expires_at: datetime
    ) -> None: ...
    async def upload_meta(self, upload_id: str) -> tuple[str, datetime] | None: ...
    async def upload_data(self, upload_id: str) -> bytes | None: ...
    async def keep_upload_until(self, upload_id: str, expires_at: datetime) -> None: ...
    async def uploaded_bytes(self, agent: str, now: datetime) -> int: ...
    async def drop_uploads(self, before: datetime) -> int: ...


def describe(agent: str, principal: str | None, data: bytes) -> Upload:
    """What an upload is, from its bytes."""
    try:
        text = data.decode("utf-8")
        is_text = "\x00" not in text
    except UnicodeDecodeError:
        text, is_text = "", False
    lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1) if is_text else None
    return Upload(
        agent=agent,
        principal=principal,
        sha256=hashlib.sha256(data).hexdigest(),
        bytes=len(data),
        text=is_text,
        lines=lines,
    )


def references(body: Any) -> list[tuple[str, dict[str, Any]]]:
    """Every reference to an upload in a body, with where it stands (`tree[0].content`)."""
    found: list[tuple[str, dict[str, Any]]] = []

    def walk(node: Any, where: str) -> None:
        if isinstance(node, dict):
            items = cast(dict[str, Any], node)
            if UPLOAD_KEY in items:
                found.append((where or "(the body)", items))
                return
            for key, value in items.items():
                walk(value, f"{where}.{key}" if where else key)
        elif isinstance(node, list):
            for number, value in enumerate(cast(list[Any], node)):
                walk(value, f"{where}[{number}]")

    walk(body, "")
    return found


def _replaced(body: Any, replace: dict[int, Any]) -> Any:
    """The body with each reference (by identity) replaced."""
    if isinstance(body, dict):
        if id(cast(object, body)) in replace:
            return replace[id(cast(object, body))]
        return {key: _replaced(value, replace) for key, value in cast(dict[str, Any], body).items()}
    if isinstance(body, list):
        return [_replaced(value, replace) for value in cast(list[Any], body)]
    return body


class Uploads:
    """Keeps what was uploaded, and turns references to it into what a write sends."""

    def __init__(
        self,
        store: UploadStore | None,
        *,
        max_bytes: int,
        keep: timedelta,
        kept_bytes: int,
    ) -> None:
        self.store = store
        self.max_bytes = max_bytes
        self.keep = keep
        self.kept_bytes = kept_bytes
        # Without a database: this process's own memory (one replica, lost on restart).
        self._kept: dict[str, tuple[Upload, bytes, datetime]] = {}

    async def put(self, caller: Caller, data: bytes) -> tuple[Upload, datetime]:
        """Keep these bytes for this agent. Returns what was kept and until when."""
        if self.max_bytes <= 0:
            raise UploadError("uploads are switched off here (files.upload_max_bytes is 0)")
        if not data:
            raise UploadError("an upload has to have something in it")
        if len(data) > self.max_bytes:
            raise UploadError(f"an upload may be {self.max_bytes:,} bytes at most")
        now = datetime.now(UTC)
        if await self._uploaded(caller.agent, now) + len(data) > self.kept_bytes:
            raise UploadError(
                f"{caller.agent} has {self.kept_bytes:,} bytes of uploads waiting already: "
                "use them in a write, or let them run out"
            )
        upload = describe(caller.agent, caller.principal, data)
        until = now + self.keep
        if self.store is None:
            self._kept[upload.id] = (upload, data, until)
        else:
            await self.store.save_upload(
                upload.id, upload.agent, upload.model_dump_json(), data, until
            )
        return upload, until

    async def _uploaded(self, agent: str, now: datetime) -> int:
        if self.store is not None:
            return await self.store.uploaded_bytes(agent, now)
        return sum(
            u.bytes for u, _, until in self._kept.values() if u.agent == agent and until > now
        )

    async def known(self, upload_id: str) -> Upload | None:
        """The upload, if it is still kept."""
        now = datetime.now(UTC)
        if self.store is None:
            kept = self._kept.get(upload_id)
            return kept[0] if kept is not None and kept[2] > now else None
        found = await self.store.upload_meta(upload_id)
        if found is None or found[1] <= now:
            return None
        return Upload.model_validate_json(found[0])

    async def content(self, upload_id: str) -> bytes | None:
        if self.store is None:
            kept = self._kept.get(upload_id)
            return kept[1] if kept is not None else None
        return await self.store.upload_data(upload_id)

    async def hold(self, body: Any, until: datetime) -> None:
        """Keep the uploads a body names until `until` at least: the last moment its
        write may still be approved."""
        for _, written in references(body):
            upload_id = written.get(UPLOAD_KEY)
            if not isinstance(upload_id, str):
                continue
            if self.store is None:
                kept = self._kept.get(upload_id)
                if kept is not None:
                    self._kept[upload_id] = (kept[0], kept[1], max(kept[2], until))
            else:
                await self.store.keep_upload_until(upload_id, until)

    async def bind(self, body: Any, caller: Caller, until: datetime) -> Any:
        """The body as it is kept with a write that was asked for: each reference checked
        (this agent's upload, still there, text where it goes in as text) and completed
        with the upload's size and hash. The uploads are then kept until `until` at
        least: long enough for a write that nobody has to be asked about."""
        found = references(body)
        if not found:
            return body
        replace: dict[int, Any] = {}
        total = 0
        for where, written in found:
            try:
                ref = UploadRef.model_validate(written)
            except ValidationError as exc:
                raise UploadError(
                    f"{where}: a reference to an upload is written "
                    f'{{"{UPLOAD_KEY}": "<id>"}} or {{"{UPLOAD_KEY}": "<id>", "as": "base64"}} '
                    f"({exc.errors()[0]['msg']})"
                ) from None
            upload = await self.known(ref.id)
            if upload is None or upload.agent != caller.agent:
                raise UploadError(
                    f"{where}: there is no upload {ref.id} of yours (it was never made, or "
                    "its time ran out: upload the file again)"
                )
            if (upload.principal or "").lower() != (caller.principal or "").lower():
                raise UploadError(f"{where}: upload {ref.id} was made for someone else")
            if ref.form == "text" and not upload.text:
                raise UploadError(
                    f'{where}: upload {ref.id} is not text; name it with "as": "base64" '
                    "where the API takes base64"
                )
            if ref.sha256 not in (None, upload.sha256) or ref.bytes not in (None, upload.bytes):
                raise UploadError(
                    f"{where}: upload {ref.id} is not the file this reference says it is "
                    f"(it has {upload.bytes:,} bytes, SHA-256 {upload.sha256})"
                )
            total += upload.bytes
            bound: dict[str, Any] = {
                UPLOAD_KEY: upload.id,
                "as": ref.form,
                "sha256": upload.sha256,
                "bytes": upload.bytes,
            }
            if ref.form == "text" and upload.lines is not None:
                bound["lines"] = upload.lines
            replace[id(cast(object, written))] = bound
            if self.store is None:
                kept = self._kept[upload.id]
                self._kept[upload.id] = (kept[0], kept[1], max(kept[2], until))
            else:
                await self.store.keep_upload_until(upload.id, until)
        if total > REQUEST_UPLOADS * self.max_bytes:
            raise UploadError(
                f"one write may carry {REQUEST_UPLOADS * self.max_bytes:,} bytes of uploads "
                f"at most, and this one names {total:,}"
            )
        return _replaced(body, replace)

    async def fill(self, body: Any) -> Any:
        """The body as it is sent: each reference replaced by the bytes it stands for,
        which have to be the bytes the write was approved with."""
        found = references(body)
        if not found:
            return body
        replace: dict[int, Any] = {}
        for where, written in found:
            ref = UploadRef.model_validate(written)
            data = await self.content(ref.id)
            if data is None:
                raise UploadError(f"{where}: upload {ref.id} is no longer kept")
            if ref.sha256 is None or hashlib.sha256(data).hexdigest() != ref.sha256:
                raise UploadError(f"{where}: upload {ref.id} is not what this write was asked with")
            replace[id(cast(object, written))] = (
                base64.b64encode(data).decode("ascii")
                if ref.form == "base64"
                else data.decode("utf-8")
            )
        return _replaced(body, replace)

    async def sweep(self) -> int:
        """Drop what is kept past its time. Returns how many uploads went."""
        now = datetime.now(UTC)
        if self.store is not None:
            return await self.store.drop_uploads(now)
        gone = [upload_id for upload_id, kept in self._kept.items() if kept[2] <= now]
        for upload_id in gone:
            del self._kept[upload_id]
        return len(gone)
