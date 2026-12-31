"""Same-origin Stepan demo. Only the site's reverse proxy knows the ingress key."""

import json
import os
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from dashboard import stepan_public_broker
from dashboard.stepan_public_role import public_role

router = APIRouter()
_BUSY = "Сейчас много обращений. Попробуйте ещё раз через минуту."
_RETRY = "Сейчас не могу ответить. Попробуйте позже."


@dataclass
class Conversation:
    created: float
    turns: list[dict[str, str]] = field(default_factory=list)
    busy: bool = False


class Demo:
    """All admissions happen before the first await, on one worker event loop."""

    def __init__(self) -> None:
        self.sessions: OrderedDict[str, Conversation] = OrderedDict()
        self.hits: deque[tuple[float, str]] = deque()
        self.active = 0

    async def answer(self, ip: str, message: str, token: str, now: float) -> JSONResponse:
        while self.hits and self.hits[0][0] <= now - 60:
            self.hits.popleft()
        if self.active >= 8 or len(self.hits) >= 120 or sum(k == ip for _, k in self.hits) >= 20:
            return _response(_BUSY, 429)
        self.hits.append((now, ip))
        for key, item in list(self.sessions.items()):
            if not item.busy and item.created <= now - 7200:
                del self.sessions[key]
        session = self.sessions.get(token)
        if session is None:
            if len(self.sessions) >= 500:
                victim = next(k for k, v in self.sessions.items() if not v.busy)
                del self.sessions[victim]
            token = secrets.token_urlsafe(32)
            session = self.sessions[token] = Conversation(now)
        if session.busy:
            return _response(_BUSY, 429, token)
        self.sessions.move_to_end(token)
        session.busy = True
        self.active += 1
        try:
            user = {"role": "user", "content": message[:2000]}
            prompt, model = await public_role()
            messages = [{"role": "system", "content": prompt}, *session.turns, user]
            text = await stepan_public_broker.reply(messages, model)
            if not text.strip():
                return _response(_RETRY, 503, token)
            session.turns.extend([user, {"role": "assistant", "content": text[:2000]}])
            del session.turns[:-24]
            return _response(text[:2000], 200, token)
        except RuntimeError:
            # Never expose provider errors or request contents to the browser or logs.
            return _response(_RETRY, 503, token)
        finally:
            session.busy = False
            self.active -= 1


def _response(reply: str, status: int, token: str = "") -> JSONResponse:
    data = {"reply": reply}
    if token:
        data["session"] = token
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})


_demo = Demo()


@router.post("/demo/chat", include_in_schema=False)
async def demo_chat(request: Request) -> JSONResponse:
    key = os.environ.get("STEPAN_DEMO_INGRESS_KEY", "")
    supplied = request.headers.get("x-stepan-ingress", "")
    if len(key) < 32 or not secrets.compare_digest(key.encode(), supplied.encode()):
        return _response(_RETRY, 404)
    if request.headers.get("origin", "https://stepan2.zapleo.com") != "https://stepan2.zapleo.com":
        return _response(_RETRY, 403)
    if request.headers.get("content-type", "").partition(";")[0].strip() != "application/json":
        return _response(_RETRY, 415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16384:
            return _response(_RETRY, 413)
        body.extend(chunk)
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return _response(_RETRY, 400)
    if not isinstance(data, dict):
        return _response(_RETRY, 400)
    message = data.get("message")
    token = data.get("session")
    if not isinstance(message, str) or not message.strip():
        return _response(_RETRY, 400)
    ip = request.headers.get("x-real-ip", "unknown")
    return await _demo.answer(
        ip, message.strip(), token if isinstance(token, str) else "", time.monotonic()
    )
