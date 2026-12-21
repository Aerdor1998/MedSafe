"""Integração com Postgres REAL: migrações, integridade e retenção LGPD.

O restante da suíte usa mocks/fakes de banco, então nada exercitava o SQL de
verdade — a retenção de ``analysis_jobs`` falhava em produção por violação de
FK e nenhum teste via. Aqui cada execução cria um banco descartável, aplica
``alembic upgrade head`` do zero e roda contra ele.

Requer um Postgres com pgvector. Usa ``MEDSAFE_TEST_DATABASE_URL`` ou, na falta,
``DATABASE_URL`` (o job de CI já define). Sem banco alcançável, os testes são
pulados.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).resolve().parents[2]
HEAD_REVISION = "009"

# Capturado na coleção: testes unitários trocam DATABASE_URL via monkeypatch.
_BASE_URL = os.getenv("MEDSAFE_TEST_DATABASE_URL") or os.getenv("DATABASE_URL") or ""


def _alembic(database_url: str, *args: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "DATABASE_URL": database_url,
        "TESTING": "true",
        "DEBUG": "true",
        "SECRET_KEY": "test-secret-key-minimum-32-characters-long",
        "JWT_SECRET": "test-jwt-secret-minimum-32-characters-long",
        "POSTGRES_PASSWORD": "test_password",
        "ADMIN_INITIAL_PASSWORD": "Integration-Test-Passw0rd!",
    }
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest.fixture(scope="module")
def pg_engine():
    """Banco temporário migrado do zero até o head; removido ao final."""
    if not _BASE_URL.startswith("postgresql"):
        pytest.skip("Postgres não configurado (MEDSAFE_TEST_DATABASE_URL/DATABASE_URL)")

    base = make_url(_BASE_URL)
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # pragma: no cover - depende do ambiente
        admin.dispose()
        pytest.skip(f"Postgres inalcançável: {type(exc).__name__}")

    db_name = f"medsafe_it_{uuid.uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    temp_url = base.set(database=db_name)
    url_str = temp_url.render_as_string(hide_password=False)

    try:
        upgrade = _alembic(url_str, "upgrade", "head")
        assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr
        engine = create_engine(temp_url)
        engine.info_url = url_str  # type: ignore[attr-defined]
        yield engine
        engine.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def session_factory(pg_engine):
    factory = sessionmaker(bind=pg_engine, autocommit=False, autoflush=False)

    @contextmanager
    def _context():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    return _context


def _ago(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


class TestMigrations:
    def test_empty_database_migrates_to_head(self, pg_engine):
        with pg_engine.connect() as conn:
            version = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar()
            tables = {
                row[0]
                for row in conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                )
            }

        assert version == HEAD_REVISION
        assert {
            "triage",
            "reports",
            "analysis_jobs",
            "hitl_reviews",
            "drug_interactions",
            "users",
            "user_sessions",
            "audit_logs",
        } <= tables

    def test_autogenerate_never_proposes_dropping_user_tables(self, pg_engine):
        """env.py importava só models.py: o autogenerate propunha DROP TABLE users."""
        from alembic.autogenerate import compare_metadata
        from alembic.migration import MigrationContext
        from backend.app.db import user_models  # noqa: F401
        from backend.app.db.database import Base

        with pg_engine.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), Base.metadata)

        removed = {d[1].name for d in diffs if d[0] == "remove_table"}
        assert not removed & {"users", "user_sessions", "audit_logs"}

    def test_hitl_review_fk_does_not_block_job_deletion(self, pg_engine):
        with pg_engine.connect() as conn:
            delete_rule = conn.execute(
                text(
                    """
                    SELECT confdeltype FROM pg_constraint
                    WHERE conrelid = 'hitl_reviews'::regclass
                      AND confrelid = 'analysis_jobs'::regclass
                    """
                )
            ).scalar()

        assert delete_rule == "n"  # ON DELETE SET NULL

    def test_triage_accepts_unknown_age(self, session_factory):
        """A API aceita idade ausente; o INSERT respondia HTTP 500."""
        from backend.app.db.models import Triage

        with session_factory() as db:
            triage = Triage(user_id="u-age", age=None, meds_in_use=["dipirona"])
            db.add(triage)
            db.commit()
            db.refresh(triage)

            assert triage.id is not None
            assert triage.age is None


class TestRetention:
    def test_reviewed_job_is_purged_and_review_survives(self, session_factory):
        """Antes: FK de hitl_reviews abortava o DELETE toda noite, sem erro visível."""
        from backend.app.db.models import AnalysisJob, HITLReview
        from backend.app.workers import data_retention_worker as worker

        with session_factory() as db:
            old_job = AnalysisJob(
                session_id=f"old-{uuid.uuid4().hex}",
                status="completed",
                payload={"patient_data": {"age": 70}, "notes": "PHI"},
                state={"interactions": []},
                finished_at=_ago(400),
            )
            stuck_job = AnalysisJob(
                session_id=f"stuck-{uuid.uuid4().hex}",
                status="pending",
                payload={"patient_data": {"age": 30}},
                created_at=_ago(500),  # nunca terminou: sem finished_at
            )
            recent_job = AnalysisJob(
                session_id=f"new-{uuid.uuid4().hex}",
                status="completed",
                payload={"patient_data": {"age": 40}},
                finished_at=_ago(10),
            )
            db.add_all([old_job, stuck_job, recent_job])
            db.flush()
            review = HITLReview(
                session_id=old_job.session_id,
                job_id=old_job.id,
                reviewer_id="pharmacist-1",
                approved=True,
            )
            db.add(review)
            db.commit()
            old_id, stuck_id, recent_id = old_job.id, stuck_job.id, recent_job.id
            review_id = review.id

        policy = worker.RetentionPolicy(
            table_name="analysis_jobs",
            retention_days=365,
            date_column="finished_at",
            fallback_date_column="created_at",
            soft_delete=False,
            anonymize_columns=["payload", "state", "last_error"],
        )
        with patch.object(worker, "get_db_context", session_factory):
            result = worker.execute_retention_policy(policy)

        assert result.errors == []
        assert result.records_deleted == 2

        with session_factory() as db:
            remaining = {
                row[0] for row in db.execute(text("SELECT id FROM analysis_jobs"))
            }
            kept_review = db.get(HITLReview, review_id)

            assert old_id not in remaining
            assert stuck_id not in remaining
            assert recent_id in remaining
            # A decisão clínica continua auditável, sem apontar para o job
            assert kept_review is not None
            assert kept_review.job_id is None
            assert kept_review.reviewer_id == "pharmacist-1"

    def test_anonymization_keeps_column_types(self, session_factory):
        """Listas JSON continuam listas; texto recebe o marcador sem aspas."""
        from backend.app.db.models import Triage
        from backend.app.workers import data_retention_worker as worker

        with session_factory() as db:
            old = Triage(
                user_id="u-ret",
                age=64,
                meds_in_use=["varfarina", "AAS"],
                allergies=["penicilina"],
                cid_codes=["I48"],
                renal_function={"gfr": 40},
                notes="paciente relata sangramento",
                created_at=_ago(365 * 6),
            )
            recent = Triage(
                user_id="u-ret",
                age=30,
                meds_in_use=["dipirona"],
                notes="recente",
                created_at=_ago(5),
            )
            db.add_all([old, recent])
            db.commit()
            old_id, recent_id = old.id, recent.id

        policy = worker.RetentionPolicy(
            table_name="triage",
            retention_days=365 * 5,
            date_column="created_at",
            soft_delete=True,
            anonymize_columns=[
                "meds_in_use",
                "allergies",
                "notes",
                "cid_codes",
                "renal_function",
                "hepatic_function",
            ],
        )
        with patch.object(worker, "get_db_context", session_factory):
            result = worker.execute_retention_policy(policy)

        assert result.errors == []

        with session_factory() as db:
            old_row = db.get(Triage, old_id)
            recent_row = db.get(Triage, recent_id)

            assert old_row.is_deleted is True
            assert old_row.meds_in_use == []
            assert old_row.allergies == []
            assert old_row.cid_codes == []
            assert old_row.renal_function == {}
            assert old_row.hepatic_function is None  # NULL permanece NULL
            assert old_row.notes == worker.ANONYMIZED_MARKER
            # Registro recente intocado
            assert recent_row.is_deleted is not True
            assert recent_row.meds_in_use == ["dipirona"]
            assert recent_row.notes == "recente"

    def test_failed_statement_reports_error_instead_of_fake_success(
        self, session_factory
    ):
        from backend.app.workers import data_retention_worker as worker

        policy = worker.RetentionPolicy(
            table_name="tabela_que_nao_existe",
            retention_days=1,
            soft_delete=False,
        )
        with patch.object(worker, "get_db_context", session_factory):
            result = worker.execute_retention_policy(policy)

        assert result.errors
        assert result.records_deleted == 0


class TestMigration009RoundTrip:
    """Por último: faz downgrade/upgrade da 009 no banco temporário."""

    def test_legacy_risk_labels_are_normalized_on_upgrade(
        self, pg_engine, session_factory
    ):
        url = pg_engine.info_url
        pg_engine.dispose()

        with session_factory() as db:
            db.execute(text("DELETE FROM triage WHERE age IS NULL"))
            db.commit()

        down = _alembic(url, "downgrade", "008")
        assert down.returncode == 0, down.stdout + down.stderr

        with session_factory() as db:
            triage_id = db.execute(
                text("INSERT INTO triage (age) VALUES (50) RETURNING id")
            ).scalar()
            for label in ("RiskLevel.HIGH", "RiskLevel.CRITICAL", "low"):
                db.execute(
                    text(
                        "INSERT INTO reports (triage_id, risk_level, model_used) "
                        "VALUES (:triage_id, :label, 'test-model')"
                    ),
                    {"triage_id": triage_id, "label": label},
                )
            db.commit()

        pg_engine.dispose()
        up = _alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr

        with session_factory() as db:
            labels = sorted(
                row[0]
                for row in db.execute(
                    text("SELECT risk_level FROM reports WHERE triage_id = :t"),
                    {"t": triage_id},
                )
            )
            high_risk_hits = db.execute(
                text(
                    "SELECT count(*) FROM reports "
                    "WHERE triage_id = :t AND risk_level IN ('critical', 'high')"
                ),
                {"t": triage_id},
            ).scalar()

        assert labels == ["critical", "high", "low"]
        assert high_risk_hits == 2
