"""Extract public Telegram evidence without confusing replies with post bodies."""
from __future__ import annotations

from html.parser import HTMLParser


class PublicPosts(HTMLParser):
    """Keep publication bodies and displayed counters in separate fields."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.posts: dict[str, dict[str, object]] = {}
        self.current: dict[str, object] | None = None
        self.stack: list[str] = []
        self.capture: str | None = None
        self.depth = 0
        self.reaction_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        if values.get("data-post"):
            ident = values["data-post"].rsplit("/", 1)[-1]
            if ident in self.posts:
                raise ValueError(f"Duplicate public post {ident}")
            self.current = {"text": "", "views_display": None, "reactions": None}
            self.posts[ident] = self.current
        if tag in {"br", "img", "meta", "link", "input", "hr", "source", "wbr"}:
            if tag == "br" and self.capture == "text":
                self.handle_data("\n")
            return
        self.stack.append(tag)
        if self.current is None or self.capture is not None:
            return
        if "js-message_text" in classes:
            self.capture = "text"
        elif "tgme_widget_message_views" in classes:
            self.capture = "views_display"
            self.current["views_display"] = ""
        elif "tgme_reaction" in classes:
            self.capture = "reaction"
            self.reaction_parts = []
        if self.capture:
            self.depth = len(self.stack)

    def handle_endtag(self, tag: str) -> None:
        if tag not in self.stack:
            return
        while self.stack:
            closing_depth = len(self.stack)
            item = self.stack.pop()
            if self.capture and closing_depth == self.depth:
                if self.capture == "reaction" and self.current is not None:
                    digits = "".join(self.reaction_parts).strip()
                    if not digits.isdecimal():
                        raise ValueError(f"Unrecognized reaction count {digits!r}")
                    self.current["reactions"] = (
                        int(self.current["reactions"] or 0) + int(digits)
                    )
                self.capture = None
            if item == tag:
                break

    def handle_data(self, data: str) -> None:
        if self.current is None or self.capture is None:
            return
        if self.capture == "reaction":
            if not any(char.isalpha() for char in data) and data.strip().isdecimal():
                self.reaction_parts.append(data)
        else:
            self.current[self.capture] = str(self.current[self.capture]) + data


def parse_public_posts(page: str) -> dict[str, dict[str, object]]:
    parser = PublicPosts()
    parser.feed(page)
    return parser.posts
