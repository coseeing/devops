from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import sys

import jinja2
import yaml


ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK = ROOT / "ansible_yaml/sso-playbook.yml"
sys.path.insert(0, str(ROOT / "ansible_yaml/filter_plugins"))

from compose_filters import redact_secrets  # noqa: E402
from sso_filters import sso_dsn_strict_sql_mode, sso_secret_values  # noqa: E402

POST_COMMON = ROOT / "ansible_yaml/common/post-common.yml"

BASE_SECRET = {
    "HYDRA_DSN": "mysql://sso_hydra_dev:hpw@tcp(db:3306)/hydra_dev?max_conns=20",
    "KRATOS_DSN": "mysql://sso_kratos_dev:kpw@tcp(db:3306)/kratos_dev?max_conns=20",
    "HYDRA_SYSTEM_SECRET": "hydra-secret",
    "KRATOS_COOKIE_SECRET": "cookie-secret",
    "KRATOS_CIPHER_SECRET": "cipher-secret",
    "KRATOS_GOOGLE_CLIENT_ID": "google-id",
    "KRATOS_GOOGLE_CLIENT_SECRET": "google-secret",
    "KRATOS_GMAIL_ADDRESS": "sso@example.com",
    "KRATOS_GMAIL_APP_PASSWORD": "gmail-secret",
    "OATHKEEPER_SHARED_SECRET": "oathkeeper-secret",
    "TRUSTED_CONSENT_CLIENT_IDS": "client-id",
}


def load_play() -> dict[str, Any]:
    return yaml.safe_load(PLAYBOOK.read_text())[0]


def named_task(name: str) -> dict[str, Any]:
    return next(task for task in load_play()["tasks"] if task["name"] == name)


def render_template(source: str, **context: object) -> str:
    # Ansible templates with trim_blocks enabled.
    environment = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True)
    environment.filters["to_json"] = json.dumps
    environment.filters["sso_secret_values"] = sso_secret_values
    environment.filters["sso_dsn_strict_sql_mode"] = sso_dsn_strict_sql_mode
    environment.filters["bool"] = bool
    return environment.from_string(source).render(**context)


def play_var(name: str, **context: object) -> str:
    return render_template(load_play()["vars"][name], **context)


def render_compose(secret_data: dict[str, str] | None = None, postfix: str = "-dev",
                   live: bool = True, mail_sink: bool = False) -> str:
    task = named_task("Write SSO Compose file")
    suffix = play_var("sso_suffix", project_postfix=postfix)
    return render_template(
        task["copy"]["content"],
        ecr_location="622913514517.dkr.ecr.ap-northeast-1.amazonaws.com",
        deploy_tag="dev",
        deploy_domain="sso-dev.coseeing.org",
        project_postfix=postfix,
        sso_suffix=suffix,
        sso_compose_project=play_var("sso_compose_project", sso_suffix=suffix),
        sso_traefik_live=live,
        sso_mail_sink=mail_sink,
        sso_mailpit_image=load_play()["vars"]["sso_mailpit_image"],
        image_name="622913514517.dkr.ecr.ap-northeast-1.amazonaws.com/sso-center:dev",
        secret_data=secret_data or BASE_SECRET,
        traefik_router_prefix=play_var("traefik_router_prefix", sso_suffix=suffix),
        traefik_labels_list=["traefik.http.routers.center.rule=test"],
        traefik_labels_hydra=["traefik.http.routers.hydra.rule=test"],
        traefik_labels_kratos=["traefik.http.routers.kratos.rule=test"],
        traefik_labels_kratos_schemas=[
            "traefik.http.routers.kratos-schemas.rule=test"
        ],
        traefik_labels_oathkeeper=["traefik.http.routers.hydra-admin.rule=test"],
    )


def test_first_task_is_read_only_preflight() -> None:
    tasks = load_play()["tasks"]
    assert tasks[0]["ansible.builtin.include_tasks"] == "sso/preflight.yml"
    preflight = yaml.safe_load((ROOT / "ansible_yaml/sso/preflight.yml").read_text())
    for task in preflight:
        module = next(k for k in task if k in (
            "ansible.builtin.assert", "sso_secret"))
        if module == "sso_secret":
            assert task["sso_secret"]["op"] == "check"
            assert task["become"] is False
    prod = next(t for t in preflight if "prod" in str(t.get("when", "")))
    assert "missing.encryption" in prod["ansible.builtin.assert"]["that"][0]
    assert "KRATOS_CIPHER_SECRET must be exactly 32" in prod["ansible.builtin.assert"]["fail_msg"]


