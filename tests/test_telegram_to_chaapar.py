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


@pytest.mark.parametrize("field,obj,method,upload,name", [
    ("video", {"file_id": "v1", "mime_type": "video/mp4"}, "sendVideo", "video", "video.mp4"),
    ("video", {"file_id": "v2", "mime_type": "video/quicktime", "file_name": "clip"}, "sendVideo", "video",
     "clip.mov"),
    ("video_note", {"file_id": "n1"}, "sendVideo", "video", "video_note.mp4"),
    ("animation", {"file_id": "g1", "mime_type": "video/mp4"}, "sendVideo", "video", "animation.mp4"),
    ("sticker", {"file_id": "s1", "is_video": True, "is_animated": False}, "sendVideo", "video", "sticker.webm"),
    ("audio", {"file_id": "a1", "mime_type": "audio/mpeg", "file_name": "song.mp3"}, "sendVoice", "voice",
     "song.mp3"),
    ("audio", {"file_id": "a2", "mime_type": "audio/mp4", "file_name": "track.m4a"}, "sendVoice", "voice",
     "track.m4a"),
    ("document", {"file_id": "d1", "mime_type": "application/pdf", "file_name": "report.pdf"}, "sendDocument",
     "document", "report.pdf"),
    ("video", {"file_id": "v3", "mime_type": "video/x-flv", "file_name": "old.flv"}, None, None, None),
])
async def test_files_use_native_chaapar_methods(env, field, obj, method, upload, name):
    env.tg.add_file(obj["file_id"], b"DATA")
    fields = {field: {**obj, "file_unique_id": "u" + obj["file_id"], "file_size": 4}}
    if field == "animation":
        fields["document"] = dict(fields["animation"])
    await env.from_tg(env.tg_message(TG_CHANNEL, 30, caption="cap", **fields))
    call = one(env.ch_sends())
    if method is None:  # a video format Chaapar does not accept: notice
        assert call.method == "sendMessage" and "«.flv»" in call.params["text"]
        return
    assert call.method == method
    assert call.params["document_name"] == name
    assert call.params["caption"] == "cap"
    assert call.files[upload] == (name, b"DATA", call.files[upload][2])
    assert "duration" not in call.params  # an audio file is not a voice message
    assert env.store.edit_target("tg", TG_CHANNEL, 30).editable == "caption"
    if method == "sendVideo":
        assert call.message.media_type == "video"


async def test_voice_is_a_chaapar_voice_message_with_duration(env):
    env.tg.add_file("o1", b"OggS")
    await env.from_tg(env.tg_message(TG_GROUP, 36, voice={"file_id": "o1", "file_unique_id": "uo",
                                                          "mime_type": "audio/ogg", "duration": 7}))
    call = one(env.ch_sends())
    assert call.method == "sendVoice" and call.params["duration"] == 7
    assert call.params["document_name"] == "voice.ogg" and call.params["caption"] == "Ali Rezaei:"
    assert call.message.media_type == "voice" and call.message.voice.duration == 7


@pytest.mark.parametrize("duration,sent", [(0, 1), (None, 1), (5000, 3600)])
async def test_voice_duration_is_positive_and_within_limit(env, duration, sent):
    env.tg.add_file("o", b"OggS")
    voice = {"file_id": "o", "mime_type": "audio/ogg"}
    if duration is not None:
        voice["duration"] = duration
    await env.from_tg(env.tg_message(TG_CHANNEL, 37, voice=voice))
    assert one(env.ch_sends()).params["duration"] == sent


