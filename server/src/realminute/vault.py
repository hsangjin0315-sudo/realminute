from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from .fileio import atomic_write_secret, atomic_write_text
from .phone_access import Approval

POINTER = "vault-id"
STATE = "vault.json"
VAULT_VERSION = 3
HOME_ENV = "REALMINUTE_VAULT_HOME"
LEGACY_IDENTITY = "pc-identity.json"
LEGACY_DEVICES = "paired-devices.json"
LEGACY_TEMP = re.compile(r"(?:pc-identity|paired-devices)\.json\..+\.tmp")

VAULT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
PC_ID_RE = re.compile(r"^[0-9a-f]{32}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX_ANY_RE = re.compile(r"^[0-9a-f]+$")
DEVICE_ID_RE = re.compile(r"^[0-9a-f]{16,64}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _check_no_symlink(path: Path) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("refusing symlink path")


def _ensure_private_dir(directory: Path) -> None:
    if directory.is_symlink():
        raise ValueError("refusing symlink directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass


def _load_json_strict(path: Path) -> dict | None:
    _check_no_symlink(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("expected JSON object")
    return data


def vault_root() -> Path:
    home = Path(os.environ[HOME_ENV]) if os.environ.get(HOME_ENV) else Path.home()
    return home / ".realminute-vaults"


def read_id(data: Path) -> str | None:
    path = data / POINTER
    _check_no_symlink(path)
    try:
        raw = path.read_text(encoding="ascii")
    except FileNotFoundError:
        return None
    found = raw.strip()
    if not VAULT_ID_RE.fullmatch(found):
        raise ValueError("invalid vault pointer")
    return found


def vault_dir(vault_id: str) -> Path:
    if not VAULT_ID_RE.fullmatch(vault_id):
        raise ValueError("invalid vault id")
    return vault_root() / vault_id


def new_state(vault_id: str = "", uploads: dict | None = None) -> dict:
    return {
        "version": VAULT_VERSION,
        "vault_id": vault_id,
        "pc_id": "",
        "pc_pin": "",
        "private_key_pem": "",
        "public_key_spki_der_hex": "",
        "listener_enabled": False,
        "devices": {},
        "uploads": validate_uploads(uploads or {}),
    }


def _valid_upload(key: object, entry: object) -> bool:
    return (isinstance(key, str) and (UUID_RE.fullmatch(key) or HEX64_RE.fullmatch(key))
            and isinstance(entry, dict)
            and isinstance(entry.get("account_scope"), str)
            and HEX64_RE.fullmatch(entry["account_scope"])
            and isinstance(entry.get("session_id", ""), str)
            and isinstance(entry.get("pc_only"), bool))


def validate_uploads(uploads: object) -> dict:
    if not isinstance(uploads, dict) or not all(_valid_upload(k, v) for k, v in uploads.items()):
        raise ValueError("invalid uploads")
    return uploads


def verified_uploads(uploads: object) -> dict:
    if not isinstance(uploads, dict):
        return {}
    return {key: {field: value[field] for field in ("account_scope", "session_id", "pc_only") if field in value}
            for key, value in uploads.items() if _valid_upload(key, value)}


def validate_devices(devices: object) -> dict:
    if not isinstance(devices, dict):
        raise ValueError("invalid devices")
    for did, entry in devices.items():
        if not isinstance(did, str) or not DEVICE_ID_RE.fullmatch(did) or not isinstance(entry, dict):
            raise ValueError("invalid device record")
        if entry.get("device_id") != did or not isinstance(entry.get("revoked"), bool):
            raise ValueError("invalid device record")
        if "approval" in entry:
            Approval.read(entry["approval"])
        if not HEX64_RE.fullmatch(str(entry.get("account_scope", ""))):
            raise ValueError("invalid account_scope")
        pub_raw = entry.get("device_pub", "")
        if not isinstance(pub_raw, str) or not HEX_ANY_RE.fullmatch(pub_raw) or len(pub_raw) % 2 != 0:
            raise ValueError("invalid device_pub encoding")
    return devices


def validate_state(state: object, vault_id: str = "") -> dict:
    if not isinstance(state, dict) or state.get("version") != VAULT_VERSION:
        raise ValueError("invalid vault state schema")
    if not VAULT_ID_RE.fullmatch(str(state.get("vault_id", ""))):
        raise ValueError("invalid vault id")
    if vault_id and state["vault_id"] != vault_id:
        raise ValueError("vault id mismatch")
    listener = state.get("listener_enabled")
    if not isinstance(listener, bool):
        raise ValueError("invalid listener_enabled flag")
    port = state.get("listener_port")
    if port is not None and (type(port) is not int or not 0 < port <= 65535):
        raise ValueError("invalid listener_port")
    validate_devices(state.get("devices"))
    validate_uploads(state.get("uploads"))
    pem = state.get("private_key_pem")
    spki = state.get("public_key_spki_der_hex")
    pin = state.get("pc_pin")
    pc_id = state.get("pc_id")
    if not all(isinstance(value, str) for value in (pem, spki, pin, pc_id)):
        raise ValueError("invalid identity fields")
    if not pem and not spki and not pin and pc_id == "":
        if state["devices"]:
            raise ValueError("device list without PC identity")
        return state
    if (not PC_ID_RE.fullmatch(str(pc_id)) or not HEX64_RE.fullmatch(pin)
            or not HEX_ANY_RE.fullmatch(spki) or len(spki) % 2 != 0
            or not pin_for_spki(spki) == pin or not pem):
        raise ValueError("invalid vault identity")
    return state


def pin_for_spki(spki_hex: str) -> str:
    return hashlib.sha256(bytes.fromhex(spki_hex)).hexdigest()


def save(vault_id: str, state: dict) -> None:
    validate_state(state, vault_id)
    directory = vault_dir(vault_id)
    _ensure_private_dir(directory)
    atomic_write_secret(directory / STATE, json.dumps(state, sort_keys=True, ensure_ascii=False))


def create(data: Path, state: dict) -> tuple[str, dict]:
    vault_id = secrets.token_hex(16)
    state = {**state, "vault_id": vault_id}
    save(vault_id, state)
    _ensure_private_dir(data)
    atomic_write_text(data / POINTER, vault_id + "\n", refuse_symlink=True, fsync_dir=True)
    return vault_id, state


def load(data: Path) -> dict | None:
    vault_id = read_id(data)
    if vault_id is None:
        return None
    path = vault_dir(vault_id) / STATE
    return validate_state(_load_json_strict(path), vault_id)


def _clean_legacy(data: Path) -> None:
    try:
        entries = list(os.scandir(data))
    except OSError:
        return
    for entry in entries:
        if entry.name in (LEGACY_IDENTITY, LEGACY_DEVICES) or LEGACY_TEMP.fullmatch(entry.name):
            try:
                if entry.stat(follow_symlinks=False).st_nlink == 1:
                    os.unlink(entry.path)
            except OSError:
                pass


def _legacy_identity(data: Path) -> dict | None:
    found = _load_json_strict(data / LEGACY_IDENTITY)
    if found is None:
        return None
    if (found.get("version") != 2
            or not PC_ID_RE.fullmatch(str(found.get("pc_id", "")))
            or not HEX64_RE.fullmatch(str(found.get("pc_pin", "")))
            or not isinstance(found.get("private_key_pem"), str)
            or not isinstance(found.get("public_key_spki_der_hex"), str)
            or not HEX_ANY_RE.fullmatch(found["public_key_spki_der_hex"])
            or len(found["public_key_spki_der_hex"]) % 2 != 0
            or found["pc_pin"] != pin_for_spki(found["public_key_spki_der_hex"])):
        raise ValueError("invalid pc-identity.json schema")
    return found


def _legacy_devices(data: Path) -> dict | None:
    found = _load_json_strict(data / LEGACY_DEVICES)
    if found is None:
        return None
    if (found.get("version") != 2
            or not isinstance(found.get("devices"), dict)
            or not isinstance(found.get("uploads", {}), dict)
            or not isinstance(found.get("listener_enabled", False), bool)):
        raise ValueError("invalid paired-devices.json schema")
    port = found.get("listener_port")
    if port is not None and (type(port) is not int or not 0 < port <= 65535):
        raise ValueError("invalid listener_port")
    validate_devices(found["devices"])
    found["uploads"] = verified_uploads(found.get("uploads", {}))
    return found


def _legacy_state(data: Path) -> dict:
    ident = _legacy_identity(data)
    devices = _legacy_devices(data)
    if devices is not None and devices.get("pc_id", "") and not PC_ID_RE.fullmatch(str(devices["pc_id"])):
        raise ValueError("invalid paired-devices.json pc_id")
    if ident is not None and devices is not None and devices.get("pc_id", "") != ident["pc_id"]:
        raise ValueError("pc-identity.json and paired-devices.json disagree")
    state = new_state()
    if ident is not None:
        state.update(pc_id=ident["pc_id"], pc_pin=ident["pc_pin"],
                     private_key_pem=ident["private_key_pem"],
                     public_key_spki_der_hex=ident["public_key_spki_der_hex"])
    if devices is not None:
        state.update(devices=devices["devices"], uploads=devices["uploads"],
                     listener_enabled=devices.get("listener_enabled", False))
        if "listener_port" in devices:
            state["listener_port"] = devices["listener_port"]
    return state


def _identity_key(state: dict):
    if not state["private_key_pem"]:
        return None
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        key = serialization.load_pem_private_key(state["private_key_pem"].encode("ascii"), password=None)
    except (TypeError, UnsupportedAlgorithm) as exc:
        raise ValueError("invalid PC identity key") from exc
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("pc_identity key must be P-256")
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if spki.hex() != state["public_key_spki_der_hex"]:
        raise ValueError("vault identity key mismatch")
    return key


def open_or_create(data: Path):
    state = load(data)
    if state is not None:
        return state, _identity_key(state)
    state = _legacy_state(data)
    key = _identity_key(state)
    _, state = create(data, state)
    _clean_legacy(data)
    return state, key


def uploads_for_backup(data: Path) -> dict:
    state = load(data)
    if state is not None:
        return verified_uploads(state.get("uploads", {}))
    devices = _legacy_devices(data)
    return devices["uploads"] if devices is not None else {}
