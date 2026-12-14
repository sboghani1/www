from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


@dataclass(frozen=True)
class Config:
    bot_token: str
    allowed_user_id: int
    # The bot's @username; startup refuses to run under another identity.
    expected_username: str
    state_dir: Path
    grade_interval_seconds: int = 600

    @classmethod
    def from_env(cls) -> "Config":
        allowed_user_id = int(_required("TELEGRAM_ALLOWED_USER_ID"))
        if allowed_user_id <= 0:
            raise ValueError("TELEGRAM_ALLOWED_USER_ID must be positive")
        state_dir = Path(os.getenv("PELL_STATE_DIR", "/var/lib/pell-bot"))
        if not state_dir.is_absolute():
            raise ValueError("PELL_STATE_DIR must be absolute")
        interval = int(os.getenv("PELL_GRADE_INTERVAL_SECONDS", "600"))
        if interval <= 0:
            raise ValueError("PELL_GRADE_INTERVAL_SECONDS must be positive")
        return cls(
            bot_token=_required("PELL_BOT_TOKEN"),
            allowed_user_id=allowed_user_id,
            expected_username=_required("PELL_EXPECTED_USERNAME").lstrip("@"),
            state_dir=state_dir,
            grade_interval_seconds=interval,
        )

    @property
    def database_path(self) -> Path:
        return self.state_dir / "pell.db"
