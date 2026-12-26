"""Limits of both Bot APIs (sizes in bytes, text lengths in UTF-16 code units)."""
from __future__ import annotations

MB = 1024 * 1024

# --- Chaapar (docs 2026-12-26: sendPhoto / sendDocument / sendVideo / sendVoice /
# sendMediaGroup / "سقف‌ها در یک نگاه") -------------------------------------------------
CHAAPAR_TEXT_MAX = 4000  # text and caption (also album and location captions)
CHAAPAR_PHOTO_MAX = 5 * MB
CHAAPAR_DOCUMENT_MAX = 25 * MB
CHAAPAR_VIDEO_MAX = 100 * MB  # sendVideo, and videos sent with sendDocument
CHAAPAR_VOICE_MAX = 25 * MB  # sendVoice (voice messages and audio files)
CHAAPAR_VOICE_DURATION_MAX = 3600  # sendVoice duration, seconds
CHAAPAR_ALBUM_MIN = 2  # sendMediaGroup: 2-10 photo/video items in one album message
CHAAPAR_ALBUM_MAX = 10
CHAAPAR_PHOTO_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "gif", "webp"})
CHAAPAR_VIDEO_EXTENSIONS = frozenset({"mp4", "mkv", "webm", "mov", "avi", "3gp", "m4v"})
CHAAPAR_VOICE_EXTENSIONS = frozenset({"ogg", "oga", "opus", "mp3", "wav", "m4a", "aac", "flac"})
CHAAPAR_DOCUMENT_EXTENSIONS = frozenset({
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "rtf", "csv", "ods", "odt", "odp",
    "zip", "rar", "7z", "tar", "gz", "mp3", "wav", "ogg",
}) | CHAAPAR_VIDEO_EXTENSIONS

# --- Telegram Bot API (cloud server) ---------------------------------------------
TELEGRAM_DOWNLOAD_MAX = 20 * MB  # getFile
TELEGRAM_UPLOAD_MAX = 50 * MB  # multipart upload, any file
TELEGRAM_PHOTO_UPLOAD_MAX = 10 * MB
TELEGRAM_TEXT_MAX = 4096
TELEGRAM_CAPTION_MAX = 1024
TELEGRAM_ALBUM_MAX = 10


def chaapar_limit(kind: str, extension: str) -> int:
    """Chaapar size limit of a file sent as ``kind`` (photo / video / voice / audio / document)."""
    if kind == "photo":
        return CHAAPAR_PHOTO_MAX
    if kind == "video":
        return CHAAPAR_VIDEO_MAX
    if kind in ("voice", "audio"):
        return CHAAPAR_VOICE_MAX
    return chaapar_document_limit(extension)


def chaapar_extensions(kind: str) -> frozenset:
    """Extensions Chaapar accepts for a file sent as ``kind``."""
    if kind == "photo":
        return CHAAPAR_PHOTO_EXTENSIONS
    if kind == "video":
        return CHAAPAR_VIDEO_EXTENSIONS
    if kind in ("voice", "audio"):
        return CHAAPAR_VOICE_EXTENSIONS
    return CHAAPAR_DOCUMENT_EXTENSIONS


def chaapar_document_limit(extension: str) -> int:
    """Chaapar size limit of a document with this (lower-case, dot-less) extension."""
    return CHAAPAR_VIDEO_MAX if extension in CHAAPAR_VIDEO_EXTENSIONS else CHAAPAR_DOCUMENT_MAX


def human_size(size: int) -> str:
    """``5242880`` -> ``"5 MB"`` (one decimal when needed)."""
    value = size / MB
    text = f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{text} MB"
