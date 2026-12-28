package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
)

func TestDeepSeekLive(t *testing.T) {
	if os.Getenv("RUN_DEEPSEEK_TEST") != "1" {
		t.Skip("Live test disabled")
	}
	catalog, err := os.ReadFile("providers.json")
	if err != nil {
		t.Fatal(err)
	}
	g := newGateway(strings.Repeat("x", 32), t.TempDir(), catalog, &testStore{})
	if g.providers["deepseek"].Base != "https://api.deepseek.com/v1" {
		t.Fatal("Unexpected DeepSeek base URL")
	}
	rawKey, err := io.ReadAll(io.LimitReader(os.Stdin, 1025))
	key := strings.TrimSpace(string(rawKey))
	if err != nil || len(key) < 8 || len(key) > 1024 {
		t.Fatal("Invalid key input")
	}
	checkDeepSeek(t, g, key)
}

func checkDeepSeek(t *testing.T, g *gateway, key string) {
	t.Helper()
	model := os.Getenv("DEEPSEEK_TEST_MODEL")
	if model == "" {
		model = "deepseek-flash"
	}
	call := func(uid int, method, route, payload string) string {
		t.Helper()
		req := httptest.NewRequest(method, signed(g, uid, "deepseek", route, 120), strings.NewReader(payload))
		req.Header.Set("Authorization", "Bearer "+key)
		resp := run(g, req)
		if resp.Code != http.StatusOK {
			t.Fatalf("%s returned HTTP %d", route, resp.Code)
		}
		raw := readAudit(t, g.dir, strconv.Itoa(uid)+"/*.jsonl.zst")
		if strings.Contains(raw, key) {
			t.Fatal("Credential found in audit")
		}
		return resp.Body.String()
	}
	var models struct {
		Data []struct{ ID string }
	}
	if err := json.Unmarshal([]byte(call(1, "GET", "models", "")), &models); err != nil {
		t.Fatal("Invalid model list")
	}
	var ids []string
	for _, item := range models.Data {
		ids = append(ids, item.ID)
	}
	if !slices.Contains(ids, model) {
		t.Fatalf("Model %q unavailable, listed IDs %q", model, ids)
	}
	t.Logf("Model list OK, using %s", model)
	for i, stream := range []bool{false, true} {
		body, _ := json.Marshal(map[string]any{
			"model": model, "stream": stream, "max_tokens": 12,
			"thinking": map[string]string{"type": "disabled"},
			"messages": []map[string]string{{"role": "user", "content": "Reply only OK"}},
		})
		reply := call(i+2, "POST", "chat/completions", string(body))
		if !strings.Contains(reply, "choices") || (stream && !strings.Contains(reply, "[DONE]")) || (!stream && !json.Valid([]byte(reply))) {
			t.Fatal("Unexpected response format")
		}
		t.Logf("Chat stream=%v OK, compressed audit verified", stream)
	}
}

func TestDeepSeekModel(t *testing.T) {
	for _, model := range []string{"deepseek-flash", "test-alternate"} {
		t.Run(model, func(t *testing.T) {
			t.Setenv("DEEPSEEK_TEST_MODEL", "")
			if model != "deepseek-flash" {
				t.Setenv("DEEPSEEK_TEST_MODEL", model)
			}
			g := setup(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/deepseek/models" {
					io.WriteString(w, `{"data":[{"id":"test-alternate"},{"id":"deepseek-flash","name":"DeepSeek-V4.1-Flash"}]}`)
					return
				}
				var req struct {
					Model  string
					Stream bool
				}
				if json.NewDecoder(r.Body).Decode(&req) != nil || req.Model != model || r.URL.Path != "/deepseek/chat/completions" {
					t.Error("Unexpected chat request")
					w.WriteHeader(400)
					return
				}
				if req.Stream {
					w.Header().Set("Content-Type", "text/event-stream")
					io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"OK\"}}]}\n\ndata: [DONE]\n\n")
					return
				}
				io.WriteString(w, `{"choices":[{"message":{"content":"OK"}}]}`)
			})
			checkDeepSeek(t, g, testKey)
		})
	}
}
