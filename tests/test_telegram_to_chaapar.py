"""Telegram -> Chaapar: every message type, prefixing, limits, replies, edits, loop guard."""
from __future__ import annotations

import pytest

from chaapy_bridge.limits import MB
from conftest import CH_CHANNEL, CH_GROUP, JPEG, TG_BOT_ID, TG_CHANNEL, TG_GROUP

pytestmark = pytest.mark.asyncio


def one(calls):
    assert len(calls) == 1, calls
    return calls[0]


# --- text -------------------------------------------------------------------------
async def test_channel_text_has_no_prefix(env):
    await env.from_tg(env.tg_message(TG_CHANNEL, 10, text="سلام دنیا"))
    call = one(env.ch_sends())
    assert call.method == "sendMessage"
    assert call.params == {"chat_id": CH_CHANNEL, "text": "سلام دنیا"}
    assert env.store.chaapar_for(TG_CHANNEL, 10) == call.result["message_id"]


async def test_group_text_is_prefixed_with_sender(env):
    await env.from_tg(env.tg_message(TG_GROUP, 11, text="hello"))
    assert one(env.ch_sends()).params["text"] == "Ali Rezaei:\nhello"
    assert one(env.ch_sends()).params["chat_id"] == CH_GROUP


async def test_group_sender_chat_and_username_names(env):
    await env.from_tg(env.tg_message(TG_GROUP, 12, text="a", sender_chat={"id": -1, "title": "Admins"}))
    await env.from_tg(env.tg_message(TG_GROUP, 13, text="b", user={"id": 7, "username": "nick"}))
    texts = [c.params["text"] for c in env.ch_sends()]
    assert texts == ["Admins:\na", "@nick:\nb"]


async def test_long_text_is_split_and_not_editable(env):
    text = ("کلمه " * 1000).strip()  # 4999 chars
    await env.from_tg(env.tg_message(TG_CHANNEL, 14, text=text))
    calls = env.ch_sends()
    assert len(calls) == 2
    assert all(len(c.params["text"]) <= 4000 for c in calls)
    assert " ".join(c.params["text"] for c in calls) == text
    assert env.store.edit_target("tg", TG_CHANNEL, 14) is None


# --- media ------------------------------------------------------------------------
async def test_photo_uses_largest_size_and_caption(env):
    env.tg.add_file("big", JPEG)
    sizes = [{"file_id": "small", "file_unique_id": "us", "width": 90, "height": 90, "file_size": 100},
             {"file_id": "big", "file_unique_id": "ub", "width": 1280, "height": 720, "file_size": len(JPEG)}]
    await env.from_tg(env.tg_message(TG_GROUP, 20, photo=sizes, caption="عکس"))
    call = one(env.ch_sends())
    assert call.method == "sendPhoto"
    assert call.params["caption"] == "Ali Rezaei:\nعکس"
    assert call.files["photo"][1] == JPEG
    assert env.tg.downloads == ["big"]


async def test_photo_skips_sizes_over_chaapar_limit(env):
    env.tg.add_file("mid", JPEG)
    sizes = [{"file_id": "mid", "width": 800, "height": 600, "file_size": 1 * MB},
             {"file_id": "huge", "width": 4000, "height": 3000, "file_size": 6 * MB}]
    await env.from_tg(env.tg_message(TG_CHANNEL, 21, photo=sizes))
    assert one(env.ch_sends()).method == "sendPhoto"
    assert env.tg.downloads == ["mid"]


