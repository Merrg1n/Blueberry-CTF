package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

const maxBody = 8 << 20
const perPlayer = 4

type provider struct {
	Base   string
	Routes []string
}

type gateway struct {
	key       []byte
	providers map[string]provider
	dir       string
	store     auditStore
	client    *http.Client
	mu        sync.Mutex
	active    map[int64]int
}

func newGateway(key, dir string, catalog []byte, store auditStore) *gateway {
	g := &gateway{
		key: []byte(key), dir: dir, store: store, active: make(map[int64]int),
		client: &http.Client{
			Transport: &http.Transport{
				DialContext:         (&net.Dialer{Timeout: 10 * time.Second}).DialContext,
				TLSHandshakeTimeout: 10 * time.Second, ResponseHeaderTimeout: 2 * time.Minute,
				IdleConnTimeout: 60 * time.Second, MaxIdleConnsPerHost: 24,
				ForceAttemptHTTP2: true,
			},
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
			Timeout:       10 * time.Minute,
		},
	}
	if len(key) < 32 || json.Unmarshal(catalog, &g.providers) != nil || len(g.providers) == 0 {
		log.Fatal("Invalid gateway configuration")
	}
	for _, p := range g.providers {
		if !strings.HasPrefix(p.Base, "https://") || len(p.Routes) == 0 {
			log.Fatal("Invalid provider configuration")
		}
	}
	return g
}

func (g *gateway) player(provider, ticket string) (int64, int64) {
	unsigned, signature, ok := strings.Cut(ticket, "-")
	mac := hmac.New(sha256.New, g.key)
	mac.Write([]byte(provider + "/" + unsigned))
	if !ok || !hmac.Equal([]byte(signature), []byte(hex.EncodeToString(mac.Sum(nil)))) {
		return 0, 0
	}
	fields := strings.Split(unsigned, ".")
	if len(fields) != 3 {
		return 0, 0
	}
	uid, err := strconv.ParseUint(fields[0], 10, 32)
	start, err1 := strconv.ParseInt(fields[1], 10, 64)
	end, err2 := strconv.ParseInt(fields[2], 10, 64)
	now := time.Now().Unix()
	if err != nil || err1 != nil || err2 != nil || uid == 0 || now < start || now >= end {
		return 0, 0
	}
	return int64(uid), end
}

func (g *gateway) acquire(uid int64) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.active[uid] >= perPlayer {
		return false
	}
	g.active[uid]++
	return true
}

func (g *gateway) release(uid int64) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.active[uid]--
	if g.active[uid] == 0 {
		delete(g.active, uid)
	}
}

func reject(w http.ResponseWriter, status int, reason string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{"message": reason, "type": "gateway_error"}})
}

