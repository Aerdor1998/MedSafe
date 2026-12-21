#!/usr/bin/env python3
"""Fail-fast checks for a MedSafe production deployment.

The script never prints secret values. It validates only presence, minimum length,
placeholder usage, required secret files, YAML syntax, and Docker Compose structure.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SECRET_MINIMUMS = {
    "SECRET_KEY": 32,
    "JWT_SECRET": 32,
    "POSTGRES_PASSWORD": 16,
    "REDIS_PASSWORD": 16,
    "GRAFANA_PASSWORD": 16,
}


# Segredos que são interpolados crus em URLs (postgresql://, redis://) e na
# linha de comando do redis-server: caracteres reservados quebram a conexão.
URL_EMBEDDED_SECRETS = ("POSTGRES_PASSWORD", "REDIS_PASSWORD")
URL_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._~\-]")

# Quem precisa LER cada secret dentro dos containers (bind mount preserva dono e
# modo do host): API = uid 1000; Prometheus e Alertmanager = uid/gid 65534.
SECRET_READERS = {
    "secrets/prometheus/metrics_auth_token": (1000, 65534),
    "secrets/alertmanager/discord_webhook_url": (65534,),
}


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader que entende as tags de merge do Compose (!override, !reset)."""


def _compose_tag(loader: yaml.Loader, _suffix: str, node: yaml.Node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _compose_tag)


def weak_secret(value: str) -> bool:
    """True para segredos triviais: poucos caracteres distintos ou sequência repetida."""
    if len(set(value)) < 8:
        return True
    lowered = value.lower()
    return any(marker in lowered for marker in ("change_me", "changeme", "password"))


def readable_by(path: Path, uid: int) -> bool:
    """O arquivo pode ser lido por um processo com este uid/gid (sem privilégio)?"""
    info = path.stat()
    mode = info.st_mode
    if info.st_uid == uid:
        return bool(mode & stat.S_IRUSR)
    if info.st_gid == uid:
        return bool(mode & stat.S_IRGRP)
    return bool(mode & stat.S_IROTH)


