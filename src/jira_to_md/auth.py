"""
Credential storage.

Two backends are supported, both encrypting the API token at rest:

    1. keyring (default) — stores the token in the OS-native credential
       vault: macOS Keychain, Windows Credential Manager, or Linux
       Secret Service. Zero friction for the user.

    2. encrypted_file (--password) — Fernet-encrypted blob in a file
       under the user's config directory. Unlocked with a passphrase
       the user types every run. Useful on headless servers without a
       keyring backend, or when the user prefers a portable encrypted
       file.

Non-secret data (site URL, email, choice of backend) is stored in
plain JSON in `config.json` regardless of which backend is in use.
Only the API token itself is protected.

Public API:
    Credentials                 — dataclass holding (site, email, api_token)
    CredentialStore             — saves / loads / resets credentials
    CredentialsNotFoundError    — raised when nothing is stored
    normalize_site              — strip protocol + trailing slash
    get_config_dir              — platform-appropriate config directory
"""

from __future__ import annotations

import base64
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

import keyring
import keyring.errors
import platformdirs
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

log = logging.getLogger(__name__)


# --- Constants --------------------------------------------------------------

APP_NAME = "jira-to-md"  # Used by platformdirs to pick a config directory.

# Identifier used when storing the API token in the OS keyring.
KEYRING_SERVICE_NAME = "jira-to-md"

# File names inside the config directory.
CONFIG_FILE_NAME = "config.json"
ENCRYPTED_FILE_NAME = "credentials.enc"

# PBKDF2 iteration count — OWASP 2023 recommendation for PBKDF2-SHA256.
# Higher = harder to brute-force, but also slower for the legitimate user.
# 600,000 takes ~0.3 s on a typical laptop, which is the right balance.
PBKDF2_ITERATIONS = 600_000

# Length of the random salt used by Fernet password derivation, in bytes.
PBKDF2_SALT_BYTES = 16

# Minimum length we'll accept for a user-chosen passphrase.
MIN_PASSPHRASE_LENGTH = 8


# --- Credentials value object ----------------------------------------------

@dataclass
class Credentials:
    """The three things we need to talk to Jira.

    We use a `dataclass` here — it's a small Python feature that gives us
    auto-generated __init__ / __repr__ / __eq__ from just the field
    declarations. The alternative would be ~15 lines of boilerplate.
    """
    site: str       # e.g. "mycompany.atlassian.net"
    email: str      # e.g. "user@company.com"
    api_token: str  # e.g. "ATATT3xFfGF0..."

    @classmethod
    def from_env(cls) -> Credentials | None:
        """Build a Credentials from environment variables, if all three
        are set. Useful for CI scripts and automation where prompting
        and on-disk credential stores don't make sense.

        Returns `None` if any of the three env vars is missing.
        """
        site = os.environ.get("JIRA_SITE")
        email = os.environ.get("JIRA_EMAIL")
        token = os.environ.get("JIRA_API_TOKEN")
        if site and email and token:
            return cls(
                site=normalize_site(site),
                email=email,
                api_token=token,
            )
        return None

    def redacted(self) -> str:
        """Return a description of these creds that is safe to log.

        We never log the full API token. We show only the first 4
        characters plus the total length, which is enough to
        distinguish two different tokens during debugging.
        """
        head = self.api_token[:4] if self.api_token else ""
        return (
            f"site={self.site} email={self.email} "
            f"token={head}…({len(self.api_token)} chars)"
        )


# --- Helpers ---------------------------------------------------------------

def normalize_site(site: str) -> str:
    """Strip protocol scheme and trailing slashes from a site URL.

    Users sometimes paste 'https://foo.atlassian.net/' with the full
    URL; the rest of the code wants just 'foo.atlassian.net'. This
    function lets the user paste either form.

    Examples:
        normalize_site("https://mycompany.atlassian.net/")  -> "mycompany.atlassian.net"
        normalize_site("mycompany.atlassian.net")           -> "mycompany.atlassian.net"
    """
    site = site.strip()
    for prefix in ("https://", "http://"):
        if site.lower().startswith(prefix):
            site = site[len(prefix):]
    return site.rstrip("/")


