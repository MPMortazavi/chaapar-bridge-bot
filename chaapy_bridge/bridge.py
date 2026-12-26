"""The bridge: relays messages between paired Telegram and Chaapar chats."""
from __future__ import annotations

import asyncio
import collections
import logging
import signal
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Deque, Dict, Hashable, List, Optional, Sequence, Set, Tuple

from chaapar import AsyncBot, Dispatcher, Router
from chaapar.exceptions import BadRequest, ChaaparAPIError, ChaaparError
from chaapar.types import BufferedInputFile, File, InputMediaPhoto, InputMediaVideo, Message

from . import limits, media
from .config import Config, Pair
from .store import CHAAPAR, TELEGRAM, Store
from .telegram import FILE_FIELDS, TelegramClient, TelegramError, TelegramNetworkError
from .text import (
    REASON_DOWNLOAD_FAILED,
    REASON_SEND_FAILED,
    html_header,
    join_lines,
    notice,
    plain_header,
    reason_bad_format,
    reason_too_big,
    reason_too_big_download,
    render_html,
    render_plain,
    split_text,
    utf16_len,
    visible_len,
)

logger = logging.getLogger("chaapy_bridge")

ALLOWED_UPDATES = ("message", "edited_message", "channel_post", "edited_channel_post")
TG_TO_CH = "tg2ch"  # file_id cache directions
CH_TO_TG = "ch2tg"
UNKNOWN_NAME = "کاربر"
#: seconds to wait for the next item of a Telegram album before sending it to Chaapar
ALBUM_DELAY = 1.0


@dataclass
class PendingAlbum:
    """Items of one Telegram album (same ``media_group_id``) waiting to be sent as one Chaapar album."""

    pair: Pair
    messages: List[Dict[str, Any]]
    timer: Optional[asyncio.TimerHandle] = None


@dataclass(frozen=True)
class Sent:
    """One message the bridge created on the target side."""

    message_id: int
    editable: Optional[str] = None  # "text" | "caption" | None
    note: Optional[str] = None


class ChatSequencer:
    """Runs jobs one at a time per key (chat) and concurrently across keys."""

    def __init__(self) -> None:
        self._queues: Dict[Hashable, Deque[Callable[[], Awaitable[Any]]]] = {}
        self._tasks: Set["asyncio.Task[None]"] = set()

    def submit(self, key: Hashable, job: Callable[[], Awaitable[Any]]) -> None:
        queue = self._queues.get(key)
        if queue is not None:
            queue.append(job)
            return
        queue = self._queues[key] = collections.deque([job])
        task = asyncio.ensure_future(self._drain(key, queue))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _drain(self, key: Hashable, queue: Deque[Callable[[], Awaitable[Any]]]) -> None:
        try:
            while queue:
                job = queue.popleft()
                try:
                    await job()
                except Exception:  # noqa: BLE001 - one failing job never stops the chat
                    logger.exception("Unhandled error while relaying (chat %s)", key)
        finally:
            if self._queues.get(key) is queue:
                del self._queues[key]

    async def wait(self) -> None:
        """Wait until every queued job ran (jobs submitted meanwhile included)."""
        while True:
            # a finished task can stay in the set until its done callback runs: wait only for the others
            pending = [task for task in self._tasks if not task.done()]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)


def telegram_sender_name(msg: Dict[str, Any]) -> str:
    chat = msg.get("sender_chat")
    if isinstance(chat, dict) and chat.get("title"):
        return str(chat["title"])
    user = msg.get("from") or {}
    name = " ".join(str(x) for x in (user.get("first_name"), user.get("last_name")) if x).strip()
    if name:
        return name
    if user.get("username"):
        return "@" + str(user["username"])
    return UNKNOWN_NAME


def chaapar_sender_name(message: Message) -> str:
    user = message.from_user
    if user is None:
        return UNKNOWN_NAME
    if user.name:
        return user.name
    if user.username:
        return "@" + user.username
    return UNKNOWN_NAME


