"""Idempotency rules for the SSO Secrets Manager entry (module_utils/sso_secrets.py)."""

from __future__ import annotations

import importlib.util
import itertools
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ansible_yaml/module_utils"))
sys.path.insert(0, str(ROOT / "ansible_yaml/filter_plugins"))

import sso_secrets as s  # noqa: E402
from sso_filters import sso_secret_values  # noqa: E402


_NUMBERS = itertools.count(1)


def counter_gen():
    """Deterministic but never-repeating values across the whole test run."""
    return lambda length: f"g{next(_NUMBERS)}".ljust(length, "x")


def complete_dev_secret():
    secret, _ = s.plan_bootstrap(
        {key: "manual" for key in s.MANUAL_KEYS},
        "dev",
        {
            "HYDRA_DSN": {"user": "sso_hydra_dev", "database": "hydra_dev"},
            "KRATOS_DSN": {"user": "sso_kratos_dev", "database": "kratos_dev"},
        },
        "rds.example",
        gen=counter_gen(),
    )
    return secret


DATABASES = {
    "HYDRA_DSN": {"user": "sso_hydra_dev", "database": "hydra_dev"},
    "KRATOS_DSN": {"user": "sso_kratos_dev", "database": "kratos_dev"},
}


def test_dev_bootstrap_generates_everything_but_manual_keys() -> None:
    secret, added = s.plan_bootstrap(None, "dev", DATABASES, "rds.example", gen=counter_gen())
    assert set(added) == {
        *s.ENCRYPTION_KEYS, "OATHKEEPER_SHARED_SECRET", "SSO_ADMIN_CLIENT_SECRET",
        "TRUSTED_CONSENT_CLIENT_IDS", "HYDRA_DSN", "KRATOS_DSN",
    }
    assert len(secret["KRATOS_CIPHER_SECRET"]) == 32
    assert secret["TRUSTED_CONSENT_CLIENT_IDS"] == ""
    hydra = s.parse_dsn(secret["HYDRA_DSN"])
    assert (hydra["user"], hydra["host"], hydra["port"], hydra["database"]) == (
        "sso_hydra_dev", "rds.example", 3306, "hydra_dev")
    assert secret["HYDRA_DSN"].endswith("?max_conns=20&max_idle_conns=4")
    assert s.missing_keys(secret)["manual"] == list(s.MANUAL_KEYS)


def test_bootstrap_never_replaces_a_set_value() -> None:
    first, _ = s.plan_bootstrap(None, "dev", DATABASES, "rds.example", gen=counter_gen())
    second, added = s.plan_bootstrap(first, "dev", DATABASES, "rds.example", gen=counter_gen())
    assert added == []
    assert second == first


def test_bootstrap_keeps_empty_trusted_consent_list() -> None:
    secret, added = s.plan_bootstrap({"TRUSTED_CONSENT_CLIENT_IDS": ""}, "dev", gen=counter_gen())
    assert "TRUSTED_CONSENT_CLIENT_IDS" not in added


def test_prod_never_generates_encryption_secrets() -> None:
    secret, added = s.plan_bootstrap({}, "prod", DATABASES, "rds.example", gen=counter_gen())
    assert not set(s.ENCRYPTION_KEYS) & set(added)
    assert s.missing_keys(secret)["encryption"] == list(s.ENCRYPTION_KEYS)
    assert "OATHKEEPER_SHARED_SECRET" in added and "HYDRA_DSN" in added


def test_dsns_are_only_generated_when_databases_are_managed() -> None:
    _, added = s.plan_bootstrap({}, "dev", gen=counter_gen())
    assert "HYDRA_DSN" not in added
    assert "HYDRA_DSN" in s.missing_keys({})["generated"]


def test_cipher_length_is_validated() -> None:
    assert s.missing_keys({"KRATOS_CIPHER_SECRET": "short"})["invalid"] == ["KRATOS_CIPHER_SECRET"]


def test_dsn_round_trip_encodes_reserved_characters() -> None:
    dsn = s.build_dsn("u", "p@ss:/word", "h", 3306, "db")
    parts = s.parse_dsn(dsn)
    assert parts["password"] == "p@ss:/word"
    assert "@ss" not in dsn


def test_prepend_rotation_keeps_old_values_and_is_recorded() -> None:
    current = complete_dev_secret()
    rotated, applied = s.plan_rotation(current, "hydra-system", "r1", gen=counter_gen())
    assert not applied
    assert rotated["HYDRA_SYSTEM_SECRET"] != current["HYDRA_SYSTEM_SECRET"]
    assert rotated["HYDRA_SYSTEM_SECRET_OLD"] == [current["HYDRA_SYSTEM_SECRET"]]
    assert rotated[s.ROTATION_STATE_KEY] == {"hydra-system": ["r1"]}

    again, applied = s.plan_rotation(rotated, "hydra-system", "r1", gen=counter_gen())
    assert applied and again == rotated

    twice, _ = s.plan_rotation(rotated, "hydra-system", "r2", gen=counter_gen())
    assert twice["HYDRA_SYSTEM_SECRET_OLD"] == [
        rotated["HYDRA_SYSTEM_SECRET"], current["HYDRA_SYSTEM_SECRET"]]


