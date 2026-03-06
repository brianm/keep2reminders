import base64
import hashlib
import json
import logging
import os
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import gkeepapi
import requests
import requests.adapters
from Cryptodome.Cipher import PKCS1_v1_5
from Cryptodome.PublicKey import RSA
from urllib3.poolmanager import PoolManager

logger = logging.getLogger(__name__)

_TOKEN_FILE = Path.home() / ".config" / "keep2reminders" / "credentials.json"


def _creds_save(email: str, token: str) -> None:
    """Save credentials to a mode-600 JSON file."""
    _TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    _TOKEN_FILE.write_text(json.dumps({"email": email, "token": token}))
    _TOKEN_FILE.chmod(0o600)


def _creds_load() -> tuple[str, str] | None:
    """Load credentials from file. Returns (email, token) or None."""
    if not _TOKEN_FILE.exists():
        return None
    try:
        data = json.loads(_TOKEN_FILE.read_text())
        return data["email"], data["token"]
    except Exception:
        return None

# Stable fake Android device ID — any 16-char hex string works
_ANDROID_ID = "0123456789abcdef"

# Google's RSA public key for the Android auth API (from Google Play Services 7.3.29)
_GOOGLE_PUBLIC_KEY_B64 = (
    b"AAAAgMom/1a/v0lblO2Ubrt60J2gcuXSljGFQXgcyZWveWLEwo6prwgi3"
    b"iJIZdodyhKZQrNWp5nKJ3srRXcUW+F1BD3baEVGcmEgqaLZUNBjm057pK"
    b"RI16kB0YppeGx5qIQ5QjKzsR8ETQbKLNWgRY0QRNVz34kMJR3P/LgHax/"
    b"6rmf5AAAAAwEAAQ=="
)


class _GoogleAuthAdapter(requests.adapters.HTTPAdapter):
    """Mirrors gpsoauth's AuthHTTPAdapter: clears OP_NO_TICKET to avoid 403."""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.options &= ~ssl.OP_NO_TICKET  # type: ignore[attr-defined]
        self.poolmanager = PoolManager(*args, ssl_context=ctx, **kwargs)


def _get_master_token(email: str, password: str) -> str:
    """Exchange email + app-password for a Google master token.

    gpsoauth ≥1.1.0 switched to PKCS1_OAEP but Google's Android auth API
    still uses PKCS1_v1_5.  We implement the correct flow directly.
    """
    binary_key = base64.b64decode(_GOOGLE_PUBLIC_KEY_B64)

    # Parse the key: [4-byte big-endian mod_len][mod][4-byte big-endian exp_len][exp]
    mod_len = int.from_bytes(binary_key[:4], "big")
    n = int.from_bytes(binary_key[4 : 4 + mod_len], "big")
    exp_off = 4 + mod_len
    exp_len = int.from_bytes(binary_key[exp_off : exp_off + 4], "big")
    e = int.from_bytes(binary_key[exp_off + 4 : exp_off + 4 + exp_len], "big")

    key = RSA.construct((n, e))
    cipher = PKCS1_v1_5.new(key)
    plain = (email + "\x00" + password).encode("utf-8")
    encrypted = cipher.encrypt(plain)

    key_sig = hashlib.sha1(binary_key).digest()[:4]
    enc_password = base64.urlsafe_b64encode(b"\x00" + key_sig + encrypted).decode()

    session = requests.Session()
    session.mount("https://android.clients.google.com", _GoogleAuthAdapter())
    session.headers.update({
        "User-Agent": "GoogleAuth/1.4",
        "Accept-Encoding": "identity",
        "Content-Type": "application/x-www-form-urlencoded",
    })

    resp = session.post("https://android.clients.google.com/auth", data={
        "accountType": "HOSTED_OR_GOOGLE",
        "Email": email,
        "has_permission": "1",
        "add_account": "1",
        "EncryptedPasswd": enc_password,
        "service": "ac2dm",
        "source": "android",
        "androidId": _ANDROID_ID,
        "device_country": "us",
        "operatorCountry": "us",
        "lang": "en",
        "sdk_version": "17",
        "google_play_services_version": "240913000",
        "client_sig": "38918a453d07199354f8b19af05ec6562ced5788",
        "callerSig": "38918a453d07199354f8b19af05ec6562ced5788",
        "droidguard_results": "dummy123",
    }, verify=True)

    result = {}
    for line in resp.text.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            result[k] = v

    token = result.get("Token")
    if not token:
        error = result.get("Error", "unknown error")
        details = result.get("Info", "")
        raise ValueError(
            f"Master login failed: {error}"
            + (f" ({details})" if details else "")
        )
    return token


