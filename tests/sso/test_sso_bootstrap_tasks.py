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
                        "post-deploy.yml")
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


def test_prod_pauses_for_the_manual_dump_restore() -> None:
    pause = next(t for t in tasks("database.yml") if t["name"].startswith("Pause point"))
    assert pause["when"] == "sso_environment == 'prod'"
    assert "restore the mysqldump" in pause["ansible.builtin.assert"]["fail_msg"]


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


def test_dsns_are_only_generated_for_users_that_do_not_exist() -> None:
    secrets = next(t for t in tasks("secrets.yml") if t.get("sso_secret", {}).get("op") == "bootstrap")
    assert "sso_databases_to_generate" in secrets["sso_secret"]["databases"]
    play = yaml.safe_load((ROOT / "ansible_yaml/sso-playbook.yml").read_text())[0]
    order = [t.get("ansible.builtin.include_tasks") for t in play["tasks"]]
    assert order.index("sso/database-precheck.yml") < order.index("sso/secrets.yml")
