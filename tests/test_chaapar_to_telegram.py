"""Chaapar -> Telegram: every message type, prefixing, limits, albums, replies, edits, loop guard."""
from __future__ import annotations

import pytest

from chaapy_bridge.limits import MB
from conftest import CH_BOT_ID, CH_CHANNEL, CH_GROUP, JPEG, TG_CHANNEL, TG_GROUP

pytestmark = pytest.mark.asyncio


def one(calls):
    assert len(calls) == 1, calls
    return calls[0]


def register(env, payload, content=b"DATA", kind=None):
    """Make the files of a Chaapar update downloadable from the mock bot."""
    msg = payload.get("message") or payload.get("channel_post")
    if msg.get("photo_file"):
        env.ch.add_file(content, kind="photo", file_id=msg["photo_file"]["file_id"],
                        mime_type=msg["photo_file"].get("mime_type"))
    if msg.get("document_file"):
        meta = msg["document_file"]
        env.ch.add_file(content, file_id=meta["file_id"], file_name=meta.get("file_name"),
                        mime_type=meta.get("mime_type"))
    for item in msg.get("media") or []:
        env.ch.add_file(content, kind="photo" if item["type"] == "photo" else "document", file_id=item["file_id"],
                        file_name=item.get("file_name"), mime_type=item.get("mime_type"))
    return payload


# --- text -------------------------------------------------------------------------
async def test_channel_post_text_without_prefix(env):
    payload = env.ch_channel("text", "خبر <مهم> & فوری")
    await env.from_ch(payload)
    call = one(env.tg.sends)
    assert call.method == "sendMessage"
    assert call.params["chat_id"] == TG_CHANNEL
    assert call.params["text"] == "خبر &lt;مهم&gt; &amp; فوری"
    assert call.params["parse_mode"] == "HTML"
    mid = payload["channel_post"]["message_id"]
    assert env.store.telegram_for(CH_CHANNEL, mid) == env.store.edit_target("ch", CH_CHANNEL, mid).message_id


async def test_group_text_has_bold_sender(env):
    await env.from_ch(env.ch_group("text", "hi <b>"))
    assert one(env.tg.sends).params["text"] == "<b>Sara Ahmadi:</b>\nhi &lt;b&gt;"


async def test_sender_name_is_escaped_and_falls_back_to_username(env):
    await env.from_ch(env.ch_group("text", "x", name="<Evil>"))
    await env.from_ch(env.ch_group("text", "y", name=None, username="sara"))
    texts = [c.params["text"] for c in env.tg.sends]
    assert texts == ["<b>&lt;Evil&gt;:</b>\nx", "<b>@sara:</b>\ny"]


async def test_long_group_text_is_split_for_telegram(env):
    body = "a" * 3990 + " " + "b" * 100  # fits Chaapar (4000), not Telegram with the prefix (4096)
    env.ch.validate = False
    await env.from_ch(env.ch_group("text", body))
    calls = env.tg.sends
    assert len(calls) == 2
    assert calls[0].params["text"].startswith("<b>Sara Ahmadi:</b>\n")
    assert calls[0].params["text"].endswith("a" * 10)
    assert calls[1].params["text"] == "b" * 100
    assert all(len(c.params["text"]) <= 4096 for c in calls)


# --- media ------------------------------------------------------------------------
async def test_photo_is_downloaded_and_uploaded(env):
    payload = register(env, env.ch_group("photo", "cap"), JPEG)
    await env.from_ch(payload)
    call = one(env.tg.sends)
    assert call.method == "sendPhoto"
    assert call.files["photo"] == ("photo.jpg", JPEG)
    assert call.params["caption"] == "<b>Sara Ahmadi:</b>\ncap"
    assert call.params["chat_id"] == str(TG_GROUP)
    assert env.ch.calls_of("getFile")


async def test_gif_photo_is_sent_as_animation(env):
    payload = env.ch_channel("photo")
    payload["channel_post"]["photo_file"]["mime_type"] = "image/gif"
    register(env, payload, b"GIF89a")
    await env.from_ch(payload)
    call = one(env.tg.sends)
    assert call.method == "sendAnimation"
    assert call.files["animation"] == ("animation.gif", b"GIF89a")
    assert "caption" not in call.params


@pytest.mark.parametrize("builder,args,method,field,name", [
    ("video", ("clip.mp4", "c"), "sendVideo", "video", "clip.mp4"),
    ("voice", (), "sendVoice", "voice", "voice.ogg"),
    ("audio", ("song.mp3", "c"), "sendAudio", "audio", "song.mp3"),
    ("document", ("report.pdf", "c"), "sendDocument", "document", "report.pdf"),
])
async def test_files_use_the_matching_method(env, builder, args, method, field, name):
    payload = register(env, env.ch_channel(builder, *args))
    await env.from_ch(payload)
    call = one(env.tg.sends)
    assert call.method == method
    assert call.files[field] == (name, b"DATA")


