"""
Error tracking via SDK compatível com Sentry (GlitchTip self-hosted).

O backend de destino é definido apenas pelo SENTRY_DSN (env): hoje um
GlitchTip local (docker-compose.glitchtip.yml); trocar de backend no
lançamento é trocar o DSN — nenhuma mudança de código.

SECURITY/LGPD: este app processa PHI. Os guardas send_default_pii=False e
include_local_variables=False são obrigatórios — variáveis locais de stack
frames (patient_data, medication_text, state) carregariam dados de paciente
para dentro dos eventos de erro.
"""

import logging

logger = logging.getLogger(__name__)


def _scrub_event(event, _hint):
    """Remove corpo, cookies, cabeçalhos sensíveis e redige mensagens (LGPD)."""
    try:
        from .log_redaction import redact_sensitive_data

        request = event.get("request")
        if isinstance(request, dict):
            request.pop("data", None)
            request.pop("cookies", None)
            request.pop("query_string", None)
            headers = request.get("headers")
            if isinstance(headers, dict):
                for name in list(headers):
                    if name.lower() in {"authorization", "cookie", "x-device-id"}:
                        headers[name] = "[REDACTED]"

        logentry = event.get("logentry")
        if isinstance(logentry, dict):
            for key in ("message", "formatted"):
                if isinstance(logentry.get(key), str):
                    logentry[key] = redact_sensitive_data(logentry[key])
        if isinstance(event.get("message"), str):
            event["message"] = redact_sensitive_data(event["message"])

        for exc in (event.get("exception") or {}).get("values") or []:
            if isinstance(exc, dict) and isinstance(exc.get("value"), str):
                exc["value"] = redact_sensitive_data(exc["value"])
    except Exception:
        # Em dúvida, não envia: evento com dado sensível é pior que evento perdido.
        return None
    return event


def _scrub_breadcrumb(crumb, _hint):
    """Breadcrumbs de log/HTTP sem dados sensíveis."""
    try:
        from .log_redaction import redact_sensitive_data

        if isinstance(crumb.get("message"), str):
            crumb["message"] = redact_sensitive_data(crumb["message"])
        crumb.pop("data", None)
    except Exception:
        return None
    return crumb


def setup_error_tracking(settings) -> bool:
    """
    Inicializa o error tracking se SENTRY_DSN estiver configurado.

    Args:
        settings: instância de Settings (usa sentry_dsn, environment,
            app_version e sentry_traces_sample_rate)

    Returns:
        True se o SDK foi inicializado; False em no-op (sem DSN ou SDK
        indisponível). Nunca levanta exceção — error tracking não pode
        derrubar a aplicação.
    """
    dsn = getattr(settings, "sentry_dsn", None)
    if not dsn:
        logger.info("Error tracking desabilitado (SENTRY_DSN não configurado)")
        return False

    try:
        import sentry_sdk
    except ImportError:
        logger.warning(
            "SENTRY_DSN configurado mas sentry-sdk não está instalado — "
            "error tracking desabilitado"
        )
        return False

    try:
        sentry_sdk.init(
            dsn=dsn,
            environment=settings.environment,
            release=f"medsafe@{settings.app_version}",
            traces_sample_rate=getattr(settings, "sentry_traces_sample_rate", 0.0),
            # LGPD/PHI: nunca enviar PII implícito nem variáveis locais de
            # stack frames (contêm patient_data/medication_text).
            send_default_pii=False,
            include_local_variables=False,
            # send_default_pii=False NÃO impede a integração FastAPI/Starlette
            # de anexar o corpo JSON da requisição (até ~10 KB): senhas de
            # /auth/* e o payload clínico de /analyze iriam para o tracker.
            max_request_body_size="never",
            before_send=_scrub_event,
            before_breadcrumb=_scrub_breadcrumb,
        )
    except Exception as e:
        logger.error(f"Falha ao inicializar error tracking: {e}")
        return False

    logger.info(
        "Error tracking inicializado (environment=%s, release=medsafe@%s)",
        settings.environment,
        settings.app_version,
    )
    return True
