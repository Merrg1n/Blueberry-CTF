CREATE TABLE check_event (
    id bigserial PRIMARY KEY,
    contest timestamp NOT NULL,
    user_id integer NOT NULL,
    session_id text NOT NULL,
    kind text NOT NULL,
    created timestamp NOT NULL DEFAULT clock_timestamp(),
    received timestamp,
    ip inet,
    agent text,
    problem_id integer,
    file_id integer,
    filename text,
    submit_id integer,
    fingerprint text,
    fp_requested boolean NOT NULL DEFAULT false,
    probes text[],
    heartbeat boolean NOT NULL DEFAULT false,
    check_ip boolean NOT NULL DEFAULT false
);

CREATE INDEX check_user ON check_event (contest, user_id, created);
CREATE INDEX check_session ON check_event (contest, session_id, created DESC) WHERE kind = 'poll';
CREATE INDEX check_fingerprint ON check_event (contest, fingerprint) WHERE fingerprint IS NOT NULL;