@pytest.mark.parametrize("field,obj,name", [
    ("video", {"file_id": "v1", "mime_type": "video/mp4"}, "video.mp4"),
    ("video", {"file_id": "v2", "mime_type": "video/quicktime", "file_name": "clip"}, "clip.mov"),
    ("audio", {"file_id": "a1", "mime_type": "audio/mpeg", "file_name": "song.mp3"}, "song.mp3"),
    ("voice", {"file_id": "o1", "mime_type": "audio/ogg"}, "voice.ogg"),
    ("video_note", {"file_id": "n1"}, "video_note.mp4"),
    ("document", {"file_id": "d1", "mime_type": "application/pdf", "file_name": "report.pdf"}, "report.pdf"),
    ("animation", {"file_id": "g1", "mime_type": "video/mp4"}, "animation.mp4"),
    ("sticker", {"file_id": "s1", "is_video": True, "is_animated": False}, "sticker.webm"),
])
async def test_files_are_sent_as_documents(env, field, obj, name):
    env.tg.add_file(obj["file_id"], b"DATA")
    fields = {field: {**obj, "file_unique_id": "u" + obj["file_id"], "file_size": 4}}
    if field == "animation":
        fields["document"] = dict(fields["animation"])
    await env.from_tg(env.tg_message(TG_CHANNEL, 30, caption="cap", **fields))
    call = one(env.ch_sends())
    assert call.method == "sendDocument"
    assert call.params["document_name"] == name
    assert call.params["caption"] == "cap"
    assert call.files["document"][1] == b"DATA"
    assert env.store.edit_target("tg", TG_CHANNEL, 30).editable == "caption"


@pytest.mark.parametrize("fields", [
    {"sticker": {"file_id": "st", "is_animated": False, "is_video": False, "emoji": "😀"}},
    {"animation": {"file_id": "st", "mime_type": "image/gif"}, "document": {"file_id": "st"}},
    {"document": {"file_id": "st", "file_name": "pic.PNG", "mime_type": "image/png"}},
    {"sticker": {"file_id": "x", "is_animated": True, "is_video": False,
                 "thumbnail": {"file_id": "st", "width": 128, "height": 128}}},
])
async def test_image_like_content_is_sent_as_photo(env, fields):
    env.tg.add_file("st", JPEG)
    await env.from_tg(env.tg_message(TG_GROUP, 31, **fields))
    call = one(env.ch_sends())
    assert call.method == "sendPhoto"
    assert call.params["caption"] == "Ali Rezaei:"
    assert env.tg.downloads == ["st"]


async def test_animated_sticker_without_thumbnail_becomes_text(env):
    await env.from_tg(env.tg_message(TG_GROUP, 32, sticker={"file_id": "t", "is_animated": True,
                                                          "is_video": False, "emoji": "🔥"}))
    call = one(env.ch_sends())
    assert call.method == "sendMessage"
    assert call.params["text"] == "Ali Rezaei:\n[استیکر 🔥]"
    assert env.tg.downloads == []


@pytest.mark.parametrize("fields,expected", [
    ({"location": {"latitude": 35.7, "longitude": 51.4}},
     "📍 موقعیت مکانی\n35.7, 51.4\nhttps://www.openstreetmap.org/?mlat=35.7&mlon=51.4#map=16/35.7/51.4"),
    ({"venue": {"location": {"latitude": 1, "longitude": 2}, "title": "Cafe", "address": "Main st"},
      "location": {"latitude": 1, "longitude": 2}}, "📍 Cafe — Main st\n1, 2\n"),
    ({"contact": {"phone_number": "+98912", "first_name": "Reza"}}, "👤 مخاطب: Reza\n📞 +98912"),
    ({"poll": {"question": "Q?", "options": [{"text": "A"}, {"text": "B"}]}}, "📊 نظرسنجی: Q?\n▫️ A\n▫️ B"),
    ({"dice": {"emoji": "🎲", "value": 4}}, "🎲 4"),
])
async def test_non_file_content_becomes_text(env, fields, expected):
    await env.from_tg(env.tg_message(TG_CHANNEL, 33, **fields))
    call = one(env.ch_sends())
    assert call.method == "sendMessage"
    assert call.params["text"].startswith(expected)
    assert env.store.edit_target("tg", TG_CHANNEL, 33) is None  # live location edits are ignored


