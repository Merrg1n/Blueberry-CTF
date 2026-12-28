package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type postgres struct {
	*pgxpool.Pool
}

const (
	maxHistory       = 32768
	maxNewNodes      = 4096
	rewriteThreshold = 128
)

type metadata struct {
	Body   any
	Field  string
	Scalar bool
	Inline []inlineMessage
}

type inlineMessage struct {
	Index int
	Value any
}

type history struct {
	meta   metadata
	tools  json.RawMessage
	nodes  [][]byte
	hashes [][]byte
	bodies [][]byte
}

func splitHistory(endpoint string, body any) (history, error) {
	h := history{meta: metadata{Body: body}}
	doc, ok := body.(map[string]any)
	if !ok {
		return h, nil
	}
	if tools, ok := doc["tools"]; ok {
		raw, err := json.Marshal(tools)
		if err != nil {
			return h, err
		}
		h.tools = raw
		delete(doc, "tools")
	}
	field := "messages"
	if endpoint == "responses" {
		field = "input"
	}
	var items []any
	switch v := doc[field].(type) {
	case []any:
		if len(v) > maxHistory {
			return h, nil
		}
		items = v
	case string:
		h.meta.Scalar = true
		items = []any{v}
	default:
		return h, nil
	}
	delete(doc, field)
	h.meta.Field = field
	var pair [64]byte
	for i, item := range items {
		msg, _ := item.(map[string]any)
		if msg["role"] == "system" || msg["role"] == "developer" {
			h.meta.Inline = append(h.meta.Inline, inlineMessage{i, item})
			continue
		}
		raw, err := json.Marshal(item)
		if err != nil {
			return h, err
		}
		hash := sha256.Sum256(raw)
		copy(pair[32:], hash[:])
		node := sha256.Sum256(pair[:])
		copy(pair[:32], node[:])
		h.nodes = append(h.nodes, node[:])
		h.hashes = append(h.hashes, hash[:])
		h.bodies = append(h.bodies, raw)
	}
	return h, nil
}

func (db postgres) prefix(ctx context.Context, uid int64, nodes [][]byte) (int, error) {
	depth, start := 0, len(nodes)
	for depth < start {
		mid := (depth + start + 1) / 2
		var found bool
		err := db.QueryRow(ctx, "SELECT EXISTS(SELECT FROM audit.nodes WHERE uid=$1 AND hash=$2)", uid, nodes[mid-1]).Scan(&found)
		if err != nil {
			return 0, err
		}
		if found {
			depth = mid
		} else {
			start = mid - 1
		}
	}
	return depth, nil
}

func (db postgres) insert(ctx context.Context, a *audit, body any) error {
	h, err := splitHistory(a.endpoint, body)
	if err != nil {
		return err
	}
	meta, err := json.Marshal(h.meta)
	if err != nil {
		return err
	}
	metaHash := sha256.Sum256(meta)
	var tools []byte
	if h.tools != nil {
		hash := sha256.Sum256(h.tools)
		tools = hash[:]
	}
	n := len(h.nodes)
	start := max(0, n-8)
	var p int
	var hasMeta, hasTools bool
	err = db.QueryRow(ctx, `SELECT
		(SELECT coalesce(max(depth), 0) FROM audit.nodes WHERE uid=$1 AND hash=ANY($2::bytea[])),
		EXISTS(SELECT FROM audit.metadata WHERE uid=$1 AND hash=$3),
		EXISTS(SELECT FROM audit.metadata WHERE uid=$1 AND hash=$4)`,
		a.uid, h.nodes[start:], metaHash[:], tools).Scan(&p, &hasMeta, &hasTools)
	if err != nil {
		return err
	}
	if p == 0 && start > 0 {
		p, err = db.prefix(ctx, a.uid, h.nodes[:start])
		if err != nil {
			return err
		}
	}
	b := new(pgx.Batch)
	var keys, values [][]byte
	if !hasMeta {
		keys = append(keys, metaHash[:])
		values = append(values, a.z.EncodeAll(meta, nil))
	}
	if tools != nil && !hasTools {
		keys = append(keys, tools)
		values = append(values, a.z.EncodeAll(h.tools, nil))
	}
	if len(keys) > 0 {
		b.Queue(`INSERT INTO audit.metadata SELECT $1::bigint, * FROM unnest($2::bytea[], $3::bytea[])
			ORDER BY 2 ON CONFLICT DO NOTHING`, a.uid, keys, values)
	}

	end := n
	if n > p {
		seen := make(map[string]bool)
		if n-p > rewriteThreshold {
			rows, err := db.Query(ctx, "SELECT hash FROM audit.messages WHERE uid=$1 AND hash=ANY($2::bytea[])", a.uid, h.hashes[p:])
			if err != nil {
				return err
			}
			existing, err := pgx.CollectRows(rows, pgx.RowTo[[]byte])
			if err != nil {
				return err
			}
			for _, hash := range existing {
				seen[string(hash)] = true
			}
			end = min(n, p+maxNewNodes)
		}
		var hashes, bodies [][]byte
		for i := p; i < n; i++ {
			hash := h.hashes[i]
			if !seen[string(hash)] {
				seen[string(hash)] = true
				hashes = append(hashes, hash)
				bodies = append(bodies, a.z.EncodeAll(h.bodies[i], nil))
			}
		}
		if n-p > rewriteThreshold && len(hashes)*2 < n-p {
			end = max(p, 1)
		}
		if len(hashes) > 0 {
			b.Queue(`INSERT INTO audit.messages SELECT $1::bigint, * FROM unnest($2::bytea[], $3::bytea[])
				ORDER BY 2 ON CONFLICT DO NOTHING`, a.uid, hashes, bodies)
		}
		if end > p {
			parents := make([][]byte, end-p)
			for i := max(p, 1); i < end; i++ {
				parents[i-p] = h.nodes[i-1]
			}
			b.Queue(`INSERT INTO audit.nodes (uid, hash, parent, message, depth)
				SELECT $1::bigint, hash, parent, message, $5::int + ord
				FROM unnest($2::bytea[], $3::bytea[], $4::bytea[]) WITH ORDINALITY AS x(hash,parent,message,ord)
				ON CONFLICT DO NOTHING`, a.uid, h.nodes[p:end], parents, h.hashes[p:end], p)
		}
	}
	root := []byte(a.id)
	tip := root
	var leaf []byte
	var tail [][]byte
	if n > 0 {
		root, tip, leaf = h.nodes[0], h.nodes[n-1], h.nodes[end-1]
		if end < n {
			tail = h.hashes[end:]
		}
	}
	b.Queue(`INSERT INTO audit.requests
		(uid,id,started_at,provider,endpoint,root,tip,leaf,depth,tail,metadata,tools)
		VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)`,
		a.uid, a.id, a.started, a.provider, a.endpoint, root, tip, leaf, n, tail, metaHash[:], tools)
	return db.SendBatch(ctx, b).Close()
}

func (db postgres) finish(ctx context.Context, a *audit, elapsed int64) error {
	tag, err := db.Exec(ctx, `UPDATE audit.requests SET status=$3, state=$4, duration_ms=$5
		WHERE uid=$1 AND id=$2`, a.uid, a.id, a.status, a.state, elapsed)
	if err == nil && tag.RowsAffected() != 1 {
		return errors.New("missing audit request")
	}
	return err
}