async def test_rejected_voice_falls_back_to_document(env):
    env.tg.fail("sendVoice", 400, "Bad Request: VOICE_MESSAGES_FORBIDDEN")
    payload = register(env, env.ch_group("voice"))
    await env.from_ch(payload)
    assert [c.method for c in env.tg.sends] == ["sendVoice", "sendDocument"]
    assert env.tg.sends[1].files["document"] == ("voice.ogg", b"DATA")
    assert env.tg.sends[1].params["caption"] == "<b>Sara Ahmadi:</b>"


async def test_location_in_channel_and_group(env):
    await env.from_ch(env.ch_channel("location", 35.7, 51.4))
    call = one(env.tg.sends)
    assert call.method == "sendLocation"
    assert (call.params["latitude"], call.params["longitude"]) == (35.7, 51.4)
    env.tg.calls.clear()
    await env.from_ch(env.ch_group("location", 1.5, 2.5))
    assert [c.method for c in env.tg.sends] == ["sendMessage", "sendLocation"]
    assert env.tg.sends[0].params["text"] == "<b>Sara Ahmadi:</b>\n📍"


async def test_album_of_photos_becomes_media_group(env):
    items = [{"type": "photo", **env.factory.file("photo")} for _ in range(3)]
    payload = register(env, env.ch_group("album", *items, caption="trip"), JPEG)
    await env.from_ch(payload)
    call = one(env.tg.sends)
    assert call.method == "sendMediaGroup"
    assert [m["type"] for m in call.params["media"]] == ["photo"] * 3
    assert call.params["media"][0]["caption"] == "<b>Sara Ahmadi:</b>\ntrip"
    assert "caption" not in call.params["media"][1]
    assert sorted(call.files) == ["file0", "file1", "file2"]
    mid = payload["message"]["message_id"]
    target = env.store.edit_target("ch", CH_GROUP, mid)
    assert target.editable == "caption"


async def test_mixed_album_and_more_than_ten_items(env):
    photos = [{"type": "photo", **env.factory.file("photo")} for _ in range(11)]
    pdf = {"type": "document", **env.factory.file("document", file_name="a.pdf")}
    payload = register(env, env.ch_channel("album", *photos, pdf, caption="c"), JPEG)
    await env.from_ch(payload)
    methods = [c.method for c in env.tg.sends]
    assert methods == ["sendMediaGroup", "sendPhoto", "sendDocument"]
    assert len(env.tg.sends[0].params["media"]) == 10
    assert env.tg.sends[0].params["media"][0]["caption"] == "c"
    assert "caption" not in env.tg.sends[1].params and "caption" not in env.tg.sends[2].params
    mid = payload["channel_post"]["message_id"]
    assert env.store.telegram_for(CH_CHANNEL, mid) is not None


async def test_album_media_group_failure_falls_back_to_single_items(env):
    env.tg.fail("sendMediaGroup", 400, "Bad Request: wrong file")
    items = [{"type": "photo", **env.factory.file("photo")} for _ in range(2)]
    await env.from_ch(register(env, env.ch_channel("album", *items, caption="c"), JPEG))
    methods = [c.method for c in env.tg.sends]
    assert methods == ["sendMediaGroup", "sendPhoto", "sendPhoto"]
    assert env.tg.sends[1].params["caption"] == "c"
    assert "caption" not in env.tg.sends[2].params


async def test_album_item_too_big_gets_notice(env):
    big = {"type": "video", **env.factory.file("video", file_name="v.mp4", file_size=80 * MB)}
    small = {"type": "photo", **env.factory.file("photo")}
    payload = env.ch_group("album", big, small, caption="c")
    env.ch.add_file(JPEG, kind="photo", file_id=small["file_id"])
    await env.from_ch(payload)
    methods = [c.method for c in env.tg.sends]
    assert methods == ["sendMessage", "sendPhoto"]
    assert "⚠️ ویدیو منتقل نشد" in env.tg.sends[0].params["text"]
    assert env.tg.sends[1].params["caption"] == "<b>Sara Ahmadi:</b>\nc"


# --- limits -----------------------------------------------------------------------
async def test_file_over_telegram_upload_limit_sends_notice(env):
    payload = env.ch_group("video", "clip.mp4", "watch", file_size=60 * MB)
    await env.from_ch(payload)
    call = one(env.tg.sends)
    assert call.method == "sendMessage"
    assert call.params["text"] == ("<b>Sara Ahmadi:</b>\n⚠️ ویدیو منتقل نشد: حجم آن (60 MB) از سقف 50 MB "
                                   "در تلگرام بیشتر است.\nwatch")
    assert env.ch.calls_of("getFile") == []
    mid = payload["message"]["message_id"]
    assert env.store.edit_target("ch", CH_GROUP, mid).note.startswith("⚠️")


