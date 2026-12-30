-- Append only: who asked for what. Never updated.
CREATE TABLE {audit} (
    event_id    uuid        PRIMARY KEY,
    tenant_id   text        NOT NULL,
    actor       text        NOT NULL,
    tuple_op    text        NOT NULL CHECK (tuple_op IN ('GRANT', 'REVOKE')),
    user_ref    text        NOT NULL,
    relation    text        NOT NULL,
    object_ref  text        NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE {outbox} (
    seq               bigserial   PRIMARY KEY,
    event_id          uuid        NOT NULL UNIQUE REFERENCES {audit} (event_id),
    tenant_id         text        NOT NULL,
    tuple_op          text        NOT NULL CHECK (tuple_op IN ('GRANT', 'REVOKE')),
    user_ref          text        NOT NULL,
    relation          text        NOT NULL,
    object_ref        text        NOT NULL,
    -- Takes access away: a REVOKE, or a GRANT of restricted_exclude.
    narrowing         boolean     NOT NULL,
    status            text        NOT NULL DEFAULT 'PENDING_SYNC'
        CHECK (status IN ('PENDING_SYNC', 'SYNCED', 'SYNC_FAILED')),
    attempts          integer     NOT NULL DEFAULT 0,
    -- An exception type name, never a message.
    last_error        text,
    created_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    next_attempt_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    -- NULL while the row still has to be applied.
    processed_at      timestamptz,
    revocation_lag_ms double precision,
    superseded_by     bigint,
    -- When to write an applied narrowing change a second time.
    confirm_at        timestamptz
);

CREATE INDEX ON {outbox} (tenant_id, object_ref, seq) WHERE processed_at IS NULL;
CREATE INDEX ON {outbox} (tenant_id, seq) WHERE processed_at IS NULL AND narrowing;
CREATE INDEX ON {outbox} (confirm_at) WHERE confirm_at IS NOT NULL;
CREATE INDEX ON {outbox} (tenant_id, object_ref, relation, user_ref, seq);
CREATE INDEX ON {outbox} (tenant_id, seq);

-- The highest document revision whose folder was registered, so an old one cannot move it back.
CREATE TABLE {documents} (
    tenant_id text   NOT NULL,
    doc_id    text   NOT NULL,
    revision  bigint NOT NULL,
    PRIMARY KEY (tenant_id, doc_id)
);