def test_traefik_is_checked_before_anything_changes() -> None:
    tasks = load_play()["tasks"]
    assert tasks[1]["name"] == "Check existing Traefik configuration"
    assert tasks[1]["stat"]["path"] == "{{ traefik_path }}/traefik.yml"
    assert tasks[2]["name"] == "Require existing Traefik configuration"
    assertion = tasks[2]["assert"]
    assert assertion["that"] == ["sso_traefik_config.stat.exists"]
    assert "主機上沒有 Traefik" in assertion["fail_msg"]
    assert "entry 網路" in assertion["fail_msg"]


def test_secret_name_is_per_environment() -> None:
    secret_name = load_play()["vars"]["secret_name"]
    assert render_template(secret_name, project_postfix="-dev") == "dev/sso"
    assert render_template(secret_name, project_postfix="") == "prod/sso"


def test_env_file_is_private_and_not_logged() -> None:
    task = named_task("Write SSO environment file")
    assert task["copy"]["mode"] == "0600"
    assert task["no_log"] is True


def test_env_template_omits_missing_old_secrets() -> None:
    content = named_task("Write SSO environment file")["copy"]["content"]
    base_secret = BASE_SECRET
    without_old = render_template(
        content,
        deploy_domain="sso-dev.coseeing.org",
        deploy_tag="dev",
        sso_suffix="-dev",
        secret_data=base_secret,
    )
    assert "_OLD" not in without_old
    assert "HYDRA_SYSTEM_SECRET_0=hydra-secret" in without_old
    assert "HYDRA_SYSTEM_SECRET_1" not in without_old
    assert "CENTER_" not in without_old
    assert "OATHKEEPER_SHARED_SECRET=oathkeeper-secret" in without_old

    with_old = render_template(
        content,
        deploy_domain="sso-dev.coseeing.org",
        deploy_tag="dev",
        sso_suffix="-dev",
        secret_data={
            **base_secret,
            "HYDRA_SYSTEM_SECRET_OLD": "old-hydra",
            "KRATOS_COOKIE_SECRET_OLD": ["old-cookie-1", "old-cookie-2"],
        },
    )
    assert "HYDRA_SYSTEM_SECRET_0=hydra-secret\nHYDRA_SYSTEM_SECRET_1=old-hydra\n" in with_old
    assert "KRATOS_COOKIE_SECRET_2=old-cookie-2" in with_old
    assert "KRATOS_CIPHER_SECRET_1" not in with_old


def test_compose_lists_every_secret_value_new_first() -> None:
    secret = {**BASE_SECRET, "HYDRA_SYSTEM_SECRET_OLD": ["h1", "h2"],
              "KRATOS_CIPHER_SECRET_OLD": "c1"}
    services = yaml.safe_load(render_compose(secret))["services"]
    hydra = services["hydra"]["environment"]
    assert [hydra[f"SECRETS_SYSTEM_{i}"] for i in range(3)] == [
        "${HYDRA_SYSTEM_SECRET_0}", "${HYDRA_SYSTEM_SECRET_1}", "${HYDRA_SYSTEM_SECRET_2}"]
    kratos = services["kratos"]["environment"]
    assert kratos["SECRETS_COOKIE_0"] == "${KRATOS_COOKIE_SECRET_0}"
    assert "SECRETS_COOKIE_1" not in kratos
    assert kratos["SECRETS_CIPHER_1"] == "${KRATOS_CIPHER_SECRET_1}"


def test_compose_without_old_values_has_single_entries() -> None:
    hydra = yaml.safe_load(render_compose())["services"]["hydra"]["environment"]
    assert hydra["SECRETS_SYSTEM_0"] == "${HYDRA_SYSTEM_SECRET_0}"
    assert "SECRETS_SYSTEM_1" not in hydra