async def test_service_messages_are_ignored(env):
    await env.from_tg(env.tg_message(TG_GROUP, 34, new_chat_members=[{"id": 1}]))
    await env.from_tg(env.tg_message(TG_GROUP, 35, pinned_message={"message_id": 1}))
    assert env.ch_sends() == []


async def test_album_items_prefix_only_first(env):
    for fid in ("p1", "p2"):
        env.tg.add_file(fid, JPEG)
    photo = lambda fid: [{"file_id": fid, "width": 10, "height": 10, "file_size": len(JPEG)}]  # noqa: E731
    await env.from_tg(env.tg_message(TG_GROUP, 40, photo=photo("p1"), media_group_id="g", caption="album"))
    await env.from_tg(env.tg_message(TG_GROUP, 41, photo=photo("p2"), media_group_id="g"))
    first, second = env.ch_sends()
    assert first.params["caption"] == "Ali Rezaei:\nalbum"
    assert "caption" not in second.params


# --- limits -----------------------------------------------------------------------
async def test_file_over_telegram_download_limit_sends_notice_without_download(env):
    await env.from_tg(env.tg_message(TG_GROUP, 50, caption="big one",
                                     video={"file_id": "v", "file_size": 30 * MB, "mime_type": "video/mp4"}))
    call = one(env.ch_sends())
    assert call.method == "sendMessage"
    assert call.params["text"].startswith("Ali Rezaei:\n⚠️ ویدیو منتقل نشد: حجم آن بیش از 20 MB")
    assert call.params["text"].endswith("\nbig one")
    assert env.tg.calls_of("getFile") == []
    target = env.store.edit_target("tg", TG_GROUP, 50)
    assert target.editable == "text" and target.note.startswith("⚠️")


async def test_image_document_over_photo_limit_sends_notice(env):
    await env.from_tg(env.tg_message(TG_CHANNEL, 51, document={"file_id": "d", "file_name": "a.png",
                                                              "file_size": 6 * MB}))
    text = one(env.ch_sends()).params["text"]
    assert text == "⚠️ عکس منتقل نشد: حجم آن (6 MB) از سقف 5 MB در چاپار بیشتر است."


async def test_unsupported_extension_sends_notice(env):
    await env.from_tg(env.tg_message(TG_CHANNEL, 52, caption="setup",
                                     document={"file_id": "d", "file_name": "setup.exe", "file_size": 10}))
    text = one(env.ch_sends()).params["text"]
    assert text == "⚠️ فایل منتقل نشد: فرمت «.exe» در چاپار پشتیبانی نمی‌شود.\nsetup"


async def test_unknown_size_checked_after_download(env):
    env.tg.add_file("p", b"\xff\xd8" + b"0" * (5 * MB + 10))
    await env.from_tg(env.tg_message(TG_CHANNEL, 53, photo=[{"file_id": "p", "width": 1, "height": 1}]))
    assert one(env.ch_sends()).params["text"].startswith("⚠️ عکس منتقل نشد: حجم آن")


async def test_getfile_too_big_error_sends_notice(env):
    env.tg.fail("getFile", 400, "Bad Request: file is too big")
    await env.from_tg(env.tg_message(TG_CHANNEL, 54, audio={"file_id": "a", "file_name": "x.mp3"}))
    assert "بیش از 20 MB" in one(env.ch_sends()).params["text"]


async def test_chaapar_rejecting_file_sends_notice(env):
    env.tg.add_file("d", b"PDF")
    env.ch.queue_error("sendDocument", 400, "File content does not match its extension")
    await env.from_tg(env.tg_message(TG_CHANNEL, 55, caption="c",
                                     document={"file_id": "d", "file_name": "x.pdf", "file_size": 3}))
    sends = env.ch_sends()
    assert [c.method for c in sends] == ["sendDocument", "sendMessage"]
    assert sends[1].params["text"] == "⚠️ فایل منتقل نشد: ارسال آن با خطا روبه‌رو شد.\nc"


