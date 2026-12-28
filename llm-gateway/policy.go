package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
)

const maxJSONDepth = 64

var errInvalidJSON = errors.New("invalid json")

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

func parseStrictObject(body []byte) (map[string]any, error) {
	if !json.Valid(body) {
		return nil, errInvalidJSON
	}
	dec := json.NewDecoder(bytes.NewReader(body))
	val, err := decodeStrict(dec, 0)
	if err != nil {
		return nil, err
	}
	doc, ok := val.(map[string]any)
	if !ok {
		return nil, errInvalidJSON
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, errInvalidJSON
	}
	return doc, nil
}

func decodeStrict(dec *json.Decoder, depth int) (any, error) {
	if depth > maxJSONDepth {
		return nil, errInvalidJSON
	}
	tok, err := dec.Token()
	if err != nil {
		return nil, err
	}
	delim, ok := tok.(json.Delim)
	if !ok {
		return tok, nil
	}
	switch delim {
	case '{':
		obj := make(map[string]any)
		for dec.More() {
			keyTok, err := dec.Token()
			if err != nil {
				return nil, err
			}
			key, ok := keyTok.(string)
			if !ok {
				return nil, errInvalidJSON
			}
			if _, exists := obj[key]; exists {
				return nil, errInvalidJSON
			}
			val, err := decodeStrict(dec, depth+1)
			if err != nil {
				return nil, err
			}
			obj[key] = val
		}
		end, err := dec.Token()
		if err != nil || end != json.Delim('}') {
			return nil, errInvalidJSON
		}
		return obj, nil
	case '[':
		var list []any
		for dec.More() {
			val, err := decodeStrict(dec, depth+1)
			if err != nil {
				return nil, err
			}
			list = append(list, val)
		}
		end, err := dec.Token()
		if err != nil || end != json.Delim(']') {
			return nil, errInvalidJSON
		}
		return list, nil
	default:
		return nil, errInvalidJSON
	}
}

func allowed(body []byte, route string) bool {
	doc, err := parseStrictObject(body)
	if err != nil {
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
	return offline(doc, 0, route)
}

func offline(node any, depth int, route string) bool {
	if depth > maxJSONDepth {
		return false
	}
	switch v := node.(type) {
	case []any:
		for _, entry := range v {
			if !offline(entry, depth+1, route) {
				return false
			}
		}
	case map[string]any:
		isToolUse := route == "messages" && depth > 0 && v["type"] == "tool_use"
		for k, child := range v {
			switch strings.ToLower(k) {
			case "input_schema", "parameters", "schema":
				continue
			case "input":
				if isToolUse {
					continue
				}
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
			if !offline(child, depth+1, route) {
				return false
			}
		}
	}
	return true
}
