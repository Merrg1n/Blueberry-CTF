package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"unicode/utf8"
)

type apiKeys struct {
	bearer string
	apiKey string
}

func credentials(h http.Header) (apiKeys, bool) {
	token, key := h.Values("Authorization"), h.Values("X-Api-Key")
	if len(token) > 1 || len(key) > 1 || len(token)+len(key) == 0 {
		return apiKeys{}, false
	}
	var keys apiKeys
	if len(token) == 1 {
		scheme, raw, ok := strings.Cut(token[0], " ")
		if !ok || !strings.EqualFold(scheme, "Bearer") || !validKey(raw) {
			return apiKeys{}, false
		}
		keys.bearer = raw
	}
	if len(key) == 1 {
		if !validKey(key[0]) {
			return apiKeys{}, false
		}
		keys.apiKey = key[0]
	}
	return keys, true
}

func validKey(value string) bool {
	return value != "" && len(value) <= 1024 && !strings.ContainsAny(value, " \t,")
}

func (keys apiKeys) apply(h http.Header, route string) {
	if route == "messages" && keys.apiKey != "" {
		h.Set("X-Api-Key", keys.apiKey)
		return
	}
	key := keys.bearer
	if key == "" {
		key = keys.apiKey
	}
	h.Set("Authorization", "Bearer "+key)
}

func decodeValue(d *json.Decoder, depth int) (any, bool) {
	token, err := d.Token()
	if err != nil {
		return nil, false
	}
	delim, container := token.(json.Delim)
	if !container {
		return token, true
	}
	if depth >= 64 {
		return nil, false
	}
	switch delim {
	case '{':
		obj := make(map[string]any)
		for d.More() {
			key, err := d.Token()
			name, ok := key.(string)
			if _, exists := obj[name]; err != nil || !ok || exists {
				return nil, false
			}
			value, ok := decodeValue(d, depth+1)
			if !ok {
				return nil, false
			}
			obj[name] = value
		}
		end, err := d.Token()
		return obj, err == nil && end == json.Delim('}')
	case '[':
		list := []any{}
		for d.More() {
			value, ok := decodeValue(d, depth+1)
			if !ok {
				return nil, false
			}
			list = append(list, value)
		}
		end, err := d.Token()
		return list, err == nil && end == json.Delim(']')
	}
	return nil, false
}

func parseRequest(body []byte) map[string]any {
	if !utf8.Valid(body) {
		return nil
	}
	d := json.NewDecoder(bytes.NewReader(body))
	d.UseNumber()
	value, ok := decodeValue(d, 0)
	if !ok {
		return nil
	}
	if _, err := d.Token(); err != io.EOF {
		return nil
	}
	doc, _ := value.(map[string]any)
	return doc
}

func allowed(doc map[string]any, route string) bool {
	model, _ := doc["model"].(string)
	field := "messages"
	if route == "responses" {
		field = "input"
	}
	if strings.TrimSpace(model) == "" || doc[field] == nil {
		return false
	}
	if tools, ok := doc["tools"]; ok {
		list, ok := tools.([]any)
		if !ok && tools != nil {
			return false
		}
		for _, t := range list {
			tool, ok := t.(map[string]any)
			if !ok {
				return false
			}
			if route == "messages" {
				if tool["type"] != nil && tool["type"] != "custom" {
					return false
				}
			} else if tool["type"] != "function" {
				return false
			}
		}
	}
	return offline(doc, route)
}

func offline(node any, scope string) bool {
	switch v := node.(type) {
	case []any:
		for _, entry := range v {
			if !offline(entry, scope) {
				return false
			}
		}
	case map[string]any:
		for k, child := range v {
			next := ""
			switch {
			case scope == "messages" && k == "messages":
				next = "message"
			case scope == "message" && v["role"] == "assistant" && k == "content":
				next = "assistant_block"
			case scope == "assistant_block" && v["type"] == "tool_use" && k == "input":
				continue
			}
			switch strings.ToLower(k) {
			case "input_schema", "parameters", "schema":
				continue
			case "web_search", "web_search_options", "enable_search", "search_options", "enable_web_search", "web_fetch", "mcp_servers", "plugins", "plugin_ids", "background", "previous_response_id", "conversation":
				if child != nil && child != false {
					return false
				}
			case "type":
				s, _ := child.(string)
				if strings.HasPrefix(s, "web_search") || strings.HasPrefix(s, "web_fetch") || s == "builtin_function" || s == "mcp" || s == "url" {
					return false
				}
			case "url", "image_url", "file_url", "video_url", "audio_url", "document_url":
				if s, ok := child.(string); ok && !strings.HasPrefix(s, "data:") {
					return false
				}
			}
			if !offline(child, next) {
				return false
			}
		}
	}
	return true
}
