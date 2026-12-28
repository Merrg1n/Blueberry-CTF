package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const maxBody = 8 << 20
const perPlayer = 4

var providerIDPattern = regexp.MustCompile(`^[a-z0-9-]+$`)

type provider struct {
	Base   string
	Routes []string
}

type gateway struct {
	key       []byte
	providers map[string]provider
	dir       string
	client    *http.Client
	mu        sync.Mutex
	active    map[string]int
	inflight  sync.WaitGroup
}

func validateProviders(providers map[string]provider) error {
	if len(providers) == 0 {
		return errors.New("empty provider catalog")
	}
	for id, p := range providers {
		if !providerIDPattern.MatchString(id) {
			return fmt.Errorf("invalid provider id %q", id)
		}
		if !strings.HasPrefix(p.Base, "https://") || len(p.Routes) == 0 {
			return fmt.Errorf("invalid provider configuration for %q", id)
		}
	}
	return nil
}

func checkAuditDir(dir string) error {
	f, err := os.CreateTemp(dir, ".probe-*")
	if err != nil {
		return err
	}
	name := f.Name()
	errClose := f.Close()
	errRemove := os.Remove(name)
	if errClose != nil {
		return errClose
	}
	return errRemove
}

func newGateway(key, dir string, catalog []byte) *gateway {
	g := &gateway{
		key: []byte(key), dir: dir, active: make(map[string]int),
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
	if len(key) < 32 || json.Unmarshal(catalog, &g.providers) != nil || validateProviders(g.providers) != nil {
		log.Fatal("Invalid gateway configuration")
	}
	return g
}

func (g *gateway) player(provider, ticket string) (string, int64) {
	unsigned, signature, ok := strings.Cut(ticket, "-")
	mac := hmac.New(sha256.New, g.key)
	mac.Write([]byte(provider + "/" + unsigned))
	if !ok || !hmac.Equal([]byte(signature), []byte(hex.EncodeToString(mac.Sum(nil)))) {
		return "", 0
	}
	fields := strings.Split(unsigned, ".")
	if len(fields) != 3 {
		return "", 0
	}
	uid, err := strconv.ParseUint(fields[0], 10, 32)
	start, err1 := strconv.ParseInt(fields[1], 10, 64)
	end, err2 := strconv.ParseInt(fields[2], 10, 64)
	now := time.Now().Unix()
	if err != nil || err1 != nil || err2 != nil || uid == 0 || now < start || now >= end {
		return "", 0
	}
	return strconv.FormatUint(uid, 10), end
}

func (g *gateway) acquire(uid string) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.active[uid] >= perPlayer {
		return false
	}
	g.active[uid]++
	return true
}

func (g *gateway) release(uid string) {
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
	g.inflight.Add(1)
	defer g.inflight.Done()

	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	if r.Method == "GET" && r.URL.Path == "/healthz" {
		if err := checkAuditDir(g.dir); err != nil {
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
	if uid == "" {
		reject(w, 401, "Invalid or expired player URL")
		return
	}
	if !g.acquire(uid) {
		reject(w, 429, "At most four concurrent requests per player")
		return
	}
	defer g.release(uid)
	auth, key := credentials(r.Header, route)
	if key == "" {
		reject(w, 401, "Supply one upstream API key")
		return
	}
	var body []byte
	if r.Method == "POST" {
		var err error
		body, err = io.ReadAll(http.MaxBytesReader(w, r.Body, maxBody))
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			reject(w, 413, "Request exceeds 8 MiB")
			return
		}
		if err != nil || r.Header.Get("Content-Encoding") != "" || !allowed(body, route) {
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
	req.Header.Set(auth, r.Header.Get(auth))
	if r.Method == "POST" {
		req.Header.Set("Content-Type", "application/json")
	}
	if route == "messages" {
		req.Header.Set("Anthropic-Version", "2023-06-01")
	}
	record, err := startAudit(g.dir, uid, name, route, body, key, ticket)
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

func serve(ctx context.Context, ln net.Listener, g *gateway, drainTimeout, flushTimeout time.Duration) error {
	reqCtx, cancelRequests := context.WithCancel(context.Background())
	defer cancelRequests()

	server := &http.Server{
		Handler: g,
		BaseContext: func(net.Listener) context.Context {
			return reqCtx
		},
		ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 60 * time.Second,
		WriteTimeout: 11 * time.Minute, IdleTimeout: 60 * time.Second, MaxHeaderBytes: 32 << 10,
	}

	errCh := make(chan error, 1)
	go func() {
		errCh <- server.Serve(ln)
	}()

	select {
	case err := <-errCh:
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	case <-ctx.Done():
	}

	drainCtx, cancelDrain := context.WithTimeout(context.Background(), drainTimeout)
	defer cancelDrain()
	if err := server.Shutdown(drainCtx); err != nil {
		cancelRequests()
		done := make(chan struct{})
		go func() {
			g.inflight.Wait()
			close(done)
		}()
		select {
		case <-done:
		case <-time.After(flushTimeout):
		}
		_ = server.Close()
	}

	if err := <-errCh; err != nil && !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}

func main() {
	catalog, err := os.ReadFile("providers.json")
	if err != nil {
		log.Fatal("Missing provider catalog")
	}
	g := newGateway(os.Getenv("LLM_SIGNING_KEY"), "audit", catalog)
	if err := checkAuditDir(g.dir); err != nil {
		log.Fatalf("Audit directory %q is not writable (ensure container UID 0 owns it): %v", g.dir, err)
	}
	ln, err := net.Listen("tcp", ":11453")
	if err != nil {
		log.Fatal(err)
	}
	sigCtx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	if err := serve(sigCtx, ln, g, 20*time.Second, 5*time.Second); err != nil {
		log.Fatal(err)
	}
}
