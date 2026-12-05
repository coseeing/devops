"""Pure logic for the SSO Secrets Manager entry (prod/sso, dev/sso).

Every function here works on plain dicts so it can be unit tested without
AWS. The rules that keep re-runs safe live here:

* bootstrap only adds keys that are absent (or empty); it never replaces a
  value that is already set;
* prod never generates the Hydra/Kratos encryption secrets, because prod
  data restored from the old deployment can only be read with the old values;
  neither does dev when it is filled from a prod dump (it must use prod's);
* a rotation records its rotation id, and the same id never rotates twice.
"""

from __future__ import annotations

import copy
import re
import secrets
import string
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

ALPHABET = string.ascii_letters + string.digits

# Ory encryption/signing secrets. Prod must bring the values from the old
# deployment; dev generates them, unless dev is filled from a prod dump, in
# which case dev must hold exactly prod's values (current and _OLD lists).
ENCRYPTION_KEYS = (
    "HYDRA_SYSTEM_SECRET",
    "KRATOS_COOKIE_SECRET",
    "KRATOS_CIPHER_SECRET",
)
# Values a human gets from Google / Gmail. Never generated.
MANUAL_KEYS = (
    "KRATOS_GOOGLE_CLIENT_ID",
    "KRATOS_GOOGLE_CLIENT_SECRET",
    "KRATOS_GMAIL_ADDRESS",
    "KRATOS_GMAIL_APP_PASSWORD",
)
# Generated in every environment when missing.
GENERATED_KEYS = {
    "OATHKEEPER_SHARED_SECRET": 32,
    "SSO_ADMIN_CLIENT_SECRET": 48,
}
SECRET_LENGTH = 32
KRATOS_CIPHER_LENGTH = 32
DB_PASSWORD_LENGTH = 32
DSN_QUERY = "?max_conns=20&max_idle_conns=4"
# Which DSN key belongs to which pending-password key during a rotation.
DSN_KEYS = {
    "HYDRA_DSN": "HYDRA_DB_PASSWORD_NEXT",
    "KRATOS_DSN": "KRATOS_DB_PASSWORD_NEXT",
}
ADMIN_CLIENT_SECRET_KEY = "SSO_ADMIN_CLIENT_SECRET"
ADMIN_CLIENT_NEXT_KEY = "SSO_ADMIN_CLIENT_SECRET_NEXT"
ROTATION_STATE_KEY = "SSO_ROTATION_IDS"
ROTATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# action -> (kind, key)
ROTATIONS: Dict[str, Tuple[str, Optional[str]]] = {
    "hydra-system": ("prepend", "HYDRA_SYSTEM_SECRET"),
    "kratos-cookie": ("prepend", "KRATOS_COOKIE_SECRET"),
    "kratos-cipher": ("prepend", "KRATOS_CIPHER_SECRET"),
    "oathkeeper": ("replace", "OATHKEEPER_SHARED_SECRET"),
    "db-passwords": ("stage-db", None),
    "sso-admin-client": ("stage-admin", None),
    "drop-old-kratos-cookie": ("drop", "KRATOS_COOKIE_SECRET"),
    # Not rotations: only record the id so a one-shot dev step runs once.
    "dev-db-reset": ("record", None),
    "dev-dump-cleanup": ("record", None),
}
# One-shot actions that are only allowed in one environment.
ACTION_ENVIRONMENTS = {"dev-db-reset": "dev", "dev-dump-cleanup": "dev"}

_DSN_RE = re.compile(
    r"^mysql://(?P<user>[^:@/]+):(?P<password>[^@]*)@tcp\("
    r"(?P<host>[^:)]+):(?P<port>\d+)\)/(?P<database>[^?]+)(?P<query>\?.*)?$"
)

Generator = Callable[[int], str]


class SecretPlanError(ValueError):
    """Raised when the requested change would be unsafe."""


