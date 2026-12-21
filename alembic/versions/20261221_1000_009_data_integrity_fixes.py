"""data integrity fixes found in the production-readiness audit

1. ``hitl_reviews.job_id`` passa a ``ON DELETE SET NULL``. Sem isso a retenção
   LGPD de ``analysis_jobs`` (hard delete) falhava toda noite com violação de
   FK assim que existia um job revisado — e o payload com dados do paciente
   nunca era eliminado. A revisão continua rastreável por ``session_id``.
2. ``triage.age`` passa a aceitar NULL: a API aceita idade ausente
   (``Optional[int]``) e o INSERT quebrava com HTTP 500.
3. ``reports.risk_level`` normalizado: o código gravava ``str(RiskLevel.X)``
   (``"RiskLevel.HIGH"``) em vez de ``"high"``; o índice parcial
   ``idx_reports_high_risk`` nunca casava.
4. Índices que o modelo declara e nenhuma migração criava
   (``analysis_jobs.user_id`` / ``triage_id``), usados pela busca de
   idempotência e pelas listagens.
5. ``embeddings.vector`` alinhado à dimensão do modelo (1024) quando a tabela
   está vazia. Com dados, a coluna é preservada: trocar a dimensão exige
   re-embedding e é decisão operacional.

Revision ID: 009
Revises: 008
Create Date: 2026-12-21 10:00:00.000000

"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "009"
down_revision = "008"
branch_labels = None
depends_on = None

EMBEDDING_DIM = 1024
LEGACY_EMBEDDING_DIM = 768


def _hitl_job_fk_name(bind) -> str:
    """Nome real da FK hitl_reviews.job_id (não assume o default do Postgres)."""
    row = bind.execute(
        sa.text(
            """
            SELECT con.conname
            FROM pg_constraint con
            JOIN pg_attribute att
              ON att.attrelid = con.conrelid AND att.attnum = ANY (con.conkey)
            WHERE con.contype = 'f'
              AND con.conrelid = 'hitl_reviews'::regclass
              AND att.attname = 'job_id'
            """
        )
    ).fetchone()
    return row[0] if row else "hitl_reviews_job_id_fkey"


def _recreate_hitl_job_fk(ondelete) -> None:
    bind = op.get_bind()
    op.drop_constraint(_hitl_job_fk_name(bind), "hitl_reviews", type_="foreignkey")
    op.create_foreign_key(
        "hitl_reviews_job_id_fkey",
        "hitl_reviews",
        "analysis_jobs",
        ["job_id"],
        ["id"],
        ondelete=ondelete,
    )


def _set_embedding_dim_if_empty(dim: int) -> None:
    bind = op.get_bind()
    has_rows = bind.execute(sa.text("SELECT EXISTS (SELECT 1 FROM embeddings)")).scalar()
    if has_rows:
        print(
            "009: embeddings contém dados — dimensão do vetor preservada "
            "(re-embedding necessário para alterar)."
        )
        return
    op.execute("DROP INDEX IF EXISTS idx_embeddings_vector_hnsw")
    op.execute(f"ALTER TABLE embeddings ALTER COLUMN vector TYPE vector({int(dim)})")
    op.execute(
        """
        CREATE INDEX idx_embeddings_vector_hnsw
        ON embeddings
        USING hnsw (vector vector_cosine_ops)
        WITH (m = 16, ef_construction = 64)
        """
    )


def upgrade() -> None:
    # 1. Retenção de analysis_jobs não pode ser bloqueada por revisões HITL
    _recreate_hitl_job_fk("SET NULL")

    # 2. Idade ausente é um estado clínico válido (desconhecida), não um erro
    op.alter_column("triage", "age", existing_type=sa.Integer(), nullable=True)

    # 3. Vocabulário único de risco: critical|high|medium|low|unknown
    op.execute(
        """
        UPDATE reports
        SET risk_level = lower(replace(risk_level, 'RiskLevel.', ''))
        WHERE risk_level LIKE 'RiskLevel.%'
        """
    )

    # 4. Índices declarados no modelo e ausentes no banco
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_analysis_jobs_user_created "
        "ON analysis_jobs (user_id, created_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_analysis_jobs_triage_id "
        "ON analysis_jobs (triage_id)"
    )

    # 5. Dimensão do vetor conforme o modelo de embedding configurado
    _set_embedding_dim_if_empty(EMBEDDING_DIM)

    print("✅ 009: correções de integridade aplicadas.")


def downgrade() -> None:
    _set_embedding_dim_if_empty(LEGACY_EMBEDDING_DIM)
    op.execute("DROP INDEX IF EXISTS idx_analysis_jobs_triage_id")
    op.execute("DROP INDEX IF EXISTS idx_analysis_jobs_user_created")
    # risk_level: a normalização não é revertida (o formato antigo era um bug).
    # triage.age: só volta a NOT NULL se não houver idades nulas.
    bind = op.get_bind()
    has_null_age = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM triage WHERE age IS NULL)")
    ).scalar()
    if not has_null_age:
        op.alter_column("triage", "age", existing_type=sa.Integer(), nullable=False)
    _recreate_hitl_job_fk(None)