def test_prepend_accepts_legacy_string_old_value() -> None:
    current = {**complete_dev_secret(), "KRATOS_COOKIE_SECRET_OLD": "legacy"}
    rotated, _ = s.plan_rotation(current, "kratos-cookie", "r1", gen=counter_gen())
    assert rotated["KRATOS_COOKIE_SECRET_OLD"] == [current["KRATOS_COOKIE_SECRET"], "legacy"]


def test_cipher_rotation_keeps_32_characters() -> None:
    rotated, _ = s.plan_rotation(complete_dev_secret(), "kratos-cipher", "r1", gen=counter_gen())
    assert len(rotated["KRATOS_CIPHER_SECRET"]) == 32


def test_only_kratos_cookie_old_values_can_be_dropped() -> None:
    assert "drop-old-hydra-system" not in s.ROTATIONS
    assert "drop-old-kratos-cipher" not in s.ROTATIONS
    current, _ = s.plan_rotation(complete_dev_secret(), "kratos-cookie", "r1", gen=counter_gen())
    dropped, _ = s.plan_rotation(current, "drop-old-kratos-cookie", "r2", gen=counter_gen())
    assert "KRATOS_COOKIE_SECRET_OLD" not in dropped
    assert dropped["KRATOS_COOKIE_SECRET"] == current["KRATOS_COOKIE_SECRET"]


def test_db_rotation_stages_then_promotes() -> None:
    current = complete_dev_secret()
    staged, _ = s.plan_rotation(current, "db-passwords", "r1", gen=counter_gen())
    assert staged["HYDRA_DSN"] == current["HYDRA_DSN"]
    accounts = {a["dsn_key"]: a for a in s.db_accounts(staged)}
    assert accounts["HYDRA_DSN"]["next_password"] == staged["HYDRA_DB_PASSWORD_NEXT"]

    # An interrupted run keeps its pending password under a new id.
    restaged, _ = s.plan_rotation(staged, "db-passwords", "r2", gen=counter_gen())
    assert restaged["HYDRA_DB_PASSWORD_NEXT"] == staged["HYDRA_DB_PASSWORD_NEXT"]

    promoted = s.plan_promote(staged, "db-passwords")
    assert "HYDRA_DB_PASSWORD_NEXT" not in promoted
    assert s.parse_dsn(promoted["HYDRA_DSN"])["password"] == staged["HYDRA_DB_PASSWORD_NEXT"]
    assert s.parse_dsn(promoted["HYDRA_DSN"])["database"] == "hydra_dev"
    assert s.plan_promote(promoted, "db-passwords") == promoted


def test_admin_client_rotation_stages_then_promotes() -> None:
    current = complete_dev_secret()
    staged, _ = s.plan_rotation(current, "sso-admin-client", "r1", gen=counter_gen())
    assert staged["SSO_ADMIN_CLIENT_SECRET"] == current["SSO_ADMIN_CLIENT_SECRET"]
    promoted = s.plan_promote(staged, "sso-admin-client")
    assert promoted["SSO_ADMIN_CLIENT_SECRET"] == staged["SSO_ADMIN_CLIENT_SECRET_NEXT"]
    assert "SSO_ADMIN_CLIENT_SECRET_NEXT" not in promoted


@pytest.mark.parametrize("rotation_id", ["", "has space", "x" * 65, "-lead"])
def test_rotation_id_is_validated(rotation_id: str) -> None:
    with pytest.raises(s.SecretPlanError):
        s.plan_rotation(complete_dev_secret(), "oathkeeper", rotation_id)


def test_rotation_of_unset_key_fails() -> None:
    with pytest.raises(s.SecretPlanError):
        s.plan_rotation({}, "hydra-system", "r1")


def test_secret_values_filter_orders_current_first() -> None:
    secret = {"K": "new", "K_OLD": ["old1", "old2", "new"]}
    assert sso_secret_values(secret, "K") == ["new", "old1", "old2"]
    assert sso_secret_values({"K": "new", "K_OLD": "old"}, "K") == ["new", "old"]
    assert sso_secret_values({"K": "new"}, "K") == ["new"]


# --- dev filled from a prod dump ------------------------------------------

