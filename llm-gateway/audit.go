package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/klauspost/compress/zstd"
)

type audit struct {
	file    *os.File
	z       *zstd.Encoder
	enc     *json.Encoder
	secrets *strings.Replacer
	started time.Time
	status  int
	state   string
}

var keyPattern = regexp.MustCompile("sk-[A-Za-z0-9_-]{16,}")

func (a *audit) clean(s string) string {
	return keyPattern.ReplaceAllString(a.secrets.Replace(s), "[redacted]")
}

func (a *audit) scrub(value any) any {
	switch v := value.(type) {
	case string:
		return a.clean(v)
	case []any:
		for i, item := range v {
			v[i] = a.scrub(item)
		}
	case map[string]any:
		for k, item := range v {
			switch strings.ToLower(k) {
			case "api_key", "apikey", "x-api-key", "authorization", "access_token":
				v[k] = "[redacted]"
			default:
				v[k] = a.scrub(item)
			}
			if safe := a.clean(k); safe != k {
				v[safe] = v[k]
				delete(v, k)
			}
		}
	}
	return value
}

func (a *audit) payload(raw []byte) any {
	if len(raw) == 0 {
		return nil
	}
	var v any
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	if d.Decode(&v) != nil || !json.Valid(raw) {
		return a.clean(string(raw))
	}
	return a.scrub(v)
}

func redactor(values ...string) *strings.Replacer {
	slices.SortFunc(values, func(a, b string) int { return len(b) - len(a) })
	var pairs []string
	for _, value := range values {
		if value != "" {
			pairs = append(pairs, value, "[redacted]")
		}
	}
	return strings.NewReplacer(pairs...)
}

func startAudit(root, uid, name, route string, body []byte, keys apiKeys, ticket string) (*audit, error) {
	dir := filepath.Join(root, uid)
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	now := time.Now()
	f, err := os.CreateTemp(dir, fmt.Sprintf("%d_%s_*", now.UnixMilli(), name))
	if err != nil {
		return nil, err
	}
	z, err := zstd.NewWriter(f, zstd.WithEncoderConcurrency(1), zstd.WithEncoderLevel(zstd.SpeedFastest))
	if err != nil {
		f.Close()
		return nil, err
	}
	a := &audit{file: f, z: z, enc: json.NewEncoder(z), started: now, status: 502, state: "incomplete",
		secrets: redactor(ticket, keys.bearer, keys.apiKey)}
	if err := a.enc.Encode(map[string]any{"endpoint": route, "request": a.payload(body)}); err == nil {
		err = z.Flush()
		if err == nil {
			return a, nil
		}
	}
	z.Close()
	f.Close()
	return nil, fmt.Errorf("audit write failed")
}

func (a *audit) close() {
	elapsed := time.Since(a.started).Milliseconds()
	e1 := a.enc.Encode(map[string]any{"duration_ms": elapsed})
	e2 := a.z.Close()
	e3 := a.file.Close()
	name := a.file.Name()
	if e1 != nil || e2 != nil || e3 != nil || os.Rename(name, fmt.Sprintf("%s.%d.%s.jsonl.zst", name, a.status, a.state)) != nil {
		log.Print("Audit finalization failed")
	}
}

func (a *audit) relay(w http.ResponseWriter, resp *http.Response) {
	if strings.HasPrefix(strings.ToLower(resp.Header.Get("Content-Type")), "text/event-stream") {
		a.stream(w, resp)
		return
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 2*maxBody+1))
	if err != nil || len(body) > 2*maxBody {
		a.state = "read_error"
		reject(w, 502, "Invalid or oversized response")
		return
	}
	if a.enc.Encode(map[string]any{"response": a.payload(body)}) != nil || a.z.Flush() != nil {
		a.state = "audit_error"
		reject(w, 503, "Audit storage unavailable")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(resp.StatusCode)
	if _, err := w.Write(body); err != nil {
		a.state = "cancelled"
		return
	}
	a.state = "complete"
}

func (a *audit) stream(w http.ResponseWriter, resp *http.Response) {
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(resp.StatusCode)
	rc := http.NewResponseController(w)
	reader := bufio.NewReader(resp.Body)
	var line []byte
	done := false
	for {
		data, err := reader.ReadSlice('\n')
		line = append(line, data...)
		if len(line) > maxBody {
			a.state = "oversized_event"
			panic(http.ErrAbortHandler)
		}
		if err == bufio.ErrBufferFull {
			continue
		}
		if len(line) > 0 {
			raw := bytes.TrimRight(line, "\r\n")
			var item any = map[string]any{"line": a.clean(string(raw))}
			if data, ok := bytes.CutPrefix(raw, []byte("data:")); ok {
				value := a.payload(bytes.TrimSpace(data))
				item = map[string]any{"data": value}
				event, _ := value.(map[string]any)
				if value == "[DONE]" || event["type"] == "message_stop" || event["type"] == "response.completed" {
					done = true
				}
			}
			if a.enc.Encode(item) != nil {
				a.state = "audit_error"
				panic(http.ErrAbortHandler)
			}
			if _, e := w.Write(line); e != nil || rc.Flush() != nil {
				a.state = "cancelled"
				return
			}
			line = line[:0]
		}
		if err == io.EOF {
			if done {
				a.state = "complete"
			}
			return
		}
		if err != nil {
			a.state = "interrupted"
			panic(http.ErrAbortHandler)
		}
	}
}
