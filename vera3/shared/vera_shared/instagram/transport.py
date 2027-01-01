"""Private API operations adapted from Stepan 2's InstagrapiTransport."""

from __future__ import annotations

import base64
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


def fields(item: Any, names: tuple[str, ...]) -> dict:
    result = {name: getattr(item, name, None) for name in names}
    for name in {"pk", "id", "user_id"} & result.keys():
        if result[name] is not None:
            result[name] = str(result[name])
    return result


def own_id(client: Any, settings: dict) -> int:
    uid = (settings.get("authorization_data") or {}).get("ds_user_id") or client.user_id
    if not uid:
        raise ValueError("Instagram session has no owner identifier")
    return int(uid)


def shared_post(message: Any) -> dict | None:
    """Чужая публикация, которую переслали: автор, подпись и ссылка уже есть в ответе со списком диалогов."""
    share = getattr(message, "xma_share", None)
    if share is None:
        return None
    try:
        url = urlsplit(getattr(share, "video_url", None) or "")
        host = url.hostname or ""
    except ValueError:  # битый адрес одного сообщения не останавливает приём остальных
        url, host = urlsplit(""), ""
    # Метки отслеживания из адреса и чужие сайты в события не попадают.
    public = url.scheme == "https" and (host == "instagram.com" or host.endswith(".instagram.com"))
    return {
        "author": getattr(share, "header_title_text", None) or "",
        "title": getattr(share, "title", None) or "",
        "url": f"https://{host}{url.path}" if public else "",
    }


def inbox_thread(thread: Any) -> dict:
    return {
        **fields(thread, ("id", "thread_title", "is_group")),
        "users": [fields(u, ("pk", "username")) for u in thread.users],
        # Библиотека отдаёт местное время без зоны, поэтому наружу идёт метка UTC.
        "messages": [
            {**fields(m, ("id", "user_id", "text", "item_type")), "at": m.timestamp.timestamp(),
             "share": shared_post(m)}
            for m in thread.messages
        ],
    }


def execute(client: Any, settings: dict, action: str, args: dict) -> dict:
    if action == "posts":
        posts = client.user_medias_v1(own_id(client, settings), args.get("amount", 3))
        return {
            "posts": [
                fields(p, ("pk", "code", "caption_text", "like_count", "comment_count"))
                for p in posts
            ]
        }
    if action == "comments":
        return {
            "comments": [
                fields(c, ("pk", "text"))
                for c in client.media_comments(args["media_id"], args.get("amount", 20))
            ]
        }
    if action == "reply_comment":
        result = client.media_comment(
            args["media_id"], args["text"], replied_to_comment_id=int(args["comment_id"])
        )
        return fields(result, ("pk", "text"))
    if action == "dialogs":
        return {
            "dialogs": [
                fields(t, ("id", "thread_title"))
                for t in client.direct_threads(amount=args.get("amount", 20))
            ]
        }
    if action == "inbox":
        threads = client.direct_threads(
            amount=args["amount"], thread_message_limit=args["per_thread"]
        )
        return {"owner_id": str(own_id(client, settings)), "threads": [inbox_thread(t) for t in threads]}
    if action == "messages":
        return {
            "messages": [
                fields(m, ("id", "user_id", "text"))
                for m in client.direct_messages(
                    int(args["thread_id"]), amount=args.get("amount", 20)
                )
            ]
        }
    if action == "send_message":
        return fields(
            client.direct_send(args["text"], thread_ids=[int(args["thread_id"])]), ("id",)
        )
    if action == "publish_photo":
        image = base64.b64decode(args["image_base64"], validate=True)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "photo.jpg"
            path.write_bytes(image)
            return fields(client.photo_upload(path, args["caption"]), ("pk", "code"))
    raise ValueError("Unknown Instagram operation")
