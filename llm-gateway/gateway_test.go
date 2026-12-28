package main

import (
	"bufio"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/klauspost/compress/zstd"
)

const testKey = "only-a-test-not-a-provider-key"
const prompt = "{\"model\":\"demo\",\"messages\":[{\"role\":\"user\",\"content\":\"你好\"}]}"

type testStore struct {
	requests sync.Map
	states   sync.Map
	err      error
}

func (s *testStore) insert(_ context.Context, a *audit, body any) error {
	s.requests.Store(a.id, body)
	return s.err
}

func (s *testStore) finish(_ context.Context, a *audit, elapsed int64) error {
	s.states.Store(a.id, fmt.Sprintf("%d.%s", a.status, a.state))
	return nil
}

func setup(t *testing.T, handler http.HandlerFunc) *gateway {
	t.Helper()
	catalog, err := os.ReadFile("providers.json")
	if err != nil {
		t.Fatal(err)
	}
	g := newGateway(strings.Repeat("x", 32), t.TempDir(), catalog, &testStore{})
	upstream := httptest.NewTLSServer(handler)
	t.Cleanup(upstream.Close)
	g.client.Transport = upstream.Client().Transport
	for name, p := range g.providers {
		p.Base = upstream.URL + "/" + name
		g.providers[name] = p
	}
	return g
}

func signed(g *gateway, uid int, name, route string, seconds int64) string {
	now := time.Now().Unix()
	claim := fmt.Sprintf("%s/%d.%d.%d", name, uid, now-10, now+seconds)
	mac := hmac.New(sha256.New, g.key)
	mac.Write([]byte(claim))
	return fmt.Sprintf("/llm/%s-%x/v1/%s", claim, mac.Sum(nil), route)
}

func request(path, body string) *http.Request {
	r := httptest.NewRequest("POST", path, strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+testKey)
	return r
}

func run(g *gateway, r *http.Request) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	g.ServeHTTP(w, r)
	return w
}

func readAudit(t *testing.T, dir, pattern string) string {
	t.Helper()
	paths, _ := filepath.Glob(filepath.Join(dir, pattern))
	if len(paths) != 1 {
		t.Fatalf("Expected one %s, got %d", pattern, len(paths))
	}
	f, err := os.Open(paths[0])
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	z, err := zstd.NewReader(f)
	if err != nil {
		t.Fatal(err)
	}
	defer z.Close()
	body, err := io.ReadAll(z)
	if err != nil {
		t.Fatal(err)
	}
	return string(body)
}

func TestForwardAndRedact(t *testing.T) {
	g := setup(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/deepseek/chat/completions" || r.Header.Get("Authorization") != "Bearer "+testKey {
			t.Error("Provider did not receive expected path or credential")
		}
		if r.Header.Get("Cookie") != "" || r.Header.Get("X-Forwarded-For") != "" {
			t.Error("Unexpected client headers")
		}
		body, _ := io.ReadAll(r.Body)
		if !strings.Contains(string(body), testKey) {
			t.Error("Forwarded request was changed")
		}
		w.Header().Set("Set-Cookie", "bad=1")
		w.WriteHeader(401)
		fmt.Fprintf(w, "{\"error\":\"invalid %s\"}", testKey)
	})
	path := signed(g, 9, "deepseek", "chat/completions", 60)
	body := strings.Replace(prompt, "你好", "你好 "+testKey+" "+path, 1)
	r := request(path, body)
	r.Header.Set("Cookie", "private=1")
	r.Header.Set("X-Forwarded-For", "192.0.2.1")
	w := run(g, r)
	if w.Code != 401 || w.Header().Get("Set-Cookie") != "" || !strings.Contains(w.Body.String(), testKey) {
		t.Fatal("Incorrect upstream response")
	}
	raw := readAudit(t, g.dir, "9/*.jsonl.zst")
	if strings.Contains(raw, testKey) || strings.Contains(raw, "你好") || !strings.Contains(raw, "invalid") {
		t.Error("Incomplete or unredacted audit")
	}
	store := g.store.(*testStore)
	files, _ := filepath.Glob(filepath.Join(g.dir, "9", "*.jsonl.zst"))
	id := strings.TrimSuffix(filepath.Base(files[0]), ".jsonl.zst")
	doc, _ := store.requests.Load(id)
	state, _ := store.states.Load(id)
	data, _ := json.Marshal(doc)
	if strings.Contains(string(data), testKey) || strings.Contains(string(data), path) || !strings.Contains(string(data), "你好") || state != "401.complete" {
		t.Fatal("Incorrect request audit")
	}
}

