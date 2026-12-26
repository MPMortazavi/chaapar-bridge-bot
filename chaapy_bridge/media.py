"""How each message type maps to the other side (pure functions, no I/O)."""
from __future__ import annotations

import mimetypes
import os
from dataclasses import dataclass
from typing import Any, Dict, Optional, Union

from . import limits

# Persian labels used in notices
LABEL_PHOTO = "عکس"
LABEL_VIDEO = "ویدیو"
LABEL_DOCUMENT = "فایل"
LABEL_AUDIO = "فایل صوتی"
LABEL_VOICE = "پیام صوتی"
LABEL_VIDEO_NOTE = "پیام ویدیویی"
LABEL_ANIMATION = "گیف"
LABEL_STICKER = "استیکر"

_MIME_EXT = {
    "image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp",
    "video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm", "video/x-matroska": "mkv",
    "video/3gpp": "3gp", "video/x-msvideo": "avi", "video/x-m4v": "m4v",
    "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/ogg": "ogg", "audio/opus": "ogg",
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/mp4": "m4a", "audio/x-m4a": "m4a",
    "audio/flac": "flac", "application/pdf": "pdf", "application/zip": "zip",
}


def extension_of(filename: Optional[str]) -> str:
    """``"Report.PDF"`` -> ``"pdf"``; ``""`` when there is none."""
    return os.path.splitext(filename or "")[1].lstrip(".").lower()


def extension_for_mime(mime: Optional[str]) -> str:
    if not mime:
        return ""
    mime = mime.split(";", 1)[0].strip().lower()
    if mime in _MIME_EXT:
        return _MIME_EXT[mime]
    guessed = mimetypes.guess_extension(mime) or ""
    return guessed.lstrip(".").lower()


def file_name(name: Optional[str], mime: Optional[str], default_stem: str, default_ext: str) -> str:
    """A file name that always has an extension (from the name, the MIME type or the default)."""
    name = os.path.basename((name or "").strip())
    if name and extension_of(name):
        return name
    ext = extension_for_mime(mime) or default_ext
    stem = name or default_stem
    return f"{stem}.{ext}" if ext else stem


# =====================================================================================
# Telegram -> Chaapar
# =====================================================================================
#: how a Telegram file is sent on Chaapar: sendPhoto / sendVideo / sendVoice (voice message,
#: positive duration) / sendVoice without duration (audio file) / sendDocument
PHOTO, VIDEO, VOICE, AUDIO, DOCUMENT = "photo", "video", "voice", "audio", "document"
#: kinds Chaapar accepts in an album (sendMediaGroup)
ALBUM_KINDS = (PHOTO, VIDEO)


@dataclass(frozen=True)
class TelegramFile:
    """A Telegram file to re-send on Chaapar; ``kind`` picks the Chaapar method."""

    label: str
    file_id: str
    unique_id: Optional[str]
    size: Optional[int]
    filename: str
    kind: str
    duration: Optional[int] = None  # seconds, voice messages only

    @property
    def extension(self) -> str:
        return extension_of(self.filename)

    @property
    def as_photo(self) -> bool:
        return self.kind == PHOTO

    @property
    def chaapar_method(self) -> str:
        """``photo`` / ``video`` / ``voice`` / ``audio`` / ``document`` (also the file_id cache key)."""
        return self.kind


@dataclass(frozen=True)
class TelegramLocation:
    """A Telegram location or venue, sent with Chaapar's sendLocation."""

    latitude: float
    longitude: float
    title: Optional[str] = None


def _tg_file(label: str, obj: Dict[str, Any], filename: str, kind: str,
             duration: Optional[int] = None) -> TelegramFile:
    size = obj.get("file_size")
    return TelegramFile(label=label, file_id=str(obj["file_id"]), unique_id=obj.get("file_unique_id"),
                        size=size if isinstance(size, int) else None, filename=filename, kind=kind,
                        duration=duration)


