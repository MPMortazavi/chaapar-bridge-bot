"""A small async client for the Telegram Bot API, built directly on httpx."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple, Union

import httpx

logger = logging.getLogger("chaapy_bridge.telegram")

DEFAULT_API_URL = "https://api.telegram.org"

#: field name of the uploaded file for each send method
FILE_FIELDS = {
    "sendPhoto": "photo",
    "sendVideo": "video",
    "sendDocument": "document",
    "sendAudio": "audio",
    "sendVoice": "voice",
    "sendAnimation": "animation",
}

FileContent = Union[bytes, str]  # bytes = upload, str = file_id


class TelegramError(Exception):
    """The Bot API answered ``ok: false``."""

    def __init__(self, method: str, code: int, description: str,
                 parameters: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(f"{method}: [{code}] {description}")
        self.method = method
        self.code = code
        self.description = description
        self.parameters = parameters or {}

    @property
    def retry_after(self) -> Optional[float]:
        value = self.parameters.get("retry_after")
        try:
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None


class TelegramNetworkError(Exception):
    """The request failed on the network (it may or may not have reached Telegram)."""


def _form_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def reply_parameters(reply_to: Optional[int]) -> Optional[Dict[str, Any]]:
    if not reply_to:
        return None
    return {"message_id": int(reply_to), "allow_sending_without_reply": True}


class TelegramClient:
    """Telegram Bot API client.

    :param proxy: optional ``http://``, ``https://`` or ``socks5://`` proxy URL
        (SOCKS needs the ``socks`` extra).
    :param transport: custom httpx transport (tests use ``httpx.MockTransport``).
    :param max_retries: retries of a request that never reached the server, and of 429s.
    :param max_retry_after: a 429 asking to wait longer than this is raised instead.
    """

    def __init__(
        self,
        token: str,
        *,
        api_url: str = DEFAULT_API_URL,
        proxy: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        timeout: float = 30.0,
        upload_timeout: float = 300.0,
        max_retries: int = 5,
        max_retry_after: float = 300.0,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        token = (token or "").strip()
        if not token:
            raise ValueError("Telegram token is empty")
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout
        self.upload_timeout = upload_timeout
        self.max_retries = max_retries
        self.max_retry_after = max_retry_after
        self._sleep = sleep
        kwargs: Dict[str, Any] = {"timeout": timeout}
        if transport is not None:
            kwargs["transport"] = transport
        elif proxy:
            kwargs["proxy"] = proxy
        self._client = httpx.AsyncClient(**kwargs)

    async def close(self) -> None:
        await self._client.aclose()

    def _url(self, method: str) -> str:
        return f"{self.api_url}/bot{self.token}/{method}"

    # --- core -------------------------------------------------------------------------
    async def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        files: Optional[Dict[str, Tuple[str, bytes]]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        """Call ``method`` and return its ``result``.

        Retries (with backoff) only when the request certainly did not reach the server
        (connect errors) and on 429 (``retry_after``), so a message is never sent twice.
        """
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        attempt = 0
        while True:
            attempt += 1
            try:
                if files:
                    data = {k: _form_value(v) for k, v in clean.items()}
                    upload = {name: (fname, content) for name, (fname, content) in files.items()}
                    response = await self._client.post(self._url(method), data=data, files=upload,
                                                       timeout=timeout or self.upload_timeout)
                else:
                    response = await self._client.post(self._url(method), json=clean,
                                                       timeout=timeout or self.timeout)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
                if attempt > self.max_retries:
                    raise TelegramNetworkError(f"cannot connect to Telegram ({method}): {e}") from e
                delay = min(2 ** attempt, 30)
                logger.warning("Telegram %s: connect failed (%s), retry in %ss", method, e, delay)
                await self._sleep(delay)
                continue
            except httpx.HTTPError as e:
                raise TelegramNetworkError(f"network error calling Telegram {method}: {e}") from e
            try:
                payload = response.json()
            except ValueError:
                payload = {"ok": False, "error_code": response.status_code, "description": response.text[:200]}
            if not isinstance(payload, dict):
                raise TelegramError(method, response.status_code, f"invalid response: {payload!r}"[:200])
            if payload.get("ok"):
                return payload.get("result")
            error = TelegramError(method, int(payload.get("error_code") or response.status_code),
                                  str(payload.get("description") or "error"), payload.get("parameters"))
            if error.code == 429:
                wait = error.retry_after
                if wait is None:
                    try:
                        wait = float(response.headers.get("retry-after", "1"))
                    except ValueError:
                        wait = 1.0
                if attempt <= self.max_retries and wait <= self.max_retry_after:
                    logger.warning("Telegram %s rate limited, sleeping %ss", method, wait)
                    await self._sleep(wait)
                    continue
            raise error

    # --- methods ------------------------------------------------------------------------
    async def get_me(self) -> Dict[str, Any]:
        return await self.call("getMe")

    async def delete_webhook(self) -> Any:
        return await self.call("deleteWebhook", {"drop_pending_updates": False})

    async def get_updates(self, offset: Optional[int], timeout: int,
                          allowed_updates: Sequence[str]) -> List[Dict[str, Any]]:
        params = {"offset": offset, "timeout": timeout, "allowed_updates": list(allowed_updates)}
        return await self.call("getUpdates", params, timeout=self.timeout + timeout) or []

    async def send_message(self, chat_id: int, text: str, *, reply_to: Optional[int] = None,
                           parse_mode: Optional[str] = "HTML") -> Dict[str, Any]:
        params = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode,
                  "reply_parameters": reply_parameters(reply_to)}
        return await self.call("sendMessage", params)

    async def send_file(self, method: str, chat_id: int, content: FileContent, filename: str, *,
                        caption: Optional[str] = None, reply_to: Optional[int] = None,
                        parse_mode: Optional[str] = "HTML") -> Dict[str, Any]:
        """``sendPhoto`` / ``sendVideo`` / ``sendDocument`` / ``sendAudio`` / ``sendVoice`` /
        ``sendAnimation`` with uploaded bytes or an existing Telegram ``file_id``."""
        field = FILE_FIELDS[method]
        params: Dict[str, Any] = {"chat_id": chat_id, "caption": caption or None,
                                  "parse_mode": parse_mode if caption else None,
                                  "reply_parameters": reply_parameters(reply_to)}
        if isinstance(content, str):
            return await self.call(method, {**params, field: content})
        return await self.call(method, params, files={field: (filename, content)})

    async def send_location(self, chat_id: int, latitude: float, longitude: float, *,
                            reply_to: Optional[int] = None) -> Dict[str, Any]:
        params = {"chat_id": chat_id, "latitude": latitude, "longitude": longitude,
                  "reply_parameters": reply_parameters(reply_to)}
        return await self.call("sendLocation", params)

    async def send_media_group(self, chat_id: int, items: Sequence[Tuple[str, bytes, str]], *,
                               caption: Optional[str] = None, reply_to: Optional[int] = None,
                               parse_mode: str = "HTML") -> List[Dict[str, Any]]:
        """``sendMediaGroup`` of 2-10 uploaded ``(type, content, filename)`` items
        (``type`` is ``photo`` or ``video``); ``caption`` goes on the first item."""
        media: List[Dict[str, Any]] = []
        files: Dict[str, Tuple[str, bytes]] = {}
        for i, (kind, content, filename) in enumerate(items):
            name = f"file{i}"
            entry: Dict[str, Any] = {"type": kind, "media": f"attach://{name}"}
            if i == 0 and caption:
                entry["caption"] = caption
                entry["parse_mode"] = parse_mode
            media.append(entry)
            files[name] = (filename, content)
        params = {"chat_id": chat_id, "media": media, "reply_parameters": reply_parameters(reply_to)}
        return await self.call("sendMediaGroup", params, files=files) or []

    async def edit_message_text(self, chat_id: int, message_id: int, text: str,
                                parse_mode: str = "HTML") -> Any:
        return await self.call("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                                                   "text": text, "parse_mode": parse_mode})

    async def edit_message_caption(self, chat_id: int, message_id: int, caption: str,
                                   parse_mode: str = "HTML") -> Any:
        return await self.call("editMessageCaption", {"chat_id": chat_id, "message_id": message_id,
                                                      "caption": caption, "parse_mode": parse_mode})

    async def download(self, file_id: str, max_size: Optional[int] = None) -> bytes:
        """``getFile`` + download of the content (raises :class:`TelegramError` when too big)."""
        info = await self.call("getFile", {"file_id": file_id})
        path = (info or {}).get("file_path")
        if not path:
            raise TelegramError("getFile", 400, "no file_path returned")
        size = info.get("file_size")
        if max_size is not None and isinstance(size, int) and size > max_size:
            raise TelegramError("getFile", 400, f"file is too big ({size} bytes)")
        url = f"{self.api_url}/file/bot{self.token}/{path}"
        attempt = 0
        while True:
            attempt += 1
            try:
                async with self._client.stream("GET", url, timeout=self.upload_timeout) as response:
                    if response.status_code != 200:
                        body = await response.aread()
                        raise TelegramError("downloadFile", response.status_code,
                                            body[:200].decode("utf-8", "replace"))
                    chunks: List[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if max_size is not None and total > max_size:
                            raise TelegramError("downloadFile", 400, "file is too big")
                        chunks.append(chunk)
                    return b"".join(chunks)
            except httpx.TransportError as e:
                # a download is idempotent: retry any transport error, bounded
                if attempt > self.max_retries:
                    raise TelegramNetworkError(f"cannot download a Telegram file: {e}") from e
                await self._sleep(min(2 ** attempt, 30))
