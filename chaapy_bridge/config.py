"""Configuration: tokens from the environment (or a ``.env`` file), pairs from TOML."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, MutableMapping, Optional

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10
    import tomli as tomllib

CHANNEL = "channel"
GROUP = "group"
BOTH = "both"
TO_CHAAPAR = "telegram_to_chaapar"
TO_TELEGRAM = "chaapar_to_telegram"
DIRECTIONS = (BOTH, TO_CHAAPAR, TO_TELEGRAM)


class ConfigError(ValueError):
    """The configuration is missing or invalid."""


@dataclass(frozen=True)
class Pair:
    """One mirrored pair: a Telegram chat and a Chaapar chat of the same kind."""

    name: str
    kind: str  # "channel" | "group"
    telegram_chat_id: int
    chaapar_chat_id: int
    direction: str = BOTH

    @property
    def is_group(self) -> bool:
        return self.kind == GROUP

    @property
    def to_chaapar(self) -> bool:
        return self.direction in (BOTH, TO_CHAAPAR)

    @property
    def to_telegram(self) -> bool:
        return self.direction in (BOTH, TO_TELEGRAM)


@dataclass
class Config:
    telegram_token: str
    chaapar_token: str
    pairs: List[Pair]
    database: str = "bridge.sqlite3"
    telegram_proxy: Optional[str] = None
    telegram_api_url: str = "https://api.telegram.org"
    chaapar_api_url: str = "https://web.chaapar.ir"
    log_level: str = "INFO"
    by_telegram: Dict[int, Pair] = field(default_factory=dict, repr=False)
    by_chaapar: Dict[int, Pair] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.by_telegram = {}
        self.by_chaapar = {}
        for pair in self.pairs:
            if pair.telegram_chat_id in self.by_telegram:
                raise ConfigError(f"Telegram chat {pair.telegram_chat_id} is used by more than one pair")
            if pair.chaapar_chat_id in self.by_chaapar:
                raise ConfigError(f"Chaapar chat {pair.chaapar_chat_id} is used by more than one pair")
            self.by_telegram[pair.telegram_chat_id] = pair
            self.by_chaapar[pair.chaapar_chat_id] = pair


def read_env_file(path: Path, environ: MutableMapping[str, str]) -> None:
    """Load ``KEY=VALUE`` lines into ``environ`` without overriding variables already set."""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in environ:
            environ[key] = value


def _int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value.strip())
        raise ConfigError(f"{where} must be an integer chat id, got {value!r}")
    return value


def parse_pairs(items: Any) -> List[Pair]:
    if not isinstance(items, list) or not items:
        raise ConfigError("the config needs at least one [[pairs]] entry")
    pairs: List[Pair] = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ConfigError(f"pairs #{i} must be a table")
        name = str(item.get("name") or f"pair-{i}")
        kind = str(item.get("kind") or "").lower()
        if kind not in (CHANNEL, GROUP):
            raise ConfigError(f"pairs '{name}': kind must be 'channel' or 'group'")
        direction = str(item.get("direction") or BOTH).lower()
        if direction not in DIRECTIONS:
            raise ConfigError(f"pairs '{name}': direction must be one of {', '.join(DIRECTIONS)}")
        if "telegram" not in item or "chaapar" not in item:
            raise ConfigError(f"pairs '{name}': both 'telegram' and 'chaapar' chat ids are required")
        pairs.append(Pair(name=name, kind=kind,
                          telegram_chat_id=_int(item["telegram"], f"pairs '{name}' telegram"),
                          chaapar_chat_id=_int(item["chaapar"], f"pairs '{name}' chaapar"),
                          direction=direction))
    return pairs


def load_config(path: Optional[str] = None, *, env_file: Optional[str] = ".env",
                environ: Optional[MutableMapping[str, str]] = None) -> Config:
    """Read the TOML file at ``path`` (default ``$BRIDGE_CONFIG`` or ``config.toml``).

    Tokens come from ``TELEGRAM_TOKEN`` / ``CHAAPAR_TOKEN``; ``TELEGRAM_PROXY``,
    ``BRIDGE_DB`` and ``LOG_LEVEL`` override the file.
    """
    env: MutableMapping[str, str] = os.environ if environ is None else environ
    if env_file and Path(env_file).is_file():
        read_env_file(Path(env_file), env)
    path = path or env.get("BRIDGE_CONFIG") or "config.toml"
    file = Path(path)
    if not file.is_file():
        raise ConfigError(f"config file not found: {file}")
    try:
        data: Mapping[str, Any] = tomllib.loads(file.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{file}: invalid TOML: {e}") from e

    telegram_token = (env.get("TELEGRAM_TOKEN") or "").strip()
    chaapar_token = (env.get("CHAAPAR_TOKEN") or "").strip()
    missing = [n for n, v in (("TELEGRAM_TOKEN", telegram_token), ("CHAAPAR_TOKEN", chaapar_token)) if not v]
    if missing:
        raise ConfigError(f"missing environment variable(s): {', '.join(missing)}")

    telegram = data.get("telegram") or {}
    chaapar = data.get("chaapar") or {}
    if not isinstance(telegram, dict) or not isinstance(chaapar, dict):
        raise ConfigError("[telegram] and [chaapar] must be tables")
    proxy = (env.get("TELEGRAM_PROXY") or telegram.get("proxy") or "").strip() or None
    return Config(
        telegram_token=telegram_token,
        chaapar_token=chaapar_token,
        pairs=parse_pairs(data.get("pairs")),
        database=str(env.get("BRIDGE_DB") or data.get("database") or "bridge.sqlite3"),
        telegram_proxy=proxy,
        telegram_api_url=str(telegram.get("api_url") or "https://api.telegram.org"),
        chaapar_api_url=str(chaapar.get("api_url") or "https://web.chaapar.ir"),
        log_level=str(env.get("LOG_LEVEL") or data.get("log_level") or "INFO").upper(),
    )
