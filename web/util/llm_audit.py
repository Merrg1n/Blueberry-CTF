import json
import os

import zstandard
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

pool = ConnectionPool(
    kwargs=dict(host=os.getenv("LLM_AUDIT_HOST", "db"), dbname="blueberry", user="blueberry_audit_reader",
                password=os.environ["LLM_AUDIT_READER_PASSWORD"], row_factory=dict_row,
                options="-c statement_timeout=5000"),
    min_size=0, max_size=2, timeout=5, open=True,
)

columns = "uid, id, provider, endpoint, started_at, status, state, duration_ms, depth"
order = "started_at DESC, id DESC"
page_size = 50


def list_records(uid, provider, page, grouped):
    filters, params = [], []
    if uid is not None:
        filters.append("uid = %s")
        params.append(uid)
    if provider:
        filters.append("provider = %s")
        params.append(provider)
    where = " AND ".join(filters) or "true"
    query = f"SELECT {columns} FROM audit.requests WHERE {where}"
    if grouped:
        query = f"""
            SELECT * FROM (
                SELECT DISTINCT ON (uid, root) {columns}, count(*) OVER (PARTITION BY uid, root) AS attempts
                FROM audit.requests WHERE {where} ORDER BY uid, root, {order}
            ) AS conversations
        """
    with pool.connection() as conn:
        return paginate(conn, query, params, page)


def paginate(conn, query, params, page):
    rows = conn.execute(f"{query} ORDER BY {order} LIMIT %s OFFSET %s",
                        [*params, page_size + 1, (page - 1) * page_size]).fetchall()
    return rows[:page_size], len(rows) > page_size


def related(conn, record, page, branches):
    query = f"SELECT {columns} FROM audit.requests WHERE uid = %s AND root = %s"
    if branches:
        query = f"""
            SELECT * FROM (
                SELECT DISTINCT ON (tip) {columns}, count(*) OVER (PARTITION BY tip) AS attempts
                FROM audit.requests r WHERE uid = %s AND root = %s
                AND NOT EXISTS (SELECT FROM audit.nodes WHERE uid = r.uid AND parent = r.tip)
                AND NOT EXISTS (SELECT FROM audit.requests WHERE uid = r.uid AND leaf = r.tip AND tail IS NOT NULL)
                AND (r.tail IS NULL OR NOT EXISTS (
                    SELECT FROM audit.requests s
                    WHERE s.uid = r.uid AND s.leaf = r.leaf AND s.tail IS NOT NULL
                    AND s.depth > r.depth AND s.tail[1:cardinality(r.tail)] = r.tail
                ))
                ORDER BY tip, {order}
            ) AS branches
        """
    return paginate(conn, query, [record["uid"], record["root"]], page)


def get_record(conn, uid, name):
    return conn.execute("""
        SELECT r.*, m.body AS params, t.body AS tool_params
        FROM audit.requests r JOIN audit.metadata m ON m.uid = r.uid AND m.hash = r.metadata
        LEFT JOIN audit.metadata t ON t.uid = r.uid AND t.hash = r.tools
        WHERE r.uid = %s AND r.id = %s
    """, [uid, name]).fetchone()


def restore(conn, record, forks=None):
    decoder = zstandard.ZstdDecompressor()

    def unpack(data):
        with decoder.stream_reader(data) as stream:
            return json.loads(stream.read())

    meta = unpack(record["params"])
    body = meta["Body"]
    if record["tool_params"] is not None:
        body["tools"] = unpack(record["tool_params"])
    if not meta["Field"]:
        return body
    uid = record["uid"]
    rows = conn.execute("""
        WITH RECURSIVE path AS (
            SELECT hash, parent, message, depth FROM audit.nodes WHERE uid = %s AND hash = %s
            UNION ALL
            SELECT n.* FROM path CROSS JOIN LATERAL (
                SELECT hash, parent, message, depth FROM audit.nodes WHERE uid = %s AND hash = path.parent LIMIT 1
            ) n
        ), items AS (
            SELECT hash, message, depth FROM path
            UNION ALL
            SELECT NULL, message, %s + ord FROM unnest(%s::bytea[]) WITH ORDINALITY AS tail(message, ord)
        )
        SELECT m.body, %s AND EXISTS (
            SELECT FROM (
                SELECT message FROM audit.nodes WHERE uid = m.uid AND parent = items.hash
                UNION
                SELECT tail[1] FROM audit.requests WHERE uid = m.uid AND leaf = items.hash AND tail IS NOT NULL
            ) AS children OFFSET 1
        ) AS fork
        FROM items JOIN audit.messages m ON m.uid = %s AND m.hash = items.message
        ORDER BY items.depth
    """, [uid, record["leaf"], uid, record["depth"] - len(record["tail"] or []), record["tail"],
          forks is not None, uid]).fetchall()
    if len(rows) != record["depth"]:
        raise ValueError("Incomplete audit history")
    inline = {entry["Index"]: entry["Value"] for entry in meta["Inline"] or []}
    messages = []
    history = iter(rows)
    for index in range(len(rows) + len(inline)):
        if index in inline:
            messages.append(inline[index])
        else:
            row = next(history)
            messages.append(unpack(row["body"]))
            if row["fork"]:
                forks.add(index)
    body[meta["Field"]] = messages[0] if meta["Scalar"] else messages
    return body
