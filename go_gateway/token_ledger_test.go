package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTokenLedgerPersistenceAndQuota(t *testing.T) {
	dir := t.TempDir()
	txtPath := filepath.Join(dir, "tokens.txt")
	tl := NewTokenLedger(txtPath)

	entry, err := tl.Create("sk-mi50-test1", "Ban Test - Harness", 200)
	if err != nil {
		t.Fatalf("Create failed: %v", err)
	}
	if entry.Key != "sk-mi50-test1" || entry.TokenLimit != 200 || !entry.Enabled {
		t.Fatalf("Unexpected entry: %+v", entry)
	}

	// Simulate SSE stream response carrying timings + usage in final chunk
	rec := httptest.NewRecorder()
	mw := newUsageMeterWriter(rec, tl, entry.Key)
	mw.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	mw.WriteHeader(http.StatusOK)
	_, _ = mw.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"Hello\"}}]}\n\n"))
	_, _ = mw.Write([]byte("data: {\"choices\":[],\"usage\":{\"prompt_tokens\":150,\"completion_tokens\":35},\"timings\":{\"prompt_n\":50,\"cache_n\":100,\"predicted_n\":35}}\n\n"))
	_, _ = mw.Write([]byte("data: [DONE]\n\n"))
	mw.Finish()

	got, ok := tl.Get(entry.Key)
	if !ok {
		t.Fatalf("Entry disappeared")
	}
	if got.InputTokens != 50 || got.CacheTokens != 100 || got.OutputTokens != 35 || got.TotalTokens != 185 {
		t.Fatalf("Unexpected usage counts: %+v", got)
	}
	if code, _ := tl.CheckAllowed(entry.Key); code != 0 {
		t.Fatalf("Expected allowed (0) below quota, got %d", code)
	}

	// Simulate non-stream JSON pushing total_tokens over limit (185 + 30 = 215 >= 200)
	rec2 := httptest.NewRecorder()
	mw2 := newUsageMeterWriter(rec2, tl, entry.Key)
	mw2.Header().Set("Content-Type", "application/json")
	mw2.WriteHeader(http.StatusOK)
	_, _ = mw2.Write([]byte(`{"id":"1","usage":{"prompt_tokens":20,"completion_tokens":10}}`))
	mw2.Finish()

	if code, _ := tl.CheckAllowed(entry.Key); code != http.StatusTooManyRequests {
		t.Fatalf("Expected 429 quota exceeded, got %d", code)
	}

	// Reload from .txt file to verify persistence format
	rawTxt, err := os.ReadFile(txtPath)
	if err != nil {
		t.Fatalf("Read txt failed: %v", err)
	}
	if !strings.Contains(string(rawTxt), "sk-mi50-test1 | Ban Test - Harness | 70 | 100 | 45 | 215 | 200 | active") {
		t.Fatalf("Unexpected ledger text line:\n%s", string(rawTxt))
	}
	tl2 := NewTokenLedger(txtPath)
	got2, ok2 := tl2.Get(entry.Key)
	if !ok2 || got2.TotalTokens != 215 || got2.TokenLimit != 200 {
		t.Fatalf("Reloaded mismatch: %+v", got2)
	}

	// Verify pause -> 403
	disabled := false
	_, _ = tl2.Update(entry.Key, nil, nil, &disabled, false)
	if code, _ := tl2.CheckAllowed(entry.Key); code != http.StatusForbidden {
		t.Fatalf("Expected 403 when paused, got %d", code)
	}
}

func TestHandleLedgerAPIRoleEnforcement(t *testing.T) {
	tl := NewTokenLedger(filepath.Join(t.TempDir(), "tokens.txt"))
	e1, _ := tl.Create("sk-mi50-u1", "User 1", 1000)
	_, _ = tl.Create("sk-mi50-u2", "User 2", 2000)

	// Child user cannot create key (403)
	rCreate := httptest.NewRequest(http.MethodPost, "/api/tokens/create", bytes.NewBufferString(`{"note":"Hack"}`))
	wCreate := httptest.NewRecorder()
	handleLedgerAPI(wCreate, rCreate, tl, "user", e1.Key)
	if wCreate.Code != http.StatusForbidden {
		t.Fatalf("Expected 403 for child create, got %d", wCreate.Code)
	}

	// Child user cannot export .txt (403)
	rExp := httptest.NewRequest(http.MethodGet, "/api/tokens/export.txt", nil)
	wExp := httptest.NewRecorder()
	handleLedgerAPI(wExp, rExp, tl, "user", e1.Key)
	if wExp.Code != http.StatusForbidden {
		t.Fatalf("Expected 403 for child export, got %d", wExp.Code)
	}

	// Child user sees ONLY their own row on GET /api/tokens
	rList := httptest.NewRequest(http.MethodGet, "/api/tokens", nil)
	wList := httptest.NewRecorder()
	handleLedgerAPI(wList, rList, tl, "user", e1.Key)
	if wList.Code != http.StatusOK {
		t.Fatalf("Expected 200 for child list, got %d", wList.Code)
	}
	var out struct {
		Role string       `json:"role"`
		Keys []TokenEntry `json:"keys"`
	}
	_ = json.Unmarshal(wList.Body.Bytes(), &out)
	if out.Role != "user" || len(out.Keys) != 1 || out.Keys[0].Key != e1.Key {
		t.Fatalf("Child list leaked or wrong: %+v", out)
	}

	// Admin sees all 2 keys & export succeeds
	rAdm := httptest.NewRequest(http.MethodGet, "/api/tokens", nil)
	wAdm := httptest.NewRecorder()
	handleLedgerAPI(wAdm, rAdm, tl, "admin", "")
	_ = json.Unmarshal(wAdm.Body.Bytes(), &out)
	if out.Role != "admin" || len(out.Keys) != 2 {
		t.Fatalf("Admin list wrong: %+v", out)
	}
}

func TestTokenLedgerExternalReload(t *testing.T) {
	path := filepath.Join(t.TempDir(), "tokens_shared.txt")
	tl1 := NewTokenLedger(path)
	tl2 := NewTokenLedger(path)
	_, err := tl1.Create("sk-mi50-ext1", "From Python or Hub", 5000)
	if err != nil {
		t.Fatalf("Create failed: %v", err)
	}
	e, ok := tl2.Get("sk-mi50-ext1")
	if !ok || e.Note != "From Python or Hub" || e.TokenLimit != 5000 {
		t.Fatalf("Expected tl2 to auto-reload external edit, got ok=%v entry=%+v", ok, e)
	}
}