PROD_ENCRYPTION = {
    "HYDRA_SYSTEM_SECRET": "p-hydra", "HYDRA_SYSTEM_SECRET_OLD": ["p-hydra-old"],
    "KRATOS_COOKIE_SECRET": "p-cookie",
    "KRATOS_CIPHER_SECRET": "p" * 32,
}


def test_dev_dump_bootstrap_never_generates_encryption_secrets() -> None:
    secret, added = s.plan_bootstrap(None, "dev", DATABASES, "rds.example",
                                     gen=counter_gen(), generate_encryption=False)
    assert not set(added) & set(s.ENCRYPTION_KEYS)
    assert s.missing_keys(secret)["encryption"] == list(s.ENCRYPTION_KEYS)
    # prod never generates them, whatever the flag says.
    secret, added = s.plan_bootstrap(None, "prod", gen=counter_gen(), generate_encryption=True)
    assert not set(added) & set(s.ENCRYPTION_KEYS)


def test_compare_encryption_requires_exact_copy_including_old_lists() -> None:
    same = s.compare_encryption(dict(PROD_ENCRYPTION), PROD_ENCRYPTION)
    assert same == {"reference_exists": True, "mismatch": [], "shared": True}
    # A single _OLD string equals a one-item list (same as Ory receives it).
    as_string = dict(PROD_ENCRYPTION, HYDRA_SYSTEM_SECRET_OLD="p-hydra-old")
    assert s.compare_encryption(as_string, PROD_ENCRYPTION)["mismatch"] == []
    # Missing _OLD list (prod rotated, dev not re-synced) is a mismatch.
    stale = {k: v for k, v in PROD_ENCRYPTION.items() if k != "HYDRA_SYSTEM_SECRET_OLD"}
    result = s.compare_encryption(stale, PROD_ENCRYPTION)
    assert result["mismatch"] == ["HYDRA_SYSTEM_SECRET"] and result["shared"]
    # An extra _OLD that prod does not have is a mismatch too.
    extra = dict(PROD_ENCRYPTION, KRATOS_COOKIE_SECRET_OLD=["dev-only"])
    assert s.compare_encryption(extra, PROD_ENCRYPTION)["mismatch"] == ["KRATOS_COOKIE_SECRET"]


def test_compare_encryption_with_generated_dev_secrets_shares_nothing() -> None:
    result = s.compare_encryption(complete_dev_secret(), PROD_ENCRYPTION)
    assert result["mismatch"] == list(s.ENCRYPTION_KEYS) and not result["shared"]
    missing = s.compare_encryption(None, None)
    assert missing == {"reference_exists": False, "mismatch": list(s.ENCRYPTION_KEYS),
                       "shared": False}
    output = json.dumps(s.compare_encryption(dict(PROD_ENCRYPTION), PROD_ENCRYPTION))
    assert "p-hydra" not in output and "p" * 32 not in output


def test_dev_db_reset_only_records_its_id_and_only_on_dev() -> None:
    current = complete_dev_secret()
    desired, applied = s.plan_rotation(current, "dev-db-reset", "reset-1", environment="dev")
    assert not applied
    assert desired.pop(s.ROTATION_STATE_KEY) == {"dev-db-reset": ["reset-1"]}
    assert desired == current
    desired, _ = s.plan_rotation(current, "dev-db-reset", "reset-1", environment="dev")
    _, applied = s.plan_rotation(desired, "dev-db-reset", "reset-1", environment="dev")
    assert applied
    for env in ("prod", None):
        for action in ("dev-db-reset", "dev-dump-cleanup"):
            with pytest.raises(s.SecretPlanError):
                s.plan_rotation(current, action, "reset-2", environment=env)


# --- module against a mocked Secrets Manager -------------------------------

