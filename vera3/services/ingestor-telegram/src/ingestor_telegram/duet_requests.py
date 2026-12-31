"""Request bodies of the userbot adapter: one strict model per operation, no extra fields."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from vera_shared import outgoing_editor
from vera_shared.db.duet_media import Digest, Upload
from vera_shared.telegram_text import hidden_links, utf16_len

from ingestor_telegram import duet_check, duet_file

Peer = Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
Limit = Annotated[int, Field(strict=True, ge=1, le=50)]
Query = Annotated[str, Field(min_length=1, max_length=256)]
Cursor = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Operation = Literal["chats", "history", "search", "prepare", "status", "check", "file"]
PREPARE_UNITS = 3500
MessageId = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Chats(_Arguments):
    cursor: Cursor | None = None
    limit: Limit = 30
    after_chat_id: Peer | None = None
    query: Query | None = None


class Scheduled(_Arguments):
    chat_id: Peer


class History(_Arguments):
    chat_id: Peer
    limit: Limit = 30
    before_id: Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)] = 0


class Search(_Arguments):
    cursor: Cursor | None = None
    query: Query
    chat_id: Peer | None = None
    limit: Limit = 30


class Prepare(_Arguments):
    chat_id: Peer
    # The bot's preview adds a header and must fit Telegram's 4096-character message.
    text: Annotated[str, Field(max_length=PREPARE_UNITS)] = ""
    attachment_id: Digest | None = None
    reply_to: MessageId | None = None
    # Hub path only: a retry with the same request_id returns the first pending send.
    request_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{8,64}$")] | None = None
    # Hub path only: the Office card this message belongs to.
    task_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None

    def edited(self, *, owner: bool, post: bool) -> Prepare:
        """Bind the preview, journal and approval to the same text. A saved edition is already final."""
        text = outgoing_editor.prepare(self.text, channel="telegram_user", markup="markdown",
                                       audience="owner" if owner else "public" if post else "external",
                                       purpose="post" if post else "reply", locked=post)
        return self if text == self.text else Prepare.model_validate({**self.model_dump(), "text": text})

    @model_validator(mode="after")
    def validate_message(self) -> Prepare:
        if self.attachment_id:
            # Telegram counts what the reader sees, the addresses of hidden links are not part of it.
            if (not self.request_id or utf16_len(hidden_links(self.text)[0]) > 1024
                    or utf16_len(self.text) > PREPARE_UNITS):
                raise ValueError("invalid attachment caption")
        elif not self.text.strip() or utf16_len(self.text) > PREPARE_UNITS:
            raise ValueError("invalid text")
        return self


class Status(_Arguments):
    pending_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


MODELS = {"scheduled": Scheduled, "chats": Chats, "history": History, "search": Search, "prepare": Prepare,
          "status": Status, "check": duet_check.CheckSend, "file": duet_file.ReadFile, "upload_part": Upload}