func (g *gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	if r.Method == "GET" && r.URL.Path == "/healthz" {
		if checkAuditDir(g.dir) != nil {
			reject(w, 503, "Audit storage unavailable")
			return
		}
		w.WriteHeader(204)
		return
	}
	parts := strings.SplitN(r.URL.Path, "/", 6)
	if len(parts) != 6 || parts[1] != "llm" || parts[4] != "v1" || r.URL.RawPath != "" || r.URL.IsAbs() {
		reject(w, 404, "Unknown endpoint")
		return
	}
	name, ticket, route := parts[2], parts[3], parts[5]
	p, ok := g.providers[name]
	if !ok || !slices.Contains(p.Routes, route) || (r.URL.RawQuery != "" && !(route == "messages" && r.URL.RawQuery == "beta=true")) {
		reject(w, 403, "Endpoint is not enabled")
		return
	}
	if (route == "models" && r.Method != "GET") || (route != "models" && r.Method != "POST") {
		reject(w, 405, "Method not allowed")
		return
	}
	uid, end := g.player(name, ticket)
	if uid == 0 {
		reject(w, 401, "Invalid or expired player URL")
		return
	}
	if !g.acquire(uid) {
		reject(w, 429, "At most four concurrent requests per player")
		return
	}
	defer g.release(uid)
	keys, ok := credentials(r.Header)
	if !ok {
		reject(w, 401, "Missing or invalid upstream API key")
		return
	}
	var body []byte
	var doc map[string]any
	if r.Method == "POST" {
		var err error
		body, err = io.ReadAll(http.MaxBytesReader(w, r.Body, maxBody))
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			reject(w, 413, "Request exceeds 8 MiB")
			return
		}
		if err != nil || r.Header.Get("Content-Encoding") != "" {
			reject(w, 400, "Invalid or unsupported offline request")
			return
		}
		doc = parseRequest(body)
		if !allowed(doc, route) {
			reject(w, 400, "Invalid or unsupported offline request")
			return
		}
	}
	ctx, cancel := context.WithDeadline(r.Context(), time.Unix(end, 0))
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, r.Method, p.Base+"/"+route, bytes.NewReader(body))
	if err != nil {
		reject(w, 502, "Provider configuration error")
		return
	}
	keys.apply(req.Header, route)
	if r.Method == "POST" {
		req.Header.Set("Content-Type", "application/json")
	}
	if route == "messages" {
		req.Header.Set("Anthropic-Version", "2023-06-01")
	}
	record, err := g.startAudit(ctx, uid, name, route, doc, keys, ticket)
	if err != nil {
		reject(w, 503, "Audit storage unavailable")
		return
	}
	defer record.close()
	resp, err := g.client.Do(req)
	if err != nil {
		record.state = "upstream_error"
		if r.Context().Err() != nil {
			record.state = "cancelled"
		}
		reject(w, 502, "Upstream unavailable")
		return
	}
	defer resp.Body.Close()
	record.status = resp.StatusCode
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		record.state = "redirect_blocked"
		reject(w, 502, "Upstream redirects are disabled")
		return
	}
	if retry := resp.Header.Get("Retry-After"); retry != "" {
		w.Header().Set("Retry-After", retry)
	}
	record.relay(w, resp)
}

func serve(stop context.Context, server *http.Server, listener net.Listener, grace time.Duration) error {
	requests, cancel := context.WithCancel(context.Background())
	defer cancel()
	server.BaseContext = func(net.Listener) context.Context { return requests }
	done := make(chan error, 1)
	go func() { done <- server.Serve(listener) }()
	select {
	case err := <-done:
		return err
	case <-stop.Done():
		timer := time.AfterFunc(grace, cancel)
		defer timer.Stop()
		ctx, finish := context.WithTimeout(context.Background(), grace+7*time.Second)
		defer finish()
		return server.Shutdown(ctx)
	}
}

func main() {
	const dir = "audit"
	if err := checkAuditDir(dir); err != nil {
		log.Fatalf("Cannot write audit directory as UID %d, check mount ownership and permissions: %v", os.Getuid(), err)
	}
	catalog, err := os.ReadFile("providers.json")
	if err != nil {
		log.Fatal("Missing provider catalog")
	}
	cfg, err := pgxpool.ParseConfig("")
	if err != nil {
		log.Fatal("Invalid audit database configuration")
	}
	cfg.MaxConns = 8
	pool, err := pgxpool.NewWithConfig(context.Background(), cfg)
	if err != nil {
		log.Fatal("Cannot open audit pool")
	}
	server := &http.Server{
		Addr: ":11453", Handler: newGateway(os.Getenv("LLM_SIGNING_KEY"), dir, catalog, postgres{pool}),
		ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 60 * time.Second,
		WriteTimeout: 11 * time.Minute, IdleTimeout: 60 * time.Second, MaxHeaderBytes: 32 << 10,
	}
	stop, unregister := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer unregister()
	listener, err := net.Listen("tcp", server.Addr)
	if err != nil {
		log.Fatal(err)
	}
	if err := serve(stop, server, listener, 20*time.Second); err != nil {
		log.Fatal(err)
	}
	pool.Close()
}
