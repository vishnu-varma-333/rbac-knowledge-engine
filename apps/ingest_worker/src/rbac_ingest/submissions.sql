CREATE SEQUENCE IF NOT EXISTS {s};
CREATE TABLE IF NOT EXISTS {t} (
    tenant_id text NOT NULL,
    doc_id text NOT NULL,
    seq bigint NOT NULL,
    revision bigint NOT NULL,
    PRIMARY KEY (tenant_id, doc_id)
)