async def test_long_caption_is_truncated_to_4000(env):
    env.tg.add_file("d", b"x")
    await env.from_tg(env.tg_message(TG_GROUP, 56, caption="ب" * 4100,
                                     document={"file_id": "d", "file_name": "x.zip", "file_size": 1}))
    caption = one(env.ch_sends()).params["caption"]
    assert len(caption) == 4000 and caption.endswith("…") and caption.startswith("Ali Rezaei:\n")


async def test_file_id_cache_avoids_second_upload(env):
    env.tg.add_file("p", JPEG)
    photo = [{"file_id": "p", "file_unique_id": "same", "width": 1, "height": 1, "file_size": len(JPEG)}]
    await env.from_tg(env.tg_message(TG_CHANNEL, 57, photo=photo))
    await env.from_tg(env.tg_message(TG_CHANNEL, 58, photo=photo))
    first, second = env.ch_sends()
    assert "photo" in first.files
    assert second.files == {} and second.params["photo"] == first.result["photo_file"]["file_id"]
    assert env.tg.downloads == ["p"]


async def test_bad_cached_file_id_falls_back_to_upload(env):
    env.tg.add_file("p", JPEG)
    env.store.cache_file("tg2ch", "same", "photo", "AAAAAAAAAAAAAAAAAAAAAAAA")
    env.ch.queue_error("sendPhoto", 400, "Invalid file_id")
    photo = [{"file_id": "p", "file_unique_id": "same", "width": 1, "height": 1}]
    await env.from_tg(env.tg_message(TG_CHANNEL, 59, photo=photo))
    calls = env.ch_sends()
    assert [bool(c.files) for c in calls] == [False, True]
    assert calls[1].ok


# --- replies & edits ------------------------------------------------------------------
async def test_reply_maps_to_mirrored_message(env):
    await env.from_tg(env.tg_message(TG_GROUP, 60, text="first"))
    mirrored = env.store.chaapar_for(TG_GROUP, 60)
    await env.from_tg(env.tg_message(TG_GROUP, 61, text="answer", reply_to_message={"message_id": 60}))
    assert env.ch_sends()[1].params["reply_to"] == mirrored


async def test_reply_to_unknown_or_topic_root_is_plain(env):
    await env.from_tg(env.tg_message(TG_GROUP, 62, text="x", reply_to_message={"message_id": 1}))
    await env.from_tg(env.tg_message(TG_GROUP, 63, text="y",
                                     reply_to_message={"message_id": 2, "forum_topic_created": {}}))
    assert all("reply_to" not in c.params for c in env.ch_sends())


async def test_reply_to_a_message_that_came_from_chaapar(env):
    env.store.add_link("ch", TG_GROUP, 70, CH_GROUP, 9000, "text")
    await env.from_tg(env.tg_message(TG_GROUP, 71, text="re", reply_to_message={"message_id": 70}))
    assert one(env.ch_sends()).params["reply_to"] == 9000


async def test_edited_text_edits_mirror(env):
    await env.from_tg(env.tg_message(TG_GROUP, 80, text="old"))
    mirrored = env.store.chaapar_for(TG_GROUP, 80)
    await env.from_tg(env.tg_message(TG_GROUP, 80, text="new", edit_date=1), edited=True)
    edit = one(env.ch.calls_of("editMessage"))
    assert edit.params == {"chat_id": CH_GROUP, "message_id": mirrored, "text": "Ali Rezaei:\nnew"}
    assert len(env.ch_sends()) == 1