func TestGatewayCredentials(t *testing.T) {
	const other = "second-test-credential"
	for _, tc := range []struct {
		provider, route, bearer, key, wantBearer, wantKey string
	}{
		{"qwen", "responses", testKey, other, testKey, ""},
		{"qwen", "responses", testKey, testKey, testKey, ""},
		{"qwen", "responses", "", other, other, ""},
		{"deepseek", "chat/completions", testKey, other, testKey, ""},
		{"deepseek", "chat/completions", "", other, other, ""},
		{"deepseek", "models", testKey, other, testKey, ""},
		{"deepseek", "models", "", other, other, ""},
		{"deepseek-anthropic", "messages", testKey, other, "", other},
		{"deepseek-anthropic", "messages", testKey, "", testKey, ""},
		{"deepseek-anthropic", "messages", "", other, "", other},
	} {
		t.Run(tc.route, func(t *testing.T) {
			var calls atomic.Int32
			g := setup(t, func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				auth, key := r.Header.Values("Authorization"), r.Header.Values("X-Api-Key")
				if len(auth)+len(key) != 1 || (tc.wantBearer != "" && r.Header.Get("Authorization") != "Bearer "+tc.wantBearer) || r.Header.Get("X-Api-Key") != tc.wantKey {
					t.Error("Unexpected upstream authentication")
				}
				fmt.Fprintf(w, "{\"result\":\"%s %s\"}", tc.bearer, tc.key)
			})
			body := strings.Replace(prompt, "你好", tc.bearer+" "+tc.key, 1)
			if tc.route == "responses" {
				body = strings.Replace(body, "messages", "input", 1)
			}
			r := request(signed(g, 1, tc.provider, tc.route, 60), body)
			if tc.route == "models" {
				r.Method, r.Body = http.MethodGet, http.NoBody
			}
			if tc.bearer == "" {
				r.Header.Del("Authorization")
			}
			if tc.key != "" {
				r.Header.Set("X-Api-Key", tc.key)
			}
			if run(g, r).Code != 200 || calls.Load() != 1 {
				t.Fatal("Expected one successful upstream call")
			}
			raw := readAudit(t, g.dir, "1/*.jsonl.zst")
			if strings.Contains(raw, testKey) || strings.Contains(raw, other) || !strings.Contains(raw, "[redacted]") {
				t.Fatal("Credential redaction failed")
			}
			g.store.(*testStore).requests.Range(func(_, body any) bool {
				data, err := json.Marshal(body)
				if err != nil || strings.Contains(string(data), testKey) || strings.Contains(string(data), other) {
					t.Fatal("Credential leaked into request audit")
				}
				return true
			})
		})
	}
}

func TestInvalidCredentials(t *testing.T) {
	g := setup(t, func(http.ResponseWriter, *http.Request) { t.Error("Unexpected upstream call") })
	for _, h := range []http.Header{
		{"Authorization": {"Bearer "}},
		{"Authorization": {"Basic demo"}, "X-Api-Key": {testKey}},
		{"Authorization": {"Bearer a", "Bearer b"}, "X-Api-Key": {testKey}},
		{"Authorization": {"Bearer " + testKey}, "X-Api-Key": {"a", "b"}},
		{"Authorization": {"Bearer " + testKey}, "X-Api-Key": {"a,b"}},
		{"X-Api-Key": {""}},
		{"X-Api-Key": {"a b"}},
		{"X-Api-Key": {strings.Repeat("a", 1025)}},
	} {
		r := request(signed(g, 1, "qwen", "responses", 60), "")
		r.Header = h
		if run(g, r).Code != http.StatusUnauthorized {
			t.Fatal("Malformed credentials accepted")
		}
	}
}

