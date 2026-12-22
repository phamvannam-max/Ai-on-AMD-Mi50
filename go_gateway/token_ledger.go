package main

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// TokenEntry dai dien 1 API Key con duoc cap phat, luu dang text trong ~/.mi50_api_tokens.txt.
type TokenEntry struct {
	Key          string `json:"key"`
	Note         string `json:"note"`
	InputTokens  int64  `json:"input_tokens"`
	CacheTokens  int64  `json:"cache_tokens"`
	OutputTokens int64  `json:"output_tokens"`
	TotalTokens  int64  `json:"total_tokens"`
	TokenLimit   int64  `json:"token_limit"`
	Enabled      bool   `json:"enabled"`
	UpdatedAt    string `json:"updated_at"`
}

// TokenLedger quan ly danh sach API Key, dem token input/cache/output, gioi han quota & ghi ra file .txt.
type TokenLedger struct {
	mu          sync.Mutex
	filePath    string
	entries     map[string]*TokenEntry
	order       []string
	modTimeNano int64
	fileSize    int64
}

func defaultLedgerPath() string {
	if p := strings.TrimSpace(os.Getenv("MI50_TOKEN_LEDGER_FILE")); p != "" {
		return p
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".mi50_api_tokens.txt")
}

func NewTokenLedger(path string) *TokenLedger {
	if path == "" {
		path = defaultLedgerPath()
	}
	tl := &TokenLedger{
		filePath: path,
		entries:  make(map[string]*TokenEntry),
	}
	tl.load()
	return tl
}

func sanitizeField(s string) string {
	s = strings.ReplaceAll(s, "|", "-")
	s = strings.ReplaceAll(s, "\r", " ")
	s = strings.ReplaceAll(s, "\n", " ")
	return strings.TrimSpace(s)
}

func generateAPIKey() string {
	b := make([]byte, 12)
	_, _ = rand.Read(b)
	return "sk-mi50-" + hex.EncodeToString(b)
}

func (tl *TokenLedger) load() {
	tl.mu.Lock()
	defer tl.mu.Unlock()
	tl.loadLocked()
}

func (tl *TokenLedger) statSig() (int64, int64) {
	info, err := os.Stat(tl.filePath)
	if err != nil {
		return -1, -1
	}
	return info.ModTime().UnixNano(), info.Size()
}

func (tl *TokenLedger) syncIfChangedLocked() {
	mt, sz := tl.statSig()
	if mt != tl.modTimeNano || sz != tl.fileSize {
		tl.loadLocked()
	}
}

func (tl *TokenLedger) loadLocked() {
	tl.entries = make(map[string]*TokenEntry)
	tl.order = nil
	f, err := os.Open(tl.filePath)
	if err != nil {
		tl.modTimeNano, tl.fileSize = -1, -1
		return
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		ln := strings.TrimSpace(sc.Text())
		if ln == "" || strings.HasPrefix(ln, "#") {
			continue
		}
		parts := strings.Split(ln, "|")
		if len(parts) < 8 {
			continue
		}
		k := sanitizeField(parts[0])
		if k == "" {
			continue
		}
		note := sanitizeField(parts[1])
		inTok, _ := strconv.ParseInt(strings.TrimSpace(parts[2]), 10, 64)
		cacheTok, _ := strconv.ParseInt(strings.TrimSpace(parts[3]), 10, 64)
		outTok, _ := strconv.ParseInt(strings.TrimSpace(parts[4]), 10, 64)
		limTok, _ := strconv.ParseInt(strings.TrimSpace(parts[6]), 10, 64)
		st := strings.ToLower(strings.TrimSpace(parts[7]))
		upd := ""
		if len(parts) >= 9 {
			upd = strings.TrimSpace(parts[8])
		}
		tot := inTok + cacheTok + outTok
		tl.entries[k] = &TokenEntry{
			Key:          k,
			Note:         note,
			InputTokens:  inTok,
			CacheTokens:  cacheTok,
			OutputTokens: outTok,
			TotalTokens:  tot,
			TokenLimit:   limTok,
			Enabled:      st != "paused" && st != "disabled" && st != "0",
			UpdatedAt:    upd,
		}
		tl.order = append(tl.order, k)
	}
	tl.modTimeNano, tl.fileSize = tl.statSig()
}