def load_module():
    pytest.importorskip("ansible")
    import ansible.module_utils as amu

    sys.modules["ansible.module_utils.sso_secrets"] = s
    amu.sso_secrets = s
    spec = importlib.util.spec_from_file_location(
        "sso_secret_module", ROOT / "ansible_yaml/library/sso_secret.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def secretsmanager():
    moto = pytest.importorskip("moto")
    boto3 = pytest.importorskip("boto3")
    with moto.mock_aws():
        yield boto3.client("secretsmanager", region_name="ap-northeast-1")


def params(**extra):
    base = {"secret_id": "dev/sso", "region": "ap-northeast-1", "environment": "dev",
            "databases": DATABASES, "db_host": "rds.example", "db_port": 3306,
            "action": "", "rotation_id": "", "return_db_accounts": False}
    base.update(extra)
    return base


def stored(client, name="dev/sso"):
    return json.loads(client.get_secret_value(SecretId=name)["SecretString"])


def test_module_creates_then_is_a_no_op(secretsmanager) -> None:
    module = load_module()
    first = module.run(params(op="bootstrap"), secretsmanager, False)
    assert first["changed"] and not first["exists"]
    created = stored(secretsmanager)
    versions = len(secretsmanager.list_secret_version_ids(SecretId="dev/sso")["Versions"])

    second = module.run(params(op="bootstrap"), secretsmanager, False)
    assert not second["changed"] and second["added_keys"] == []
    assert stored(secretsmanager) == created
    assert len(secretsmanager.list_secret_version_ids(SecretId="dev/sso")["Versions"]) == versions
    assert "db_accounts" not in second
    output = json.dumps(second)
    for value in created.values():
        if isinstance(value, str) and len(value) >= 16:
            assert value not in output


def test_module_preserves_unknown_and_manual_keys(secretsmanager) -> None:
    secretsmanager.create_secret(Name="dev/sso", SecretString=json.dumps(
        {"KRATOS_GMAIL_ADDRESS": "a@b", "HYDRA_SYSTEM_SECRET": "keep-me", "EXTRA": "x"}))
    module = load_module()
    module.run(params(op="bootstrap"), secretsmanager, False)
    data = stored(secretsmanager)
    assert data["HYDRA_SYSTEM_SECRET"] == "keep-me"
    assert data["EXTRA"] == "x" and data["KRATOS_GMAIL_ADDRESS"] == "a@b"


def test_module_check_mode_and_check_op_never_write(secretsmanager) -> None:
    module = load_module()
    result = module.run(params(op="bootstrap"), secretsmanager, True)
    assert result["changed"]
    with pytest.raises(secretsmanager.exceptions.ResourceNotFoundException):
        secretsmanager.get_secret_value(SecretId="dev/sso")
    result = module.run(params(op="check"), secretsmanager, False)
    assert not result["changed"] and not result["exists"]
    assert result["missing"]["encryption"] == list(s.ENCRYPTION_KEYS)


def test_module_rotation_is_applied_once(secretsmanager) -> None:
    module = load_module()
    module.run(params(op="bootstrap"), secretsmanager, False)
    before = stored(secretsmanager)
    first = module.run(params(op="rotate", action="oathkeeper", rotation_id="r1"),
                       secretsmanager, False)
    after = stored(secretsmanager)
    assert first["changed"] and after["OATHKEEPER_SHARED_SECRET"] != before["OATHKEEPER_SHARED_SECRET"]
    again = module.run(params(op="rotate", action="oathkeeper", rotation_id="r1"),
                       secretsmanager, False)
    assert again["already_applied"] and not again["changed"]
    assert stored(secretsmanager) == after


def test_module_compares_dev_with_prod_without_returning_values(secretsmanager) -> None:
    secretsmanager.create_secret(Name="prod/sso", SecretString=json.dumps(PROD_ENCRYPTION))
    secretsmanager.create_secret(Name="dev/sso", SecretString=json.dumps(PROD_ENCRYPTION))
    module = load_module()
    result = module.run(params(op="check", compare_secret_id="prod/sso"), secretsmanager, False)
    assert result["compare"] == {"reference_exists": True, "mismatch": [], "shared": True}
    assert "p-hydra" not in json.dumps(result)
    result = module.run(params(op="check"), secretsmanager, False)
    assert "compare" not in result


def test_module_dump_bootstrap_keeps_encryption_keys_missing(secretsmanager) -> None:
    module = load_module()
    result = module.run(params(op="bootstrap", generate_encryption=False), secretsmanager, False)
    assert result["missing"]["encryption"] == list(s.ENCRYPTION_KEYS)
    assert not set(stored(secretsmanager)) & set(s.ENCRYPTION_KEYS)


def test_module_refuses_a_dev_db_reset_on_prod(secretsmanager) -> None:
    secretsmanager.create_secret(Name="prod/sso", SecretString=json.dumps(PROD_ENCRYPTION))
    module = load_module()
    with pytest.raises(s.SecretPlanError):
        module.run(params(op="rotate", secret_id="prod/sso", environment="prod",
                          action="dev-db-reset", rotation_id="r1"), secretsmanager, False)


def test_module_reports_recorded_ids_but_no_values(secretsmanager) -> None:
    module = load_module()
    module.run(params(op="bootstrap"), secretsmanager, False)
    module.run(params(op="rotate", action="dev-db-reset", rotation_id="r1"), secretsmanager, False)
    module.run(params(op="rotate", action="dev-dump-cleanup", rotation_id="r1"), secretsmanager, False)
    result = module.run(params(op="check"), secretsmanager, False)
    assert result["rotation_ids"] == {"dev-db-reset": ["r1"], "dev-dump-cleanup": ["r1"]}