def _video_or_document(label: str, obj: Dict[str, Any], filename: str) -> TelegramFile:
    kind = VIDEO if extension_of(filename) in limits.CHAAPAR_VIDEO_EXTENSIONS else DOCUMENT
    return _tg_file(label, obj, filename, kind)


def _voice_duration(value: Any) -> int:
    """A positive duration (Chaapar shows the voice bubble only for ``duration > 0``), at most 3600."""
    seconds = value if isinstance(value, int) and not isinstance(value, bool) else 0
    return min(max(seconds, 1), limits.CHAAPAR_VOICE_DURATION_MAX)


def best_photo_size(sizes: Any) -> Optional[Dict[str, Any]]:
    """The largest ``PhotoSize`` that fits Chaapar's photo limit (else the smallest one)."""
    items = [s for s in (sizes or []) if isinstance(s, dict) and s.get("file_id")]
    if not items:
        return None
    items.sort(key=lambda s: (int(s.get("width") or 0) * int(s.get("height") or 0), int(s.get("file_size") or 0)))
    fitting = [s for s in items if not isinstance(s.get("file_size"), int) or s["file_size"] <= limits.CHAAPAR_PHOTO_MAX]
    return fitting[-1] if fitting else items[0]


def telegram_content(msg: Dict[str, Any]) -> Union[TelegramFile, TelegramLocation, str, None]:
    """What to send to Chaapar for a Telegram message.

    Returns a :class:`TelegramFile`, a :class:`TelegramLocation`, a placeholder text
    (``str``) for content Chaapar cannot show natively, or ``None`` for plain text and
    for service messages. Plain text is handled by the caller (``msg["text"]``).
    """
    if msg.get("photo"):
        best = best_photo_size(msg["photo"])
        if best is not None:
            return _tg_file(LABEL_PHOTO, best, "photo.jpg", PHOTO)
    if isinstance(msg.get("animation"), dict):  # also carries "document": check it first
        a = msg["animation"]
        if (a.get("mime_type") or "").lower() == "image/gif":
            return _tg_file(LABEL_ANIMATION, a, "animation.gif", PHOTO)
        return _video_or_document(LABEL_ANIMATION, a,
                                  file_name(a.get("file_name"), a.get("mime_type"), "animation", "mp4"))
    if isinstance(msg.get("video"), dict):
        v = msg["video"]
        return _video_or_document(LABEL_VIDEO, v, file_name(v.get("file_name"), v.get("mime_type"), "video", "mp4"))
    if isinstance(msg.get("video_note"), dict):
        return _tg_file(LABEL_VIDEO_NOTE, msg["video_note"], "video_note.mp4", VIDEO)
    if isinstance(msg.get("voice"), dict):
        v = msg["voice"]
        name = file_name(None, v.get("mime_type"), "voice", "ogg")
        if extension_of(name) in limits.CHAAPAR_VOICE_EXTENSIONS:
            return _tg_file(LABEL_VOICE, v, name, VOICE, _voice_duration(v.get("duration")))
        return _tg_file(LABEL_VOICE, v, name, DOCUMENT)
    if isinstance(msg.get("audio"), dict):
        a = msg["audio"]
        name = file_name(a.get("file_name"), a.get("mime_type"), "audio", "mp3")
        kind = AUDIO if extension_of(name) in limits.CHAAPAR_VOICE_EXTENSIONS else DOCUMENT
        return _tg_file(LABEL_AUDIO, a, name, kind)
    if isinstance(msg.get("document"), dict):
        d = msg["document"]
        name = file_name(d.get("file_name"), d.get("mime_type"), "file", "")
        as_photo = extension_of(name) in limits.CHAAPAR_PHOTO_EXTENSIONS
        return _tg_file(LABEL_PHOTO if as_photo else LABEL_DOCUMENT, d, name, PHOTO if as_photo else DOCUMENT)
    if isinstance(msg.get("sticker"), dict):
        s = msg["sticker"]
        emoji = s.get("emoji") or ""
        if s.get("is_video"):
            return _tg_file(LABEL_STICKER, s, "sticker.webm", VIDEO)
        if s.get("is_animated"):
            thumb = s.get("thumbnail") or s.get("thumb")
            if isinstance(thumb, dict) and thumb.get("file_id"):
                return _tg_file(LABEL_STICKER, thumb, "sticker.webp", PHOTO)
            return f"[{LABEL_STICKER} {emoji}]".replace(" ]", "]")
        return _tg_file(LABEL_STICKER, s, "sticker.webp", PHOTO)
    if isinstance(msg.get("venue"), dict):
        v = msg["venue"]
        loc = v.get("location") or {}
        title = " — ".join(x for x in (v.get("title"), v.get("address")) if x)
        return _location(loc, title) or location_text(loc.get("latitude"), loc.get("longitude"), title)
    if isinstance(msg.get("location"), dict):
        loc = msg["location"]
        return _location(loc) or location_text(loc.get("latitude"), loc.get("longitude"))
    if isinstance(msg.get("contact"), dict):
        c = msg["contact"]
        who = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
        return f"👤 مخاطب: {who}\n📞 {c.get('phone_number', '')}".strip()
    if isinstance(msg.get("poll"), dict):
        p = msg["poll"]
        options = "\n".join(f"▫️ {o.get('text', '')}" for o in p.get("options") or [] if isinstance(o, dict))
        return f"📊 نظرسنجی: {p.get('question', '')}\n{options}".strip()
    if isinstance(msg.get("dice"), dict):
        d = msg["dice"]
        return f"{d.get('emoji', '🎲')} {d.get('value', '')}".strip()
    for key in ("story", "game", "invoice", "giveaway", "paid_media", "checklist"):
        if key in msg:
            return "[پیامی از تلگرام که در چاپار پشتیبانی نمی‌شود]"
    return None


