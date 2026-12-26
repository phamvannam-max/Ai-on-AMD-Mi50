package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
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

func TestEdgeProxy503AndChildKeyV1Models(t *testing.T) {
	oldAc := acDB
	oldTL := tokenLedger
	defer func() {
		acDB = oldAc
		tokenLedger = oldTL
	}()

	dir := t.TempDir()
	acDB = NewAccountDB(filepath.Join(dir, "ac.db"))
	if err := acDB.SetupInitial("admin_test", "Secret123", "Secret123"); err != nil {
		t.Fatalf("SetupInitial failed: %v", err)
	}
	tokenLedger = NewTokenLedger(filepath.Join(dir, "tokens.txt"))
	entry, err := tokenLedger.Create("sk-mi50-childkey1", "Child Note", 0)
	if err != nil {
		t.Fatalf("Create token failed: %v", err)
	}

	// 1. Offline py_hub -> ErrorHandler returns JSON 503 (not empty 502)
	deadURL, _ := url.Parse("http://127.0.0.1:1")
	deadMux := newEdgeMux(newPyReverseProxy(deadURL), "http://127.0.0.1:1", deadURL.String())
	reqDead := httptest.NewRequest(http.MethodGet, "/login", nil)
	wDead := httptest.NewRecorder()
	deadMux.ServeHTTP(wDead, reqDead)
	if wDead.Code != http.StatusServiceUnavailable || !strings.Contains(wDead.Body.String(), "backend_unavailable") {
		t.Fatalf("Expected JSON 503 for offline py_hub, got %d body=%s", wDead.Code, wDead.Body.String())
	}

	// 2. Child key cookie accessing GET /v1/models keeps Bearer <ownerKey> on forward
	var seenAuth string
	pyMock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenAuth = r.Header.Get("Authorization")
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"object":"list","data":[]}`))
	}))
	defer pyMock.Close()
	pyURL, _ := url.Parse(pyMock.URL)
	liveMux := newEdgeMux(newPyReverseProxy(pyURL), "http://127.0.0.1:1", pyMock.URL)

	recLogin := httptest.NewRecorder()
	issueChildCookie(recLogin, entry.Key)
	cookies := recLogin.Result().Cookies()

	reqModels := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
	for _, ck := range cookies {
		reqModels.AddCookie(ck)
	}
	wModels := httptest.NewRecorder()
	liveMux.ServeHTTP(wModels, reqModels)
	if wModels.Code != http.StatusOK || seenAuth != "Bearer "+entry.Key {
		t.Fatalf("Expected 200 and Bearer %s, got code=%d auth=%q body=%s", entry.Key, wModels.Code, seenAuth, wModels.Body.String())
	}

	// 3. Offline llama-server on POST /v1/chat/completions returns JSON 503 (never empty 502)
	reqChat := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(`{"model":"local","messages":[{"role":"user","content":"hi"}]}`))
	reqChat.Header.Set("Authorization", "Bearer "+entry.Key)
	wChat := httptest.NewRecorder()
	liveMux.ServeHTTP(wChat, reqChat)
	if wChat.Code != http.StatusServiceUnavailable || !strings.Contains(wChat.Body.String(), "server_unavailable") {
		t.Fatalf("Expected JSON 503 when llama-server offline, got code=%d body=%s", wChat.Code, wChat.Body.String())
	}

	// 4. Stale keep-alive / first-attempt EOF from llama-server retries cleanly and streams 200 SSE
	attempts := 0
	flakyLlama := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attempts++
		if attempts == 1 {
			if hj, ok := w.(http.Hijacker); ok {
				conn, _, err := hj.Hijack()
				if err == nil {
					_ = conn.Close()
					return
				}
			}
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"OK\"}}]}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer flakyLlama.Close()

	retryMux := newEdgeMux(newPyReverseProxy(pyURL), flakyLlama.URL, pyMock.URL)
	reqRetry := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(`{"model":"local","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
	reqRetry.Header.Set("Authorization", "Bearer "+entry.Key)
	wRetry := httptest.NewRecorder()
	retryMux.ServeHTTP(wRetry, reqRetry)
	if wRetry.Code != http.StatusOK || attempts != 2 || !strings.Contains(wRetry.Body.String(), `"content":"OK"`) {
		t.Fatalf("Expected retry success on 2nd attempt, got code=%d attempts=%d body=%s", wRetry.Code, attempts, wRetry.Body.String())
	}
}
