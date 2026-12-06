"""Every public SSO route, rendered exactly as the playbook renders it.

The Traefik labels are built by the playbook's own set_fact expressions (the
extra/*.yml files through replace_placeholders -> apply_prefix ->
flatten_to_labels) and placed in the rendered compose file, for the host each
environment gets from domain.json.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import jinja2
import pytest
import yaml
from test_sso_playbook import (
    BASE_SECRET,
    ROOT,
    load_play,
    named_task,
    play_var,
    render_template,
)
from traefik_filters import FilterModule

PRE_COMMON = ROOT / "ansible_yaml/common/pre-common.yml"
DOMAINS = json.loads((ROOT / ".github/workflows/config/domain.json").read_text())["sso"]
TRAEFIK = FilterModule()

# compose service -> (label variable, path prefix it serves, prefix stripped
# before the request reaches the container, a request path)
PUBLIC_ROUTES = {
    "center": ("traefik_labels_list", "/center", None, "/center/welcome"),
    "hydra": ("traefik_labels_hydra", "/.well-known", None, "/.well-known/openid-configuration"),
    "kratos": ("traefik_labels_kratos", "/kratos", "/kratos", "/kratos/self-service/login/browser"),
    "kratos-schemas": ("traefik_labels_kratos_schemas", "/kratos/schemas", "/kratos/schemas",
                       "/kratos/schemas/identity.schema.json"),
    "oathkeeper": ("traefik_labels_oathkeeper", "/hydra/admin", None, "/hydra/admin/clients"),
}


def evaluate(expression: str, **context: object) -> object:
    """Evaluate one Ansible set_fact value with the real Traefik filters."""
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters.update(TRAEFIK.filters())
    env.filters["from_yaml"] = yaml.safe_load
    env.globals["lookup"] = lambda kind, path: Path(path).read_text()
    inner = expression.strip()
    assert inner.startswith("{{") and inner.endswith("}}")
    return env.compile_expression(inner[2:-2].strip())(**context)


def set_fact_tasks(tasks: list[dict]) -> dict[str, str]:
    return {k: v for task in tasks for k, v in task.get("set_fact", {}).items()}


def rendered_labels(env: str) -> dict[str, list[str]]:
    suffix = "-dev" if env == "dev" else "-prod"
    domain = DOMAINS[env]["domain"]
    context = {
        "playbook_dir": str(ROOT / "ansible_yaml"),
        "project_name": "sso",
        "domain": domain,
        "traefik_certresolver": play_var("traefik_certresolver", sso_suffix=suffix),
        "traefik_router_prefix": play_var("traefik_router_prefix", sso_suffix=suffix),
    }
    facts = set_fact_tasks(yaml.safe_load(PRE_COMMON.read_text()))
    facts.update(set_fact_tasks(load_play()["tasks"]))
    for name in ["traefik_source_config", "sso_traefik_hydra", "sso_traefik_kratos",
                 "sso_traefik_kratos_schemas", "sso_traefik_oathkeeper"]:
        context[name] = evaluate(facts[name], **context)
    labels = {var: evaluate(facts[var], **context) for var, *_ in PUBLIC_ROUTES.values()}
    compose = yaml.safe_load(render_template(
        named_task("Write SSO Compose file")["copy"]["content"],
        ecr_location="ecr", deploy_tag=env, deploy_domain=domain,
        project_postfix="-dev" if env == "dev" else "", sso_suffix=suffix,
        sso_compose_project=f"sso{suffix}", sso_traefik_live=True, sso_mail_sink=False,
        sso_mailpit_image="mailpit", image_name="ecr/sso-center", secret_data=BASE_SECRET,
        traefik_router_prefix=context["traefik_router_prefix"], **labels,
    ))
    return {name: service.get("labels", []) for name, service in compose["services"].items()}


def parse(labels: list[str]) -> dict[str, str]:
    return dict(label.split("=", 1) for label in labels)


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_every_public_router_uses_the_domain_json_host(env: str) -> None:
    domain = DOMAINS[env]["domain"]
    services = rendered_labels(env)
    public = {name for name, labels in services.items() if "traefik.enable=true" in labels}
    assert public == set(PUBLIC_ROUTES)
    for name in public:
        labels = parse(services[name])
        rules = {k: v for k, v in labels.items() if re.fullmatch(r"traefik\.http\.routers\.[^.]+\.rule", k)}
        assert rules, name
        for key, rule in rules.items():
            assert rule.startswith(f"Host(`{domain}`) && "), (name, key, rule)
            assert re.findall(r"Host\(`([^`]*)`\)", rule) == [domain], (name, rule)
        _, served, _, _ = PUBLIC_ROUTES[name]
        assert any(f"PathPrefix(`{served}`)" in rule for rule in rules.values()), name


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_strip_prefix_middlewares_are_defined_and_strip(env: str) -> None:
    services = rendered_labels(env)
    for name, (_, _, stripped, _) in PUBLIC_ROUTES.items():
        labels = parse(services[name])
        used = {m for k, v in labels.items() if k.endswith(".middlewares") for m in v.split(",")}
        defined = {k.split(".")[3] for k in labels if k.startswith("traefik.http.middlewares.")}
        # A router naming a middleware that this container does not define
        # is dropped by Traefik.
        assert used <= defined, (name, used, defined)
        # Traefik decodes an indexed key for a list of values
        # (`prefixes[0]=/kratos`) to an empty list: no error, nothing stripped.
        assert not any(re.search(r"\[\d+\]", k) for k in labels), name
        prefixes = [v for k, v in labels.items() if k.lower().endswith(".stripprefix.prefixes")]
        assert prefixes == ([stripped] if stripped else []), (name, prefixes)


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_requests_reach_the_intended_service_with_the_right_path(env: str) -> None:
    """Resolve each request like Traefik: highest-priority matching router."""
    domain = DOMAINS[env]["domain"]
    routers = []
    for name, labels in rendered_labels(env).items():
        parsed = parse(labels)
        for key, rule in parsed.items():
            m = re.fullmatch(r"traefik\.http\.routers\.([^.]+)\.rule", key)
            if not m:
                continue
            base = f"traefik.http.routers.{m.group(1)}"
            strip = [
                parsed[f"traefik.http.middlewares.{mw}.stripPrefix.prefixes"]
                for mw in parsed.get(f"{base}.middlewares", "").split(",") if mw
            ]
            routers.append((int(parsed[f"{base}.priority"]), name, rule, strip))
    for path, expected, stripped in [
        ("/kratos/health/ready", "kratos", "/health/ready"),
        ("/kratos/self-service/login/browser", "kratos", "/self-service/login/browser"),
        ("/kratos/sessions/whoami", "kratos", "/sessions/whoami"),
        ("/kratos/schemas/identity.schema.json", "kratos-schemas", "/identity.schema.json"),
        ("/kratos/admin/identities", "oathkeeper", "/kratos/admin/identities"),
        ("/hydra/admin/clients", "oathkeeper", "/hydra/admin/clients"),
        ("/.well-known/openid-configuration", "hydra", "/.well-known/openid-configuration"),
        ("/oauth2/auth", "hydra", "/oauth2/auth"),
        ("/center/welcome", "center", "/center/welcome"),
    ]:
        matches = sorted(
            (r for r in routers
             if f"Host(`{domain}`)" in r[2]
             and any(path.startswith(p) for p in re.findall(r"PathPrefix\(`([^`]*)`\)", r[2]))),
            key=lambda r: -r[0],
        )
        assert matches, path
        assert len(matches) == 1 or matches[0][0] > matches[1][0], (path, matches)
        _, service, _, strip = matches[0]
        forwarded = path
        for prefix in strip:
            forwarded = forwarded.removeprefix(prefix)
        assert (service, forwarded) == (expected, stripped), path


def test_flatten_to_labels_joins_value_lists_and_indexes_object_lists() -> None:
    labels = TRAEFIK.flatten_to_labels({
        "http": {
            "middlewares": {"s": {"stripPrefix": {"prefixes": ["/a", "/b"]}}},
            "services": {"x": {"loadBalancer": {"servers": [{"url": "http://u"}]}}},
        }
    })
    assert labels == [
        "traefik.http.middlewares.s.stripPrefix.prefixes=/a,/b",
        "traefik.http.services.x.loadBalancer.servers[0].url=http://u",
    ]