func (tl *TokenLedger) formatTextLocked() string {
	var buf strings.Builder
	nowStr := time.Now().Format(time.RFC3339)
	buf.WriteString("# MI50 API TOKEN LEDGER | Updated: " + nowStr + "\n")
	buf.WriteString("# API_KEY | TEN_GHI_CHU | INPUT_TOKEN | CACHE_TOKEN | OUTPUT_TOKEN | TONG_DA_DUNG | GIOI_HAN_TOKEN | TRANG_THAI | CAP_NHAT\n")
	for _, k := range tl.order {
		e, ok := tl.entries[k]
		if !ok {
			continue
		}
		st := "active"
		if !e.Enabled {
			st = "paused"
		}
		buf.WriteString(fmt.Sprintf("%s | %s | %d | %d | %d | %d | %d | %s | %s\n",
			e.Key, e.Note, e.InputTokens, e.CacheTokens, e.OutputTokens, e.TotalTokens, e.TokenLimit, st, e.UpdatedAt))
	}
	return buf.String()
}

func (tl *TokenLedger) saveLocked() error {
	dir := filepath.Dir(tl.filePath)
	if dir != "" && dir != "." {
		_ = os.MkdirAll(dir, 0755)
	}
	content := tl.formatTextLocked()
	tmp := tl.filePath + ".tmp"
	if err := os.WriteFile(tmp, []byte(content), 0600); err != nil {
		return err
	}
	if err := os.Rename(tmp, tl.filePath); err != nil {
		return err
	}
	tl.modTimeNano, tl.fileSize = tl.statSig()
	return nil
}

func (tl *TokenLedger) ExportText() string {
	tl.mu.Lock()
	defer tl.mu.Unlock()
	tl.syncIfChangedLocked()
	return tl.formatTextLocked()
}

func (tl *TokenLedger) FilePath() string {
	return tl.filePath
}

func (tl *TokenLedger) Get(key string) (TokenEntry, bool) {
	tl.mu.Lock()
	defer tl.mu.Unlock()
	tl.syncIfChangedLocked()
	e, ok := tl.entries[strings.TrimSpace(key)]
	if !ok {
		return TokenEntry{}, false
	}
	return *e, true
}

func (tl *TokenLedger) List(onlyKey string) []TokenEntry {
	tl.mu.Lock()
	defer tl.mu.Unlock()
	tl.syncIfChangedLocked()
	if onlyKey != "" {
		if e, ok := tl.entries[onlyKey]; ok {
			return []TokenEntry{*e}
		}
		return []TokenEntry{}
	}
	out := make([]TokenEntry, 0, len(tl.order))
	for _, k := range tl.order {
		if e, ok := tl.entries[k]; ok {
			out = append(out, *e)
		}
	}
	sort.SliceStable(out, func(i, j int) bool {
		return i < j
	})
	return out
}

func (tl *TokenLedger) Create(customKey, note string, limit int64) (TokenEntry, error) {
	tl.mu.Lock()
	defer tl.mu.Unlock()
	tl.syncIfChangedLocked()
	k := sanitizeField(customKey)
	if k == "" {
		k = generateAPIKey()
	}
	if _, exists := tl.entries[k]; exists {
		return TokenEntry{}, fmt.Errorf("API Key '%s' da ton tai", k)
	}
	n := sanitizeField(note)
	if n == "" {
		n = "Tai khoan con"
	}
	if limit < 0 {
		limit = 0
	}
	e := &TokenEntry{
		Key:        k,
		Note:       n,
		TokenLimit: limit,
		Enabled:    true,
		UpdatedAt:  time.Now().Format("2006-01-02 15:04:05"),
	}
	tl.entries[k] = e
	tl.order = append(tl.order, k)
	_ = tl.saveLocked()
	return *e, nil
}

