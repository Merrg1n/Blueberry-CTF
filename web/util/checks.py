import hmac
import secrets
from datetime import datetime
from functools import wraps
from urllib.parse import urlsplit

from flask import current_app, g, request, session
from util.db import db_pool

PROBE_SITES = [
    dict(url="https://pss.bdstatic.com/static/superman/img/topnav/newbaike-889054f349.png",
         integrity="sha256-LbqSr89FNfdLW4vbgQFOWDpb+cmpi4A/FXsMPlyZcQk="),
    dict(url="https://img.alicdn.com/tps/i3/T1OjaVFl4dXXa.JOZB-114-114.png",
         integrity="sha256-xsVxdLKPksO1v2SwILqENoYt5wkcI4yomPJS7W06yLU="),
    dict(url="https://storage.360buyimg.com/retail-mall/mall-common-component/favicon.ico",
         integrity="sha256-1xvK5yFONAHUKvi49KKI2iX9xyYB51klhuVZbkX0gbo="),
]
PROBE_HOSTS = [urlsplit(site["url"]).hostname for site in PROBE_SITES]

OPTIONS = {
    "fingerprint": "Browser fingerprints",
    "network": "Network checks (" + ", ".join(PROBE_HOSTS) + ")",
    "heartbeat": "Online heartbeat",
    "ip": "IP changes",
    "login": "Successful logins",
    "visit": "Problem views",
    "download": "Attachment downloads",
    "submit": "Submission environment",
}
POLL = {"fingerprint", "network", "heartbeat", "ip"}


def settings():
    return set(current_app.config.get("CHECKS", "").split(",")) & OPTIONS.keys()


def active():
    start, end = current_app.config.get("START_TIME"), current_app.config.get("END_TIME")
    if start and end and start <= datetime.now() < end:
        return settings()
    return set()


def ensure_session():
    if "check_id" not in session:
        session["check_id"] = secrets.token_hex(16)
    return session["check_id"]


def monitor_page():
    if not g.get("user") or g.is_admin or not settings():
        return {}
    start, end = current_app.config.get("START_TIME"), current_app.config.get("END_TIME")
    now = datetime.now()
    if not start or not end or start >= end or now >= end:
        return {}
    return dict(check_delay=max(0, int((start - now).total_seconds() * 1000) + 100),
                check_session=ensure_session() if settings() & POLL else None)


def digest(value):
    key = current_app.secret_key.encode()
    data = f"{current_app.config['START_TIME']}:{value}"
    return hmac.digest(key, data.encode(), "sha256").hex()


def identity(uid):
    return [current_app.config["START_TIME"], uid, digest(ensure_session())]


def best_effort(fn):
    @wraps(fn)
    def guarded(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as error:
            current_app.logger.warning("Check unavailable (%s)", type(error).__name__)
    return guarded


@best_effort
def record(kind, *, user=None, problem=None, file=None, submit=None):
    user = user or g.get("user")
    flags = active()
    if not user or user["is_admin"] or kind not in flags:
        return
    agent = request.headers.get("User-Agent", "")[:512] if kind == "login" else None
    file = file or {}
    with db_pool.connection(timeout=1) as conn:
        conn.execute("SET LOCAL statement_timeout = '750ms'")
        conn.execute("""
            INSERT INTO check_event
            (contest, user_id, session_id, kind, ip, agent, problem_id, file_id, filename,
             submit_id, check_ip, fingerprint)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, (
                SELECT fingerprint FROM check_event
                WHERE contest = %s AND user_id = %s AND session_id = %s AND kind = 'poll'
                AND fingerprint IS NOT NULL
                AND received > now() - interval '3 minutes' AND %s
                ORDER BY created DESC LIMIT 1))
        """, [*identity(user["id"]), kind, request.remote_addr, agent, problem,
              file.get("id"), file.get("filename"), submit, "ip" in flags,
              *identity(user["id"]), "fingerprint" in flags])


@best_effort
def issue(flags):
    ids = identity(g.user["id"])
    with db_pool.connection(timeout=1) as conn:
        conn.execute("SET LOCAL statement_timeout = '750ms'")
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [ids[2]])
        row = conn.execute("""
            INSERT INTO check_event (contest, user_id, session_id, kind, fp_requested, heartbeat)
            SELECT %s, %s, %s, 'poll', %s, %s
            WHERE NOT EXISTS (
                SELECT 1 FROM check_event WHERE contest = %s AND session_id = %s
                AND kind = 'poll' AND created > clock_timestamp() - interval '50 seconds')
            RETURNING id
        """, [*ids, "fingerprint" in flags, "heartbeat" in flags, ids[0], ids[2]]).fetchone()
        if row:
            task = dict(round=row["id"], options=sorted(flags))
            if "network" in flags:
                task["sites"] = PROBE_SITES
            return task
        recent = conn.execute("""
            SELECT greatest(0, ceil(extract(epoch FROM created + interval '55 seconds' - clock_timestamp()) * 1000))::int AS wait
            FROM check_event WHERE contest = %s AND session_id = %s AND kind = 'poll'
            ORDER BY created DESC LIMIT 1
        """, [ids[0], ids[2]]).fetchone()
        if recent:
            return dict(wait=recent["wait"])


