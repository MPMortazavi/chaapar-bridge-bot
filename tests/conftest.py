"""Offline fixtures: a fake Telegram Bot API (httpx.MockTransport) and chaapy's AsyncMockBot."""
from __future__ import annotations

import collections
import email.parser
import email.policy
import itertools
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import httpx
import pytest
from chaapar.testing import AsyncMockBot, UpdateFactory

from chaapy_bridge.bridge import Bridge
from chaapy_bridge.config import Config, Pair
from chaapy_bridge.store import Store
from chaapy_bridge.telegram import FILE_FIELDS, TelegramClient

TG_BOT_ID = 999
CH_BOT_ID = 777
TG_CHANNEL, CH_CHANNEL = -1001111, 5001
TG_GROUP, CH_GROUP = -1002222, 5002
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


@dataclass
class TgCall:
    method: str
    params: Dict[str, Any]
    files: Dict[str, Tuple[str, bytes]] = field(default_factory=dict)

    @property
    def text(self) -> Optional[str]:
        return self.params.get("text", self.params.get("caption"))

    @property
    def reply_to(self) -> Optional[int]:
        rp = self.params.get("reply_parameters")
        return rp.get("message_id") if isinstance(rp, dict) else None


def _maybe_json(value: str) -> Any:
    if value[:1] in "{[":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _parse_multipart(request: httpx.Request) -> Tuple[Dict[str, Any], Dict[str, Tuple[str, bytes]]]:
    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(head + request.content)
    params: Dict[str, Any] = {}
    files: Dict[str, Tuple[str, bytes]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename is not None:
            files[name] = (filename, payload)
        else:
            params[name] = _maybe_json(payload.decode("utf-8"))
    return params, files


class FakeTelegram:
    """Answers like the Telegram Bot API and records every call."""

    def __init__(self) -> None:
        self.calls: List[TgCall] = []
        self.files: Dict[str, bytes] = {}
        self.file_sizes: Dict[str, int] = {}
        self.errors: Dict[str, Deque[Tuple[int, str, Dict[str, Any]]]] = collections.defaultdict(collections.deque)
        self.updates: Deque[Any] = collections.deque()
        self.on_empty_updates: Optional[Callable[[], None]] = None
        self.connect_failures = 0
        self.downloads: List[str] = []
        self._ids = itertools.count(100)
        self._file_ids = itertools.count(1)

    # --- helpers for tests ---
    def add_file(self, file_id: str, content: bytes, size: Optional[int] = None) -> None:
        self.files[file_id] = content
        if size is not None:
            self.file_sizes[file_id] = size

    def fail(self, method: str, code: int, description: str = "Bad Request", **parameters: Any) -> None:
        self.errors[method].append((code, description, parameters))

    def calls_of(self, *methods: str) -> List[TgCall]:
        return [c for c in self.calls if c.method in methods]

    @property
    def sends(self) -> List[TgCall]:
        return [c for c in self.calls if c.method.startswith("send")]

    # --- transport ---
    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.connect_failures:
            self.connect_failures -= 1
            raise httpx.ConnectError("boom", request=request)
        path = request.url.path
        if path.startswith("/file/"):
            file_path = path.split("/", 3)[3]
            file_id = file_path.split("/", 1)[1]
            self.downloads.append(file_id)
            return httpx.Response(200, content=self.files.get(file_id, b""))
        method = path.rsplit("/", 1)[1]
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            params, files = _parse_multipart(request)
        else:
            params, files = (json.loads(request.content) if request.content else {}), {}
        self.calls.append(TgCall(method, params, files))
        if self.errors[method]:
            code, desc, parameters = self.errors[method].popleft()
            body: Dict[str, Any] = {"ok": False, "error_code": code, "description": desc}
            if parameters:
                body["parameters"] = parameters
            return httpx.Response(code, json=body)
        return httpx.Response(200, json={"ok": True, "result": self._result(method, params, files)})

    def _message(self, chat_id: Any, **extra: Any) -> Dict[str, Any]:
        return {"message_id": next(self._ids), "chat": {"id": chat_id}, "date": 0, **extra}

    def _result(self, method: str, p: Dict[str, Any], files: Dict[str, Any]) -> Any:
        if method == "getMe":
            return {"id": TG_BOT_ID, "is_bot": True, "username": "bridge_bot"}
        if method == "deleteWebhook":
            return True
        if method == "getUpdates":
            if self.updates:
                return self.updates.popleft()
            if self.on_empty_updates:
                self.on_empty_updates()
            return []
        if method == "getFile":
            fid = p["file_id"]
            size = self.file_sizes.get(fid, len(self.files.get(fid, b"")))
            return {"file_id": fid, "file_unique_id": "u" + fid, "file_size": size, "file_path": f"files/{fid}"}
        if method == "sendMessage":
            return self._message(p["chat_id"], text=p["text"])
        if method == "sendLocation":
            return self._message(p["chat_id"], location={"latitude": p["latitude"], "longitude": p["longitude"]})
        if method in FILE_FIELDS:
            field_name = FILE_FIELDS[method]
            obj = {"file_id": f"tg-sent-{next(self._file_ids)}", "file_unique_id": "x"}
            value: Any = [obj] if method == "sendPhoto" else obj
            return self._message(p["chat_id"], **{field_name: value})
        if method == "sendMediaGroup":
            return [self._message(p["chat_id"]) for _ in p["media"]]
        if method in ("editMessageText", "editMessageCaption"):
            return self._message(p["chat_id"])
        raise AssertionError(f"unexpected Telegram method {method}")


@dataclass
class Env:
    bridge: Bridge
    tg: FakeTelegram
    ch: AsyncMockBot
    store: Store
    factory: UpdateFactory
    sleeps: List[float]
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    # --- Telegram side ---
    def tg_message(self, chat_id: int, message_id: Optional[int] = None, *, user: Optional[Dict[str, Any]] = None,
                   **fields: Any) -> Dict[str, Any]:
        msg: Dict[str, Any] = {"message_id": message_id or next(self._ids), "date": 0,
                               "chat": {"id": chat_id, "type": "channel" if chat_id == TG_CHANNEL else "supergroup"}}
        if chat_id != TG_CHANNEL:
            msg["from"] = user or {"id": 42, "is_bot": False, "first_name": "Ali", "last_name": "Rezaei"}
        msg.update(fields)
        return msg

    async def from_tg(self, msg: Dict[str, Any], *, edited: bool = False) -> None:
        channel = msg["chat"]["id"] == TG_CHANNEL
        key = ("edited_" if edited else "") + ("channel_post" if channel else "message")
        await self.bridge.handle_telegram_update({"update_id": next(self._ids), key: msg})

    # --- Chaapar side ---
    async def from_ch(self, payload: Dict[str, Any]) -> None:
        await self.bridge.dispatcher.feed_raw_update(self.ch, payload)

    def ch_group(self, builder: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        kwargs.setdefault("chat_id", CH_GROUP)
        kwargs.setdefault("chat_type", "group")
        return getattr(self.factory, builder)(*args, **kwargs)

    def ch_channel(self, builder: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        kwargs.setdefault("chat_id", CH_CHANNEL)
        if builder == "text":
            return self.factory.channel_post(*args, **kwargs)
        from chaapar.testing import as_channel_post
        kwargs.setdefault("chat_type", "channel")
        return as_channel_post(getattr(self.factory, builder)(*args, **kwargs))

    def ch_sends(self) -> List[Any]:
        return [c for c in self.ch.calls if c.method in ("sendMessage", "sendPhoto", "sendDocument", "sendVideo",
                                                         "sendVoice", "sendLocation", "sendMediaGroup")]


@pytest.fixture
def env() -> Any:
    fake = FakeTelegram()
    sleeps: List[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    telegram = TelegramClient("123:TEST", transport=httpx.MockTransport(fake.handler), sleep=fake_sleep)
    ch = AsyncMockBot(bot_id=CH_BOT_ID)
    config = Config(telegram_token="123:TEST", chaapar_token=ch.token, pairs=[
        Pair("news", "channel", TG_CHANNEL, CH_CHANNEL),
        Pair("chat", "group", TG_GROUP, CH_GROUP),
    ])
    store = Store(":memory:")
    bridge = Bridge(config, telegram, ch, store)
    bridge.telegram_bot_id = TG_BOT_ID
    factory = UpdateFactory(user_id=55, name="Sara Ahmadi", username="sara",
                            message_ids=ch.next_message_id)
    yield Env(bridge, fake, ch, store, factory, sleeps)
    store.close()
