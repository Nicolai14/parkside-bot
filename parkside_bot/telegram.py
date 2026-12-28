import logging

import requests

log = logging.getLogger(__name__)
MAX_LEN = 4000


class Telegram:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}"
        self.session = requests.Session()

    def call(self, method: str, http_timeout: int = 30, **params):
        r = self.session.post(f"{self.base}/{method}", json=params, timeout=http_timeout)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"telegram {method}: {data.get('description')}")
        return data["result"]

    def get_updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        params = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", http_timeout=timeout + 10, **params)

    def send(self, chat_id: int, text: str, image: str | None = None) -> None:
        """Send HTML text; an image URL is shown as a small preview thumbnail next to the text."""
        chunks = split(text)
        for i, chunk in enumerate(chunks):
            preview = (
                {"url": image, "prefer_small_media": True, "show_above_text": False}
                if image and i == len(chunks) - 1
                else {"is_disabled": True}
            )
            try:
                self.call(
                    "sendMessage",
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode="HTML",
                    link_preview_options=preview,
                )
            except (RuntimeError, requests.RequestException) as e:
                log.error("send to %s failed: %s", chat_id, e)

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in commands])


def split(text: str) -> list[str]:
    if len(text) <= MAX_LEN:
        return [text]
    chunks, current = [], ""
    for block in text.split("\n\n"):
        if current and len(current) + len(block) + 2 > MAX_LEN:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{block}" if current else block
        while len(current) > MAX_LEN:
            cut = current.rfind("\n", 0, MAX_LEN)
            cut = cut if cut > 0 else MAX_LEN
            chunks.append(current[:cut])
            current = current[cut:].lstrip("\n")
    if current:
        chunks.append(current)
    return chunks
