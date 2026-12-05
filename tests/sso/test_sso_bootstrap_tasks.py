"""Static guarantees of the SSO bootstrap/rotation task files and workflow."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
SSO = ROOT / "ansible_yaml/sso"


def tasks(name: str) -> list[dict[str, Any]]:
    result = []
    for task in yaml.safe_load((SSO / name).read_text()):
        result.append(task)
        result.extend(task.get("block", []))
    return result


def all_tasks() -> list[dict[str, Any]]:
    return [t for f in ("preflight.yml", "secrets.yml", "database-precheck.yml", "database.yml",
                        "database-reset.yml", "dump-cleanup.yml", "post-deploy.yml")
            for t in tasks(f)]


def test_tasks_touching_secret_values_never_log() -> None:
    for task in all_tasks():
        if "block" in task:
            continue  # its child tasks are checked one by one
        text = yaml.safe_dump(task)
        if any(marker in text for marker in (
            "sso_rds_admin.password", "item.password", "next_password",
            "SSO_ADMIN_CLIENT_SECRET", "return_db_accounts",
        )):
            assert task.get("no_log") is True, task["name"]


def test_aws_tasks_run_on_the_runner_without_sudo() -> None:
    for task in all_tasks():
        if "sso_secret" in task:
            assert task["delegate_to"] == "localhost", task["name"]
            assert task["become"] is False, task["name"]
            assert task["run_once"] is True, task["name"]


def test_mysql_users_are_created_once_and_never_re_passworded() -> None:
    user = next(t for t in tasks("database.yml") if "ansible.mysql.mysql_user" in t)
    assert user["ansible.mysql.mysql_user"]["update_password"] == "on_create"
    assert user["when"] == "item.user not in sso_db_existing_users"


def test_db_rotation_keeps_the_old_password_until_after_deploy() -> None:
    db = yaml.safe_dump(tasks("database.yml"))
    assert "RETAIN CURRENT PASSWORD" in db
    assert "DISCARD OLD PASSWORD" not in db
    assert "DISCARD OLD PASSWORD" in yaml.safe_dump(tasks("post-deploy.yml"))


def test_prod_and_dev_dump_mode_pause_for_the_manual_dump_restore() -> None:
    pause = next(t for t in tasks("database.yml") if t["name"].startswith("Pause point"))
    count = next(t for t in tasks("database.yml") if t["name"] == "Count tables in the SSO databases")
    assert pause["when"] == count["when"] == "sso_wait_for_dump | bool"
    assert "restore the mysqldump" in pause["ansible.builtin.assert"]["fail_msg"]
    # The empty-database escape hatch stays prod only.
    assert "sso_environment == 'prod' and sso_allow_empty_prod_db" in pause["ansible.builtin.assert"]["that"][0]


def _render(expr: str, **context: object) -> str:
    import jinja2

    env = jinja2.Environment()
    env.filters["bool"] = lambda v: v if isinstance(v, bool) else str(v).lower() in ("true", "1", "yes")
    return env.from_string(expr).render(**context)


def test_dump_mode_flags() -> None:
    play_vars = yaml.safe_load((ROOT / "ansible_yaml/sso-playbook.yml").read_text())[0]["vars"]
    assert play_vars["sso_dev_from_dump"] is False and play_vars["sso_dev_send_mail"] is False

    def flags(env: str, from_dump: object, send_mail: object = False) -> tuple[str, str, str]:
        dump = _render(play_vars["sso_dump_mode"], sso_environment=env, sso_dev_from_dump=from_dump)
        dump_b = dump == "True"
        wait = _render(play_vars["sso_wait_for_dump"], sso_environment=env, sso_dump_mode=dump_b)
        sink = _render(play_vars["sso_mail_sink"], sso_dump_mode=dump_b, sso_dev_send_mail=send_mail)
        return dump, wait, sink

    assert flags("dev", False) == ("False", "False", "False")      # default dev: empty DB
    assert flags("dev", "true") == ("True", "True", "True")         # dump mode: pause + mailpit
    assert flags("dev", "true", "true") == ("True", "True", "False")  # explicit mail opt-in
    assert flags("prod", "true") == ("False", "True", "False")      # prod ignores the dev flags


def test_dev_dump_mode_never_generates_encryption_secrets() -> None:
    bootstrap = next(t for t in tasks("secrets.yml") if t.get("sso_secret", {}).get("op") == "bootstrap")
    assert bootstrap["sso_secret"]["generate_encryption"] == "{{ not sso_dump_mode | bool }}"


def test_preflight_compares_dev_with_prod_and_guards_dump_mode() -> None:
    preflight = tasks("preflight.yml")
    check = next(t for t in preflight if "sso_secret" in t)
    assert check["sso_secret"]["op"] == "check"
    assert "sso_prod_secret_name if sso_environment == 'dev'" in check["sso_secret"]["compare_secret_id"]
    dump = next(t for t in preflight if t["name"].startswith("Require dev filled from a prod dump"))
    assert dump["when"] == "sso_dump_mode | bool"
    that = dump["ansible.builtin.assert"]["that"]
    assert "sso_secret_preflight.compare.mismatch | length == 0" in that
    assert "sso_secret_preflight.missing.encryption | length == 0" in that
    assert "re-synced" in dump["ansible.builtin.assert"]["fail_msg"]
    plain = next(t for t in preflight if t["name"].startswith("Stop a dev that holds prod"))
    assert plain["ansible.builtin.assert"]["that"] == ["not sso_secret_preflight.compare.shared"]
    assert plain["when"] == ["sso_environment == 'dev'", "not sso_dump_mode | bool"]
    request = next(t for t in preflight if t["name"].startswith("Validate the dev dump-mode"))
    that = request["ansible.builtin.assert"]["that"]
    assert "not (sso_dump_mode | bool and sso_rotate in sso_shared_secret_rotations)" in that
    assert "sso_environment == 'dev' and project_postfix == '-dev'" in that[1]
    play_vars = yaml.safe_load((ROOT / "ansible_yaml/sso-playbook.yml").read_text())[0]["vars"]
    assert set(play_vars["sso_shared_secret_rotations"]) == {
        "hydra-system", "kratos-cookie", "kratos-cipher", "drop-old-kratos-cookie"}


def test_dev_database_reset_is_guarded_and_one_shot() -> None:
    play = yaml.safe_load((ROOT / "ansible_yaml/sso-playbook.yml").read_text())[0]
    order = [t.get("ansible.builtin.include_tasks") for t in play["tasks"]]
    reset_at = order.index("sso/database-reset.yml")
    assert order.index("sso/secrets.yml") < reset_at < order.index("sso/database.yml")
    assert play["tasks"][reset_at]["when"] == "sso_dev_reset_id | length > 0"
    assert play["vars"]["sso_dev_reset_id"] == ""

    reset = tasks("database-reset.yml")
    names = [t["name"] for t in reset]
    guard = reset[0]["ansible.builtin.assert"]["that"]
    assert {"sso_environment == 'dev'", "project_postfix == '-dev'", "secret_name == 'dev/sso'",
            "sso_databases.HYDRA_DSN.database == 'hydra_dev'",
            "sso_databases.KRATOS_DSN.database == 'kratos_dev'"} <= set(guard)
    record = next(t for t in reset if "sso_secret" in t)
    assert record["sso_secret"]["action"] == "dev-db-reset"
    assert record["sso_secret"]["rotation_id"] == "{{ sso_dev_reset_id }}"
    drop = next(t for t in reset if "ansible.mysql.mysql_db" in t)
    assert names.index(record["name"]) < names.index(drop["name"])
    assert drop["ansible.mysql.mysql_db"]["state"] == "absent"
    assert drop["loop"] == ["hydra_dev", "kratos_dev"]
    assert drop["when"] == "item is match('^(hydra|kratos)_dev$')"
    assert drop["no_log"] is True
    wipe = next(t for t in yaml.safe_load((SSO / "database-reset.yml").read_text()) if "block" in t)
    assert wipe["when"] == "not sso_dev_reset_record.already_applied"
    # Nothing in the reset file may name prod's databases.
    text = (SSO / "database-reset.yml").read_text()
    assert "'hydra'" not in text and "'kratos'" not in text


def test_restored_sso_admin_client_gets_devs_secret_in_dump_mode() -> None:
    align = next(t for t in yaml.safe_load((SSO / "post-deploy.yml").read_text())
                 if t["name"].startswith("Align the restored sso-admin client"))
    assert "sso_dump_mode | bool" in align["when"]
    for task in align["block"]:
        if "SSO_ADMIN_CLIENT_SECRET" in yaml.safe_dump(task):
            assert task["no_log"] is True, task["name"]


def test_rds_admin_secret_is_read_at_run_time_only() -> None:
    play = yaml.safe_load((ROOT / "ansible_yaml/sso-playbook.yml").read_text())[0]
    assert play["vars"]["sso_rds_admin_secret"].startswith("rds!db-")
    read = next(t for t in tasks("database-precheck.yml")
                if "sso_rds_admin" in t.get("ansible.builtin.set_fact", {}))
    assert read["no_log"] is True


def test_workflow_rotation_inputs_default_to_no_rotation() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ansible.yml").read_text())
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert inputs["sso_rotate"]["default"] == "none"
    play = yaml.safe_load((ROOT / "ansible_yaml/sso-playbook.yml").read_text())[0]
    assert inputs["sso_rotate"]["options"] == play["vars"]["sso_rotation_actions"]
    assert "drop-old-hydra-system" not in inputs["sso_rotate"]["options"]
    run = next(s for s in workflow["jobs"]["deploy"]["steps"] if s.get("name") == "Run Ansible Playbook")
    # Inputs reach the shell through env, never inline expressions.
    assert "${{ github.event.inputs.sso_rotation_id }}" not in run["run"]
    assert 'sso_rotation_id=$SSO_ROTATION_ID' in run["run"]


def test_workflow_dev_dump_settings_and_reset_input() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ansible.yml").read_text())
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert inputs["sso_dev_reset_id"]["default"] == ""
    steps = workflow["jobs"]["deploy"]["steps"]
    run = next(s for s in steps if s.get("name") == "Run Ansible Playbook")
    # Dump mode and mail opt-in are repository variables, not per-run inputs.
    assert run["env"]["SSO_DEV_FROM_DUMP"] == "${{ vars.SSO_DEV_FROM_DUMP }}"
    assert run["env"]["SSO_DEV_SEND_MAIL"] == "${{ vars.SSO_DEV_SEND_MAIL }}"
    assert "sso_dev_reset_id=$SSO_DEV_RESET_ID" in run["run"]
    assert "${{ github.event.inputs.sso_dev_reset_id }}" not in run["run"]
    assert '-e "sso_dev_from_dump=$( [ "$SSO_DEV_FROM_DUMP" = "true" ]' in run["run"]
    validate = next(s for s in steps if s.get("name") == "Validate SSO rotation and reset inputs")
    assert '[ "$DEPLOY_SITE" != "dev" ]' in validate["run"]


def test_dsns_are_only_generated_for_users_that_do_not_exist() -> None:
    secrets = next(t for t in tasks("secrets.yml") if t.get("sso_secret", {}).get("op") == "bootstrap")
    assert "sso_databases_to_generate" in secrets["sso_secret"]["databases"]
    play = yaml.safe_load((ROOT / "ansible_yaml/sso-playbook.yml").read_text())[0]
    order = [t.get("ansible.builtin.include_tasks") for t in play["tasks"]]
    assert order.index("sso/database-precheck.yml") < order.index("sso/secrets.yml")


# Kratos and Hydra v26.2.0 MySQL schemas (replayed from their migrations; with
# schema_migration this is 26 and 16 tables, as in the owner's prod dump).
KRATOS_V26 = {
    "continuity_containers", "courier_message_dispatches", "courier_messages", "identities",
    "identity_credential_identifiers", "identity_credential_types", "identity_credentials",
    "identity_login_codes", "identity_recovery_addresses", "identity_recovery_codes",
    "identity_recovery_tokens", "identity_registration_codes", "identity_verifiable_addresses",
    "identity_verification_codes", "identity_verification_tokens", "networks", "selfservice_errors",
    "selfservice_login_flows", "selfservice_recovery_flows", "selfservice_registration_flows",
    "selfservice_settings_flows", "selfservice_verification_flows", "session_devices",
    "session_token_exchanges", "sessions",
}
HYDRA_V26 = {
    "hydra_client", "hydra_jwk", "hydra_oauth2_access", "hydra_oauth2_authentication_session",
    "hydra_oauth2_code", "hydra_oauth2_device_auth_codes", "hydra_oauth2_flow",
    "hydra_oauth2_jti_blacklist", "hydra_oauth2_logout_request",
    "hydra_oauth2_obfuscated_authentication_session", "hydra_oauth2_oidc", "hydra_oauth2_pkce",
    "hydra_oauth2_refresh", "hydra_oauth2_trusted_jwt_bearer_issuer", "networks",
}


def _cleanup_block() -> dict[str, Any]:
    return next(t for t in yaml.safe_load((SSO / "dump-cleanup.yml").read_text()) if "block" in t)


def test_dump_cleanup_clears_only_sessions_flows_codes_and_tokens() -> None:
    statements = _cleanup_block()["vars"]["sso_dump_cleanup_statements"]
    kratos = [s["table"] for s in statements if s["db"] == "kratos_dev"]
    hydra = [s["table"] for s in statements if s["db"] == "hydra_dev"]
    assert {s["db"] for s in statements} == {"kratos_dev", "hydra_dev"}
    assert set(kratos) <= KRATOS_V26 and set(hydra) <= HYDRA_V26
    assert set(kratos) == {
        "sessions", "session_devices", "session_token_exchanges", "continuity_containers",
        "selfservice_login_flows", "selfservice_registration_flows", "selfservice_recovery_flows",
        "selfservice_settings_flows", "selfservice_verification_flows", "selfservice_errors",
        "identity_login_codes", "identity_registration_codes", "identity_recovery_codes",
        "identity_recovery_tokens", "identity_verification_codes", "identity_verification_tokens",
    }
    kept = {"identities", "identity_credentials", "identity_credential_identifiers",
            "identity_verifiable_addresses", "identity_recovery_addresses", "hydra_client",
            "hydra_jwk", "hydra_oauth2_obfuscated_authentication_session",
            "hydra_oauth2_trusted_jwt_bearer_issuer", "networks"}
    assert not kept & (set(kratos) | set(hydra))
    # Remembered consents stay; every other copied flow goes.
    flow = next(s for s in statements if s["table"] == "hydra_oauth2_flow")
    assert flow["where"] == "COALESCE(consent_remember, 0) = 0"
    assert all("where" not in s for s in statements if s is not flow)
    # Children before parents.
    order = [s["table"] for s in statements]
    assert order.index("session_devices") < order.index("sessions")
    for child, parent in (("identity_login_codes", "selfservice_login_flows"),
                          ("identity_recovery_codes", "selfservice_recovery_flows"),
                          ("identity_verification_tokens", "selfservice_verification_flows"),
                          ("hydra_oauth2_refresh", "hydra_oauth2_flow")):
        assert order.index(child) < order.index(parent)


def test_dump_cleanup_is_guarded_to_dev_and_recorded_once_per_restore() -> None:
    play = yaml.safe_load((ROOT / "ansible_yaml/sso-playbook.yml").read_text())[0]
    names = [t["name"] for t in play["tasks"]]
    order = [t.get("ansible.builtin.include_tasks") for t in play["tasks"]]
    cleanup_at = order.index("sso/dump-cleanup.yml")
    assert order.index("sso/database.yml") < cleanup_at < names.index("Write SSO Compose file")
    assert play["tasks"][cleanup_at]["when"] == ["sso_dump_mode | bool", "sso_manage_databases | bool"]

    file_tasks = yaml.safe_load((SSO / "dump-cleanup.yml").read_text())
    guard = file_tasks[0]["ansible.builtin.assert"]["that"]
    assert {"sso_environment == 'dev'", "sso_dump_mode | bool", "secret_name == 'dev/sso'",
            "sso_databases.HYDRA_DSN.database == 'hydra_dev'",
            "sso_databases.KRATOS_DSN.database == 'kratos_dev'"} <= set(guard)
    block = _cleanup_block()
    assert block["when"] == "not sso_dump_cleanup_done | bool"
    steps = block["block"]
    delete = next(t for t in steps if t["name"].startswith("Delete copied"))
    assert "item.db in ['hydra_dev', 'kratos_dev']" in delete["when"]
    assert "(item.db ~ '.' ~ item.table) in sso_dump_cleanup_existing" in delete["when"]
    record = next(t for t in steps if "sso_secret" in t)
    assert record["sso_secret"]["action"] == "dev-dump-cleanup"
    assert steps.index(delete) < steps.index(record)
    text = (SSO / "dump-cleanup.yml").read_text()
    assert "`hydra`" not in text and "`kratos`" not in text and "'hydra'" not in text


def test_dump_cleanup_id_follows_the_latest_reset() -> None:
    import jinja2

    decide = next(t for t in yaml.safe_load((SSO / "dump-cleanup.yml").read_text())
                  if t["name"] == "Decide whether this restore was already cleaned")
    facts = decide["ansible.builtin.set_fact"]
    env = jinja2.Environment()

    def run(ids: dict[str, list[str]]) -> tuple[str, str]:
        ctx = {"sso_dump_cleanup_state": {"rotation_ids": ids}}
        return (env.from_string(facts["sso_dump_cleanup_id"]).render(ctx).strip(),
                env.from_string(facts["sso_dump_cleanup_done"]).render(ctx).strip())

    assert run({}) == ("initial-restore", "False")
    assert run({"dev-dump-cleanup": ["initial-restore"]}) == ("initial-restore", "True")
    assert run({"dev-db-reset": ["r1", "r2"], "dev-dump-cleanup": ["r1"]}) == ("r2", "False")
    assert run({"dev-db-reset": ["r1", "r2"], "dev-dump-cleanup": ["r1", "r2"]}) == ("r2", "True")