func (tl *TokenLedger) Update(key string, note *string, limit *int64, enabled *bool, resetUsage bool) (TokenEntry, error) {
	tl.mu.Lock()
	defer tl.mu.Unlock()
	tl.syncIfChangedLocked()
	e, ok := tl.entries[strings.TrimSpace(key)]
	if !ok {
		return TokenEntry{}, fmt.Errorf("Khong tim thay API Key")
	}
	if note != nil {
		if sn := sanitizeField(*note); sn != "" {
			e.Note = sn
		}
	}
	if limit != nil {
		if *limit < 0 {
			e.TokenLimit = 0
		} else {
			e.TokenLimit = *limit
		}
	}
	if enabled != nil {
		e.Enabled = *enabled
	}
	if resetUsage {
		e.InputTokens = 0
		e.CacheTokens = 0
		e.OutputTokens = 0
		e.TotalTokens = 0
	}
	e.UpdatedAt = time.Now().Format("2006-01-02 15:04:05")
	_ = tl.saveLocked()
	return *e, nil
}

func (tl *TokenLedger) Delete(key string) bool {
	tl.mu.Lock()
	defer tl.mu.Unlock()
	tl.syncIfChangedLocked()
	k := strings.TrimSpace(key)
	if _, ok := tl.entries[k]; !ok {
		return false
	}
	delete(tl.entries, k)
	next := make([]string, 0, len(tl.order))
	for _, x := range tl.order {
		if x != k {
			next = append(next, x)
		}
	}
	tl.order = next
	_ = tl.saveLocked()
	return true
}

// CheckAllowed kiem tra xem API Key con con hieu luc va chua vuot gioi han token hay khong.
func (tl *TokenLedger) CheckAllowed(key string) (int, string) {
	if key == "" {
		return 0, ""
	}
	tl.mu.Lock()
	defer tl.mu.Unlock()
	tl.syncIfChangedLocked()
	e, ok := tl.entries[key]
	if !ok {
		return 0, ""
	}
	if !e.Enabled {
		return http.StatusForbidden, fmt.Sprintf("API Key (%s) da bi tam khoa boi Admin.", e.Note)
	}
	if e.TokenLimit > 0 && e.TotalTokens >= e.TokenLimit {
		return http.StatusTooManyRequests, fmt.Sprintf("API Key (%s) da vuot gioi han %d / %d token.", e.Note, e.TotalTokens, e.TokenLimit)
	}
	return 0, ""
}

func (tl *TokenLedger) AddUsage(key string, inTok, cacheTok, outTok int64) {
	if key == "" || (inTok <= 0 && cacheTok <= 0 && outTok <= 0) {
		return
	}
	tl.mu.Lock()
	defer tl.mu.Unlock()
	tl.syncIfChangedLocked()
	e, ok := tl.entries[key]
	if !ok {
		return
	}
	if inTok > 0 {
		e.InputTokens += inTok
	}
	if cacheTok > 0 {
		e.CacheTokens += cacheTok
	}
	if outTok > 0 {
		e.OutputTokens += outTok
	}
	e.TotalTokens = e.InputTokens + e.CacheTokens + e.OutputTokens
	e.UpdatedAt = time.Now().Format("2006-01-02 15:04:05")
	_ = tl.saveLocked()
}

func jsonInt64(v any) (int64, bool) {
	switch x := v.(type) {
	case float64:
		return int64(x), true
	case int64:
		return x, true
	case int:
		return int64(x), true
	case json.Number:
		n, err := x.Int64()
		return n, err == nil
	}
	return 0, false
}