def test_compose_internal_urls_are_environment_scoped() -> None:
    rendered = render_compose()
    compose = yaml.safe_load(rendered)
    for service in compose["services"].values():
        assert service["container_name"].endswith("-dev")
    assert "//kratos:" not in rendered
    assert "//hydra:" not in rendered
    assert "//kratos-admin:" not in rendered
    assert "//hydra-admin:" not in rendered
    center = compose["services"]["center"]["environment"]
    assert center["NEXT_PUBLIC_ORY_SDK_URL"] == "http://sso-kratos-dev:4433"
    assert center["KRATOS_ADMIN_URL"] == "http://sso-kratos-admin-dev:4434"
    assert center["HYDRA_ADMIN_URL"] == "http://sso-hydra-admin-dev:4445"
    assert center["SSO_PUBLIC_ORIGIN"] == "${SSO_PUBLIC_ORIGIN}"
    kratos = compose["services"]["kratos"]["environment"]
    assert kratos["OAUTH2_PROVIDER_URL"] == "http://sso-hydra-admin-dev:4445"


def test_compose_has_no_published_ports_and_has_memory_limits() -> None:
    services = yaml.safe_load(render_compose())["services"]
    assert all("ports" not in service for service in services.values())
    assert services["hydra"]["mem_limit"] == "256M"
    assert services["hydra-admin"]["mem_limit"] == "128M"
    assert services["kratos-admin"]["mem_limit"] == "256M"
    assert services["oathkeeper"]["mem_limit"] == "128M"
    assert services["kratos"]["mem_limit"] == "256M"
    assert services["kratos-schemas"]["mem_limit"] == "32M"
    assert services["center"]["mem_limit"] == "384M"


def test_only_public_services_join_entry() -> None:
    services = yaml.safe_load(render_compose())["services"]
    public = {
        name
        for name, service in services.items()
        if "entry" in service.get("networks", [])
    }
    assert public == {"hydra", "kratos", "kratos-schemas", "oathkeeper", "center"}
    for admin in ("hydra-admin", "kratos-admin"):
        assert services[admin]["networks"] == ["sso-dev"]
        assert services[admin]["labels"] == ["traefik.enable=false"]


def test_center_listens_on_every_network_traefik_dials_entry() -> None:
    # The Next.js standalone server binds to $HOSTNAME, which Docker sets to
    # the container id; that resolves to one network's IP only, so Traefik
    # dialing the `entry` IP got "connection refused" (502) in prod.
    for postfix, suffix in (("-dev", "-dev"), ("", "-prod")):
        center = yaml.safe_load(render_compose(postfix=postfix))["services"]["center"]
        assert center["environment"]["HOSTNAME"] == "0.0.0.0", suffix
        assert center["environment"]["PORT"] == "3000", suffix
        assert "traefik.docker.network=entry" in center["labels"], suffix
        assert (
            f"traefik.http.services.sso-service{suffix}--center"
            ".loadbalancer.server.port=3000" in center["labels"]
        ), suffix


def test_public_and_admin_apis_run_in_separate_containers() -> None:
    services = yaml.safe_load(render_compose())["services"]
    assert services["hydra"]["command"][-1] == "public"
    assert services["hydra-admin"]["command"][-1] == "admin"
    assert services["hydra-admin"]["environment"] == services["hydra"]["environment"]
    assert "/etc/config/kratos/bind-public-only.yml" in services["kratos"]["command"]
    assert "--watch-courier" in services["kratos"]["command"]
    assert "/etc/config/kratos/bind-admin-only.yml" in services["kratos-admin"]["command"]
    assert "--watch-courier" not in services["kratos-admin"]["command"]
    assert services["kratos-admin"]["environment"] == services["kratos"]["environment"]


def test_default_mail_goes_through_gmail_without_a_sink() -> None:
    services = yaml.safe_load(render_compose())["services"]
    assert "mailpit" not in services
    assert "smtp.gmail.com:587" in services["kratos"]["environment"]["COURIER_SMTP_CONNECTION_URI"]
    assert set(services["kratos"]["depends_on"]) == {"kratos-migrate"}