async def test_edited_caption_edits_mirror_and_keeps_notice(env):
    env.tg.add_file("d", b"x")
    await env.from_tg(env.tg_message(TG_CHANNEL, 81, caption="a",
                                     document={"file_id": "d", "file_name": "x.pdf", "file_size": 1}))
    await env.from_tg(env.tg_message(TG_CHANNEL, 81, caption="b",
                                     document={"file_id": "d", "file_name": "x.pdf"}), edited=True)
    await env.from_tg(env.tg_message(TG_CHANNEL, 82, caption="c",
                                     document={"file_id": "e", "file_name": "x.exe", "file_size": 1}))
    await env.from_tg(env.tg_message(TG_CHANNEL, 82, caption="d",
                                     document={"file_id": "e", "file_name": "x.exe"}), edited=True)
    edits = env.ch.calls_of("editMessage")
    assert edits[0].params["text"] == "b"
    assert edits[1].params["text"] == "⚠️ فایل منتقل نشد: فرمت «.exe» در چاپار پشتیبانی نمی‌شود.\nd"


async def test_edit_of_unknown_message_or_empty_caption_is_ignored(env):
    await env.from_tg(env.tg_message(TG_GROUP, 83, text="never seen"), edited=True)
    env.tg.add_file("d", b"x")
    await env.from_tg(env.tg_message(TG_CHANNEL, 84, caption="a",
                                     document={"file_id": "d", "file_name": "x.pdf", "file_size": 1}))
    await env.from_tg(env.tg_message(TG_CHANNEL, 84, document={"file_id": "d", "file_name": "x.pdf"}),
                      edited=True)
    assert env.ch.calls_of("editMessage") == []
    assert len(env.ch_sends()) == 1


async def test_failed_edit_is_logged_not_raised(env, caplog):
    await env.from_tg(env.tg_message(TG_CHANNEL, 85, text="a"))
    env.ch.queue_error("editMessage", 422, "E2EE messages cannot be edited by the server")
    await env.from_tg(env.tg_message(TG_CHANNEL, 85, text="b"), edited=True)
    assert "Cannot edit Chaapar message" in caplog.text


# --- loop guard, duplicates, routing ------------------------------------------------
async def test_own_messages_are_never_relayed(env):
    await env.from_tg(env.tg_message(TG_GROUP, 90, text="mine", user={"id": TG_BOT_ID, "is_bot": True}))
    await env.from_tg(env.tg_message(TG_GROUP, 91, text="via", via_bot={"id": TG_BOT_ID}))
    env.store.add_link("ch", TG_CHANNEL, 92, CH_CHANNEL, 1, "text")  # a mirror we posted
    await env.from_tg(env.tg_message(TG_CHANNEL, 92, text="mirror"))
    await env.from_tg(env.tg_message(TG_CHANNEL, 92, text="mirror edited"), edited=True)
    assert env.ch.calls == []


async def test_duplicate_update_is_relayed_once(env):
    msg = env.tg_message(TG_CHANNEL, 93, text="once")
    await env.from_tg(msg)
    await env.from_tg(msg)
    assert len(env.ch_sends()) == 1


async def test_unpaired_chat_and_direction(env):
    await env.from_tg(env.tg_message(-100999, 94, text="nobody"))
    from chaapy_bridge.config import Config, Pair
    env.bridge.config = Config("t", "c", [Pair("one", "channel", TG_CHANNEL, CH_CHANNEL, "chaapar_to_telegram")])
    await env.from_tg(env.tg_message(TG_CHANNEL, 95, text="blocked"))
    assert env.ch.calls == []


async def test_one_failing_message_does_not_stop_the_next(env, caplog):
    env.ch.queue_error("sendMessage", 403, "Bot is not a member of this chat")
    await env.from_tg(env.tg_message(TG_CHANNEL, 96, text="fails"))
    await env.from_tg(env.tg_message(TG_CHANNEL, 97, text="works"))
    assert [c.ok for c in env.ch_sends()] == [False, True]
    assert "Failed to relay Telegram update" in caplog.text
    assert env.store.chaapar_for(TG_CHANNEL, 96) is None
