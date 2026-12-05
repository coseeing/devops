from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ansible_yaml/filter_plugins"))

from compose_filters import redact_secrets  # noqa: E402
from sso_filters import SSO_SQL_MODE, sso_dsn_strict_sql_mode  # noqa: E402

DSN = "mysql://sso_hydra_dev:pw123@tcp(db.example:3306)/hydra_dev?max_conns=20&max_idle_conns=4"


def query(dsn: str) -> dict[str, list[str]]:
    # The DSN host part `tcp(...)` is not a URL; only the query matters here.
    return parse_qs(urlsplit(dsn.replace("tcp(", "").replace(")", "")).query)


def test_sql_mode_is_the_mysql_84_default_strict_mode() -> None:
    # coseeing-main's parameter group (default.mysql8.4) sets
    # sql_mode=NO_ENGINE_SUBSTITUTION; Ory's NULL -> NOT NULL changes on
    # foreign-key columns fail there with Error 1832.
    assert "STRICT_TRANS_TABLES" in SSO_SQL_MODE.split(",")
    assert SSO_SQL_MODE == (
        "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,"
        "ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION"
    )


def test_strict_sql_mode_is_appended_and_password_untouched() -> None:
    result = sso_dsn_strict_sql_mode(DSN)
    assert result.startswith(DSN + "&sql_mode=")
    params = query(result)
    # go-sql-driver sends unknown params as `SET sql_mode=<value>`: a quoted string.
    assert params["sql_mode"] == ["'" + SSO_SQL_MODE + "'"]
    assert params["max_conns"] == ["20"]
    # Only URL-safe characters: the value goes into the compose .env file.
    tail = result[len(DSN):]
    assert all(ch.isalnum() or ch in "&=_%" for ch in tail)


def test_dsn_without_query_gets_one() -> None:
    plain = "mysql://u:p@tcp(h:3306)/db"
    assert sso_dsn_strict_sql_mode(plain).startswith(plain + "?sql_mode=")


def test_existing_sql_mode_is_respected() -> None:
    custom = DSN + "&sql_mode=TRADITIONAL"
    assert sso_dsn_strict_sql_mode(custom) == custom


def test_filter_is_idempotent() -> None:
    once = sso_dsn_strict_sql_mode(DSN)
    assert sso_dsn_strict_sql_mode(once) == once


@pytest.mark.parametrize("bad", ["", None])
def test_empty_dsn_is_an_error(bad: object) -> None:
    with pytest.raises(ValueError):
        sso_dsn_strict_sql_mode(bad)  # type: ignore[arg-type]


def test_redact_secrets_masks_known_values_and_url_credentials() -> None:
    text = (
        "connecting to mysql://sso_kratos_dev:s3cretPW@tcp(db:3306)/kratos\n"
        "smtp://me%40gmail.com:app-pass@smtp.gmail.com:587\n"
        "token=TopSecretValue42 and short=ab\n"
    )
    out = redact_secrets(text, ["TopSecretValue42", "ab", "", None])
    assert "s3cretPW" not in out
    assert "app-pass" not in out
    assert "TopSecretValue42" not in out
    assert "mysql://sso_kratos_dev:***@tcp(db:3306)/kratos" in out
    # Values shorter than 6 characters would mask ordinary words; skip them.
    assert "short=ab" in out


def test_redact_secrets_without_values() -> None:
    assert redact_secrets("plain log line") == "plain log line"
    assert redact_secrets(None) == ""