def test_dev_dump_mode_sends_every_mail_to_mailpit() -> None:
    services = yaml.safe_load(render_compose(mail_sink=True))["services"]
    kratos = services["kratos"]
    uri = kratos["environment"]["COURIER_SMTP_CONNECTION_URI"]
    assert uri == "smtp://sso-mailpit-dev:1025/?disable_starttls=true"
    assert "gmail" not in uri
    assert services["kratos-admin"]["environment"] == kratos["environment"]
    assert "--watch-courier" in kratos["command"]
    assert kratos["depends_on"]["mailpit"] == {"condition": "service_started"}
    mailpit = services["mailpit"]
    assert mailpit["container_name"] == "sso-mailpit-dev"
    assert mailpit["image"].startswith("axllent/mailpit:v")
    assert mailpit["networks"] == ["sso-dev"]
    assert mailpit["labels"] == ["traefik.enable=false"]
    assert "ports" not in mailpit


def test_oauth_sign_in_returns_to_hydra() -> None:
    kratos = yaml.safe_load(render_compose())["services"]["kratos"]["environment"]
    assert kratos["SELFSERVICE_ALLOWED_RETURN_URLS_2"] == "${SSO_PUBLIC_ORIGIN}/oauth2/auth"
    assert kratos["OAUTH2_PROVIDER_OVERRIDE_RETURN_TO"] == "true"


def test_oathkeeper_keeps_go_templates_and_reads_issuer_from_env() -> None:
    oathkeeper = yaml.safe_load(render_compose())["services"]["oathkeeper"]
    env = oathkeeper["environment"]
    headers = json.loads(env["MUTATORS_HEADER_CONFIG_HEADERS"])
    assert headers == {
        "X-Auth-Subject": "{{ .Subject }}",
        "X-Auth-Email": "{{ .Extra.email }}",
        "X-From-Oathkeeper": "${OATHKEEPER_SHARED_SECRET}",
    }
    assert json.loads(env["AUTHENTICATORS_JWT_CONFIG_JWKS_URLS"]) == [
        "${SSO_PUBLIC_ORIGIN}/.well-known/jwks.json"
    ]
    assert json.loads(env["AUTHENTICATORS_JWT_CONFIG_TRUSTED_ISSUERS"]) == [
        "${SSO_PUBLIC_ORIGIN}"
    ]
    assert (
        "traefik.http.services.sso-service-dev--oathkeeper.loadbalancer.server.port=4455"
        in oathkeeper["labels"]
    )


def test_oathkeeper_routes_cover_both_admin_apis() -> None:
    config = yaml.safe_load((ROOT / "ansible_yaml/extra/sso-oathkeeper.yml").read_text())
    routers = config["http"]["routers"]
    assert set(routers) == {"hydra-admin", "kratos-admin"}
    assert "PathPrefix(`/hydra/admin`)" in routers["hydra-admin"]["rule"]
    assert "PathPrefix(`/kratos/admin`)" in routers["kratos-admin"]["rule"]
    # Must beat the /kratos public router (priority 20).
    assert all(router["priority"] == 100 for router in routers.values())


def test_all_sso_images_are_untagged_before_compose_up() -> None:
    play = load_play()
    tasks = play["tasks"]
    names = [task["name"] for task in tasks]
    untag = named_task("Untag other SSO images before deployment")
    assert untag["community.docker.docker_image"] == {
        "name": "{{ ecr_location }}/{{ item }}:{{ deploy_tag }}",
        "state": "absent",
        "force_absent": True,
    }
    assert untag["loop"] == "{{ sso_other_images }}"
    assert play["vars"]["sso_other_images"] == [
        "sso-kratos",
        "sso-hydra",
        "sso-kratos-schemas",
        "sso-oathkeeper",
    ]
    assert names.index(untag["name"]) < names.index("Include common deployment tasks")