async def test_rejected_video_or_voice_is_sent_as_document(env):
    env.tg.add_file("v", b"DATA")
    env.ch.queue_error("sendVideo", 400, "File content does not match its extension")
    await env.from_tg(env.tg_message(TG_CHANNEL, 38, caption="c", video={"file_id": "v", "mime_type": "video/mp4",
                                                                         "file_unique_id": "uv"}))
    calls = env.ch_sends()
    assert [c.method for c in calls] == ["sendVideo", "sendDocument"]
    assert calls[1].params["document_name"] == "video.mp4" and calls[1].params["caption"] == "c"
    assert env.tg.downloads == ["v"]  # downloaded once
    assert env.store.cached_file("tg2ch", "uv", "document") == calls[1].result["document_file"]["file_id"]
    # m4a is not a Chaapar document format: no second try, a notice
    env.tg.add_file("m", b"DATA")
    env.ch.queue_error("sendVoice", 400, "File content does not match its extension")
    await env.from_tg(env.tg_message(TG_CHANNEL, 39, audio={"file_id": "m", "mime_type": "audio/mp4",
                                                            "file_name": "a.m4a"}))
    assert [c.method for c in env.ch_sends()[2:]] == ["sendVoice", "sendMessage"]


async def test_cached_video_file_id_is_reused(env):
    env.tg.add_file("v", b"DATA")
    video = {"file_id": "v", "file_unique_id": "same", "mime_type": "video/mp4", "file_size": 4}
    await env.from_tg(env.tg_message(TG_CHANNEL, 40, video=video))
    await env.from_tg(env.tg_message(TG_CHANNEL, 41, video=video))
    first, second = env.ch_sends()
    assert second.files == {} and second.params["video"] == first.result["video"]["file_id"]
    assert env.tg.downloads == ["v"]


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


async def test_location_and_venue_use_send_location(env):
    await env.from_tg(env.tg_message(TG_CHANNEL, 42, location={"latitude": 35.7, "longitude": 51.4}))
    await env.from_tg(env.tg_message(TG_GROUP, 43, venue={"location": {"latitude": 1, "longitude": 2},
                                                          "title": "Cafe", "address": "Main st"},
                                     location={"latitude": 1, "longitude": 2}))
    first, second = env.ch_sends()
    assert first.method == second.method == "sendLocation"
    assert first.params == {"chat_id": CH_CHANNEL, "latitude": 35.7, "longitude": 51.4}
    assert second.params["caption"] == "Ali Rezaei:\nCafe — Main st"
    assert second.message.location.latitude == 1
    # live location updates (edits) are not mirrored
    await env.from_tg(env.tg_message(TG_CHANNEL, 42, location={"latitude": 35.8, "longitude": 51.4}), edited=True)
    assert env.ch.calls_of("editMessage") == [] and env.store.edit_target("tg", TG_CHANNEL, 42) is None


async def test_location_rejected_by_chaapar_falls_back_to_text(env):
    env.ch.queue_error("sendLocation", 400, "Invalid coordinates (latitude -90..90, longitude -180..180)")
    await env.from_tg(env.tg_message(TG_CHANNEL, 44, location={"latitude": 35.7, "longitude": 51.4}))
    calls = env.ch_sends()
    assert [c.method for c in calls] == ["sendLocation", "sendMessage"]
    assert calls[1].params["text"].startswith("📍 موقعیت مکانی\n35.7, 51.4\nhttps://www.openstreetmap.org/")


