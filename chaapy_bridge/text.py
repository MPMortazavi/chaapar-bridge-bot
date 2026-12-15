"""Text helpers: UTF-16 lengths, splitting, the sender prefix and Persian notices."""
from __future__ import annotations

import html
from typing import List, Optional

ELLIPSIS = "…"


def utf16_len(text: str) -> int:
    """Length as both APIs count it (an emoji outside the BMP counts as 2)."""
    return len(text.encode("utf-16-le")) // 2


def truncate(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` UTF-16 units, ending with an ellipsis when cut."""
    if utf16_len(text) <= limit:
        return text
    budget = limit - 1
    out: List[str] = []
    used = 0
    for ch in text:
        n = utf16_len(ch)
        if used + n > budget:
            break
        out.append(ch)
        used += n
    return "".join(out).rstrip() + ELLIPSIS


def split_text(text: str, limit: int) -> List[str]:
    """Split ``text`` into chunks of at most ``limit`` UTF-16 units.

    Prefers to cut at a newline, then at a space, in the second half of a chunk.
    Never returns an empty list for a non-empty text, and no chunk is empty.
    """
    chunks: List[str] = []
    rest = text
    while utf16_len(rest) > limit:
        # longest prefix that fits
        used = 0
        cut = 0
        for i, ch in enumerate(rest):
            n = utf16_len(ch)
            if used + n > limit:
                break
            used += n
            cut = i + 1
        cut = max(cut, 1)  # a single character wider than the limit: never loop forever
        window = rest[:cut]
        best = -1
        if cut < len(rest) and rest[cut] in "\n ":
            best = cut  # the window ends exactly at a separator
        else:
            for sep in ("\n", " "):
                pos = window.rfind(sep)
                if pos >= cut // 2:
                    best = pos
                    break
        if best > 0:
            chunk, rest = window[:best], rest[best + 1:]
        else:
            chunk, rest = window, rest[cut:]
        if chunk.strip():
            chunks.append(chunk)
    if rest.strip() or not chunks:
        chunks.append(rest)
    return chunks


def plain_header(name: Optional[str]) -> str:
    """Sender line for Chaapar (no formatting support): ``"Name:"``."""
    return f"{name}:" if name else ""


def html_header(name: Optional[str]) -> str:
    """Sender line for Telegram (HTML parse mode): ``"<b>Name:</b>"``."""
    return f"<b>{html.escape(name)}:</b>" if name else ""


def join_lines(*parts: Optional[str]) -> str:
    """Join the non-empty parts with newlines."""
    return "\n".join(p for p in parts if p)


def render_plain(name: Optional[str], body: str, limit: int, note: Optional[str] = None) -> str:
    """Chaapar text: ``Name:`` line, an optional notice line, then the body (truncated to fit)."""
    head = join_lines(plain_header(name), note)
    if not body:
        return truncate(head, limit)
    if not head:
        return truncate(body, limit)
    budget = limit - utf16_len(head) - 1
    if budget <= 1:
        return truncate(head, limit)
    return f"{head}\n{truncate(body, budget)}"


def render_html(name: Optional[str], body: str, limit: int, note: Optional[str] = None) -> str:
    """Telegram HTML text: bold ``Name:``, notice line, escaped body; visible length <= limit."""
    visible_head = join_lines(plain_header(name), note)
    head = join_lines(html_header(name), html.escape(note) if note else None)
    if not body:
        return head
    if not head:
        return html.escape(truncate(body, limit))
    budget = limit - utf16_len(visible_head) - 1
    if budget <= 1:
        return head
    return f"{head}\n{html.escape(truncate(body, budget))}"


def visible_len(name: Optional[str], body: str, note: Optional[str] = None) -> int:
    """Visible (parsed) length of what :func:`render_plain`/:func:`render_html` would produce."""
    return utf16_len(join_lines(plain_header(name), note, body))


# --- Persian notices ------------------------------------------------------------
def notice(label: str, reason: str) -> str:
    return f"⚠️ {label} منتقل نشد: {reason}"


def reason_too_big_download(limit: str) -> str:
    return f"حجم آن بیش از {limit} است و ربات تلگرام نمی‌تواند آن را دریافت کند."


def reason_too_big(size: str, limit: str, platform: str) -> str:
    return f"حجم آن ({size}) از سقف {limit} در {platform} بیشتر است."


def reason_bad_format(extension: str) -> str:
    shown = f".{extension}" if extension else "بدون پسوند"
    return f"فرمت «{shown}» در چاپار پشتیبانی نمی‌شود."


REASON_SEND_FAILED = "ارسال آن با خطا روبه‌رو شد."
REASON_DOWNLOAD_FAILED = "دریافت آن از مبدأ ممکن نشد."
