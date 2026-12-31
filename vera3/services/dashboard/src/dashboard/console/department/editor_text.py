"""Edit new social actions before validation, deduplication and durable storage."""
from __future__ import annotations

from fastapi import HTTPException
from vera_shared import outgoing_editor
from vera_shared.threads.api import ThreadsError
from vera_shared.threads.publish import prepare_text

from dashboard.console.studio_team import state as st


def prepare(tool: str, args: st.Row) -> st.Row:
    try:
        if tool == "editor.text_photo" and isinstance(caption := args.get("caption"), str):
            # The owner's preview and the public post must be the same edition.
            text = outgoing_editor.prepare(caption, channel="telegram_bot", audience="public",
                                           purpose="post", markup="markdown")
            return {**args, "caption": text}
        if tool == "threads.publish" and isinstance(text := args.get("text"), str) and text:
            return {**args, "text": prepare_text(text, reply=bool(args.get("reply_to_id")))}
    except ThreadsError as exc:
        raise HTTPException(422, str(exc)) from None
    except ValueError:
        raise HTTPException(422, "Проверьте подпись и ссылки в тексте выпуска") from None
    return args
