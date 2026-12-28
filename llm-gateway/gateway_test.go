package main

import (
	"bufio"
	"context"
	"crypto/hmac"
	"crypto/sha256"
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

func setup(t *testing.T, handler http.HandlerFunc) *gateway {
	t.Helper()
	catalog, err := os.ReadFile("providers.json")
	if err != nil {
		t.Fatal(err)
	}
	g := newGateway(strings.Repeat("x", 32), t.TempDir(), catalog)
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
	raw := readAudit(t, g.dir, "9/*.401.complete.jsonl.zst")
	if strings.Contains(raw, testKey) || strings.Contains(raw, path) || !strings.Contains(raw, "你好") || !strings.Contains(raw, "invalid") {
		t.Error("Incomplete or unredacted audit")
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
	g.dir = filepath.Join(g.dir, "file")
	if err := os.WriteFile(g.dir, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if run(g, request(path, prompt)).Code != 503 {
		t.Error("Audit outage did not block upstream")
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
			wire := "data: {\"delta\":\"hello " + testKey + "\"}\r\n\r\ndata: " + test.end + "\n\n"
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
				r.Header.Del("Authorization")
				r.Header.Set("X-Api-Key", testKey)
			}
			w := run(g, r)
			if !w.Flushed || w.Body.String() != wire {
				t.Fatal("SSE bytes changed")
			}
			raw := readAudit(t, g.dir, "1/*.200.complete.jsonl.zst")
			if strings.Contains(raw, testKey) || !strings.Contains(raw, "hello") {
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
	all, _ := filepath.Glob(filepath.Join(g.dir, "*", "*.200.complete.jsonl.zst"))
	if len(all) != 80 {
		t.Fatalf("Expected 80 completed audits, got %d", len(all))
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
	if len(g.active) != 0 || !strings.Contains(readAudit(t, g.dir, "1/*.200.*.jsonl.zst"), "partial") {
		t.Fatal("Interrupted stream did not release its slot or retain data")
	}
}

func TestAnthropicToolUseInputAllowed(t *testing.T) {
	g := setup(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"id":"msg_1","type":"message","content":[{"type":"text","text":"ok"}]}`)
	})
	path := signed(g, 3, "deepseek-anthropic", "messages", 60)
	toolUseReq := `{
		"model": "demo",
		"max_tokens": 16,
		"messages": [
			{"role": "user", "content": "fetch target"},
			{"role": "assistant", "content": [
				{"type": "tool_use", "id": "toolu_1", "name": "local_fetch",
				 "input": {"url": "http://127.0.0.1:8080/flag", "background": true, "type": "url"}}
			]},
			{"role": "user", "content": [
				{"type": "tool_result", "tool_use_id": "toolu_1", "content": "200 OK"}
			]}
		]
	}`
	r := request(path, toolUseReq)
	r.Header.Del("Authorization")
	r.Header.Set("X-Api-Key", testKey)
	if got := run(g, r).Code; got != 200 {
		t.Fatalf("Expected Anthropic tool_use input with url to pass, got %d", got)
	}

	// Media source URL on /messages and top-level input URL on /responses must still be blocked.
	mediaURL := `{
		"model": "demo",
		"max_tokens": 16,
		"messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}]}]
	}`
	r2 := request(path, mediaURL)
	r2.Header.Del("Authorization")
	r2.Header.Set("X-Api-Key", testKey)
	if got := run(g, r2).Code; got != 400 {
		t.Fatalf("Expected remote media url on messages to be rejected, got %d", got)
	}

	responsesURL := `{"model":"demo","type":"tool_use","input":[{"role":"user","content":[{"type":"input_image","image_url":"https://example.com/a.png"}]}]}`
	if got := run(g, request(signed(g, 3, "qwen", "responses", 60), responsesURL)).Code; got != 400 {
		t.Fatalf("Expected remote image_url in responses input to be rejected, got %d", got)
	}
}

func TestDuplicateJSONKeysRejected(t *testing.T) {
	g := setup(t, func(http.ResponseWriter, *http.Request) { t.Error("Unexpected upstream call") })
	path := signed(g, 4, "deepseek", "chat/completions", 60)
	for _, body := range []string{
		`{"model":"demo","messages":[{"role":"user","content":"hi"}],"web_search":true,"web_search":false}`,
		`{"model":"demo","messages":[{"role":"user","content":"hi"}],"web_search":true,"web_\u0073earch":false}`,
		`{"model":"demo","messages":[{"role":"user","content":"hi","url":"https://example.com","url":"data:text/plain,ok"}]}`,
	} {
		if got := run(g, request(path, body)).Code; got != 400 {
			t.Errorf("Expected duplicate JSON key payload to return 400, got %d", got)
		}
	}
}

func TestValidateProvidersAndHealthz(t *testing.T) {
	for _, id := range []string{"", "DeepSeek", "local_mock", "../escape", "bad/id"} {
		if err := validateProviders(map[string]provider{
			id: {Base: "https://example.invalid/v1", Routes: []string{"models"}},
		}); err == nil {
			t.Errorf("Expected invalid provider id %q to fail validation", id)
		}
	}
	if err := validateProviders(map[string]provider{
		"deepseek-v2": {Base: "https://example.invalid/v1", Routes: []string{"models"}},
	}); err != nil {
		t.Fatalf("Expected valid provider id to pass, got %v", err)
	}

	g := setup(t, func(http.ResponseWriter, *http.Request) {})
	if got := run(g, httptest.NewRequest("GET", "/healthz", nil)).Code; got != 204 {
		t.Fatalf("Expected 204 from /healthz when audit dir writable, got %d", got)
	}
	g.dir = filepath.Join(g.dir, "missing")
	if got := run(g, httptest.NewRequest("GET", "/healthz", nil)).Code; got != 503 {
		t.Fatalf("Expected 503 from /healthz when audit dir unwritable, got %d", got)
	}
}

func TestGracefulShutdownFinalizesAudit(t *testing.T) {
	started := make(chan struct{})
	g := setup(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"delta\":\"before-stop\"}\n\n")
		w.(http.Flusher).Flush()
		close(started)
		<-r.Context().Done()
	})
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- serve(ctx, ln, g, 100*time.Millisecond, 2*time.Second)
	}()

	req, _ := http.NewRequest("POST", "http://"+ln.Addr().String()+signed(g, 5, "deepseek", "chat/completions", 60), strings.NewReader(prompt))
	req.Header.Set("Authorization", "Bearer "+testKey)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	<-started
	bufio.NewReader(resp.Body).ReadString('\n')

	cancel()
	if err := <-done; err != nil {
		t.Fatalf("serve returned error: %v", err)
	}
	resp.Body.Close()

	entries, err := os.ReadDir(filepath.Join(g.dir, "5"))
	if err != nil || len(entries) != 1 || !strings.HasSuffix(entries[0].Name(), ".jsonl.zst") {
		t.Fatalf("Expected single finalized audit file after shutdown, got %v (err=%v)", entries, err)
	}
	raw := readAudit(t, g.dir, "5/*.200.*.jsonl.zst")
	if !strings.Contains(raw, "before-stop") || !strings.Contains(raw, "duration_ms") {
		t.Fatalf("Expected finalized audit with streamed chunk and duration_ms, got %s", raw)
	}
}
