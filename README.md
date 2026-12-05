# devops

Dedicated to DevOps stuffs

- [OpenVPN 中文部署與 Mac 連線操作手冊（含系統架構圖）](docs/openvpn-course-operations.zh-TW.md)

## Python development

Python projects use [uv](https://docs.astral.sh/uv/) (pinned to 0.13.9 in Dockerfiles and CI). Each project has its own `pyproject.toml` and committed `uv.lock`:

| Project | Python | Tests |
|---|---|---|
| `vms_portal/` | 3.12–3.14 (image: 3.13) | `uv run pytest` |
| `web_health_check/` | 3.14 | `uv run pytest` |

The repo-level tests (`tests/`) and the Lambda tests (`lambda/windows_vm_shutdown/tests`) run in the `vms_portal` environment, as CI does:

```sh
cd vms_portal
uv sync                                       # install runtime + dev deps from uv.lock
uv run pytest ../tests ../lambda/windows_vm_shutdown/tests
```

- Add a dependency: `uv add <pkg>` (dev only: `uv add --dev <pkg>`), then commit `pyproject.toml` and `uv.lock`.
- Upgrade one package: `uv lock --upgrade-package <pkg>`.
- CI and Docker builds install with `uv sync --frozen`, so a stale `uv.lock` fails the build. Check with `uv lock --check`.
- Audit: `uv export --frozen --no-hashes --no-emit-project -o /tmp/req.txt && uvx pip-audit -r /tmp/req.txt`.