func TestOfflineRoutes(t *testing.T) {
	g := setup(t, func(http.ResponseWriter, *http.Request) { t.Error("Unexpected upstream call") })
	path := signed(g, 1, "deepseek", "chat/completions", 60)
	for _, test := range []struct {
		path string
		body string
		code int
	}{
		{signed(g, 1, "deepseek", "chat/completions", -1), prompt, 401},
		{strings.Replace(path, "/1.", "/2.", 1), prompt, 401},
		{strings.Replace(path, "deepseek", "qwen", 1), prompt, 401},
		{strings.Replace(path, "deepseek", "other", 1), prompt, 403},
		{path + "?target=test", prompt, 403},
		{signed(g, 1, "deepseek", "files", 60), prompt, 403},
		{path, "{", 400},
		{path, strings.Repeat(" ", maxBody+1), 413},
		{path, prompt[:len(prompt)-1] + ",\"enable_search\":true}", 400},
		{path, prompt[:len(prompt)-1] + ",\"tools\":[{\"type\":\"web_search\"}]}", 400},
		{path, strings.Replace(prompt, "\"你好\"", "{\"image_url\":{\"url\":\"https://example.com\"}}", 1), 400},
	} {
		if got := run(g, request(test.path, test.body)).Code; got != test.code {
			t.Errorf("Expected %d, got %d", test.code, got)
		}
	}
	noKey := request(path, prompt)
	noKey.Header.Del("Authorization")
	if run(g, noKey).Code != 401 {
		t.Error("Missing API key accepted")
	}
	g.store.(*testStore).err = context.DeadlineExceeded
	if run(g, request(path, prompt)).Code != 503 {
		t.Error("Database outage did not block upstream")
	}
	if files, _ := filepath.Glob(filepath.Join(g.dir, "1", "*")); len(files) != 0 {
		t.Error("Failed request left a response file")
	}
	g.store.(*testStore).err = nil
	g.dir = filepath.Join(g.dir, "file")
	if err := os.WriteFile(g.dir, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if run(g, request(path, prompt)).Code != 503 {
		t.Error("Audit outage did not block upstream")
	}
}

func TestAuditHealth(t *testing.T) {
	g := setup(t, nil)
	health := func() int { return run(g, httptest.NewRequest("GET", "/healthz", nil)).Code }
	if health() != 204 {
		t.Fatal("Writable audit directory reported unhealthy")
	}
	if entries, err := os.ReadDir(g.dir); err != nil || len(entries) != 0 {
		t.Fatal("Audit probe left files behind")
	}
	g.dir = filepath.Join(g.dir, "missing")
	if health() != 503 {
		t.Fatal("Missing audit directory reported healthy")
	}
}

func TestAnthropicToolHistory(t *testing.T) {
	const body = `{"model":"demo","messages":[{"role":"assistant","content":[{"type":"tool_use","id":"t1","name":"local","input":{"url":"http://localhost","background":true,"nested":{"type":"url"}}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"t1","content":"ok"}]}]}`
	g := setup(t, func(w http.ResponseWriter, r *http.Request) {
		if raw, err := io.ReadAll(r.Body); err != nil || string(raw) != body {
			t.Error("Unexpected request forwarded")
		}
	})
	path := signed(g, 1, "deepseek-anthropic", "messages", 60)
	if got := run(g, request(path, body)).Code; got != 200 {
		t.Fatalf("Tool history returned %d", got)
	}
	for _, tc := range []struct{ path, body string }{
		{path, strings.Replace(body, "assistant", "user", 1)},
		{path, strings.Replace(body, `"type":"tool_result"`, `"type":"image","source":{"type":"url","url":"https://example.invalid/a"}`, 1)},
		{signed(g, 1, "deepseek", "chat/completions", 60), body},
		{signed(g, 1, "qwen", "responses", 60), `{"model":"demo","input":[{"type":"input_image","image_url":"https://example.invalid/a"}]}`},
	} {
		if got := run(g, request(tc.path, tc.body)).Code; got != 400 {
			t.Errorf("Expected offline request rejection, got %d", got)
		}
	}
}

func TestStrictRequest(t *testing.T) {
	g := setup(t, func(http.ResponseWriter, *http.Request) { t.Error("Unexpected upstream call") })
	path := signed(g, 1, "deepseek", "chat/completions", 60)
	nested := func(n int) string {
		return `{"model":"demo","messages":` + strings.Repeat("[", n) + "1" + strings.Repeat("]", n) + "}"
	}
	for _, body := range []string{
		`{"model":"demo","messages":[],"web_search":true,"web_search":false}`,
		`{"model":"demo","messages":[],"web_search":true,"web_\u0073earch":false}`,
		`{"model":"demo","messages":[{"content":null,"content":"ok"}]}`,
		`{"model":"demo","messages":[],"schema":{"a":1,"a":2}}`,
		prompt + "{}",
		prompt + "x",
		strings.Replace(prompt, "你好", "\xff", 1),
		nested(64),
	} {
		if got := run(g, request(path, body)).Code; got != 400 {
			t.Errorf("Expected 400, got %d for %q", got, body)
		}
	}
	if parseRequest([]byte(nested(63))) == nil {
		t.Fatal("Rejected valid nesting depth")
	}
	doc := parseRequest([]byte(`{"model":"demo","messages":[],"seed":9007199254740993} `))
	if doc["seed"] != json.Number("9007199254740993") {
		t.Fatal("Lost precision in request audit")
	}
}

func TestShutdownFinalizesStream(t *testing.T) {
	for _, state := range []string{"complete", "interrupted"} {
		t.Run(state, func(t *testing.T) {
			release := make(chan struct{})
			g := setup(t, func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				io.WriteString(w, "data: {\"delta\":\"partial\"}\n\n")
				w.(http.Flusher).Flush()
				select {
				case <-release:
					io.WriteString(w, "data: [DONE]\n\n")
				case <-r.Context().Done():
				}
			})
			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			server := &http.Server{Handler: g}
			grace := 20 * time.Millisecond
			if state == "complete" {
				grace = 3 * time.Second
				server.RegisterOnShutdown(func() { close(release) })
			}
			ctx, stop := context.WithCancel(t.Context())
			defer stop()
			done := make(chan error, 1)
			go func() { done <- serve(ctx, server, listener, grace) }()
			url := "http://" + listener.Addr().String() + signed(g, 1, "deepseek", "chat/completions", 60)
			req, _ := http.NewRequest("POST", url, strings.NewReader(prompt))
			req.Header.Set("Authorization", "Bearer "+testKey)
			resp, err := (&http.Client{Timeout: 10 * time.Second}).Do(req)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			stop()
			if err := <-done; err != nil {
				t.Fatal(err)
			}
			raw := readAudit(t, g.dir, "1/*.jsonl.zst")
			if !strings.Contains(raw, "partial") || !strings.Contains(raw, "duration_ms") || strings.Contains(raw, "[DONE]") != (state == "complete") {
				t.Fatalf("Unexpected stream audit: %s", raw)
			}
			var got any
			g.store.(*testStore).states.Range(func(_, value any) bool { got = value; return false })
			if got != "200."+state {
				t.Fatalf("Unexpected final state: %v", got)
			}
		})
	}
}

