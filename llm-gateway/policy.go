package main

import (
	"encoding/json"
	"net/http"
	"strings"
)

func credentials(h http.Header, route string) (string, string) {
	token, key := h.Values("Authorization"), h.Values("X-Api-Key")
	if len(token)+len(key) != 1 {
		return "", ""
	}
	var name, value string
	if len(token) == 1 {
		scheme, raw, ok := strings.Cut(token[0], " ")
		if !ok || !strings.EqualFold(scheme, "Bearer") {
			return "", ""
		}
		name, value = "Authorization", raw
	} else if route == "messages" {
		name, value = "X-Api-Key", key[0]
	}
	if len(value) > 1024 || strings.ContainsAny(value, " \t,") {
		return "", ""
	}
	return name, value
}

func allowed(body []byte, route string) bool {
	var doc map[string]any
	if json.Unmarshal(body, &doc) != nil {
		return false
	}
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
	return offline(doc, 0)
}

func offline(node any, depth int) bool {
	if depth > 64 {
		return false
	}
	switch v := node.(type) {
	case []any:
		for _, entry := range v {
			if !offline(entry, depth+1) {
				return false
			}
		}
	case map[string]any:
		for k, child := range v {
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
			if !offline(child, depth+1) {
				return false
			}
		}
	}
	return true
}