async def test_caption_over_1024_is_sent_as_separate_text(env):
    payload = register(env, env.ch_channel("photo", "x" * 2000), JPEG)
    await env.from_ch(payload)
    photo, text = env.tg.sends
    assert photo.method == "sendPhoto" and "caption" not in photo.params
    assert text.method == "sendMessage" and text.params["text"] == "x" * 2000
    mid = payload["channel_post"]["message_id"]
    target = env.store.edit_target("ch", CH_CHANNEL, mid)
    assert target.editable == "text" and target.message_id == text_id(env, 1)


def text_id(env, index):
    return env.store._db.execute("SELECT tg_msg FROM links ORDER BY id").fetchall()[index][0]


async def test_telegram_413_sends_notice(env):
    env.tg.fail("sendDocument", 413, "Request Entity Too Large")
    await env.from_ch(register(env, env.ch_channel("document", "a.zip", "c")))
    assert [c.method for c in env.tg.sends] == ["sendDocument", "sendMessage"]
    assert env.tg.sends[1].params["text"] == "⚠️ فایل منتقل نشد: ارسال آن با خطا روبه‌رو شد.\nc"


async def test_telegram_file_id_cache(env):
    first = register(env, env.ch_channel("document", "a.pdf"))
    second = register(env, env.ch_channel("document", "a.pdf"))
    for payload in (first, second):
        payload["channel_post"]["document_file"]["file_unique_id"] = "same-file"
    await env.from_ch(first)
    await env.from_ch(second)
    a, b = env.tg.sends
    assert "document" in a.files
    assert b.files == {} and b.params["document"] == "tg-sent-1"
    assert len(env.ch.calls_of("downloadFile")) == 1


# --- replies & edits ------------------------------------------------------------------
async def test_reply_maps_both_ways(env):
    original = env.ch_group("text", "q")
    await env.from_ch(original)
    tg_copy = env.tg.sends[0]
    answer = env.ch_group("text", "a", reply_to=original["message"]["message_id"])
    await env.from_ch(answer)
    assert env.tg.sends[1].reply_to == env.store.telegram_for(CH_GROUP, original["message"]["message_id"])
    assert tg_copy.reply_to is None
    # a Chaapar reply to a mirror of a Telegram message replies to the Telegram original
    env.store.add_link("tg", TG_GROUP, 555, CH_GROUP, 8888, "text")
    await env.from_ch(env.ch_group("text", "b", reply_to=8888))
    assert env.tg.sends[2].reply_to == 555
    assert env.tg.sends[2].params["reply_parameters"]["allow_sending_without_reply"] is True


async def test_edited_at_edits_text_and_caption(env):
    text = env.ch_group("text", "old")
    await env.from_ch(text)
    mid = text["message"]["message_id"]
    await env.from_ch(env.ch_group("edited", "new", mid))
    edit = one(env.tg.calls_of("editMessageText"))
    assert edit.params["text"] == "<b>Sara Ahmadi:</b>\nnew"
    assert edit.params["message_id"] == env.store.telegram_for(CH_GROUP, mid)

    photo = register(env, env.ch_channel("photo", "a"), JPEG)
    await env.from_ch(photo)
    edited = env.ch_channel("photo", "b", message_id=photo["channel_post"]["message_id"])
    edited["channel_post"]["edited_at"] = "2026-12-15 12:00:00"
    await env.from_ch(edited)
    cap = one(env.tg.calls_of("editMessageCaption"))
    assert cap.params["caption"] == "b"
    assert len(env.tg.sends) == 2


async def test_edit_not_modified_and_unknown_are_quiet(env, caplog):
    await env.from_ch(env.ch_group("edited", "never relayed", 424242))
    assert env.tg.calls == []
    text = env.ch_group("text", "same")
    await env.from_ch(text)
    env.tg.fail("editMessageText", 400, "Bad Request: message is not modified")
    await env.from_ch(env.ch_group("edited", "same", text["message"]["message_id"]))
    assert "Cannot edit" not in caplog.text


# --- loop guard, duplicates, routing ------------------------------------------------
async def test_own_and_mirrored_messages_are_not_relayed(env):
    await env.from_ch(env.ch_group("text", "mine", user_id=CH_BOT_ID))
    env.store.add_link("tg", TG_GROUP, 1, CH_GROUP, 7777, "text")
    await env.from_ch(env.ch_group("text", "mirror", message_id=7777))
    assert env.tg.calls == []


async def test_duplicate_delivery_is_relayed_once(env):
    payload = env.ch_channel("text", "once")
    await env.from_ch(payload)
    await env.from_ch(payload)
    assert len(env.tg.sends) == 1


async def test_unpaired_private_chat_is_ignored(env):
    await env.from_ch(env.factory.text("hello bot"))
    assert env.tg.calls == []


async def test_failure_is_logged_and_next_message_still_works(env, caplog):
    env.tg.fail("sendMessage", 403, "Forbidden: bot is not a member of the channel chat")
    await env.from_ch(env.ch_channel("text", "fails"))
    await env.from_ch(env.ch_channel("text", "works"))
    assert len(env.tg.sends) == 2
    assert "Failed to relay Chaapar message" in caplog.text