def _location(loc: Dict[str, Any], title: Optional[str] = None) -> Optional[TelegramLocation]:
    lat, lng = loc.get("latitude"), loc.get("longitude")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lat, lng)):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return TelegramLocation(float(lat), float(lng), title or None)


def location_text(lat: Any, lng: Any, title: Optional[str] = None) -> str:
    link = f"https://www.openstreetmap.org/?mlat={lat}&mlon={lng}#map=16/{lat}/{lng}"
    head = f"📍 {title}" if title else "📍 موقعیت مکانی"
    return f"{head}\n{lat}, {lng}\n{link}"


# =====================================================================================
# Chaapar -> Telegram
# =====================================================================================
def chaapar_method(kind: Optional[str], mime: Optional[str]) -> str:
    """Telegram send method for a Chaapar file of ``kind`` (media_type / album item type)."""
    kind = (kind or "").lower()
    if kind == "photo":
        return "sendAnimation" if (mime or "").lower() == "image/gif" else "sendPhoto"
    return {"video": "sendVideo", "voice": "sendVoice", "audio": "sendAudio"}.get(kind, "sendDocument")


TELEGRAM_LABELS = {
    "sendPhoto": LABEL_PHOTO, "sendAnimation": LABEL_ANIMATION, "sendVideo": LABEL_VIDEO,
    "sendVoice": LABEL_VOICE, "sendAudio": LABEL_AUDIO, "sendDocument": LABEL_DOCUMENT,
}

_DEFAULT_NAMES = {
    "sendPhoto": ("photo", "jpg"), "sendAnimation": ("animation", "gif"), "sendVideo": ("video", "mp4"),
    "sendVoice": ("voice", "ogg"), "sendAudio": ("audio", "mp3"), "sendDocument": ("file", ""),
}


def chaapar_file_name(method: str, name: Optional[str], mime: Optional[str]) -> str:
    stem, ext = _DEFAULT_NAMES[method]
    return file_name(name, mime, stem, ext)


def telegram_upload_limit(method: str) -> int:
    return limits.TELEGRAM_PHOTO_UPLOAD_MAX if method == "sendPhoto" else limits.TELEGRAM_UPLOAD_MAX