def generate(length: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def is_set(secret: Dict[str, Any], key: str) -> bool:
    value = secret.get(key)
    return value is not None and value != ""


def value_list(value: Any) -> List[str]:
    """Normalise an `_OLD` entry: absent -> [], "x" -> ["x"], list -> list."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return [item for item in value if item]
    raise SecretPlanError("an _OLD entry must be a string or a list of strings")


def parse_dsn(dsn: str) -> Dict[str, Any]:
    match = _DSN_RE.match(dsn or "")
    if not match:
        raise SecretPlanError("DSN does not match mysql://user:pass@tcp(host:port)/db")
    parts = match.groupdict()
    return {
        "user": unquote(parts["user"]),
        "password": unquote(parts["password"]),
        "host": parts["host"],
        "port": int(parts["port"]),
        "database": parts["database"],
        "query": parts["query"] or "",
    }


def build_dsn(user: str, password: str, host: str, port: int, database: str,
              query: str = DSN_QUERY) -> str:
    return "mysql://{0}:{1}@tcp({2}:{3})/{4}{5}".format(
        quote(user, safe=""), quote(password, safe=""), host, port, database, query
    )


def missing_keys(secret: Optional[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Names (never values) of required keys that are absent or invalid."""
    secret = secret or {}
    invalid = []
    cipher = secret.get("KRATOS_CIPHER_SECRET")
    if is_set(secret, "KRATOS_CIPHER_SECRET") and len(str(cipher)) != KRATOS_CIPHER_LENGTH:
        invalid.append("KRATOS_CIPHER_SECRET")
    for key in ENCRYPTION_KEYS:
        try:
            value_list(secret.get(key + "_OLD"))
        except SecretPlanError:
            invalid.append(key + "_OLD")
    for key in DSN_KEYS:
        if is_set(secret, key):
            try:
                parse_dsn(secret[key])
            except SecretPlanError:
                invalid.append(key)
    return {
        "encryption": [key for key in ENCRYPTION_KEYS if not is_set(secret, key)],
        "manual": [key for key in MANUAL_KEYS if not is_set(secret, key)],
        "generated": [
            key for key in list(GENERATED_KEYS) + list(DSN_KEYS) if not is_set(secret, key)
        ] + ([] if "TRUSTED_CONSENT_CLIENT_IDS" in secret else ["TRUSTED_CONSENT_CLIENT_IDS"]),
        "invalid": invalid,
    }


def encryption_values(secret: Optional[Dict[str, Any]], key: str) -> List[str]:
    """[current] + _OLD list of one encryption key, as Ory receives it."""
    secret = secret or {}
    head = [str(secret[key])] if is_set(secret, key) else []
    try:
        tail = value_list(secret.get(key + "_OLD"))
    except SecretPlanError:
        tail = []
    return head + tail


def compare_encryption(secret: Optional[Dict[str, Any]],
                       reference: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compare the encryption keys of two secrets. Returns names, never values.

    `mismatch` lists the keys whose current value or _OLD list differs from
    the reference; `shared` is true when any value of one appears anywhere in
    the other (a sign that dev was set up with prod's secrets).
    """
    mismatch = []
    shared = False
    for key in ENCRYPTION_KEYS:
        mine = encryption_values(secret, key)
        theirs = encryption_values(reference, key)
        if not mine or mine != theirs:
            mismatch.append(key)
        if set(mine) & set(theirs):
            shared = True
    return {"reference_exists": reference is not None, "mismatch": mismatch,
            "shared": shared}


def plan_bootstrap(
    current: Optional[Dict[str, Any]],
    environment: str,
    databases: Optional[Dict[str, Dict[str, str]]] = None,
    db_host: str = "",
    db_port: int = 3306,
    gen: Generator = generate,
    generate_encryption: bool = True,
) -> Tuple[Dict[str, Any], List[str]]:
    """Return (desired secret, names of keys added). Never changes a set key.

    `databases` maps a DSN key (HYDRA_DSN / KRATOS_DSN) to {user, database}.
    DSNs are only generated when databases and db_host are given, i.e. when
    the playbook will also create the matching MySQL user.
    Encryption secrets are only generated for dev, and only while
    `generate_encryption` is true (false when dev is filled from a prod dump).
    """
    if environment not in ("prod", "dev"):
        raise SecretPlanError("environment must be prod or dev")
    desired = copy.deepcopy(current or {})
    added: List[str] = []

    def add(key: str, value: str) -> None:
        if not is_set(desired, key):
            desired[key] = value
            added.append(key)

    if environment == "dev" and generate_encryption:
        for key in ENCRYPTION_KEYS:
            add(key, gen(SECRET_LENGTH))
    for key, length in GENERATED_KEYS.items():
        add(key, gen(length))
    if "TRUSTED_CONSENT_CLIENT_IDS" not in desired:
        desired["TRUSTED_CONSENT_CLIENT_IDS"] = ""
        added.append("TRUSTED_CONSENT_CLIENT_IDS")
    if databases and db_host:
        for key in DSN_KEYS:
            spec = databases.get(key)
            if spec and not is_set(desired, key):
                add(key, build_dsn(spec["user"], gen(DB_PASSWORD_LENGTH), db_host,
                                   db_port, spec["database"]))
    return desired, added


def rotation_ids(secret: Dict[str, Any], action: str) -> List[str]:
    state = secret.get(ROTATION_STATE_KEY) or {}
    if not isinstance(state, dict):
        raise SecretPlanError(ROTATION_STATE_KEY + " must be a JSON object")
    return list(state.get(action) or [])


def plan_rotation(
    current: Dict[str, Any],
    action: str,
    rotation_id: str,
    gen: Generator = generate,
    environment: Optional[str] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Return (desired secret, already_applied).

    A rotation id that was already recorded for this action is a no-op, so a
    re-run of the same workflow run never rotates twice.
    """
    if action not in ROTATIONS:
        raise SecretPlanError("unknown rotation action: " + str(action))
    allowed = ACTION_ENVIRONMENTS.get(action)
    if allowed and environment != allowed:
        raise SecretPlanError(action + " is only allowed for " + allowed)
    if not ROTATION_ID_PATTERN.match(rotation_id or ""):
        raise SecretPlanError("rotation id must match " + ROTATION_ID_PATTERN.pattern)
    if rotation_id in rotation_ids(current, action):
        return copy.deepcopy(current), True

    kind, key = ROTATIONS[action]
    desired = copy.deepcopy(current)
    if kind in ("prepend", "replace", "drop") and not is_set(current, key):
        raise SecretPlanError(str(key) + " is not set, nothing to rotate")
    if kind == "prepend":
        length = KRATOS_CIPHER_LENGTH if key == "KRATOS_CIPHER_SECRET" else SECRET_LENGTH
        desired[key + "_OLD"] = [current[key]] + value_list(current.get(key + "_OLD"))
        desired[key] = gen(length)
    elif kind == "replace":
        desired[key] = gen(SECRET_LENGTH)
    elif kind == "drop":
        desired.pop(key + "_OLD", None)
    elif kind == "stage-db":
        for dsn_key, next_key in DSN_KEYS.items():
            if not is_set(current, dsn_key):
                raise SecretPlanError(dsn_key + " is not set, nothing to rotate")
            # Keep a pending password from an interrupted run: MySQL may
            # already accept it, and replacing it would lose that state.
            if not is_set(desired, next_key):
                desired[next_key] = gen(DB_PASSWORD_LENGTH)
    elif kind == "stage-admin":
        if not is_set(current, ADMIN_CLIENT_SECRET_KEY):
            raise SecretPlanError(ADMIN_CLIENT_SECRET_KEY + " is not set, nothing to rotate")
        if not is_set(desired, ADMIN_CLIENT_NEXT_KEY):
            desired[ADMIN_CLIENT_NEXT_KEY] = gen(GENERATED_KEYS[ADMIN_CLIENT_SECRET_KEY])

    state = dict(desired.get(ROTATION_STATE_KEY) or {})
    state[action] = rotation_ids(current, action) + [rotation_id]
    desired[ROTATION_STATE_KEY] = state
    return desired, False


def plan_promote(current: Dict[str, Any], action: str) -> Dict[str, Any]:
    """Move pending (_NEXT) values into place once the target accepts them."""
    desired = copy.deepcopy(current)
    if action == "db-passwords":
        for dsn_key, next_key in DSN_KEYS.items():
            if is_set(desired, next_key):
                parts = parse_dsn(desired[dsn_key])
                desired[dsn_key] = build_dsn(parts["user"], desired[next_key], parts["host"],
                                             parts["port"], parts["database"], parts["query"])
                desired.pop(next_key)
    elif action == "sso-admin-client":
        if is_set(desired, ADMIN_CLIENT_NEXT_KEY):
            desired[ADMIN_CLIENT_SECRET_KEY] = desired.pop(ADMIN_CLIENT_NEXT_KEY)
    else:
        raise SecretPlanError("promote only applies to db-passwords and sso-admin-client")
    return desired


def db_accounts(secret: Dict[str, Any]) -> List[Dict[str, Any]]:
    """MySQL accounts the DSNs describe, plus any pending rotation password."""
    accounts = []
    for dsn_key, next_key in DSN_KEYS.items():
        if not is_set(secret, dsn_key):
            continue
        parts = parse_dsn(secret[dsn_key])
        parts["dsn_key"] = dsn_key
        parts["next_password"] = secret.get(next_key) or ""
        accounts.append(parts)
    return accounts
