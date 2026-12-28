\set ON_ERROR_STOP on
\getenv writer_password LLM_AUDIT_PASSWORD
\getenv reader_password LLM_AUDIT_READER_PASSWORD

BEGIN;
CREATE ROLE blueberry_audit LOGIN PASSWORD :'writer_password';
CREATE ROLE blueberry_audit_reader LOGIN PASSWORD :'reader_password';
CREATE SCHEMA audit;

CREATE TABLE audit.metadata (
    uid bigint NOT NULL,
    hash bytea NOT NULL,
    body bytea NOT NULL,
    PRIMARY KEY (uid, hash)
);

CREATE TABLE audit.messages (
    uid bigint NOT NULL,
    hash bytea NOT NULL,
    body bytea NOT NULL,
    PRIMARY KEY (uid, hash)
);

CREATE TABLE audit.nodes (
    uid bigint NOT NULL,
    hash bytea NOT NULL,
    parent bytea,
    message bytea NOT NULL,
    depth integer NOT NULL CHECK (depth > 0),
    PRIMARY KEY (uid, hash),
    FOREIGN KEY (uid, parent) REFERENCES audit.nodes,
    FOREIGN KEY (uid, message) REFERENCES audit.messages
);
CREATE INDEX ON audit.nodes (uid, parent);

CREATE TABLE audit.requests (
    uid bigint NOT NULL,
    id text NOT NULL,
    started_at timestamptz NOT NULL,
    provider text NOT NULL,
    endpoint text NOT NULL,
    root bytea NOT NULL,
    tip bytea NOT NULL,
    leaf bytea,
    depth integer NOT NULL,
    tail bytea[],
    metadata bytea NOT NULL,
    tools bytea,
    status smallint,
    state text NOT NULL DEFAULT 'incomplete',
    duration_ms bigint,
    PRIMARY KEY (uid, id),
    FOREIGN KEY (uid, leaf) REFERENCES audit.nodes,
    FOREIGN KEY (uid, metadata) REFERENCES audit.metadata,
    FOREIGN KEY (uid, tools) REFERENCES audit.metadata
);
CREATE INDEX ON audit.requests (uid, root, started_at DESC, id DESC);
CREATE INDEX ON audit.requests (started_at DESC, id DESC);
CREATE INDEX ON audit.requests (uid, leaf) WHERE tail IS NOT NULL;

GRANT USAGE ON SCHEMA audit TO blueberry_audit, blueberry_audit_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA audit TO blueberry_audit_reader;
GRANT INSERT ON ALL TABLES IN SCHEMA audit TO blueberry_audit;
GRANT SELECT (uid, hash, depth) ON audit.nodes TO blueberry_audit;
GRANT SELECT (uid, hash) ON audit.messages, audit.metadata TO blueberry_audit;
GRANT SELECT (uid, id), UPDATE (status, state, duration_ms) ON audit.requests TO blueberry_audit;
COMMIT;