func TestStreamingProtocols(t *testing.T) {
	for _, test := range []struct {
		name, route, end string
	}{
		{"deepseek", "chat/completions", "[DONE]"},
		{"deepseek-anthropic", "messages", "{\"type\":\"message_stop\"}"},
		{"qwen", "responses", "{\"type\":\"response.completed\"}"},
	} {
		t.Run(test.name, func(t *testing.T) {
			wire := "data: {\"delta\":\"hello " + testKey + " " + testKey + "-extra\"}\r\n\r\ndata: " + test.end + "\n\n"
			g := setup(t, func(w http.ResponseWriter, r *http.Request) {
				if test.route == "messages" && (r.Header.Get("X-Api-Key") != testKey || r.Header.Get("Anthropic-Version") == "") {
					t.Error("Missing Anthropic headers")
				}
				w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
				io.WriteString(w, wire)
			})
			body := prompt
			if test.route == "responses" {
				body = strings.Replace(body, "messages", "input", 1)
			}
			r := request(signed(g, 1, test.name, test.route, 60), body)
			if test.route == "messages" {
				r.Header.Set("X-Api-Key", testKey)
				r.Header.Set("Authorization", "Bearer "+testKey+"-extra")
			} else {
				r.Header.Set("X-Api-Key", testKey+"-extra")
			}
			w := run(g, r)
			if !w.Flushed || w.Body.String() != wire {
				t.Fatal("SSE bytes changed")
			}
			raw := readAudit(t, g.dir, "1/*.jsonl.zst")
			if strings.Contains(raw, testKey) || strings.Contains(raw, "-extra") || !strings.Contains(raw, "hello") {
				t.Error("Invalid SSE audit")
			}
		})
	}
}

