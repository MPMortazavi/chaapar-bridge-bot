"""Telegram client, polling loop, config, store and text helpers."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from chaapy_bridge.bridge import ChatSequencer
from chaapy_bridge.cli import main
from chaapy_bridge.config import ConfigError, load_config, read_env_file
from chaapy_bridge.store import Store
from chaapy_bridge.telegram import TelegramClient, TelegramError, TelegramNetworkError
from chaapy_bridge.text import render_html, render_plain, split_text, truncate, utf16_len
from conftest import CH_CHANNEL, CH_GROUP, TG_CHANNEL, TG_GROUP, FakeTelegram


# --- Telegram client ------------------------------------------------------------------
def client(fake, sleeps):
    async def sleep(s):
        sleeps.append(s)
    return TelegramClient("1:T", transport=httpx.MockTransport(fake.handler), sleep=sleep, max_retries=2)


async def test_429_waits_retry_after_then_succeeds():
    fake, sleeps = FakeTelegram(), []
    fake.fail("sendMessage", 429, "Too Many Requests: retry after 7", retry_after=7)
    result = await client(fake, sleeps).send_message(1, "hi")
    assert result["text"] == "hi"
    assert sleeps == [7.0]
    assert len(fake.calls_of("sendMessage")) == 2


async def test_429_with_huge_retry_after_is_raised():
    fake, sleeps = FakeTelegram(), []
    fake.fail("sendMessage", 429, "Too Many Requests", retry_after=3600)
    with pytest.raises(TelegramError) as e:
        await client(fake, sleeps).send_message(1, "hi")
    assert e.value.code == 429 and e.value.retry_after == 3600 and sleeps == []


async def test_connect_errors_are_retried_with_backoff_then_raised():
    fake, sleeps = FakeTelegram(), []
    fake.connect_failures = 2
    assert (await client(fake, sleeps).get_me())["id"] == 999
    assert sleeps == [2, 4]
    fake.connect_failures = 5
    with pytest.raises(TelegramNetworkError):
        await client(fake, sleeps).get_me()


async def test_read_errors_are_not_retried_for_sends():
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("slow", request=request)

    tg = TelegramClient("1:T", transport=httpx.MockTransport(handler))
    with pytest.raises(TelegramNetworkError):
        await tg.send_message(1, "x")
    assert len(calls) == 1  # never risk a duplicate message


async def test_download_and_size_guard():
    fake, sleeps = FakeTelegram(), []
    fake.add_file("f", b"12345")
    tg = client(fake, sleeps)
    assert await tg.download("f") == b"12345"
    with pytest.raises(TelegramError):
        await tg.download("f", max_size=3)
    fake.add_file("g", b"123456", size=2)  # getFile under-reports: the stream guard still stops it
    with pytest.raises(TelegramError):
        await tg.download("g", max_size=3)


async def test_error_description_is_kept():
    fake, sleeps = FakeTelegram(), []
    fake.fail("sendMessage", 400, "Bad Request: chat not found")
    with pytest.raises(TelegramError) as e:
        await client(fake, sleeps).send_message(1, "x")
    assert e.value.code == 400 and "chat not found" in str(e.value)


# --- polling ---------------------------------------------------------------------------
async def test_poll_telegram_relays_in_order_and_survives_errors(env, caplog):
    env.tg.fail("getUpdates", 502, "Bad Gateway")
    env.tg.updates.append([
        {"update_id": 10, "channel_post": env.tg_message(TG_CHANNEL, 1, text="one")},
        {"update_id": 11, "channel_post": env.tg_message(TG_CHANNEL, 2, text="two")},
        {"update_id": 12, "message": env.tg_message(TG_GROUP, 3, text="three")},
    ])
    env.tg.on_empty_updates = env.bridge.stop
    env.bridge._pause = lambda s: asyncio.sleep(0)
    await env.bridge.poll_telegram()
    await env.bridge.wait_idle()
    channel = [c.params["text"] for c in env.ch_sends() if c.params["chat_id"] == CH_CHANNEL]
    assert channel == ["one", "two"]
    assert any(c.params["chat_id"] == CH_GROUP for c in env.ch_sends())
    offsets = [c.params.get("offset") for c in env.tg.calls_of("getUpdates")]
    assert offsets == [None, None, 13]
    assert env.tg.calls_of("getUpdates")[0].params["allowed_updates"] == [
        "message", "edited_message", "channel_post", "edited_channel_post"]
    assert "getUpdates failed" in caplog.text


async def test_poll_telegram_invalid_token_is_fatal(env):
    env.tg.fail("getUpdates", 401, "Unauthorized")
    with pytest.raises(TelegramError):
        await env.bridge.poll_telegram()


async def test_run_starts_both_sides_and_stops_cleanly(env):
    env.tg.on_empty_updates = env.bridge.stop
    await asyncio.wait_for(env.bridge.run(), timeout=5)
    assert env.tg.calls_of("getMe") and env.tg.calls_of("deleteWebhook")
    assert env.ch.calls_of("getMe")
    assert env.bridge.telegram_bot_id == 999


async def test_sequencer_keeps_order_per_key_and_isolates_errors():
    seen = []
    seq = ChatSequencer()

    async def job(key, n, fail=False):
        await asyncio.sleep(0.001 * (3 - n))
        if fail:
            raise RuntimeError("boom")
        seen.append((key, n))

    for n in range(3):
        seq.submit("a", lambda n=n: job("a", n, fail=n == 1))
        seq.submit("b", lambda n=n: job("b", n))
    await seq.wait()
    assert [n for k, n in seen if k == "a"] == [0, 2]
    assert [n for k, n in seen if k == "b"] == [0, 1, 2]


# --- config ----------------------------------------------------------------------------
CONFIG = """
database = "data/bridge.db"
[telegram]
proxy = "socks5://127.0.0.1:1080"
[[pairs]]
name = "news"
kind = "channel"
telegram = -1001
chaapar = 3658000000000000
[[pairs]]
kind = "group"
telegram = -1002
chaapar = "3658000000000001"
direction = "telegram_to_chaapar"
"""


def test_load_config(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(CONFIG, encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text('# tokens\nexport TELEGRAM_TOKEN="1:tg"\nCHAAPAR_TOKEN=2:ch\n', encoding="utf-8")
    environ = {"CHAAPAR_TOKEN": "from-env"}
    cfg = load_config(str(path), env_file=str(env_file), environ=environ)
    assert cfg.telegram_token == "1:tg" and cfg.chaapar_token == "from-env"
    assert cfg.telegram_proxy == "socks5://127.0.0.1:1080" and cfg.database == "data/bridge.db"
    news, group = cfg.pairs
    assert (news.kind, news.telegram_chat_id, news.chaapar_chat_id, news.direction) == (
        "channel", -1001, 3658000000000000, "both")
    assert group.name == "pair-2" and group.to_chaapar and not group.to_telegram
    assert cfg.by_chaapar[3658000000000001] is group


@pytest.mark.parametrize("body,message", [
    ("", "at least one"),
    ('[[pairs]]\nkind="room"\ntelegram=1\nchaapar=2', "kind"),
    ('[[pairs]]\nkind="group"\ntelegram=1', "required"),
    ('[[pairs]]\nkind="group"\ntelegram=1\nchaapar=2\ndirection="up"', "direction"),
    ('[[pairs]]\nkind="group"\ntelegram="x"\nchaapar=2', "integer"),
    ('[[pairs]]\nkind="group"\ntelegram=1\nchaapar=2\n[[pairs]]\nkind="group"\ntelegram=1\nchaapar=3',
     "more than one"),
    ("[[pairs]\n", "invalid TOML"),
])
def test_config_errors(tmp_path, body, message):
    path = tmp_path / "c.toml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(str(path), env_file=None, environ={"TELEGRAM_TOKEN": "a", "CHAAPAR_TOKEN": "b"})


def test_missing_tokens_and_file(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(CONFIG, encoding="utf-8")
    with pytest.raises(ConfigError, match="TELEGRAM_TOKEN, CHAAPAR_TOKEN"):
        load_config(str(path), env_file=None, environ={})
    with pytest.raises(ConfigError, match="not found"):
        load_config(str(tmp_path / "nope.toml"), env_file=None, environ={})


def test_env_file_does_not_override(tmp_path):
    f = tmp_path / ".env"
    f.write_text("A=1\nB='two words'\nnot a line\n", encoding="utf-8")
    environ = {"A": "keep"}
    read_env_file(f, environ)
    assert environ == {"A": "keep", "B": "two words"}


def test_cli_fatal_error_returns_1(tmp_path, monkeypatch):
    path = tmp_path / "c.toml"
    path.write_text(CONFIG, encoding="utf-8")
    monkeypatch.setenv("TELEGRAM_TOKEN", "1:tg")
    monkeypatch.setenv("CHAAPAR_TOKEN", "1:" + "0" * 32)
    monkeypatch.setenv("BRIDGE_DB", str(tmp_path / "db.sqlite3"))

    async def boom(config):
        raise TelegramError("getMe", 401, "Unauthorized")

    monkeypatch.setattr("chaapy_bridge.cli.run", boom)
    assert main(["-c", str(path), "--env-file", str(tmp_path / "none")]) == 1


def test_cli_check(tmp_path, monkeypatch, capsys):
    path = tmp_path / "c.toml"
    path.write_text(CONFIG, encoding="utf-8")
    monkeypatch.setenv("TELEGRAM_TOKEN", "1:tg")
    monkeypatch.setenv("CHAAPAR_TOKEN", "2:ch")
    assert main(["-c", str(path), "--env-file", str(tmp_path / "none"), "--check"]) == 0
    assert "news: channel telegram=-1001 chaapar=3658000000000000 direction=both" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        main(["-c", str(tmp_path / "missing.toml"), "--check"])
    assert e.value.code == 2


# --- store & text ----------------------------------------------------------------------
def test_store_links_and_cache(tmp_path):
    store = Store(str(tmp_path / "db.sqlite3"))
    store.add_link("tg", -1, 10, 5, 20, None)
    store.add_link("tg", -1, 10, 5, 21, "caption", "note")
    assert store.chaapar_for(-1, 10) == 20 and store.telegram_for(5, 21) == 10
    assert store.is_relayed("tg", -1, 10) and not store.is_relayed("ch", 5, 20)
    assert store.is_mirror("ch", 5, 21) and not store.is_mirror("tg", -1, 10)
    target = store.edit_target("tg", -1, 10)
    assert (target.chat_id, target.message_id, target.editable, target.note) == (5, 21, "caption", "note")
    store.cache_file("tg2ch", "u", "photo", "F")
    assert store.cached_file("tg2ch", "u", "photo") == "F" and store.cached_file("tg2ch", "u", "document") is None
    store.forget_file("tg2ch", "u", "photo")
    assert store.cached_file("tg2ch", "u", "photo") is None
    store.close()
    reopened = Store(str(tmp_path / "db.sqlite3"))  # persisted
    assert reopened.chaapar_for(-1, 10) == 20
    reopened.close()


def test_text_helpers():
    assert utf16_len("a😀") == 3
    assert truncate("abcdef", 4) == "abc…"
    assert truncate("😀😀😀", 4) == "😀…"
    assert split_text("aaa bbb ccc", 7) == ["aaa bbb", "ccc"]
    assert split_text("x" * 10, 4) == ["xxxx", "xxxx", "xx"]
    assert split_text("short", 100) == ["short"]
    assert split_text("😀😀", 1) == ["😀", "😀"]  # wider than the limit: no endless loop
    assert split_text("ab\ncd ef", 6) == ["ab\ncd", "ef"]
    assert render_plain("N", "body", 4000) == "N:\nbody"
    assert render_plain(None, "", 4000) == ""
    assert render_plain("N", "", 4000, note="!") == "N:\n!"
    assert render_html("A&B", "<x>", 1024) == "<b>A&amp;B:</b>\n&lt;x&gt;"
    long = render_html("N", "y" * 2000, 1024)
    assert utf16_len(long.replace("<b>", "").replace("</b>", "")) == 1024