class Bridge:
    """Mirrors every pair of ``config.pairs`` in both (or one) direction(s)."""

    def __init__(self, config: Config, telegram: TelegramClient, chaapar: AsyncBot, store: Store, *,
                 polling_timeout: int = 25, album_delay: float = ALBUM_DELAY) -> None:
        self.config = config
        self.telegram = telegram
        self.chaapar = chaapar
        self.store = store
        self.polling_timeout = polling_timeout
        self.telegram_bot_id: Optional[int] = None
        self._sequencer = ChatSequencer()
        self._seen_groups: "collections.OrderedDict[Tuple[int, str], None]" = collections.OrderedDict()
        self.album_delay = album_delay
        self._albums: Dict[Tuple[int, str], PendingAlbum] = {}
        self._stop = asyncio.Event()
        self.dispatcher = self._build_dispatcher()

    # =================================================================================
    # running
    # =================================================================================
    def _build_dispatcher(self) -> Dispatcher:
        dp = Dispatcher()
        router = Router(name="chaapy-bridge")

        @router.message()
        async def on_message(message: Message) -> None:
            await self.handle_chaapar_message(message)

        @router.channel_post()
        async def on_channel_post(message: Message) -> None:
            await self.handle_chaapar_message(message)

        dp.include_router(router)
        return dp

    async def prepare(self) -> None:
        """``getMe`` on Telegram (own id for the loop guard) and remove a stale webhook."""
        me = await self.telegram.get_me()
        self.telegram_bot_id = int(me["id"])
        logger.info("Telegram bot @%s (id=%s)", me.get("username"), self.telegram_bot_id)
        await self.telegram.delete_webhook()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Poll both sides until stopped (SIGINT/SIGTERM) or one side fails fatally."""
        await self.prepare()
        loop = asyncio.get_running_loop()
        installed = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop)
                installed.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):  # pragma: no cover - Windows
                pass
        try:
            await self._run_pollers()
        finally:
            for sig in installed:
                loop.remove_signal_handler(sig)

    async def _run_pollers(self) -> None:
        chaapar_task = asyncio.ensure_future(self.dispatcher.start_polling(
            self.chaapar, polling_timeout=min(self.polling_timeout, 25), close_bot_session=False))
        telegram_task = asyncio.ensure_future(self.poll_telegram())
        stop_task = asyncio.ensure_future(self._stop.wait())
        await asyncio.wait({chaapar_task, telegram_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        self._stop.set()
        await self.dispatcher.stop_polling()
        telegram_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(chaapar_task), timeout=10)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - reported below
            chaapar_task.cancel()
        await asyncio.gather(chaapar_task, telegram_task, stop_task, return_exceptions=True)
        await self.flush_albums()  # albums still waiting for their last item
        for task in (chaapar_task, telegram_task):
            if not task.cancelled() and task.exception() is not None:
                raise task.exception()  # type: ignore[misc]

    async def poll_telegram(self) -> None:
        """Long-poll Telegram; updates of one chat are relayed in order."""
        offset: Optional[int] = None
        backoff = 1.0
        while not self._stop.is_set():
            try:
                updates = await self.telegram.get_updates(offset, self.polling_timeout, ALLOWED_UPDATES)
                backoff = 1.0
            except TelegramError as e:
                if e.code in (401, 404):
                    raise  # invalid token: fatal
                logger.error("Telegram getUpdates failed: %s (retry in %.0fs)", e, backoff)
                await self._pause(backoff)
                backoff = min(backoff * 2, 60)
                continue
            except TelegramNetworkError as e:
                logger.error("Telegram getUpdates failed: %s (retry in %.0fs)", e, backoff)
                await self._pause(backoff)
                backoff = min(backoff * 2, 60)
                continue
            for update in updates:
                update_id = update.get("update_id")
                if isinstance(update_id, int) and not isinstance(update_id, bool):
                    offset = update_id + 1
                self._sequencer.submit(self._telegram_key(update),
                                       lambda u=update: self.handle_telegram_update(u))

    async def _pause(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    @staticmethod
    def _telegram_key(update: Dict[str, Any]) -> Hashable:
        for key in ALLOWED_UPDATES:
            msg = update.get(key)
            if isinstance(msg, dict):
                return ("tg", (msg.get("chat") or {}).get("id"))
        return ("tg", None)

    async def wait_idle(self) -> None:
        """Wait until every queued Telegram update is processed, pending albums included (tests, shutdown)."""
        await self.flush_albums()

    async def flush_albums(self) -> None:
        """Send every album still waiting for more items, then wait until the queue is empty."""
        for key in list(self._albums):
            self._submit_album_flush(key)
        await self._sequencer.wait()

    # =================================================================================
    # Telegram -> Chaapar
    # =================================================================================
    async def handle_telegram_update(self, update: Dict[str, Any]) -> None:
        for key, edited in (("message", False), ("channel_post", False),
                            ("edited_message", True), ("edited_channel_post", True)):
            msg = update.get(key)
            if isinstance(msg, dict):
                try:
                    await self._from_telegram(msg, edited)
                except Exception:  # noqa: BLE001 - never let one message kill the loop
                    logger.exception("Failed to relay Telegram update %s", update.get("update_id"))
                return

    async def _from_telegram(self, msg: Dict[str, Any], edited: bool) -> None:
        chat_id = (msg.get("chat") or {}).get("id")
        message_id = msg.get("message_id")
        pair = self.config.by_telegram.get(chat_id) if isinstance(chat_id, int) else None
        if pair is None or not pair.to_chaapar or not isinstance(message_id, int):
            return
        if self._is_own_telegram(msg) or self.store.is_mirror(TELEGRAM, chat_id, message_id):
            return  # loop guard
        if edited:
            if not self._edit_pending_album(chat_id, msg):
                await self._edit_on_chaapar(pair, msg)
            return
        group = msg.get("media_group_id")
        album_key = (chat_id, str(group)) if group else None
        # keep the chat's order: an album still waiting for items goes out before anything newer
        await self._flush_albums_of(chat_id, keep=album_key)
        if self.store.is_relayed(TELEGRAM, chat_id, message_id):
            return  # duplicate delivery
        if isinstance(msg.get("pinned_message"), dict):
            await self._pin_on_chaapar(pair, msg["pinned_message"])
            return
        if album_key is not None and self._album_file(msg) is not None:
            self._buffer_album(album_key, pair, msg)
            return
        await self._relay_and_link(pair, msg)

    async def _relay_and_link(self, pair: Pair, msg: Dict[str, Any], prefetched: Optional[bytes] = None) -> None:
        sent = await self._relay_to_chaapar(pair, msg, prefetched)
        self._link_telegram(pair, msg, sent)

    def _link_telegram(self, pair: Pair, msg: Dict[str, Any], sent: Sequence[Sent]) -> None:
        for item in sent:
            self.store.add_link(TELEGRAM, pair.telegram_chat_id, int(msg["message_id"]), pair.chaapar_chat_id,
                                item.message_id, item.editable, item.note)

    async def _pin_on_chaapar(self, pair: Pair, pinned: Dict[str, Any]) -> None:
        """A Telegram "message pinned" service message: pin the mirrored copy on Chaapar."""
        target = pinned.get("message_id")
        if not isinstance(target, int) or isinstance(target, bool):
            return
        mirrored = self.store.chaapar_for(pair.telegram_chat_id, target)
        if mirrored is None:
            logger.debug("Pinned Telegram message %s has no Chaapar copy", target)
            return
        try:
            await self.chaapar.pin_chat_message(pair.chaapar_chat_id, mirrored)
        except ChaaparAPIError as e:
            logger.warning("Cannot pin Chaapar message %s: %s", mirrored, e)

    # --- albums ---------------------------------------------------------------------
    @staticmethod
    def _album_file(msg: Dict[str, Any]) -> Optional[media.TelegramFile]:
        """The photo / video of an album item that can go into a Chaapar album, else ``None``."""
        content = media.telegram_content(msg)
        if isinstance(content, media.TelegramFile) and content.kind in media.ALBUM_KINDS:
            return content
        return None

    def _buffer_album(self, key: Tuple[int, str], pair: Pair, msg: Dict[str, Any]) -> None:
        album = self._albums.get(key)
        if album is None:
            album = self._albums[key] = PendingAlbum(pair, [])
        if any(m.get("message_id") == msg.get("message_id") for m in album.messages):
            return  # duplicate delivery of a waiting item
        album.messages.append(msg)
        if album.timer is not None:
            album.timer.cancel()
            album.timer = None
        if len(album.messages) >= limits.CHAAPAR_ALBUM_MAX:
            self._submit_album_flush(key)  # Telegram albums have at most 10 items: nothing more will come
            return
        album.timer = asyncio.get_running_loop().call_later(self.album_delay, self._submit_album_flush, key)

    def _submit_album_flush(self, key: Tuple[int, str]) -> None:
        album = self._albums.get(key)
        if album is not None and album.timer is not None:
            album.timer.cancel()
            album.timer = None
        self._sequencer.submit(("tg", key[0]), lambda: self._flush_album(key))

    def _edit_pending_album(self, chat_id: int, msg: Dict[str, Any]) -> bool:
        """An edit of an item that is still waiting: send the edited version instead."""
        for (chat, _), album in self._albums.items():
            if chat != chat_id:
                continue
            for i, item in enumerate(album.messages):
                if item.get("message_id") == msg.get("message_id"):
                    album.messages[i] = msg
                    return True
        return False

    async def _flush_albums_of(self, chat_id: int, keep: Optional[Tuple[int, str]] = None) -> None:
        for key in [k for k in self._albums if k[0] == chat_id and k != keep]:
            await self._flush_album(key)

    async def _flush_album(self, key: Tuple[int, str]) -> None:
        album = self._albums.pop(key, None)
        if album is None:
            return  # already sent
        if album.timer is not None:
            album.timer.cancel()
        messages = sorted(album.messages, key=lambda m: int(m["message_id"]))
        messages = [m for m in messages
                    if not self.store.is_relayed(TELEGRAM, album.pair.telegram_chat_id, int(m["message_id"]))]
        try:
            await self._album_to_chaapar(album.pair, messages)
        except Exception:  # noqa: BLE001 - never let one album kill the loop
            logger.exception("Failed to relay Telegram album %s", key[1])

    async def _album_to_chaapar(self, pair: Pair, messages: List[Dict[str, Any]]) -> None:
        """Send a Telegram album as one Chaapar album (sendMediaGroup); per item when that is not possible."""
        prepared: List[Tuple[Dict[str, Any], media.TelegramFile, Any]] = []
        failed: List[Tuple[Dict[str, Any], media.TelegramFile, str]] = []
        others: List[Dict[str, Any]] = []
        for msg in messages:
            file = self._album_file(msg)
            if file is None:
                others.append(msg)
                continue
            value, reason = await self._prepare_upload(file)
            if reason is None:
                prepared.append((msg, file, value))
            else:
                failed.append((msg, file, reason))
        if len(prepared) >= limits.CHAAPAR_ALBUM_MIN and await self._send_chaapar_album(pair, prepared):
            # items that could not be sent (too big, wrong format...) get a short notice each
            name = telegram_sender_name(messages[0]) if pair.is_group else None
            for msg, file, reason in failed:
                note = notice(file.label, reason)
                result = await self.chaapar.send_message(pair.chaapar_chat_id,
                                                         render_plain(name, "", limits.CHAAPAR_TEXT_MAX, note=note))
                self._link_telegram(pair, msg, [Sent(result.message_id)])
            for msg in others:
                await self._relay_and_link(pair, msg)
            return
        # fewer than two sendable items or the album was refused: one message per item, in order
        downloaded = {file.file_id: value for _, file, value in prepared if isinstance(value, bytes)}
        for msg in messages:
            file = self._album_file(msg)
            await self._relay_and_link(pair, msg, downloaded.get(file.file_id) if file is not None else None)

    async def _send_chaapar_album(self, pair: Pair, prepared: List[Tuple[Dict[str, Any], media.TelegramFile, Any]],
                                  ) -> bool:
        first = prepared[0][0]
        name = telegram_sender_name(first) if pair.is_group else None
        captions = list(dict.fromkeys(m["caption"] for m, _, _ in prepared if m.get("caption")))
        caption = render_plain(name, "\n".join(captions), limits.CHAAPAR_TEXT_MAX) or None
        items = []
        for _, file, value in prepared:
            content = value if isinstance(value, File) else BufferedInputFile(value, file.filename)
            items.append(InputMediaPhoto(content) if file.kind == media.PHOTO else InputMediaVideo(content))
        try:
            result = await self.chaapar.send_media_group(pair.chaapar_chat_id, items, caption=caption,
                                                         reply_to=self._chaapar_reply_to(pair, first))
        except ChaaparAPIError as e:
            logger.info("Chaapar sendMediaGroup failed (%s); sending the items one by one", e)
            return False
        album = result[0] if isinstance(result, list) and result else None
        if not isinstance(album, Message):
            logger.warning("Unexpected sendMediaGroup result: %r", result)
            return True  # the album was sent; there is just nothing to link
        # one Chaapar message for the whole album: its caption is editable from the one captioned item
        carrier = next((m for m, _, _ in prepared if m.get("caption")), first)
        for msg, _, _ in prepared:
            editable = "caption" if msg is carrier and len(captions) <= 1 else None
            self._link_telegram(pair, msg, [Sent(album.message_id, editable)])
        sent_items = album.media or []
        if len(sent_items) == len(prepared):
            for (_, file, _), item in zip(prepared, sent_items):
                self.store.cache_file(TG_TO_CH, file.unique_id, file.chaapar_method, getattr(item, "file_id", None))
        return True

    def _is_own_telegram(self, msg: Dict[str, Any]) -> bool:
        if self.telegram_bot_id is None:
            return False
        for key in ("from", "via_bot"):
            user = msg.get(key)
            if isinstance(user, dict) and user.get("id") == self.telegram_bot_id:
                return True
        return False

    def _telegram_name(self, pair: Pair, msg: Dict[str, Any]) -> Optional[str]:
        if not pair.is_group:
            return None
        group = msg.get("media_group_id")
        if group:
            key = (int(msg["chat"]["id"]), str(group))
            first = key not in self._seen_groups
            self._seen_groups[key] = None
            self._seen_groups.move_to_end(key)
            while len(self._seen_groups) > 1000:
                self._seen_groups.popitem(last=False)
            if not first and not msg.get("caption"):
                return None  # the sender line is on the first item of the album
        return telegram_sender_name(msg)

    def _chaapar_reply_to(self, pair: Pair, msg: Dict[str, Any]) -> Optional[int]:
        reply = msg.get("reply_to_message")
        if not isinstance(reply, dict) or reply.get("forum_topic_created") or not reply.get("message_id"):
            return None
        return self.store.chaapar_for(pair.telegram_chat_id, int(reply["message_id"]))

    async def _relay_to_chaapar(self, pair: Pair, msg: Dict[str, Any], prefetched: Optional[bytes] = None,
                                ) -> List[Sent]:
        chat = pair.chaapar_chat_id
        name = self._telegram_name(pair, msg)
        reply_to = self._chaapar_reply_to(pair, msg)
        body = msg.get("text") or msg.get("caption") or ""

        if msg.get("text"):
            chunks = split_text(join_lines(plain_header(name), msg["text"]), limits.CHAAPAR_TEXT_MAX)
            sent: List[Sent] = []
            for i, chunk in enumerate(chunks):
                result = await self.chaapar.send_message(chat, chunk, reply_to=reply_to if i == 0 else None)
                # a text split over several messages cannot be edited as a whole
                sent.append(Sent(result.message_id, "text" if len(chunks) == 1 else None))
            return sent

        content = media.telegram_content(msg)
        if content is None:
            logger.debug("Skipping Telegram message %s without relayable content", msg.get("message_id"))
            return []
        if isinstance(content, media.TelegramLocation):
            caption = render_plain(name, join_lines(content.title, body), limits.CHAAPAR_TEXT_MAX) or None
            try:
                result = await self.chaapar.send_location(chat, content.latitude, content.longitude, caption=caption,
                                                          reply_to=reply_to)
                return [Sent(result.message_id)]  # live location updates are not mirrored
            except BadRequest as e:
                logger.warning("Chaapar rejected a location: %s; sending it as text", e)
                content = media.location_text(content.latitude, content.longitude, content.title)
        if isinstance(content, str):
            text = render_plain(name, join_lines(content, body), limits.CHAAPAR_TEXT_MAX)
            result = await self.chaapar.send_message(chat, text, reply_to=reply_to)
            return [Sent(result.message_id)]

        caption = render_plain(name, body, limits.CHAAPAR_TEXT_MAX) or None
        result, reason = await self._upload_to_chaapar(content, chat, caption, reply_to, prefetched)
        if result is not None:
            return [Sent(result.message_id, "caption")]
        note = notice(content.label, reason or REASON_SEND_FAILED)
        text = render_plain(name, body, limits.CHAAPAR_TEXT_MAX, note=note)
        result = await self.chaapar.send_message(chat, text, reply_to=reply_to)
        return [Sent(result.message_id, "text", note)]

    async def _prepare_upload(self, file: media.TelegramFile, prefetched: Optional[bytes] = None,
                              ) -> Tuple[Any, Optional[str]]:
        """Check the limits and get what to send: a cached Chaapar :class:`File`, the downloaded
        bytes, or ``(None, reason)`` when the file cannot be sent."""
        if file.extension not in limits.chaapar_extensions(file.kind):
            return None, reason_bad_format(file.extension)
        limit = limits.chaapar_limit(file.kind, file.extension)
        if prefetched is None:
            if file.size is not None and file.size > limits.TELEGRAM_DOWNLOAD_MAX:
                return None, reason_too_big_download(limits.human_size(limits.TELEGRAM_DOWNLOAD_MAX))
            if file.size is not None and file.size > limit:
                return None, reason_too_big(limits.human_size(file.size), limits.human_size(limit), "چاپار")
            cached = self.store.cached_file(TG_TO_CH, file.unique_id, file.chaapar_method)
            if cached:
                return File(file_id=cached), None
            try:
                prefetched = await self.telegram.download(file.file_id, max_size=limits.TELEGRAM_DOWNLOAD_MAX)
            except TelegramError as e:
                logger.warning("Cannot download Telegram file %s: %s", file.file_id, e)
                if "too big" in e.description.lower():
                    return None, reason_too_big_download(limits.human_size(limits.TELEGRAM_DOWNLOAD_MAX))
                return None, REASON_DOWNLOAD_FAILED
            except TelegramNetworkError as e:
                logger.warning("Cannot download Telegram file %s: %s", file.file_id, e)
                return None, REASON_DOWNLOAD_FAILED
        if len(prefetched) > limit:
            return None, reason_too_big(limits.human_size(len(prefetched)), limits.human_size(limit), "چاپار")
        return prefetched, None

    async def _upload_to_chaapar(self, file: media.TelegramFile, chat: int, caption: Optional[str],
                                 reply_to: Optional[int], prefetched: Optional[bytes] = None,
                                 ) -> Tuple[Optional[Message], Optional[str]]:
        """Send a Telegram file to Chaapar. Returns ``(message, None)`` or ``(None, reason)``."""
        value, reason = await self._prepare_upload(file, prefetched)
        if reason is not None:
            return None, reason
        method = file.chaapar_method
        if isinstance(value, File):
            try:
                return await self._chaapar_send_file(method, chat, value, file, caption, reply_to), None
            except ChaaparAPIError as e:
                logger.info("Cached Chaapar file_id failed (%s); uploading again", e)
                self.store.forget_file(TG_TO_CH, file.unique_id, method)
                value, reason = await self._prepare_upload(file)
                if reason is not None:
                    return None, reason
        try:
            result = await self._chaapar_send_file(method, chat, value, file, caption, reply_to)
        except BadRequest as e:
            if method in (media.VIDEO, media.VOICE, media.AUDIO) and self._fits_as_document(file, value):
                # e.g. content the server does not accept as a video or voice: send it as a plain file
                logger.info("Chaapar rejected %s as %s (%s); sending it as a document", file.filename, method, e)
                method = media.DOCUMENT
                try:
                    result = await self._chaapar_send_file(method, chat, value, file, caption, reply_to)
                except BadRequest as e2:
                    logger.warning("Chaapar rejected %s: %s", file.filename, e2)
                    return None, REASON_SEND_FAILED
            else:
                logger.warning("Chaapar rejected %s: %s", file.filename, e)
                return None, REASON_SEND_FAILED
        sent_file = result.file
        self.store.cache_file(TG_TO_CH, file.unique_id, method, getattr(sent_file, "file_id", None))
        return result, None

    @staticmethod
    def _fits_as_document(file: media.TelegramFile, content: Any) -> bool:
        return (isinstance(content, (bytes, bytearray)) and file.extension in limits.CHAAPAR_DOCUMENT_EXTENSIONS
                and len(content) <= limits.chaapar_document_limit(file.extension))

    async def _chaapar_send_file(self, method: str, chat: int, content: Any, file: media.TelegramFile,
                                 caption: Optional[str], reply_to: Optional[int]) -> Message:
        if method == media.PHOTO:
            return await self.chaapar.send_photo(chat, content, caption=caption, reply_to=reply_to)
        if method == media.VIDEO:
            return await self.chaapar.send_video(chat, content, document_name=file.filename, caption=caption,
                                                 reply_to=reply_to)
        if method in (media.VOICE, media.AUDIO):
            # a positive duration makes a voice message; without it Chaapar stores an audio file
            duration = file.duration if method == media.VOICE else None
            return await self.chaapar.send_voice(chat, content, duration=duration, document_name=file.filename,
                                                 caption=caption, reply_to=reply_to)
        return await self.chaapar.send_document(chat, content, document_name=file.filename, caption=caption,
                                                reply_to=reply_to)

    async def _edit_on_chaapar(self, pair: Pair, msg: Dict[str, Any]) -> None:
        target = self.store.edit_target(TELEGRAM, pair.telegram_chat_id, int(msg["message_id"]))
        if target is None:
            return  # never relayed, not editable (location, split text) or a live location update
        body = msg.get("text") or msg.get("caption") or ""
        name = telegram_sender_name(msg) if pair.is_group else None
        text = render_plain(name, body, limits.CHAAPAR_TEXT_MAX, note=target.note)
        if not text.strip():
            return  # Chaapar cannot set an empty text
        try:
            await self.chaapar.edit_message(target.chat_id, target.message_id, text)
        except ChaaparAPIError as e:
            logger.warning("Cannot edit Chaapar message %s: %s", target.message_id, e)

    # =================================================================================
    # Chaapar -> Telegram
    # =================================================================================
    async def handle_chaapar_message(self, message: Message) -> None:
        try:
            await self._from_chaapar(message)
        except Exception:  # noqa: BLE001 - never let one message kill the loop
            logger.exception("Failed to relay Chaapar message %s", getattr(message, "message_id", "?"))

    async def _from_chaapar(self, message: Message) -> None:
        chat_id = message.chat.id
        pair = self.config.by_chaapar.get(chat_id)
        if pair is None or not pair.to_telegram:
            return
        if message.from_user is not None and message.from_user.id == self.chaapar.id:
            return  # loop guard (the server already hides the bot's own messages)
        if self.store.is_mirror(CHAAPAR, chat_id, message.message_id):
            return
        relayed = self.store.is_relayed(CHAAPAR, chat_id, message.message_id)
        if message.edited_at:
            # not documented by the Chaapar Bot API; handled only if the server sends it
            if relayed:
                await self._edit_on_telegram(pair, message)
            return
        if relayed:
            return
        sent = await self._relay_to_telegram(pair, message)
        for item in sent:
            self.store.add_link(CHAAPAR, pair.telegram_chat_id, item.message_id, chat_id, message.message_id,
                                item.editable, item.note)

    async def _relay_to_telegram(self, pair: Pair, message: Message) -> List[Sent]:
        chat = pair.telegram_chat_id
        name = chaapar_sender_name(message) if pair.is_group else None
        reply_to = self.store.telegram_for(message.chat.id, message.reply_to) if message.reply_to else None
        body = message.caption or message.text or ""

        if message.media:
            return await self._album_to_telegram(chat, message.media, name, body, reply_to)
        if message.photo_file is not None:
            file: File = message.photo_file
            method = media.chaapar_method("photo", file.mime_type)
            return await self._file_to_telegram(chat, method, file, name, body, reply_to)
        file_obj = message.video or message.voice or message.audio or message.document_file
        if file_obj is not None:
            kind = ("video" if message.video is not None else "voice" if message.voice is not None
                    else "audio" if message.audio is not None else message.media_type)
            method = media.chaapar_method(kind, file_obj.mime_type)
            if message.document_name and not file_obj.file_name:
                file_obj.file_name = message.document_name
            return await self._file_to_telegram(chat, method, file_obj, name, body, reply_to)
        if message.location is not None:
            sent: List[Sent] = []
            if name or body:
                head = await self.telegram.send_message(chat, render_html(name, body or "📍", limits.TELEGRAM_TEXT_MAX),
                                                        reply_to=reply_to)
                sent.append(Sent(int(head["message_id"])))
                reply_to = None
            loc = await self.telegram.send_location(chat, message.location.lat, message.location.lng,
                                                    reply_to=reply_to)
            sent.append(Sent(int(loc["message_id"])))
            return sent
        if body:
            return await self._text_to_telegram(chat, name, body, reply_to)
        logger.debug("Skipping Chaapar message %s without relayable content", message.message_id)
        return []

    async def _text_to_telegram(self, chat: int, name: Optional[str], body: str,
                                reply_to: Optional[int]) -> List[Sent]:
        head_len = utf16_len(plain_header(name)) + 1 if name else 0
        chunks = split_text(body, limits.TELEGRAM_TEXT_MAX - head_len)
        sent: List[Sent] = []
        for i, chunk in enumerate(chunks):
            text = render_html(name if i == 0 else None, chunk, limits.TELEGRAM_TEXT_MAX)
            result = await self.telegram.send_message(chat, text, reply_to=reply_to if i == 0 else None)
            sent.append(Sent(int(result["message_id"]), "text" if len(chunks) == 1 else None))
        return sent

    async def _notice_to_telegram(self, chat: int, name: Optional[str], label: str, reason: str, body: str,
                                  reply_to: Optional[int]) -> Sent:
        note = notice(label, reason)
        result = await self.telegram.send_message(chat, render_html(name, body, limits.TELEGRAM_TEXT_MAX, note=note),
                                                  reply_to=reply_to)
        return Sent(int(result["message_id"]), "text", note)

    def _caption_fits(self, name: Optional[str], body: str) -> bool:
        return visible_len(name, body) <= limits.TELEGRAM_CAPTION_MAX

    async def _file_to_telegram(self, chat: int, method: str, file: File, name: Optional[str], body: str,
                                reply_to: Optional[int]) -> List[Sent]:
        fits = self._caption_fits(name, body)
        caption = render_html(name, body, limits.TELEGRAM_CAPTION_MAX) if fits else None
        result, reason = await self._upload_to_telegram(chat, method, file, caption, reply_to)
        if result is None:
            label = media.TELEGRAM_LABELS[method]
            return [await self._notice_to_telegram(chat, name, label, reason or REASON_SEND_FAILED, body, reply_to)]
        sent = [Sent(int(result["message_id"]), "caption" if fits else None)]
        if not fits:  # Telegram captions are limited to 1024 characters: send the text after the file
            sent.extend(await self._text_to_telegram(chat, name, body, None))
        return sent

    async def _upload_to_telegram(self, chat: int, method: str, file: File, caption: Optional[str],
                                  reply_to: Optional[int], content: Optional[bytes] = None,
                                  ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Send a Chaapar file to Telegram. Returns ``(message, None)`` or ``(None, reason)``."""
        limit = media.telegram_upload_limit(method)
        size = len(content) if content is not None else file.file_size
        if size is not None and size > limit:
            return None, reason_too_big(limits.human_size(size), limits.human_size(limit), "تلگرام")
        filename = media.chaapar_file_name(method, file.file_name, file.mime_type)

        cached = self.store.cached_file(CH_TO_TG, file.file_unique_id, method)
        if cached and content is None:
            try:
                return await self.telegram.send_file(method, chat, cached, filename, caption=caption,
                                                     reply_to=reply_to), None
            except TelegramError as e:
                if e.code not in (400, 413):
                    raise
                logger.info("Cached Telegram file_id failed (%s); uploading again", e)
                self.store.forget_file(CH_TO_TG, file.file_unique_id, method)

        if content is None:
            try:
                content = await self.chaapar.download(file)
            except ChaaparError as e:
                logger.warning("Cannot download Chaapar file %s: %s", file.file_id, e)
                return None, REASON_DOWNLOAD_FAILED
            if len(content) > limit:
                return None, reason_too_big(limits.human_size(len(content)), limits.human_size(limit), "تلگرام")

        used = method
        try:
            result = await self.telegram.send_file(method, chat, content, filename, caption=caption,
                                                   reply_to=reply_to)
        except TelegramError as e:
            if e.code not in (400, 413):
                raise
            if method == "sendDocument" or e.code == 413:
                logger.warning("Telegram rejected %s: %s", filename, e)
                return None, REASON_SEND_FAILED
            # e.g. a voice that is not OGG/Opus or a photo with odd dimensions: send it as a file
            logger.info("Telegram %s failed (%s); sending as a document", method, e)
            used = "sendDocument"
            try:
                result = await self.telegram.send_file(used, chat, content, filename, caption=caption,
                                                       reply_to=reply_to)
            except TelegramError as e2:
                if e2.code not in (400, 413):
                    raise
                logger.warning("Telegram rejected %s: %s", filename, e2)
                return None, REASON_SEND_FAILED
        self.store.cache_file(CH_TO_TG, file.file_unique_id, used, _telegram_file_id(result, used))
        return result, None

    async def _album_to_telegram(self, chat: int, items: Sequence[File], name: Optional[str], body: str,
                                 reply_to: Optional[int]) -> List[Sent]:
        fits = self._caption_fits(name, body)
        caption: Optional[str] = render_html(name, body, limits.TELEGRAM_CAPTION_MAX) if fits else None
        if not caption:
            caption = None
        pending_caption = fits  # the caption still has to be attached to the first sent item
        sent: List[Sent] = []

        # (method, item, content) in album order; visuals are downloaded up front for sendMediaGroup
        plan: List[Tuple[str, File, Optional[bytes]]] = []
        for item in items:
            method = media.chaapar_method(getattr(item, "type", None), item.mime_type)
            plan.append((method, item, None))

        async def notice_for(method: str, reason: str) -> None:
            label = media.TELEGRAM_LABELS[method]
            result = await self.telegram.send_message(
                chat, render_html(name, "", limits.TELEGRAM_TEXT_MAX, note=notice(label, reason)))
            sent.append(Sent(int(result["message_id"])))

        async def send_single(method: str, item: File, content: Optional[bytes]) -> None:
            nonlocal pending_caption, reply_to
            use_caption = caption if pending_caption else None
            result, reason = await self._upload_to_telegram(chat, method, item, use_caption, reply_to, content)
            if result is None:
                await notice_for(method, reason or REASON_SEND_FAILED)
                return
            sent.append(Sent(int(result["message_id"]), "caption" if pending_caption else None))
            pending_caption = False
            reply_to = None

        i = 0
        while i < len(plan):
            method, item, _ = plan[i]
            if method not in ("sendPhoto", "sendVideo"):
                await send_single(method, item, None)
                i += 1
                continue
            # a run of consecutive photos/videos -> media groups of up to 10
            run: List[Tuple[str, File]] = []
            while i < len(plan) and plan[i][0] in ("sendPhoto", "sendVideo") and len(run) < limits.TELEGRAM_ALBUM_MAX:
                run.append((plan[i][0], plan[i][1]))
                i += 1
            ready: List[Tuple[str, File, bytes]] = []
            for m, it in run:
                limit = media.telegram_upload_limit(m)
                if it.file_size is not None and it.file_size > limit:
                    await notice_for(m, reason_too_big(limits.human_size(it.file_size), limits.human_size(limit),
                                                       "تلگرام"))
                    continue
                try:
                    data = await self.chaapar.download(it)
                except ChaaparError as e:
                    logger.warning("Cannot download Chaapar album item %s: %s", it.file_id, e)
                    await notice_for(m, REASON_DOWNLOAD_FAILED)
                    continue
                if len(data) > limit:
                    await notice_for(m, reason_too_big(limits.human_size(len(data)), limits.human_size(limit),
                                                       "تلگرام"))
                    continue
                ready.append((m, it, data))
            if len(ready) == 1:
                await send_single(ready[0][0], ready[0][1], ready[0][2])
            elif ready:
                group = [("photo" if m == "sendPhoto" else "video", data,
                          media.chaapar_file_name(m, it.file_name, it.mime_type)) for m, it, data in ready]
                try:
                    results = await self.telegram.send_media_group(
                        chat, group, caption=caption if pending_caption else None, reply_to=reply_to)
                except TelegramError as e:
                    if e.code not in (400, 413):
                        raise
                    logger.info("sendMediaGroup failed (%s); sending the items one by one", e)
                    for m, it, data in ready:
                        await send_single(m, it, data)
                else:
                    for n, res in enumerate(results):
                        sent.append(Sent(int(res["message_id"]), "caption" if n == 0 and pending_caption else None))
                    if results:
                        pending_caption = False
                        reply_to = None

        if (pending_caption or not fits) and body:
            # the caption is too long for Telegram, or no item could carry it
            sent.extend(await self._text_to_telegram(chat, name, body, reply_to))
        return sent

    async def _edit_on_telegram(self, pair: Pair, message: Message) -> None:
        target = self.store.edit_target(CHAAPAR, message.chat.id, message.message_id)
        if target is None:
            return
        name = chaapar_sender_name(message) if pair.is_group else None
        body = message.caption or message.text or ""
        try:
            if target.editable == "caption":
                caption = render_html(name, body, limits.TELEGRAM_CAPTION_MAX, note=target.note)
                await self.telegram.edit_message_caption(target.chat_id, target.message_id, caption)
            else:
                text = render_html(name, body, limits.TELEGRAM_TEXT_MAX, note=target.note)
                if not text:
                    return
                await self.telegram.edit_message_text(target.chat_id, target.message_id, text)
        except TelegramError as e:
            if "not modified" in e.description.lower():
                return
            logger.warning("Cannot edit Telegram message %s: %s", target.message_id, e)


def _telegram_file_id(result: Any, method: str) -> Optional[str]:
    if not isinstance(result, dict):
        return None
    value = result.get(FILE_FIELDS[method])
    if isinstance(value, list):  # photo sizes
        value = value[-1] if value else None
    return value.get("file_id") if isinstance(value, dict) else None