func TestEightyStreams(t *testing.T) {
	var hits atomic.Int32
	release := make(chan struct{})
	var once sync.Once
	unblock := func() { once.Do(func() { close(release) }) }
	g := setup(t, func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"delta\":\"first\"}\n\n")
		w.(http.Flusher).Flush()
		<-release
		io.WriteString(w, "data: [DONE]\n\n")
	})
	server := httptest.NewServer(g)
	defer server.Close()
	defer unblock()
	client := &http.Client{Timeout: 45 * time.Second}
	body := strings.Replace(prompt, "你好", strings.Repeat("x", 512*1024), 1)
	open := func(uid int, provider string) (*http.Response, error) {
		req, _ := http.NewRequest("POST", server.URL+signed(g, uid, provider, "chat/completions", 120), strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+testKey)
		return client.Do(req)
	}
	responses := make(chan *http.Response, 80)
	for i := 0; i < 80; i++ {
		go func() {
			r, err := open(1+i/4, "deepseek")
			if err != nil {
				t.Error(err)
			}
			responses <- r
		}()
	}
	streams := make([]*http.Response, 80)
	for i := range streams {
		resp := <-responses
		if resp == nil || resp.StatusCode != 200 {
			t.Fatal("One of the 80 streams failed")
		}
		first, err := bufio.NewReader(resp.Body).ReadString('\n')
		if err != nil || !strings.Contains(first, "first") {
			t.Fatal("No incremental response")
		}
		streams[i] = resp
	}
	for i := 1; i <= 20; i++ {
		r, err := open(i, "qwen")
		if err != nil || r.StatusCode != 429 {
			t.Fatal("Cross-provider limit did not reject request 5")
		}
		r.Body.Close()
	}
	if hits.Load() != 80 {
		t.Fatal("Rejected requests reached the upstream")
	}
	unblock()
	for _, resp := range streams {
		_, err := io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		if err != nil {
			t.Fatal(err)
		}
	}
	count := 0
	g.store.(*testStore).states.Range(func(_, state any) bool {
		if state == "200.complete" {
			count++
		}
		return true
	})
	if count != 80 {
		t.Fatalf("Expected 80 completed audits, got %d", count)
	}
	r, err := open(1, "qwen")
	if err != nil || r.StatusCode != 200 {
		t.Fatal("Slot was not released")
	}
	io.Copy(io.Discard, r.Body)
	r.Body.Close()
}

func TestCancelAndRedirect(t *testing.T) {
	g := setup(t, func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/models") {
			http.Redirect(w, r, "/other", http.StatusTemporaryRedirect)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"delta\":\"partial\"}\n\n")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	})
	r := request(signed(g, 1, "deepseek", "models", 60), "")
	r.Method = "GET"
	if run(g, r).Code != 502 {
		t.Fatal("Provider redirect not rejected")
	}
	server := httptest.NewServer(g)
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, "POST", server.URL+signed(g, 1, "deepseek", "chat/completions", 60), strings.NewReader(prompt))
	req.Header.Set("Authorization", "Bearer "+testKey)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	bufio.NewReader(resp.Body).ReadString('\n')
	cancel()
	resp.Body.Close()
	server.Close()
	var partial bool
	g.store.(*testStore).states.Range(func(id, state any) bool {
		if strings.HasPrefix(state.(string), "200.") {
			partial = strings.Contains(readAudit(t, g.dir, "1/"+id.(string)+".jsonl.zst"), "partial")
		}
		return true
	})
	if len(g.active) != 0 || !partial {
		t.Fatal("Interrupted stream did not release its slot or retain data")
	}
}