@pytest.mark.parametrize("fields,expected", [
    ({"location": {"latitude": 135.7, "longitude": 51.4}}, "📍 موقعیت مکانی\n135.7, 51.4\n"),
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
    assert env.ch_sends() == [] and env.ch.calls_of("pinChatMessage") == []


def photo(fid, size=len(JPEG)):
    return [{"file_id": fid, "file_unique_id": "u" + fid, "width": 10, "height": 10, "file_size": size}]


MP4 = b"\x00\x00\x00\x18ftypisom" + b"0" * 16


async def test_album_is_one_chaapar_album(env):
    env.tg.add_file("p1", JPEG)
    env.tg.add_file("v2", MP4)
    await env.from_tg(env.tg_message(TG_GROUP, 400, photo=photo("p1"), media_group_id="g", caption="album"))
    await env.from_tg(env.tg_message(TG_GROUP, 401, media_group_id="g",
                                     video={"file_id": "v2", "file_unique_id": "uv2", "mime_type": "video/mp4"}))
    assert env.ch_sends() == []  # waiting for more items
    await env.bridge.wait_idle()
    call = one(env.ch_sends())
    assert call.method == "sendMediaGroup"
    assert call.params["caption"] == "Ali Rezaei:\nalbum"
    assert [(m["type"], m["media"]) for m in call.params["media"]] == [("photo", "attach://file0"),
                                                                        ("video", "attach://file1")]
    assert call.files["file0"][1] == JPEG and call.files["file1"] == ("video.mp4", MP4, "video/mp4")
    album = call.message
    assert album.media_type == "album" and album.caption == "Ali Rezaei:\nalbum"
    assert env.store.chaapar_for(TG_GROUP, 400) == env.store.chaapar_for(TG_GROUP, 401) == album.message_id
    assert env.store.edit_target("tg", TG_GROUP, 400).editable == "caption"
    assert env.store.edit_target("tg", TG_GROUP, 401) is None
    # the Chaapar file_ids are cached per item
    assert env.store.cached_file("tg2ch", "up1", "photo") == album.media[0].file_id
    assert env.store.cached_file("tg2ch", "uv2", "video") == album.media[1].file_id


async def test_album_is_sent_after_the_delay(env):
    env.bridge.album_delay = 0.01
    for fid in ("p1", "p2"):
        env.tg.add_file(fid, JPEG)
    await env.from_tg(env.tg_message(TG_CHANNEL, 402, photo=photo("p1"), media_group_id="t"))
    await env.from_tg(env.tg_message(TG_CHANNEL, 403, photo=photo("p2"), media_group_id="t"))
    import asyncio
    for _ in range(100):
        await asyncio.sleep(0.01)
        if env.ch_sends():
            break
    await env.bridge._sequencer.wait()
    assert one(env.ch_sends()).method == "sendMediaGroup"
    assert env.bridge._albums == {}


async def test_newer_message_sends_the_waiting_album_first(env):
    for fid in ("p1", "p2"):
        env.tg.add_file(fid, JPEG)
    await env.from_tg(env.tg_message(TG_CHANNEL, 404, photo=photo("p1"), media_group_id="o"))
    await env.from_tg(env.tg_message(TG_CHANNEL, 405, photo=photo("p2"), media_group_id="o"))
    await env.from_tg(env.tg_message(TG_CHANNEL, 406, text="after"))
    assert [c.method for c in env.ch_sends()] == ["sendMediaGroup", "sendMessage"]
    await env.bridge.wait_idle()
    assert len(env.ch_sends()) == 2  # the timer's flush finds nothing left


async def test_album_captions_edits_and_duplicates_while_waiting(env):
    for fid in ("p1", "p2", "p3"):
        env.tg.add_file(fid, JPEG)
    await env.from_tg(env.tg_message(TG_CHANNEL, 407, photo=photo("p1"), media_group_id="c", caption="one"))
    item2 = env.tg_message(TG_CHANNEL, 408, photo=photo("p2"), media_group_id="c", caption="two")
    await env.from_tg(item2)
    await env.from_tg(item2)  # duplicate delivery
    await env.from_tg(env.tg_message(TG_CHANNEL, 408, photo=photo("p2"), media_group_id="c", caption="TWO"),
                      edited=True)
    await env.from_tg(env.tg_message(TG_CHANNEL, 409, photo=photo("p3"), media_group_id="c", caption="one"))
    await env.bridge.wait_idle()
    call = one(env.ch_sends())
    assert len(call.params["media"]) == 3 and call.params["caption"] == "one\nTWO"
    # several different captions: no single item can edit the album caption
    assert all(env.store.edit_target("tg", TG_CHANNEL, m) is None for m in (407, 408, 409))


async def test_album_with_an_unsendable_item_gets_a_notice(env):
    for fid in ("p1", "p2"):
        env.tg.add_file(fid, JPEG)
    await env.from_tg(env.tg_message(TG_GROUP, 410, photo=photo("p1"), media_group_id="n", caption="c"))
    await env.from_tg(env.tg_message(TG_GROUP, 411, photo=photo("p2"), media_group_id="n"))
    await env.from_tg(env.tg_message(TG_GROUP, 412, media_group_id="n",
                                     video={"file_id": "big", "file_size": 30 * MB, "mime_type": "video/mp4"}))
    await env.bridge.wait_idle()
    album, note = env.ch_sends()
    assert album.method == "sendMediaGroup" and len(album.params["media"]) == 2
    assert note.method == "sendMessage"
    assert note.params["text"].startswith("Ali Rezaei:\n⚠️ ویدیو منتقل نشد: حجم آن بیش از 20 MB")
    assert env.store.chaapar_for(TG_GROUP, 412) == note.result["message_id"]


async def test_album_falls_back_to_single_items(env):
    for fid in ("p1", "p2"):
        env.tg.add_file(fid, JPEG)
    env.ch.queue_error("sendMediaGroup", 400, "Photo is too large (max 5 MB)")
    await env.from_tg(env.tg_message(TG_GROUP, 413, photo=photo("p1"), media_group_id="f", caption="album"))
    await env.from_tg(env.tg_message(TG_GROUP, 414, photo=photo("p2"), media_group_id="f"))
    await env.bridge.wait_idle()
    calls = env.ch_sends()
    assert [c.method for c in calls] == ["sendMediaGroup", "sendPhoto", "sendPhoto"]
    assert calls[1].params["caption"] == "Ali Rezaei:\nalbum" and "caption" not in calls[2].params
    assert env.tg.downloads == ["p1", "p2"]  # not downloaded again
    assert env.store.chaapar_for(TG_GROUP, 414) == calls[2].result["message_id"]


async def test_single_item_and_document_albums_are_sent_per_item(env):
    env.tg.add_file("p1", JPEG)
    await env.from_tg(env.tg_message(TG_CHANNEL, 415, photo=photo("p1"), media_group_id="s"))
    await env.bridge.wait_idle()
    assert one(env.ch_sends()).method == "sendPhoto"
    for fid in ("d1", "d2"):
        env.tg.add_file(fid, b"PDF")
    await env.from_tg(env.tg_message(TG_GROUP, 416, media_group_id="d", caption="docs",
                                     document={"file_id": "d1", "file_name": "a.pdf", "file_size": 3}))
    await env.from_tg(env.tg_message(TG_GROUP, 417, media_group_id="d",
                                     document={"file_id": "d2", "file_name": "b.pdf", "file_size": 3}))
    first, second = env.ch_sends()[1:]
    assert first.method == second.method == "sendDocument"  # sent at once, not as an album
    assert first.params["caption"] == "Ali Rezaei:\ndocs" and "caption" not in second.params


# --- pins -------------------------------------------------------------------------
async def test_telegram_pin_is_mirrored(env):
    await env.from_tg(env.tg_message(TG_GROUP, 418, text="important"))
    mirrored = env.store.chaapar_for(TG_GROUP, 418)
    env.ch.add_chat(CH_GROUP, "group")
    await env.from_tg(env.tg_message(TG_GROUP, 419, pinned_message={"message_id": 418, "date": 0}))
    pin = one(env.ch.calls_of("pinChatMessage"))
    assert pin.params == {"chat_id": CH_GROUP, "message_id": mirrored}
    assert env.ch.pinned_message(CH_GROUP) == mirrored
    assert len(env.ch_sends()) == 1  # the service message itself is not relayed


async def test_pin_of_unknown_message_or_without_right_is_logged(env, caplog):
    await env.from_tg(env.tg_message(TG_GROUP, 420, pinned_message={"message_id": 1}))
    assert env.ch.calls_of("pinChatMessage") == []
    env.store.add_link("ch", TG_GROUP, 421, CH_GROUP, 9001, "text")  # a mirror of a Chaapar message
    env.ch.queue_error("pinChatMessage", 403, "Bot needs the can_pin_messages admin right in this chat")
    await env.from_tg(env.tg_message(TG_GROUP, 422, pinned_message={"message_id": 421}))
    assert one(env.ch.calls_of("pinChatMessage")).params["message_id"] == 9001
    assert "Cannot pin Chaapar message 9001" in caplog.text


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
