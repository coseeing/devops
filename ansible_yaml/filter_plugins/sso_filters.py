"""Filters used by sso-playbook.yml."""

from __future__ import annotations

from typing import Any, Dict, List


def sso_secret_values(secret: Dict[str, Any], key: str) -> List[str]:
    """Current value first, then every `<key>_OLD` value (string or list).

    Ory reads the list in order: the first value encrypts/signs, the rest
    only decrypt/verify. Old values stay in the list until a human drops them.
    """
    values = [secret[key]]
    old = secret.get(key + "_OLD")
    if isinstance(old, str):
        old = [old] if old else []
    for value in old or []:
        if not isinstance(value, str):
            raise ValueError(key + "_OLD must be a string or a list of strings")
        if value and value not in values:
            values.append(value)
    return values


class FilterModule:
    def filters(self):
        return {"sso_secret_values": sso_secret_values}
