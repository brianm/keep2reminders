import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SyncPair:
    keep_note: str
    reminders_list: str


@dataclass
class Config:
    google_email: str
    keep_poll_interval: int
    sync_pairs: list[SyncPair]


def load_config(path: Path | None = None) -> Config:
    if path is None:
        path = Path.home() / ".config" / "keep2reminders" / "config.toml"

    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found: {path}\n"
            "Create it at ~/.config/keep2reminders/config.toml\n"
            "See README for format."
        )

    with open(path, "rb") as f:
        data = tomllib.load(f)

    if "google_email" not in data:
        raise ValueError("Config missing required field: google_email")

    if "sync" not in data or not data["sync"]:
        raise ValueError("Config missing required [[sync]] entries")

    sync_pairs = []
    for i, entry in enumerate(data["sync"]):
        if "keep_note" not in entry or "reminders_list" not in entry:
            raise ValueError(
                f"[[sync]] entry {i} must have 'keep_note' and 'reminders_list'"
            )
        sync_pairs.append(
            SyncPair(keep_note=entry["keep_note"], reminders_list=entry["reminders_list"])
        )

    return Config(
        google_email=data["google_email"],
        keep_poll_interval=data.get("keep_poll_interval", 30),
        sync_pairs=sync_pairs,
    )
