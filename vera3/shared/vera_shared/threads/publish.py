"""Create and publish Threads containers without retrying an uncertain publish."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from vera_shared.threads.api import ThreadsAPI, ThreadsError


def _image(value: Any) -> str:
    if not isinstance(value, str):
        raise ThreadsError("image_url must be a public HTTPS address")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ThreadsError("image_url must be a public HTTPS address")
    return value


async def publish(api: ThreadsAPI, token: str, args: dict[str, Any]) -> dict[str, Any]:
    text, images, reply = args.get("text", ""), args.get("images", []), args.get("reply_to_id")
    if not isinstance(text, str) or not isinstance(images, list):
        raise ThreadsError("text must be a string and images an array")
    images = [_image(image) for image in images]
    if not text and not images:
        raise ThreadsError("Supply text or images")
    if reply is not None and (not isinstance(reply, str) or not reply.isdigit()):
        raise ThreadsError("reply_to_id must be a numeric post ID")
    values: dict[str, Any] = {"text": text, "media_type": "TEXT"}
    if reply:
        values["reply_to_id"] = reply
    if len(images) == 1:
        values.update(media_type="IMAGE", image_url=images[0])
    elif images:
        children = []
        for image in images:
            child = await api.request("POST", "/v1.0/me/threads", token=token,
                                      media_type="IMAGE", image_url=image, is_carousel_item="true")
            children.append(_id(child))
        values.update(media_type="CAROUSEL", children=",".join(children))
    container = _id(await api.request("POST", "/v1.0/me/threads", token=token, **values))
    return await finish(api, token, container)


async def finish(api: ThreadsAPI, token: str, container: str) -> dict[str, Any]:
    if not container.isdigit():
        raise ThreadsError("A numeric container_id is required")
    # Media processing can outlive a hub call. Continue the same container rather than create a duplicate.
    status = await api.request("GET", f"/v1.0/{container}", token=token, fields="status,error_message")
    if status.get("status") == "FINISHED":
        return await api.request("POST", "/v1.0/me/threads_publish", token=token, creation_id=container)
    if status.get("status") == "IN_PROGRESS":
        return {"container_id": container, "status": "IN_PROGRESS", "next_operation": "publish_container",
                "instruction": "Wait for Meta media processing, then publish_container with this container_id"}
    if status.get("status") == "PUBLISHED":
        return {"container_id": container, "status": "PUBLISHED",
                "instruction": "Already published; read own posts to locate the published post"}
    raise ThreadsError("Threads container failed; no publish was attempted")


def _id(body: dict[str, Any]) -> str:
    ident = str(body.get("id", ""))
    if not ident.isdigit():
        raise ThreadsError("Threads returned no container ID")
    return ident