func extractUsageFromObj(obj map[string]any) (inTok, cacheTok, outTok int64, ok bool) {
	tim, _ := obj["timings"].(map[string]any)
	usg, _ := obj["usage"].(map[string]any)
	if tim == nil && usg == nil {
		return 0, 0, 0, false
	}

	var hasPromptN, hasCacheN bool
	var promptN int64
	if tim != nil {
		if v, exists := jsonInt64(tim["cache_n"]); exists && v >= 0 {
			cacheTok = v
			hasCacheN = true
		}
		if v, exists := jsonInt64(tim["prompt_n"]); exists && v >= 0 {
			promptN = v
			hasPromptN = true
		}
		if v, exists := jsonInt64(tim["predicted_n"]); exists && v > 0 {
			outTok = v
		}
	}
	if usg != nil {
		if !hasCacheN {
			if pd, exists := usg["prompt_tokens_details"].(map[string]any); exists {
				if v, okC := jsonInt64(pd["cached_tokens"]); okC && v >= 0 {
					cacheTok = v
				}
			}
		}
		if v, exists := jsonInt64(usg["completion_tokens"]); exists && v > 0 {
			outTok = v
		}
		if hasPromptN {
			inTok = promptN
		} else if pTot, exists := jsonInt64(usg["prompt_tokens"]); exists && pTot >= 0 {
			if pTot >= cacheTok {
				inTok = pTot - cacheTok
			} else {
				inTok = pTot
			}
		}
	} else if hasPromptN {
		inTok = promptN
	}

	return inTok, cacheTok, outTok, (inTok > 0 || cacheTok > 0 || outTok > 0)
}

// usageMeterWriter bat dong SSE hoac JSON response va tu dong cong token cho API key khi ket thuc request.
type usageMeterWriter struct {
	w          http.ResponseWriter
	flusher    http.Flusher
	ledger     *TokenLedger
	apiKey     string
	statusCode int
	sseLineBuf bytes.Buffer
	rawBodyBuf bytes.Buffer
	lastIn     int64
	lastCache  int64
	lastOut    int64
	hasUsage   bool
}

func newUsageMeterWriter(w http.ResponseWriter, ledger *TokenLedger, apiKey string) *usageMeterWriter {
	fl, _ := w.(http.Flusher)
	return &usageMeterWriter{
		w:          w,
		flusher:    fl,
		ledger:     ledger,
		apiKey:     apiKey,
		statusCode: http.StatusOK,
	}
}

func (um *usageMeterWriter) Header() http.Header { return um.w.Header() }

func (um *usageMeterWriter) WriteHeader(code int) {
	um.statusCode = code
	um.w.WriteHeader(code)
}

func (um *usageMeterWriter) Flush() {
	if um.flusher != nil {
		um.flusher.Flush()
	}
}

func (um *usageMeterWriter) scanLine(ln []byte) {
	s := bytes.TrimSpace(ln)
	if !bytes.HasPrefix(s, []byte("data:")) {
		return
	}
	payload := bytes.TrimSpace(s[5:])
	if len(payload) == 0 || bytes.Equal(payload, []byte("[DONE]")) {
		return
	}
	if !bytes.Contains(payload, []byte(`"usage"`)) && !bytes.Contains(payload, []byte(`"timings"`)) {
		return
	}
	var obj map[string]any
	if err := json.Unmarshal(payload, &obj); err != nil {
		return
	}
	if inT, caT, outT, ok := extractUsageFromObj(obj); ok {
		um.lastIn, um.lastCache, um.lastOut, um.hasUsage = inT, caT, outT, true
	}
}

func (um *usageMeterWriter) Write(p []byte) (int, error) {
	n, err := um.w.Write(p)
	if n > 0 && um.ledger != nil && um.apiKey != "" && um.statusCode < 400 {
		chunk := p[:n]
		ct := strings.ToLower(um.w.Header().Get("Content-Type"))
		if strings.Contains(ct, "text/event-stream") {
			um.sseLineBuf.Write(chunk)
			for {
				b := um.sseLineBuf.Bytes()
				idx := bytes.IndexByte(b, '\n')
				if idx < 0 {
					break
				}
				um.scanLine(b[:idx])
				um.sseLineBuf.Next(idx + 1)
			}
		} else if um.rawBodyBuf.Len() < 1024*1024 {
			um.rawBodyBuf.Write(chunk)
		}
	}
	return n, err
}