@best_effort
def receive(flags, number, fingerprint, probes):
    ids = identity(g.user["id"])
    ip = request.remote_addr if "ip" in flags else None
    if probes:
        probes = [f"{host} {status}" for host, status in zip(PROBE_HOSTS, probes)]
    if fingerprint:
        fingerprint = "3.4.2:" + digest(fingerprint)
    with db_pool.connection(timeout=1) as conn:
        conn.execute("SET LOCAL statement_timeout = '750ms'")
        updated = conn.execute("""
            UPDATE check_event SET received = clock_timestamp(), fingerprint = CASE WHEN fp_requested THEN %s END, probes = %s,
                ip = %s, heartbeat = heartbeat AND %s, check_ip = %s
            WHERE contest = %s AND user_id = %s AND session_id = %s
              AND id = %s AND kind = 'poll' AND received IS NULL
              AND created > clock_timestamp() - interval '30 seconds'
            RETURNING created, fingerprint
        """, [fingerprint, probes, ip, "heartbeat" in flags, "ip" in flags, *ids, number]).fetchone()
        if not updated:
            return False
        if updated["fingerprint"]:
            conn.execute("""
                UPDATE check_event SET fingerprint = %s
                WHERE contest = %s AND user_id = %s AND session_id = %s
                  AND kind IN ('login', 'submit') AND fingerprint IS NULL
                  AND created > %s - interval '30 seconds'
            """, [fingerprint, *ids, updated["created"]])
        return True


def installed(conn):
    return conn.execute("SELECT to_regclass('check_event') AS name").fetchone()["name"] is not None


ALERTS = {
    "shared": "Shared fingerprint",
    "multiple": "Multiple fingerprints",
    "parallel": "Concurrent sessions",
    "changed": "IP change",
    "network": "Repeated external resource access",
    "unknown": "Submitted without heartbeat",
    "missed": "Missed reports",
}
NOTES = {
    "paused": "No polls for 6 min",
}


def overview(conn, start):
    hb_enabled = "heartbeat" in settings()
    hb_live = "heartbeat" in active()
    rows = conn.execute("""
        WITH events AS (
            SELECT * FROM check_event WHERE contest = %s
        ), rounds AS (
            SELECT user_id, verified AND lag(verified) OVER w AS online,
                heartbeat AND received IS NULL AND lag(heartbeat AND received IS NULL) OVER w
                AND created <= now() - interval '30 seconds' AS missed,
                heartbeat AND received IS NOT NULL
                AND received - lag(received) OVER w <= interval '90 seconds'
                AND lag(heartbeat) OVER w AS sustained, created, session_id,
                lag(created) OVER w AS previous
            FROM events CROSS JOIN LATERAL (
                SELECT count(*) >= 2 AS verified
                FROM unnest(probes) p WHERE split_part(p, ' ', 2) = 'verified'
            ) results WHERE kind = 'poll'
            WINDOW w AS (PARTITION BY user_id, session_id ORDER BY created)
        ), activity AS (
            SELECT user_id, bool_or(online AND consecutive) AS network,
                bool_or(concurrent) AS parallel,
                max(created) FILTER (WHERE missed AND consecutive) AS last_miss, max(created) AS last_poll
            FROM (
                SELECT *, created - previous <= interval '90 seconds' AS consecutive,
                    sustained AND session_id <> lag(session_id) OVER w
                    AND previous < lag(created) OVER w
                    AND created - lag(created) OVER w < interval '60 seconds' AS concurrent
                FROM rounds WINDOW w AS (PARTITION BY user_id, sustained ORDER BY created)
            ) a GROUP BY user_id
        ), shared AS (
            SELECT fingerprint, array_agg(DISTINCT user_id) AS accounts
            FROM events WHERE fingerprint IS NOT NULL
            GROUP BY fingerprint HAVING count(DISTINCT user_id) > 1
        ), totals AS (
            SELECT user_id, count(*) AS submissions, min(submit_time) AS first_submit FROM log_flag
            WHERE submit_time >= %s AND submit_time < coalesce(%s, 'infinity'::timestamp) GROUP BY user_id
        ), players AS (
            SELECT user_id FROM events
            UNION
            SELECT user_id FROM totals WHERE %s
        ), summary AS (
            SELECT user_id, count(DISTINCT fingerprint) > 1 AS multiple,
                count(DISTINCT ip) FILTER (WHERE check_ip) > 1 AS changed,
                max(received) FILTER (WHERE heartbeat) AS last_seen,
                max(created) AS latest,
                array_agg(DISTINCT accounts::text) FILTER (WHERE accounts IS NOT NULL) AS related
            FROM players LEFT JOIN events USING (user_id) LEFT JOIN shared USING (fingerprint)
            GROUP BY user_id
        )
        SELECT s.*, u.username, coalesce(t.submissions, 0) AS submissions,
            a.network, a.parallel, a.last_poll, related IS NOT NULL AS shared,
            hb_enabled AND last_seen IS NULL AND first_submit IS NOT NULL
                AND (NOT hb_live OR first_submit <= now() - interval '30 seconds') AS unknown,
            hb_live AND last_miss IS NOT NULL AND last_miss >= now() - interval '6 minutes'
                AND (last_seen IS NULL OR last_seen < last_miss) AS missed,
            hb_live AND last_poll IS NOT NULL AND last_poll < now() - interval '6 minutes' AS paused
        FROM summary s CROSS JOIN (SELECT %s::boolean AS hb_enabled, %s::boolean AS hb_live) flags
        JOIN user_info u ON u.id = s.user_id LEFT JOIN activity a USING (user_id)
        LEFT JOIN totals t USING (user_id)
        WHERE NOT u.is_admin ORDER BY latest DESC NULLS LAST
    """, [start, start, current_app.config.get("END_TIME"), hb_enabled, hb_enabled, hb_live]).fetchall()
    for row in rows:
        row["alerts"] = [key for key in ALERTS if row[key]]
        row["notes"] = [key for key in NOTES if row[key]]
    return sorted(rows, key=lambda row: not row["alerts"])