@dataclass
class KeepItem:
    id: str
    text: str
    checked: bool
    modified_at: datetime


class KeepClient:
    def __init__(self, email: str):
        self.email = email
        self._keep = gkeepapi.Keep()
        self._authenticated = False

    def login(self, password: str) -> None:
        """Authenticate with email + app password, store master token in Keychain."""
        master_token = _get_master_token(self.email, password)
        self._store_and_auth(master_token)

    def login_with_oauth_token(self, oauth_token: str) -> None:
        """Exchange a browser oauth_token cookie for a master token and authenticate.

        Obtain the oauth_token by visiting https://accounts.google.com/EmbeddedSetup,
        logging in, and extracting the 'oauth_token' cookie value.
        """
        import gpsoauth
        result = gpsoauth.exchange_token(self.email, oauth_token, _ANDROID_ID)
        master_token = result.get("Token")
        if not master_token:
            error = result.get("Error", "unknown error")
            raise ValueError(f"Token exchange failed: {error}")
        self._store_and_auth(master_token)

    def _store_and_auth(self, master_token: str) -> None:
        self._keep.authenticate(self.email, master_token)
        _creds_save(self.email, master_token)
        self._authenticated = True
        logger.info("Authenticated with Google Keep, credentials saved to %s", _TOKEN_FILE)

    def resume(self) -> bool:
        """Load token from credentials file and resume session. Returns False if not found."""
        creds = _creds_load()
        if not creds:
            return False
        email, token = creds
        self._keep.authenticate(email, token)
        self._authenticated = True
        logger.debug("Resumed Google Keep session from %s", _TOKEN_FILE)
        return True

    def sync(self) -> None:
        """Pull latest state from Google Keep servers."""
        if not self._authenticated:
            raise RuntimeError("Not authenticated — call login() or resume() first")
        self._keep.sync()
        logger.debug("Keep sync complete")

    def get_note(self, title: str) -> gkeepapi.node.List | None:
        """Find a Keep checklist note by title (case-insensitive)."""
        for note in self._keep.all():
            if isinstance(note, gkeepapi.node.List) and note.title.strip().lower() == title.strip().lower():
                return note
        return None

    def get_items(self, note: gkeepapi.node.List) -> list[KeepItem]:
        """Return all non-deleted checklist items in the note."""
        items = []
        for item in note.items:
            if item.deleted:
                continue
            # gkeepapi timestamps are naive UTC datetimes
            ts = item.timestamps.updated
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            items.append(KeepItem(
                id=item.id,
                text=item.text,
                checked=item.checked,
                modified_at=ts,
            ))
        return items

    def add_item(self, note: gkeepapi.node.List, text: str) -> str:
        """Add a new unchecked item to the note. Returns the new item's ID."""
        item = note.add(text, False)
        logger.debug("Added Keep item %r to note %r", text, note.title)
        return item.id

    def set_item_checked(self, note: gkeepapi.node.List, item_id: str, checked: bool) -> None:
        """Set the checked state of an item by ID."""
        for item in note.items:
            if item.id == item_id:
                item.checked = checked
                logger.debug("Set Keep item %s checked=%s", item_id, checked)
                return
        logger.warning("Keep item %s not found in note %r", item_id, note.title)

    def set_item_text(self, note: gkeepapi.node.List, item_id: str, text: str) -> None:
        """Update the text of an item by ID."""
        for item in note.items:
            if item.id == item_id:
                item.text = text
                logger.debug("Updated Keep item %s text=%r", item_id, text)
                return
        logger.warning("Keep item %s not found in note %r", item_id, note.title)

    def delete_item(self, note: gkeepapi.node.List, item_id: str) -> None:
        """Delete (soft-delete) an item by ID."""
        for item in note.items:
            if item.id == item_id:
                item.delete()
                logger.debug("Deleted Keep item %s", item_id)
                return
        logger.warning("Keep item %s not found in note %r for deletion", item_id, note.title)