def get_config_dir() -> Path:
    """Return the platform-appropriate user config directory, creating
    it if necessary.

    `platformdirs.user_config_dir(APP_NAME)` returns:
      - macOS:   ~/Library/Application Support/jira-to-md
      - Linux:   ~/.config/jira-to-md
      - Windows: %LOCALAPPDATA%\\jira-to-md
    """
    config_dir = Path(platformdirs.user_config_dir(APP_NAME))
    config_dir.mkdir(parents=True, exist_ok=True)
    # On Unix, lock the directory to owner-only (mode 0o700) so that
    # other users on the same machine cannot read it. On Windows, file
    # ACLs handle this differently and `os.chmod` is mostly a no-op.
    if os.name != "nt":
        try:
            os.chmod(config_dir, 0o700)
        except OSError:
            # Best-effort — not fatal if it fails (e.g. on a strange FS).
            pass
    return config_dir


# --- Errors ----------------------------------------------------------------

class CredentialsNotFoundError(Exception):
    """Raised by CredentialStore.load() when nothing is stored."""


# --- Storage ---------------------------------------------------------------

class CredentialStore:
    """Saves and loads credentials using either the OS keyring or a
    password-encrypted file.

    Usage:
        store = CredentialStore()
        if store.has_credentials():
            creds = store.load()                  # keyring backend
            # OR for encrypted-file backend:
            creds = store.load(password=passphrase)
        else:
            store.save(creds)                     # keyring backend
            # OR:
            store.save(creds, password=passphrase)  # encrypted-file backend
    """

    def __init__(self, config_dir: Path | None = None) -> None:
        # Allow tests to inject a fake config_dir; default to the real one.
        self.config_dir = config_dir or get_config_dir()
        self.config_path = self.config_dir / CONFIG_FILE_NAME
        self.encrypted_path = self.config_dir / ENCRYPTED_FILE_NAME

    # ----- Public API ------------------------------------------------------

    def has_credentials(self) -> bool:
        """True if there are any stored credentials to load."""
        return self.config_path.exists()

    def load(self, password: str | None = None) -> Credentials:
        """Load and return the stored credentials.

        For the keyring backend, no password is needed.
        For the encrypted_file backend, the passphrase used during setup
        must be supplied via `password`.

        Raises:
            CredentialsNotFoundError: if no credentials are stored.
            ValueError: if the password is wrong, or required but missing.
        """
        if not self.config_path.exists():
            raise CredentialsNotFoundError(
                f"No credentials found in {self.config_dir}. "
                f"Run `jira-to-md --setup` first."
            )

        config = self._read_config()
        site = config["site"]
        email = config["email"]
        backend = config["backend"]

        if backend == "keyring":
            token = keyring.get_password(KEYRING_SERVICE_NAME, email)
            if not token:
                raise CredentialsNotFoundError(
                    "Config says backend=keyring but no token was found in the "
                    "OS keyring. Re-run `jira-to-md --setup`."
                )

        elif backend == "encrypted_file":
            if password is None:
                raise ValueError(
                    "This config uses an encrypted file. Pass --password and "
                    "the passphrase you set during --setup."
                )
            token = self._decrypt_token(password)

        else:
            raise ValueError(f"Unknown backend in config: {backend!r}")

        return Credentials(site=site, email=email, api_token=token)

    def save(
        self,
        creds: Credentials,
        password: str | None = None,
    ) -> None:
        """Save credentials. If `password` is provided, use the encrypted
        file backend. Otherwise use the OS keyring."""
        backend = "encrypted_file" if password is not None else "keyring"
        config_data = {
            "backend": backend,
            "site": creds.site,
            "email": creds.email,
        }
        self._write_config(config_data)

        if backend == "keyring":
            try:
                keyring.set_password(
                    KEYRING_SERVICE_NAME, creds.email, creds.api_token
                )
            except keyring.errors.NoKeyringError as e:
                # Common on headless Linux without dbus / Secret Service.
                raise RuntimeError(
                    "No OS keyring is available on this system. "
                    "Re-run with --password to use the encrypted-file backend "
                    f"instead. (Underlying error: {e})"
                ) from e
            # Clean up any leftover encrypted file from a previous backend.
            if self.encrypted_path.exists():
                self.encrypted_path.unlink()
        else:
            self._encrypt_token(creds.api_token, password)

    def reset(self) -> None:
        """Delete every stored credential. Idempotent — safe to call
        even if nothing is stored."""
        # Delete the keyring entry first, if there is one. We need the
        # email from the config to know which entry to delete.
        if self.config_path.exists():
            try:
                config = self._read_config()
                email = config.get("email")
                if email:
                    try:
                        keyring.delete_password(KEYRING_SERVICE_NAME, email)
                    except keyring.errors.PasswordDeleteError:
                        # No entry under that name — fine.
                        pass
                    except keyring.errors.NoKeyringError:
                        # No keyring backend available — also fine.
                        pass
            except (json.JSONDecodeError, OSError):
                # Config malformed or unreadable — proceed with file
                # deletion below, no-op the keyring delete.
                pass
        # Delete the on-disk files.
        for p in (self.config_path, self.encrypted_path):
            if p.exists():
                p.unlink()

    # ----- Internal helpers ------------------------------------------------

    def _read_config(self) -> dict:
        with self.config_path.open("r", encoding="utf-8") as f:
            return json.load(f)

    def _write_config(self, data: dict) -> None:
        # Atomic write: write to a temp file, then rename. This prevents
        # config corruption if the process is killed between the open
        # and the close.
        tmp = self.config_path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        tmp.replace(self.config_path)

    def _encrypt_token(self, token: str, password: str) -> None:
        """Encrypt `token` with a passphrase-derived key and persist it
        to credentials.enc. Format on disk: salt(16) + fernet_blob."""
        salt = os.urandom(PBKDF2_SALT_BYTES)
        key = _derive_fernet_key(password, salt)
        encrypted = Fernet(key).encrypt(token.encode("utf-8"))

        with self.encrypted_path.open("wb") as f:
            f.write(salt + encrypted)

        # Lock to owner read/write only on Unix.
        if os.name != "nt":
            try:
                os.chmod(self.encrypted_path, 0o600)
            except OSError:
                pass

    def _decrypt_token(self, password: str) -> str:
        """Read credentials.enc and return the decrypted token."""
        if not self.encrypted_path.exists():
            raise CredentialsNotFoundError(
                "Config says backend=encrypted_file but credentials.enc "
                "is missing. Re-run `jira-to-md --setup --password`."
            )
        with self.encrypted_path.open("rb") as f:
            blob = f.read()
        salt = blob[:PBKDF2_SALT_BYTES]
        encrypted = blob[PBKDF2_SALT_BYTES:]
        key = _derive_fernet_key(password, salt)
        try:
            decrypted = Fernet(key).decrypt(encrypted)
        except InvalidToken:
            # InvalidToken is raised both for wrong passphrases and for
            # tampered/corrupted ciphertexts. We can't tell them apart.
            raise ValueError(
                "Could not decrypt credentials.enc — wrong passphrase, "
                "or the file has been tampered with."
            ) from None
        return decrypted.decode("utf-8")


def _derive_fernet_key(password: str, salt: bytes) -> bytes:
    """Derive a Fernet-compatible 32-byte key from a passphrase + salt.

    Fernet expects its key as URL-safe base64-encoded bytes. We use
    PBKDF2 with SHA-256 and 600,000 iterations — OWASP's 2023
    recommendation. The salt prevents the same passphrase from
    producing the same key on different installs (and prevents
    pre-computed rainbow-table attacks).
    """
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    raw_key = kdf.derive(password.encode("utf-8"))
    return base64.urlsafe_b64encode(raw_key)
