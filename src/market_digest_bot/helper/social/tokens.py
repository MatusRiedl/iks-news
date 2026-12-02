"""Sign-in tokens that change while the bot runs: TikTok and X refresh tokens (a new one on every refresh,
the old one stops working) and the Instagram token (renewed by the bot every week).

The owner puts the first token in `.env.helper`. After that the file in DATA_DIR wins, because the env value
is used up by the first refresh. A different env value means the owner signed in again, so it replaces the
stored one. The file is readable by its owner only, and no token is ever logged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)
# From this long before a token runs out, the card, /helper_status and the log say so.
WARN_BEFORE_SECONDS = 14 * 86400


@dataclass(slots=True)
class TokenRecord:
    seed: str  # which env value this record came from (a short hash, not the token)
    token: str
    seeded_at: float
    refreshed_at: float | None = None  # the last successful refresh; None until the first
    expires_at: float | None = None  # when `token` stops working, if the platform said

    def __repr__(self) -> str:  # never print the token
        return f"TokenRecord(seed={self.seed!r}, refreshed_at={self.refreshed_at}, expires_at={self.expires_at})"


def _seed(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def write_private_json(path: Path, payload: Any) -> None:
    """Like `storage.atomic_write_json`, but the file is created owner-only before anything is written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    if os.name == "posix":
        os.chmod(tmp, 0o600)  # a temp file left over from a crash may have other bits
    os.replace(tmp, path)


class TokenStore:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        self._records: dict[str, TokenRecord] = self._load()
        # Set while the file could not be written; the tokens are then held in memory and saved next time.
        self.save_error: str | None = None

    def _load(self) -> dict[str, TokenRecord]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            LOGGER.warning("Could not read %s; the sign-in tokens start again from .env.helper", self.path)
            return {}
        records: dict[str, TokenRecord] = {}
        for platform, row in (raw.get("tokens") or {}).items() if isinstance(raw, dict) else ():
            try:
                records[str(platform)] = TokenRecord(
                    seed=str(row["seed"]), token=str(row["token"]), seeded_at=float(row["seeded_at"]),
                    refreshed_at=None if row.get("refreshed_at") is None else float(row["refreshed_at"]),
                    expires_at=None if row.get("expires_at") is None else float(row["expires_at"]),
                )
            except (KeyError, TypeError, ValueError):
                LOGGER.warning("Ignoring a damaged %s entry in %s", platform, self.path)
        return records

    def save(self) -> bool:
        payload = {"version": 1, "tokens": {
            platform: {"seed": r.seed, "token": r.token, "seeded_at": r.seeded_at,
                       "refreshed_at": r.refreshed_at, "expires_at": r.expires_at}
            for platform, r in self._records.items()
        }}
        try:
            write_private_json(self.path, payload)
        except OSError as exc:
            if self.save_error is None:
                LOGGER.error("Could not save the sign-in tokens to %s (%s); they are kept in memory until it works",
                             self.path, type(exc).__name__)
            self.save_error = f"token file not saved ({type(exc).__name__})"
            return False
        self.save_error = None
        return True

    def get(self, platform: str, env_value: str, *, life_seconds: float | None = None) -> TokenRecord:
        """The current token for `platform`, from the file, or from `env_value` when that is new.
        `life_seconds` is how long a fresh env token is assumed to last (Instagram's 60 days)."""
        seed = _seed(env_value)
        record = self._records.get(platform)
        if record is None or record.seed != seed:
            now = self._clock()
            if record is not None:
                LOGGER.info("New %s token in .env.helper; using it instead of the stored one", platform)
            record = TokenRecord(seed=seed, token=env_value, seeded_at=now,
                                 expires_at=now + life_seconds if life_seconds else None)
            self._records[platform] = record
            self.save()
        elif self.save_error is not None:
            self.save()
        return record

    def update(self, platform: str, token: str | None, expires_at: float | None) -> TokenRecord:
        """After a successful refresh: keep the new token (or the old one if none came back) and save it
        before it is used, so a crash can't lose a token the platform has already replaced."""
        record = self._records[platform]
        if token:
            record.token = token
        record.refreshed_at = self._clock()
        if expires_at is not None:
            record.expires_at = expires_at
        self.save()
        return record


def expiry_notice(expires_at: float | None, now: float) -> str | None:
    """The card's note once a token is close to running out."""
    if expires_at is None or expires_at - now > WARN_BEFORE_SECONDS:
        return None
    if expires_at <= now:
        return "needs a new sign-in"
    return f"sign-in runs out <t:{int(expires_at)}:R>"