def test_domain_json_and_ansible_workflow_register_sso() -> None:
    domains = json.loads((ROOT / ".github/workflows/config/domain.json").read_text())
    assert domains["sso"] == {
        "prod": {"domain": "sso.coseeing.org"},
        "dev": {"domain": "sso-dev.coseeing.org"},
    }
    # Cloudflare's free Universal SSL covers only coseeing.org and
    # *.coseeing.org; a deeper name (sso.dev.coseeing.org) gets no edge
    # certificate and the record cannot be DNS-only (SOP A.5).
    for env in domains["sso"].values():
        label, _, zone = env["domain"].partition(".")
        assert zone == "coseeing.org" and label and "." not in label
    workflow = yaml.safe_load((ROOT / ".github/workflows/ansible.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    options = triggers["workflow_dispatch"]["inputs"]["deploy_type"]["options"]
    assert "sso" in options


def test_prod_names_never_collide_with_the_old_sso_stack() -> None:
    # The old stack on the same host uses project/network `sso`, service DNS
    # names like `hydra-admin`, routers `*--sso` and directory /data/sso.
    assert play_var("sso_suffix", project_postfix="") == "-prod"
    assert play_var("docker_compose_dir", sso_suffix="-prod") == "/data/sso-prod"
    assert play_var("traefik_router_prefix", sso_suffix="-prod") == "sso-service-prod--"
    rendered = render_compose(postfix="")
    compose = yaml.safe_load(rendered)
    assert compose["name"] == "sso-prod"
    assert set(compose["networks"]) == {"sso-prod", "entry"}
    assert compose["networks"]["sso-prod"]["name"] == "sso-prod"
    for name, service in compose["services"].items():
        assert service["container_name"].endswith("-prod"), name
        assert "ports" not in service
        assert set(service["networks"]) <= {"sso-prod", "entry"}
        for label in service["labels"] if "labels" in service else []:
            assert "--sso." not in label  # old router/service naming
    center = compose["services"]["center"]["environment"]
    assert center["HYDRA_ADMIN_URL"] == "http://sso-hydra-admin-prod:4445"
    assert "//sso-hydra-admin:" not in rendered and "//sso-kratos:" not in rendered


def test_dark_deploy_disables_every_public_router() -> None:
    services = yaml.safe_load(render_compose(postfix="", live=False))["services"]
    for service in services.values():
        assert service.get("labels", ["traefik.enable=false"]) == ["traefik.enable=false"]
    live = yaml.safe_load(render_compose(postfix="", live=True))["services"]
    public = {n for n, s in live.items() if "traefik.enable=true" in s.get("labels", [])}
    assert public == {"hydra", "kratos", "kratos-schemas", "oathkeeper", "center"}


def other_routers(lines: list[str], domain: str, project: str) -> list[str]:
    import re

    task = named_task("Find other stacks that already route this SSO host")
    expression = task["ansible.builtin.set_fact"]["sso_other_routers"]
    environment = jinja2.Environment(undefined=jinja2.StrictUndefined)
    environment.filters["from_json"] = json.loads
    environment.filters["regex_escape"] = re.escape
    environment.tests["search"] = lambda value, pattern: re.search(pattern, value) is not None
    rendered = environment.from_string(
        expression.replace("| list }}", "| list | tojson }}")).render(
        sso_docker_ps={"stdout_lines": lines}, deploy_domain=domain,
        sso_compose_project=project)
    return json.loads(rendered)


def ps_line(name: str, project: str, rule: str) -> str:
    labels = f"com.docker.compose.project={project},traefik.http.routers.x.rule={rule}"
    return json.dumps({"Names": name, "Labels": labels})


def test_other_stacks_routing_the_same_host_are_detected() -> None:
    lines = [
        ps_line("sso-center-1", "sso", "Host(`sso.coseeing.org`) && PathPrefix(`/center`)"),
        ps_line("sso-center-prod", "sso-prod", "Host(`sso.coseeing.org`) && PathPrefix(`/center`)"),
        ps_line("sso-center-dev", "sso-dev", "Host(`sso-dev.coseeing.org`) && PathPrefix(`/center`)"),
        ps_line("web", "coseeing-web", "Host(`coseeing.org`)"),
        json.dumps({"Names": "plain", "Labels": ""}),
    ]
    assert other_routers(lines, "sso.coseeing.org", "sso-prod") == ["sso-center-1"]
    assert other_routers(lines, "sso-dev.coseeing.org", "sso-dev") == []
    # Once the old stack is stopped it is no longer listed by `docker ps`.
    assert other_routers(lines[1:], "sso.coseeing.org", "sso-prod") == []


def test_env_dsns_force_strict_sql_mode_without_changing_the_secret() -> None:
    content = named_task("Write SSO environment file")["copy"]["content"]
    rendered = render_template(
        content,
        deploy_domain="sso-dev.coseeing.org",
        deploy_tag="dev",
        sso_suffix="-dev",
        secret_data=BASE_SECRET,
    )
    lines = dict(line.split("=", 1) for line in rendered.splitlines() if "=" in line)
    for key in ("HYDRA_DSN", "KRATOS_DSN"):
        assert lines[key] == sso_dsn_strict_sql_mode(BASE_SECRET[key])
        assert lines[key].startswith(BASE_SECRET[key] + "&sql_mode=%27")
        assert "STRICT_TRANS_TABLES" in lines[key]


def test_migrations_never_restart_so_compose_up_cannot_wait_forever() -> None:
    services = yaml.safe_load(render_compose())["services"]
    for name in ("hydra-migrate", "kratos-migrate"):
        assert services[name]["restart"] == "no"
    for name in ("hydra", "hydra-admin"):
        assert services[name]["depends_on"]["hydra-migrate"] == {
            "condition": "service_completed_successfully"}
    for name in ("kratos", "kratos-admin"):
        assert services[name]["depends_on"]["kratos-migrate"] == {
            "condition": "service_completed_successfully"}


def test_sso_opts_in_to_a_bounded_compose_start_with_diagnostics() -> None:
    play_vars = load_play()["vars"]
    assert play_vars["compose_wait"] is True
    assert 0 < play_vars["compose_wait_timeout"] < play_vars["compose_up_timeout"] <= 1800
    assert play_vars["compose_failure_diagnostics"] is True
    names = [task["name"] for task in load_play()["tasks"]]
    redact = named_task("Remember SSO secret values to mask in compose diagnostics")
    assert redact["no_log"] is True
    assert names.index(redact["name"]) < names.index("Include common deployment tasks")


def load_post_common() -> list[dict[str, Any]]:
    return yaml.safe_load(POST_COMMON.read_text())


def test_post_common_compose_start_is_bounded_and_rescued() -> None:
    start = next(t for t in load_post_common() if t["name"] == "Start the compose project")
    run = start["block"][0]
    assert run["name"] == "Run"
    assert run["register"] == "compose_result"
    module = run["docker_compose_v2"]
    assert module["project_src"] == "{{ docker_compose_dir }}"
    assert module["wait"] == "{{ compose_wait | default(false) | bool }}"
    assert "compose_wait_timeout" in module["wait_timeout"]
    # Other playbooks keep their old behaviour: no wait, no hard limit.
    assert run["timeout"] == "{{ compose_up_timeout | default(0) | int }}"

    rescue = start["rescue"]
    diagnostics, stop = rescue
    assert diagnostics["when"] == "compose_failure_diagnostics | default(false) | bool"
    assert "ansible.builtin.fail" in stop
    assert "redact_secrets" in stop["ansible.builtin.fail"]["msg"]
    steps = {task["name"]: task for task in diagnostics["block"]}
    ps = steps["List compose containers after the failed start"]["ansible.builtin.command"]
    assert ps["argv"][:4] == ["docker", "compose", "ps", "--all"]
    logs = steps["Read the last 100 log lines of each failed service"]["ansible.builtin.shell"]
    assert "--tail 100" in logs["cmd"]
    # The real Ory error sits above a stack trace longer than 100 lines.
    assert "ERROR" in logs["cmd"] and "^Error " in logs["cmd"]
    assert ".env" not in logs["cmd"]
    for name in ("Show compose containers (secrets masked)",
                 "Show logs of the failed services (secrets masked)"):
        assert "redact_secrets(compose_log_redact" in steps[name]["ansible.builtin.debug"]["msg"]
        assert "no_log" not in steps[name]


def test_failure_logs_are_masked_with_the_sso_secret_values() -> None:
    log = "dial mysql://sso_hydra_dev:hpw@tcp(db:3306)/hydra_dev failed; cookie=cookie-secret"
    masked = redact_secrets(log, list(BASE_SECRET.values()))
    assert "hpw" not in masked
    assert "cookie-secret" not in masked


def test_workflow_has_a_job_timeout_and_ssh_keepalive() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ansible.yml").read_text())
    job = workflow["jobs"]["deploy"]
    assert 0 < job["timeout-minutes"] <= 60
    step = next(s for s in job["steps"] if s["name"] == "Run Ansible Playbook")
    ssh_args = step["env"]["ANSIBLE_SSH_ARGS"]
    assert "ServerAliveInterval=30" in ssh_args
    # Keep Ansible's defaults, which ANSIBLE_SSH_ARGS replaces.
    assert "ControlMaster=auto" in ssh_args and "ControlPersist=60s" in ssh_args
