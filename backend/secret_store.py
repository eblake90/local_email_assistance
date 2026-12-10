"""Where the OpenAI API key is kept: the computer's own keychain when there is one, else the private settings file.

Keychain = Windows Credential Manager on Windows, the Secret Service keyring (GNOME Keyring / KWallet) on Ubuntu,
through the `keyring` library, which the one-file builds include. If `keyring` is missing, or the computer has no
working keychain (for example a server with no desktop session), the key stays in settings.json with file mode 600,
which only this user can read. The key is never written to the SQLite database.
"""
from __future__ import annotations

SERVICE = "email-assistant"
ACCOUNT = "openai_api_key"

_NAMES = {  # backend class -> words a co-worker recognises
    "WinVaultKeyring": "Windows Credential Manager",
    "SecretService": "the Ubuntu keyring (Secret Service)",
    "libsecret": "the Ubuntu keyring (libsecret)",
    "kwallet": "KDE Wallet",
    "macOS": "the macOS Keychain",
}
FILE = {"where": "file", "label": "a private settings file on this computer", "note": ""}


def _keyring():
    """The keyring module and its backend when a real keychain is usable, else (None, reason)."""
    try:
        import keyring
        from keyring.backends import fail
    except Exception:
        return None, "the keychain library is not installed"
    try:
        kr = keyring.get_keyring()
    except Exception as e:
        return None, f"no keychain could be opened ({e})"
    if isinstance(kr, fail.Keyring) or "null" in type(kr).__module__ or getattr(kr, "priority", 0) <= 0:
        return None, "this computer has no keychain"
    return keyring, kr


def backend_name(kr) -> str:
    mod, cls = type(kr).__module__, type(kr).__name__
    for key, name in _NAMES.items():
        if key in mod or key in cls:
            return name
    return f"the system keychain ({cls})"


def status() -> dict:
    """{"where": "keychain"|"file", "label": human words, "note": why the file is used, if it is}"""
    mod, kr = _keyring()
    if mod is None:
        return dict(FILE, note=kr)
    return {"where": "keychain", "label": backend_name(kr), "note": ""}


def load(file_key: str) -> tuple[str, dict]:
    """Returns (key, status). A key that is in the settings file (saved when there was no keychain) is used from there."""
    st = status()
    if file_key or st["where"] != "keychain":
        return file_key, (dict(FILE) if file_key else st)
    import keyring
    try:
        return keyring.get_password(SERVICE, ACCOUNT) or "", st
    except Exception as e:  # locked or broken keychain
        return "", dict(FILE, note=f"the keychain refused ({e})")


def save(key: str) -> dict:
    """Stores (or, with an empty key, deletes) the key in the keychain. Returns the status; "file" means the caller
    must keep the key in the settings file instead."""
    st = status()
    if st["where"] != "keychain":
        return st
    import keyring
    try:
        if key:
            keyring.set_password(SERVICE, ACCOUNT, key)
        else:
            try:
                keyring.delete_password(SERVICE, ACCOUNT)
            except Exception:
                pass  # nothing stored yet
        return st
    except Exception as e:
        return dict(FILE, note=f"the keychain refused ({e})")
