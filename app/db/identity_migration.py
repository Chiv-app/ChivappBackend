"""SQL idempotente que separa identidad y publicación. Lo usan Alembic (f8a9b0c1d2e3) y `run_migrations`."""

_HAS_BASICS = """
    length(btrim(coalesce(p.stage_name, ''))) > 0
    AND coalesce(cardinality(p.genres), 0) > 0
    AND length(btrim(coalesce(p.location_city, ''))) > 0
    AND (p.price_per_hour IS NOT NULL OR p.price_per_event IS NOT NULL)
"""

IDENTITY_STATEMENTS = [
    "ALTER TABLE musician_profile ADD COLUMN IF NOT EXISTS identity_status VARCHAR(16)",
    "ALTER TABLE musician_profile ADD COLUMN IF NOT EXISTS identity_rejection_reason VARCHAR",
    "ALTER TABLE musician_profile ADD COLUMN IF NOT EXISTS identity_submitted_at TIMESTAMPTZ",
    "ALTER TABLE musician_profile ADD COLUMN IF NOT EXISTS identity_reviewed_at TIMESTAMPTZ",
    # Conserva la etiqueta quien fue aprobado por un administrador: hay registro de auditoría, o se publicó antes
    # del 08/12/2026, cuando todavía no existía la activación sin revisión. El resto con documento queda en cola.
    """
    UPDATE musician_profile p
    SET identity_status = CASE
            WHEN coalesce(p.id_document_url, '') = '' THEN 'none'
            WHEN p.status::text = 'rejected' THEN 'rejected'
            WHEN p.status::text = 'published' AND (
                p.published_at < TIMESTAMPTZ '2026-12-08 00:00:00-05'
                OR EXISTS (
                    SELECT 1 FROM admin_audit_log a
                    WHERE a.action = 'musician_profile.approve' AND a.target_id = p.id::text
                )
            ) THEN 'approved'
            ELSE 'pending'
        END,
        identity_rejection_reason = CASE WHEN p.status::text = 'rejected' THEN p.rejection_reason END,
        identity_submitted_at = CASE WHEN coalesce(p.id_document_url, '') <> '' THEN p.submitted_at END
    WHERE p.identity_status IS NULL
    """,
    # La identidad es de la persona: si un perfil estaba aprobado con el mismo documento, valen todos.
    """
    UPDATE musician_profile p
    SET identity_status = 'approved', identity_rejection_reason = NULL
    FROM musician_profile o
    WHERE o.user_id = p.user_id AND o.id <> p.id
      AND o.identity_status = 'approved' AND p.identity_status IN ('pending', 'none')
      AND coalesce(p.id_document_url, o.id_document_url) = o.id_document_url
    """,
    "ALTER TABLE musician_profile ALTER COLUMN identity_status SET DEFAULT 'none'",
    "ALTER TABLE musician_profile ALTER COLUMN identity_status SET NOT NULL",
    """
    DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_musician_profile_identity_status') THEN
            ALTER TABLE musician_profile ADD CONSTRAINT ck_musician_profile_identity_status
            CHECK (identity_status IN ('none', 'pending', 'approved', 'rejected'));
        END IF;
    END $$
    """,
    "CREATE INDEX IF NOT EXISTS ix_musician_profile_identity_status ON musician_profile (identity_status)",
    # Nadie queda oculto por estar en revisión o rechazado: vuelve a publicarse quien tiene sus datos básicos.
    f"""
    UPDATE musician_profile p
    SET status = 'published',
        published_at = coalesce(p.published_at, now()),
        rejection_reason = NULL
    FROM "user" u
    WHERE u.id = p.user_id AND u.is_active AND u.is_verified
      AND p.status::text IN ('pending_review', 'rejected')
      AND {_HAS_BASICS}
    """,
    "UPDATE musician_profile SET status = 'draft' WHERE status::text IN ('pending_review', 'rejected')",
    # El alta rápida guardaba «Criolla» y el buscador filtra por «Música criolla».
    """
    UPDATE musician_profile
    SET genres = array_replace(genres, 'Criolla',
        CASE WHEN 'Música criolla' = ANY(genres) THEN NULL ELSE 'Música criolla' END)
    WHERE 'Criolla' = ANY(genres)
    """,
    "UPDATE musician_profile SET genres = array_remove(genres, NULL) WHERE array_position(genres, NULL) IS NOT NULL",
]
