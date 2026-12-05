"""Filters used by sso-playbook.yml."""

from __future__ import annotations

from typing import Any, Dict, List
from urllib.parse import quote

# MySQL 8.4's own default sql_mode, which Ory tests its migrations against.
# coseeing-main runs with the RDS parameter group default.mysql8.4, whose
# sql_mode is only NO_ENGINE_SUBSTITUTION. In that non-strict mode MySQL
# refuses to change a foreign-key column from NULL to NOT NULL (Error 1832),
# so Hydra and Kratos migrations stop half way. Setting it per session in the
# DSN fixes the SSO databases without touching the shared RDS instance.
SSO_SQL_MODE = (
    "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,"
    "ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION"
)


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


def sso_dsn_strict_sql_mode(dsn: str) -> str:
    """Add `sql_mode=<SSO_SQL_MODE>` to an Ory MySQL DSN unless it has one.

    go-sql-driver turns an unknown DSN parameter into `SET <name>=<value>` on
    every connection, so the value is a quoted, URL-encoded string. Only
    URL-safe characters are added (the DSN is written to the compose .env
    file); the stored secret and its password are not changed.
    """
    if not dsn:
        raise ValueError("DSN is empty")
    query = dsn.partition("?")[2]
    if any(part.split("=", 1)[0] == "sql_mode" for part in query.split("&")):
        return dsn
    value = quote("'" + SSO_SQL_MODE + "'", safe="")
    return dsn + ("&" if "?" in dsn else "?") + "sql_mode=" + value


class FilterModule:
    def filters(self):
        return {
            "sso_secret_values": sso_secret_values,
            "sso_dsn_strict_sql_mode": sso_dsn_strict_sql_mode,
        }
