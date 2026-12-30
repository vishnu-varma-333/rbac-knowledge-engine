-- Append only: who replaced which document with what. The content itself is not kept.
CREATE TABLE {uploads} (
    id           bigserial   PRIMARY KEY,
    tenant_id    text        NOT NULL,
    doc_id       text        NOT NULL,
    actor        text        NOT NULL,
    content_hash text        NOT NULL,
    revision     bigint      NOT NULL,
    folder_id    text        NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX ON {uploads} (tenant_id, doc_id, content_hash);
