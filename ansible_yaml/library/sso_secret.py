#!/usr/bin/python
"""Ansible module: create-if-missing, rotate and inspect the SSO secret."""

from __future__ import annotations

import json

DOCUMENTATION = r"""
module: sso_secret
short_description: Manage the prod/sso or dev/sso Secrets Manager entry safely
description:
  - C(check) reads the secret and reports missing key names. It never writes.
  - C(bootstrap) creates the secret if absent and adds missing generated keys.
    It never replaces a key that already has a value.
  - C(rotate) applies one rotation action, recorded under a rotation id so the
    same id is never applied twice.
  - C(promote) moves pending _NEXT values into place after a rotation.
  - With I(compare_secret_id), C(check) also reads that secret and reports
    which Hydra/Kratos encryption keys differ from it (names and booleans
    only), so dev filled from a prod dump can be checked against prod/sso.
  - Returned data never contains secret values unless I(return_db_accounts)
    is set; callers must then use no_log.
options:
  secret_id: {required: true, type: str}
  region: {required: true, type: str}
  op: {required: true, type: str, choices: [check, bootstrap, rotate, promote]}
  environment: {required: true, type: str, choices: [prod, dev]}
  databases: {type: dict, default: {}}
  db_host: {type: str, default: ""}
  db_port: {type: int, default: 3306}
  action: {type: str, default: ""}
  rotation_id: {type: str, default: ""}
  return_db_accounts: {type: bool, default: false}
  compare_secret_id: {type: str, default: ""}
  generate_encryption: {type: bool, default: true}
"""

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.sso_secrets import (
    ROTATION_STATE_KEY,
    SecretPlanError,
    compare_encryption,
    db_accounts,
    missing_keys,
    plan_bootstrap,
    plan_promote,
    plan_rotation,
)


def read_secret(client, secret_id):
    """Return (dict or None when the secret does not exist)."""
    try:
        response = client.get_secret_value(SecretId=secret_id)
    except client.exceptions.ResourceNotFoundException:
        return None
    value = json.loads(response["SecretString"])
    if not isinstance(value, dict):
        raise SecretPlanError(secret_id + " must hold a JSON object")
    return value


def write_secret(client, secret_id, current, desired):
    body = json.dumps(desired, ensure_ascii=False, sort_keys=True)
    if current is None:
        client.create_secret(
            Name=secret_id,
            Description="SSO runtime secrets (managed by coseeing/devops sso-playbook.yml)",
            SecretString=body,
        )
    else:
        client.put_secret_value(SecretId=secret_id, SecretString=body)


def run(params, client, check_mode):
    """Core logic, separated from AnsibleModule for tests."""
    secret_id = params["secret_id"]
    current = read_secret(client, secret_id)
    result = {"changed": False, "exists": current is not None, "added_keys": [],
              "already_applied": False}
    desired = current

    op = params["op"]
    if op == "bootstrap":
        desired, added = plan_bootstrap(
            current, params["environment"], params.get("databases") or {},
            params.get("db_host") or "", params.get("db_port") or 3306,
            generate_encryption=params.get("generate_encryption", True) is not False,
        )
        result["added_keys"] = added
    elif op in ("rotate", "promote"):
        if current is None:
            raise SecretPlanError(secret_id + " does not exist")
        if op == "rotate":
            desired, result["already_applied"] = plan_rotation(
                current, params["action"], params["rotation_id"],
                environment=params["environment"])
        else:
            desired = plan_promote(current, params["action"])

    if desired is not None and desired != current:
        result["changed"] = True
        if not check_mode:
            write_secret(client, secret_id, current, desired)

    final = desired or {}
    result["missing"] = missing_keys(final)
    result["pending"] = sorted(key for key in final if key.endswith("_NEXT"))
    # Ids only (never secret values): which one-shot actions already ran.
    result["rotation_ids"] = {action: list(ids or []) for action, ids in
                              (final.get(ROTATION_STATE_KEY) or {}).items()}
    if params.get("compare_secret_id"):
        result["compare"] = compare_encryption(
            final if current is not None else None,
            read_secret(client, params["compare_secret_id"]))
    if params.get("return_db_accounts"):
        result["db_accounts"] = db_accounts(final)
    return result


def main():
    module = AnsibleModule(
        argument_spec=dict(
            secret_id=dict(type="str", required=True),
            region=dict(type="str", required=True),
            op=dict(type="str", required=True,
                    choices=["check", "bootstrap", "rotate", "promote"]),
            environment=dict(type="str", required=True, choices=["prod", "dev"]),
            databases=dict(type="dict", default={}),
            db_host=dict(type="str", default=""),
            db_port=dict(type="int", default=3306),
            action=dict(type="str", default=""),
            rotation_id=dict(type="str", default=""),
            return_db_accounts=dict(type="bool", default=False),
            compare_secret_id=dict(type="str", default=""),
            generate_encryption=dict(type="bool", default=True),
        ),
        supports_check_mode=True,
    )
    try:
        import boto3
    except ImportError:
        module.fail_json(msg="boto3 is required on the Ansible controller")
    client = boto3.client("secretsmanager", region_name=module.params["region"])
    try:
        result = run(module.params, client, module.check_mode)
    except SecretPlanError as error:
        module.fail_json(msg=str(error))
    except Exception as error:  # boto errors: report type only, never payloads
        module.fail_json(msg="Secrets Manager call failed: " + type(error).__name__
                         + ": " + str(error)[:300])
    module.exit_json(**result)


if __name__ == "__main__":
    main()