def load_env(path: Path) -> dict[str, str]:
    """Load a simple KEY=VALUE environment file without exposing values."""
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def validate(args: argparse.Namespace) -> tuple[list[str], list[str]]:
    """Return blocking errors and non-blocking deployment warnings."""
    errors: list[str] = []
    warnings: list[str] = []
    env_path = ROOT / args.env_file
    if not env_path.is_file():
        return [f"arquivo ausente: {env_path.name}"], warnings

    env = load_env(env_path)
    for key, minimum in SECRET_MINIMUMS.items():
        value = env.get(key, "")
        if len(value) < minimum:
            errors.append(f"{key} ausente ou menor que {minimum} caracteres")
        elif weak_secret(value):
            errors.append(f"{key} é trivial (poucos caracteres distintos/placeholder)")

    for key in URL_EMBEDDED_SECRETS:
        if URL_UNSAFE_CHARS.search(env.get(key, "")):
            errors.append(
                f"{key} contém caracteres reservados de URL; use apenas "
                "letras, dígitos, '.', '_', '~' e '-' (ex.: secrets.token_urlsafe)"
            )

    if env.get("ENVIRONMENT", "").lower() != "production":
        errors.append("ENVIRONMENT deve ser 'production'")
    if env.get("DEBUG", "false").lower() in {"1", "true", "yes"}:
        errors.append("DEBUG deve ser false em produção")
    if env.get("ALLOW_ANONYMOUS_ANALYSIS", "false").lower() in {"1", "true", "yes"}:
        errors.append("ALLOW_ANONYMOUS_ANALYSIS deve ser false em produção")

    initial_password = env.get("ADMIN_INITIAL_PASSWORD", "")
    if args.first_deploy and len(initial_password) < 12:
        errors.append("ADMIN_INITIAL_PASSWORD é obrigatória no primeiro deploy")

    origins = env.get("ALLOWED_ORIGINS", "")
    hosts = env.get("ALLOWED_HOSTS", "")
    placeholder_markers = ("seudominio", "yourdomain", "example.com")
    origin_list = [item.strip() for item in origins.split(",") if item.strip()]
    if (
        not origin_list
        or "*" in origins
        or any(not origin.startswith("https://") for origin in origin_list)
    ):
        errors.append(
            "ALLOWED_ORIGINS deve listar apenas origens HTTPS, sem wildcard "
            "(todas as entradas são verificadas)"
        )
    if not hosts or "*" in hosts:
        errors.append("ALLOWED_HOSTS deve listar hostnames explícitos")
    if any(
        marker in origins.lower() or marker in hosts.lower()
        for marker in placeholder_markers
    ):
        errors.append("ALLOWED_ORIGINS/ALLOWED_HOSTS ainda contêm domínio placeholder")

    secret_files = {
        "metrics": ROOT / "secrets/prometheus/metrics_auth_token",
        "alertmanager": ROOT / "secrets/alertmanager/discord_webhook_url",
    }
    for name, path in secret_files.items():
        try:
            length = len(path.read_text(encoding="utf-8").strip())
        except OSError:
            length = 0
        if length < 32:
            errors.append(f"secret {name} ausente ou vazio: {path.relative_to(ROOT)}")
            continue
        # chmod 600 (como o runbook antigo mandava) deixa o arquivo ilegível
        # para o Prometheus/Alertmanager, que rodam como uid 65534 — e os
        # healthchecks continuavam verdes.
        relative = str(path.relative_to(ROOT))
        unreadable = [
            uid
            for uid in SECRET_READERS.get(relative, ())
            if not readable_by(path, uid)
        ]
        if unreadable and os.name == "posix":
            errors.append(
                f"secret {name} não é legível pelo(s) uid(s) {unreadable} dos "
                f"containers: ajuste dono/modo de {relative} (ver RUNBOOK §1)"
            )

    for relative_path in (
        "docker-compose.prod.yml",
        "infra/prometheus/prometheus.yml",
        ".github/workflows/ci.yml",
    ):
        path = ROOT / relative_path
        try:
            # Loader próprio: o compose de produção usa a tag de merge
            # `!override`, que o safe_load rejeita — o preflight NUNCA passava.
            yaml.load(  # nosec B506 - _ComposeLoader deriva de SafeLoader
                path.read_text(encoding="utf-8"), Loader=_ComposeLoader
            )
        except (OSError, yaml.YAMLError) as exc:
            errors.append(f"YAML inválido em {relative_path}: {type(exc).__name__}")

    if not (ROOT / "requirements.lock").is_file():
        errors.append("requirements.lock ausente")

    if args.vercel:
        vercel = (ROOT / "frontend/vercel.json").read_text(encoding="utf-8").lower()
        if "seudominio" in vercel or "yourdomain" in vercel:
            errors.append("frontend/vercel.json ainda contém domínio placeholder")

    docker = shutil.which("docker")
    if docker:
        result = subprocess.run(
            [
                docker,
                "compose",
                "--env-file",
                str(env_path),
                "-f",
                "docker-compose.prod.yml",
                "config",
                "--quiet",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            # A mensagem do compose nomeia a variável/serviço com problema e não
            # contém valores de segredos.
            detail = (result.stderr or "").strip().splitlines()
            hint = f": {detail[-1][:200]}" if detail else ""
            errors.append(f"docker compose config falhou{hint}")
    else:
        warnings.append("Docker não encontrado; compose config não foi executado")

    return errors, warnings


def main() -> int:
    """Run production preflight checks and return a process exit code."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--first-deploy", action="store_true")
    parser.add_argument("--vercel", action="store_true")
    args = parser.parse_args()

    errors, warnings = validate(args)
    for warning in warnings:
        print(f"WARN: {warning}")
    for error in errors:
        print(f"ERRO: {error}")
    if errors:
        print(f"PREFLIGHT FALHOU ({len(errors)} erro(s))")
        return 1
    print("PREFLIGHT OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
