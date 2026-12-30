CREATE TABLE {table} (
    tenant_id          text        NOT NULL,
    doc_id             text        NOT NULL,
    -- NULL for a tombstone that nothing has tried to re-create.
    state              text        CHECK (state IN
        ('PENDING_INGEST', 'INDEXED', 'SKIPPED_UNCHANGED', 'SUPERSEDED', 'INGEST_FAILED')),
    deleted            boolean     NOT NULL DEFAULT false,
    -- The index_key whose points may be served. NULL: none of this document's points may.
    served_key         text,
    -- content_hash the payload metadata reflects. NULL whenever that is not certain.
    meta_hash          text,
    -- Highest source revision seen; for a tombstone, the revision that was deleted.
    revision           bigint      NOT NULL DEFAULT 0,
    chunk_count        integer     NOT NULL DEFAULT 0,
    -- Kept by a tombstone: a deleted document that is itself superseded still supersedes.
    supersedes_doc_id  text,
    -- Whether a live document supersedes this one. Correct in every state: readers rely on it.
    superseded         boolean     NOT NULL DEFAULT false,
    -- Documents whose payload status may lag the registry after a commit.
    pending_status     text[]      NOT NULL DEFAULT ARRAY[]::text[],
    error              text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    indexed_at         timestamptz,
    PRIMARY KEY (tenant_id, doc_id)
);

CREATE INDEX ON {table} (tenant_id, supersedes_doc_id);
