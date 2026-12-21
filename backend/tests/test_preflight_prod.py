"""scripts/preflight_prod.py — o gate de deploy precisa conseguir PASSAR e FALHAR.

Antes desta suíte o preflight nunca passava: o compose de produção usa a tag
`!override`, que o yaml.safe_load rejeita, e nenhum teste executava o script.
"""

import argparse
import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "preflight_prod", ROOT / "scripts" / "preflight_prod.py"
)
preflight = importlib.util.module_from_spec(SPEC)
sys.modules["preflight_prod"] = preflight
SPEC.loader.exec_module(preflight)

GOOD_ENV = {
    "ENVIRONMENT": "production",
    "SECRET_KEY": "q7Jm2vX9sLr4Tn8Yp3Wc6Zb1Kd5Hf0GaUeRiOo-PlMn",
    "JWT_SECRET": "Zt4Nc8Bv1Mx7Qw3Er6Ty9Ui2Op5As0DfGhJkLzXcVbN",
    "ADMIN_INITIAL_PASSWORD": "Str0ng-Initial-Pass2026",
    "POSTGRES_PASSWORD": "Xk29fLq8Zr71TnWb4YpCm6Vd",
    "REDIS_PASSWORD": "Rk29fLq8Zr71TnWb4YpCm6Vd",
    "GRAFANA_PASSWORD": "Gk29fLq8Zr71TnWb4YpCm6Vd",
    "ALLOWED_ORIGINS": "https://medsafe.clinica.org",
    "ALLOWED_HOSTS": "medsafe.clinica.org",
}


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Executa validate() com secrets válidos em tmp e sem chamar o Docker."""
    secrets_root = tmp_path / "root"
    for relative in preflight.SECRET_READERS:
        target = secrets_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("s" * 48, encoding="utf-8")
        target.chmod(0o644)

    real_root = preflight.ROOT
    # Arquivos de secret vêm do tmp; compose/prometheus/CI vêm do repositório.
    for name in ("docker-compose.prod.yml", "requirements.lock"):
        (secrets_root / name).symlink_to(real_root / name)
    for directory in ("infra", ".github", "frontend"):
        (secrets_root / directory).symlink_to(real_root / directory)
    monkeypatch.setattr(preflight, "ROOT", secrets_root)
    monkeypatch.setattr(preflight.shutil, "which", lambda _name: None)

    def _run(overrides=None, first_deploy=True):
        env = {**GOOD_ENV, **(overrides or {})}
        env_file = tmp_path / "prod.env"
        env_file.write_text(
            "\n".join(f"{k}={v}" for k, v in env.items() if v is not None) + "\n",
            encoding="utf-8",
        )
        args = argparse.Namespace(
            env_file=str(env_file), first_deploy=first_deploy, vercel=False
        )
        errors, _warnings = preflight.validate(args)
        return errors

    _run.secrets_root = secrets_root
    return _run


def test_valid_production_env_passes(run):
    """Inclui o parse do docker-compose.prod.yml real (tag !override)."""
    assert run() == []


def test_compose_merge_tags_are_parsed():
    import yaml

    loaded = yaml.load(  # nosec B506 - loader derivado de SafeLoader
        "ports: !override\n  - '127.0.0.1:9001:9000'\nenv: !reset null\n",
        Loader=preflight._ComposeLoader,
    )

    assert loaded["ports"] == ["127.0.0.1:9001:9000"]


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"SECRET_KEY": "curta"}, "SECRET_KEY"),
        ({"REDIS_PASSWORD": "a" * 20}, "REDIS_PASSWORD é trivial"),
        ({"POSTGRES_PASSWORD": "Xk29fLq8@Zr71TnWb4Yp/Cm6"}, "caracteres reservados"),
        ({"ENVIRONMENT": "development"}, "ENVIRONMENT"),
        ({"DEBUG": "true"}, "DEBUG"),
        ({"ALLOW_ANONYMOUS_ANALYSIS": "true"}, "ALLOW_ANONYMOUS_ANALYSIS"),
        (
            {"ALLOWED_ORIGINS": "https://a.org,http://b.org"},
            "ALLOWED_ORIGINS",
        ),
        ({"ALLOWED_ORIGINS": "https://app.seudominio.com"}, "placeholder"),
        ({"ALLOWED_HOSTS": "*"}, "ALLOWED_HOSTS"),
        ({"ADMIN_INITIAL_PASSWORD": ""}, "ADMIN_INITIAL_PASSWORD"),
    ],
)
def test_unsafe_configuration_is_blocked(run, overrides, expected):
    errors = run(overrides)

    assert any(expected in error for error in errors), errors


@pytest.mark.skipif(os.name != "posix", reason="permissões POSIX")
def test_secret_unreadable_by_container_user_is_blocked(run):
    """chmod 600: Prometheus/Alertmanager (uid 65534) não conseguem ler."""
    token = run.secrets_root / "secrets/prometheus/metrics_auth_token"
    token.chmod(0o600)

    errors = run()

    if os.geteuid() in (1000, 65534):
        pytest.skip("dono do arquivo coincide com um uid de container")
    assert any("não é legível" in error for error in errors), errors


def test_missing_secret_file_is_blocked(run):
    (run.secrets_root / "secrets/alertmanager/discord_webhook_url").unlink()

    assert any("secret alertmanager" in error for error in run())


def test_error_messages_never_echo_secret_values(run):
    secret = "Xk29fLq8@Zr71TnWb4Yp/Cm6"

    errors = run({"POSTGRES_PASSWORD": secret})

    assert errors and all(secret not in error for error in errors)