func (um *usageMeterWriter) Finish() {
	if um.ledger == nil || um.apiKey == "" || um.statusCode >= 400 {
		return
	}
	if um.sseLineBuf.Len() > 0 {
		um.scanLine(um.sseLineBuf.Bytes())
		um.sseLineBuf.Reset()
	}
	if !um.hasUsage && um.rawBodyBuf.Len() > 0 {
		raw := bytes.TrimSpace(um.rawBodyBuf.Bytes())
		if bytes.Contains(raw, []byte(`"usage"`)) || bytes.Contains(raw, []byte(`"timings"`)) {
			var obj map[string]any
			if json.Unmarshal(raw, &obj) == nil {
				if inT, caT, outT, ok := extractUsageFromObj(obj); ok {
					um.lastIn, um.lastCache, um.lastOut, um.hasUsage = inT, caT, outT, true
				}
			}
		}
	}
	if um.hasUsage {
		um.ledger.AddUsage(um.apiKey, um.lastIn, um.lastCache, um.lastOut)
	}
}

// handleLedgerAPI xu ly /api/tokens* va /api/whoami chung cho ca go_edge va go_gateway.
func handleLedgerAPI(w http.ResponseWriter, r *http.Request, ledger *TokenLedger, role, ownerKey string) bool {
	p := strings.TrimRight(r.URL.Path, "/")
	switch p {
	case "/api/whoami":
		if role == "" {
			writeJSON(w, http.StatusUnauthorized, map[string]any{"ok": false, "error": "Unauthorized"})
			return true
		}
		note := "Admin"
		if role == "user" {
			if e, ok := ledger.Get(ownerKey); ok {
				note = e.Note
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":      true,
			"role":    role,
			"note":    note,
			"api_key": ownerKey,
		})
		return true

	case "/api/tokens":
		if role == "" {
			writeJSON(w, http.StatusUnauthorized, map[string]any{"error": "Unauthorized"})
			return true
		}
		filterKey := ""
		if role != "admin" {
			filterKey = ownerKey
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":          true,
			"role":        role,
			"ledger_file": ledger.FilePath(),
			"keys":        ledger.List(filterKey),
		})
		return true

	case "/api/tokens/export.txt":
		if role != "admin" {
			writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "error": "Chi tai khoan Admin moi duoc tai file .txt"})
			return true
		}
		txt := ledger.ExportText()
		setCORS(w)
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		w.Header().Set("Content-Disposition", `attachment; filename="mi50_api_tokens.txt"`)
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, txt)
		return true

	case "/api/tokens/create":
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "Method not allowed"})
			return true
		}
		if role != "admin" {
			writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "error": "Chi Admin moi co quyen tao API Key"})
			return true
		}
		var req struct {
			Key        string `json:"key"`
			Note       string `json:"note"`
			TokenLimit int64  `json:"token_limit"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "JSON khong hop le"})
			return true
		}
		e, err := ledger.Create(req.Key, req.Note, req.TokenLimit)
		if err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return true
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "entry": e, "message": "Da tao API Key & luu vao file .txt"})
		return true

	case "/api/tokens/update":
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "Method not allowed"})
			return true
		}
		if role != "admin" {
			writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "error": "Chi Admin moi co quyen sua API Key"})
			return true
		}
		var req struct {
			Key        string  `json:"key"`
			Note       *string `json:"note"`
			TokenLimit *int64  `json:"token_limit"`
			Enabled    *bool   `json:"enabled"`
			ResetUsage bool    `json:"reset_usage"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "JSON khong hop le"})
			return true
		}
		e, err := ledger.Update(req.Key, req.Note, req.TokenLimit, req.Enabled, req.ResetUsage)
		if err != nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": err.Error()})
			return true
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "entry": e, "message": "Da cap nhat API Key & luu file .txt"})
		return true

	case "/api/tokens/delete":
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "Method not allowed"})
			return true
		}
		if role != "admin" {
			writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "error": "Chi Admin moi co quyen xoa API Key"})
			return true
		}
		var req struct {
			Key string `json:"key"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "JSON khong hop le"})
			return true
		}
		if !ledger.Delete(req.Key) {
			writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": "Khong tim thay API Key"})
			return true
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "message": "Da xoa API Key & cap nhat file .txt"})
		return true
	}
	return false
}
