package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"flag"
	"io"
	"log"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type secretState struct {
	mu        sync.Mutex
	adminPass string
	apiKey    string
	lastMtime time.Time
}

type keySession struct {
	Key string
	Exp time.Time
}

var (
	secrets      = &secretState{}
	acDB         = NewAccountDB("")
	loginLimiter = NewLoginLimiter()
	tokenLedger  *TokenLedger
	keySessMu    sync.Mutex
	keySessions  = map[string]keySession{}
	rulesCache   struct {
		mu      sync.RWMutex
		modTime time.Time
		content string
	}
	httpCli = &http.Client{
		Transport: &http.Transport{
			MaxIdleConns:        128,
			MaxIdleConnsPerHost: 64,
			IdleConnTimeout:     90 * time.Second,
			DisableCompression:  true,
		},
	}
	llamaCli = &http.Client{
		Transport: &http.Transport{
			MaxIdleConns:        32,
			MaxIdleConnsPerHost: 16,
			IdleConnTimeout:     2 * time.Second,
			DisableCompression:  true,
		},
	}
	ramStore = newRamStreamStore()
)

const maxChatBodyBytes = 64 * 1024 * 1024

func (s *secretState) load() (string, string) {
	home, _ := os.UserHomeDir()
	envPath := os.Getenv("MI50_HUB_SECRETS_FILE")
	if envPath == "" {
		envPath = filepath.Join(home, ".mi50_hub_secrets.env")
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.adminPass == "" {
		s.adminPass = strings.TrimSpace(os.Getenv("HUB_ADMIN_PASS"))
	}
	if s.apiKey == "" {
		s.apiKey = strings.TrimSpace(os.Getenv("HUB_API_KEY"))
	}
	if fi, err := os.Stat(envPath); err == nil && fi.ModTime().After(s.lastMtime) {
		if f, err := os.Open(envPath); err == nil {
			sc := bufio.NewScanner(f)
			for sc.Scan() {
				ln := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(sc.Text()), "export "))
				parts := strings.SplitN(ln, "=", 2)
				if len(parts) != 2 {
					continue
				}
				k := strings.TrimSpace(parts[0])
				v := strings.Trim(strings.TrimSpace(parts[1]), `"'`)
				if k == "HUB_ADMIN_PASS" && v != "" {
					s.adminPass = v
				} else if k == "HUB_API_KEY" && v != "" {
					s.apiKey = v
				}
			}
			f.Close()
			s.lastMtime = fi.ModTime()
		}
	}
	return s.adminPass, s.apiKey
}

func setCORS(w http.ResponseWriter) {
	w.Header().Set("Access-Control-Allow-Origin", "*")
	w.Header().Set("Access-Control-Allow-Headers", "Content-Type, Authorization, X-MI50-CodeMode, X-MI50-CodeMode-Strategy, X-MI50-Job-Id, X-MI50-AutoCont")
	w.Header().Set("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	setCORS(w)
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func resolveCallerAuth(r *http.Request, pyBase string) (string, string) {
	adm, key := secrets.load()
	isOpenAI := strings.HasPrefix(strings.TrimRight(r.URL.Path, "/"), "/v1")
	auth := strings.TrimSpace(r.Header.Get("Authorization"))
	if strings.HasPrefix(auth, "Bearer ") {
		tok := strings.TrimSpace(strings.TrimPrefix(auth, "Bearer "))
		if tok != "" {
			if tokenLedger != nil {
				if e, ok := tokenLedger.Get(tok); ok && e.Enabled {
					return "user", e.Key
				}
				if _, ok := tokenLedger.Get(tok); ok {
					return "user", tok
				}
			}
			// Chi cho phep admin secret tren API quan tri (/api/hub/*), KHONG cho bypass /v1/* neu chua tao API Key
			if !isOpenAI && ((key != "" && hmac.Equal([]byte(tok), []byte(key))) || (adm != "" && hmac.Equal([]byte(tok), []byte(adm)))) {
				return "admin", ""
			}
			if isOpenAI {
				return "", ""
			}
		}
	}
	if ck, err := r.Cookie("mi50_key_sess"); err == nil && ck.Value != "" && tokenLedger != nil {
		keySessMu.Lock()
		ks, ok := keySessions[ck.Value]
		if ok && time.Now().After(ks.Exp) {
			delete(keySessions, ck.Value)
			ok = false
		}
		keySessMu.Unlock()
		if ok {
			if _, exists := tokenLedger.Get(ks.Key); exists {
				return "user", ks.Key
			}
		}
	}
	if r.Header.Get("Cookie") == "" && auth == "" {
		return "", ""
	}
	req, err := http.NewRequestWithContext(r.Context(), http.MethodGet, pyBase+"/api/hub/check_auth", nil)
	if err != nil {
		return "", ""
	}
	if ck := r.Header.Get("Cookie"); ck != "" {
		req.Header.Set("Cookie", ck)
	}
	if auth != "" {
		req.Header.Set("Authorization", auth)
	}
	resp, err := httpCli.Do(req)
	if err != nil {
		return "", ""
	}
	resp.Body.Close()
	if resp.StatusCode == http.StatusOK {
		return "admin", ""
	}
	return "", ""
}

func randHex8() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func issueChildCookie(w http.ResponseWriter, apiKey string) {
	b := make([]byte, 24)
	_, _ = rand.Read(b)
	tok := hex.EncodeToString(b)
	keySessMu.Lock()
	keySessions[tok] = keySession{Key: apiKey, Exp: time.Now().Add(7 * 24 * time.Hour)}
	keySessMu.Unlock()
	http.SetCookie(w, &http.Cookie{
		Name:     "mi50_key_sess",
		Value:    tok,
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		MaxAge:   7 * 86400,
	})
}

func forwardToPy(w http.ResponseWriter, r *http.Request, pyProxy *httputil.ReverseProxy, ownerKey string) {
	p := strings.TrimRight(r.URL.Path, "/")
	if ownerKey != "" && strings.HasPrefix(p, "/v1") {
		r = r.Clone(r.Context())
		r.Header.Set("Authorization", "Bearer "+ownerKey)
	} else {
		_, key := secrets.load()
		if key != "" && r.Header.Get("Authorization") == "" {
			r = r.Clone(r.Context())
			r.Header.Set("Authorization", "Bearer "+key)
		}
	}
	pyProxy.ServeHTTP(w, r)
}

func edgeClientIP(r *http.Request) string {
	if cf := strings.TrimSpace(r.Header.Get("CF-Connecting-IP")); cf != "" {
		return cf
	}
	if xf := strings.TrimSpace(r.Header.Get("X-Forwarded-For")); xf != "" {
		return strings.TrimSpace(strings.Split(xf, ",")[0])
	}
	return strings.Split(r.RemoteAddr, ":")[0]
}

func doLlamaChatPost(r *http.Request, llamaBase string, outBody []byte) (*http.Response, error) {
	var lastErr error
	backoffs := []time.Duration{50 * time.Millisecond, 200 * time.Millisecond, 500 * time.Millisecond}
	for attempt := 0; attempt < 3; attempt++ {
		if r.Context().Err() != nil {
			return nil, r.Context().Err()
		}
		upReq, err := http.NewRequestWithContext(r.Context(), http.MethodPost, llamaBase+"/v1/chat/completions", bytes.NewReader(outBody))
		if err != nil {
			return nil, err
		}
		upReq.Header.Set("Content-Type", "application/json")
		resp, err := llamaCli.Do(upReq)
		if err == nil {
			if (resp.StatusCode == http.StatusBadGateway || resp.StatusCode == http.StatusServiceUnavailable || resp.StatusCode == http.StatusGatewayTimeout) && attempt < 2 && r.Context().Err() == nil {
				_ = resp.Body.Close()
				time.Sleep(backoffs[attempt])
				continue
			}
			return resp, nil
		}
		lastErr = err
		if attempt < 2 && r.Context().Err() == nil {
			time.Sleep(backoffs[attempt])
		}
	}
	return nil, lastErr
}

func shouldRouteCodeMode(r *http.Request, modelName string, payload map[string]any) bool {
	if r != nil {
		hdr := strings.ToLower(strings.TrimSpace(r.Header.Get("X-MI50-CodeMode")))
		if hdr == "off" || hdr == "0" || hdr == "false" {
			return false
		}
		if hdr == "on" || hdr == "1" || hdr == "true" {
			return true
		}
	}
	if strings.EqualFold(strings.TrimSpace(modelName), "local-gguf-codemode") {
		return true
	}
	// Never hijack requests that already carry caller-defined tools (e.g. DeepSeek Harness)
	if payload != nil {
		if ts, ok := payload["tools"].([]any); ok && len(ts) > 0 {
			return false
		}
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return false
	}
	cfgPath := filepath.Join(home, ".mi50_codemode_config.json")
	cfgRaw, err := os.ReadFile(cfgPath)
	if err != nil {
		return false
	}
	var cfg struct {
		Enabled bool   `json:"enabled"`
		Mode    string `json:"mode"`
	}
	if err := json.Unmarshal(cfgRaw, &cfg); err != nil || !cfg.Enabled || strings.ToLower(strings.TrimSpace(cfg.Mode)) != "auto" {
		return false
	}
	svcPath := filepath.Join(home, ".mi50_codemode_services.json")
	svcRaw, err := os.ReadFile(svcPath)
	if err != nil {
		return false
	}
	var svcDoc struct {
		Services map[string]struct {
			Enabled  *bool    `json:"enabled"`
			Keywords []string `json:"keywords"`
		} `json:"services"`
	}
	if err := json.Unmarshal(svcRaw, &svcDoc); err != nil || len(svcDoc.Services) == 0 {
		return false
	}
	msgs, _ := payload["messages"].([]any)
	var lastUser strings.Builder
	for i := len(msgs) - 1; i >= 0; i-- {
		m, ok := msgs[i].(map[string]any)
		if !ok {
			continue
		}
		if role, _ := m["role"].(string); role == "user" {
			if txt, ok := m["content"].(string); ok {
				lastUser.WriteString(strings.ToLower(txt))
			}
			break
		}
	}
	q := lastUser.String()
	if q == "" {
		return false
	}
	for name, sc := range svcDoc.Services {
		if sc.Enabled != nil && !*sc.Enabled {
			continue
		}
		nm := strings.ToLower(strings.TrimSpace(name))
		if len(nm) >= 3 && strings.Contains(q, nm) {
			return true
		}
		for _, kw := range sc.Keywords {
			k := strings.ToLower(strings.TrimSpace(kw))
			if len(k) >= 3 && strings.Contains(q, k) {
				return true
			}
		}
	}
	return false
}

func getCachedActiveRules() string {
	home, _ := os.UserHomeDir()
	fpath := filepath.Join(home, ".mi50_active_rules.md")
	st, err := os.Stat(fpath)
	if err != nil || st.Size() == 0 {
		rulesCache.mu.Lock()
		rulesCache.content = ""
		rulesCache.modTime = time.Time{}
		rulesCache.mu.Unlock()
		return ""
	}
	rulesCache.mu.RLock()
	if st.ModTime().Equal(rulesCache.modTime) {
		c := rulesCache.content
		rulesCache.mu.RUnlock()
		return c
	}
	rulesCache.mu.RUnlock()

	raw, err := os.ReadFile(fpath)
	if err != nil {
		return ""
	}
	txt := strings.TrimSpace(string(raw))
	rulesCache.mu.Lock()
	rulesCache.content = txt
	rulesCache.modTime = st.ModTime()
	rulesCache.mu.Unlock()
	return txt
}

func injectActiveModelRules(payload map[string]any) {
	rulesTxt := getCachedActiveRules()
	if rulesTxt == "" {
		return
	}
	msgs, ok := payload["messages"].([]any)
	if !ok {
		return
	}
	if len(msgs) > 0 {
		if m0, ok := msgs[0].(map[string]any); ok {
			if role, _ := m0["role"].(string); role == "system" {
				if existing, _ := m0["content"].(string); existing != "" {
					if !strings.Contains(existing, rulesTxt) {
						m0["content"] = rulesTxt + "\n\n---\n\n" + existing
					}
				} else {
					m0["content"] = rulesTxt
				}
				return
			}
		}
	}
	sysMsg := map[string]any{"role": "system", "content": rulesTxt}
	payload["messages"] = append([]any{sysMsg}, msgs...)
}

func handleDirectChat(w http.ResponseWriter, r *http.Request, llamaBase, pyBase string, pyProxy *httputil.ReverseProxy) {
	startedAt := time.Now()
	if !acDB.IsInitialized() {
		writeJSON(w, http.StatusUnauthorized, map[string]any{"error": map[string]any{"message": "He thong chua khoi tao tai khoan (ac.db). Hay truy cap giao dien Web de tao tai khoan quan tri lan dau.", "type": "setup_required"}})
		return
	}
	role, ownerKey := resolveCallerAuth(r, pyBase)
	if role == "" || ownerKey == "" {
		writeJSON(w, http.StatusUnauthorized, map[string]any{"error": map[string]any{"message": "Bat buoc su dung API Key da khai bao trong Danh sach API Key (.txt)!", "type": "invalid_api_key"}})
		return
	}
	if tokenLedger != nil {
		if code, msg := tokenLedger.CheckAllowed(ownerKey); code != 0 {
			writeJSON(w, code, map[string]any{"error": map[string]any{"message": msg, "type": "token_limit_or_disabled"}})
			return
		}
	}

	rawBody, err := io.ReadAll(io.LimitReader(r.Body, maxChatBodyBytes+1))
	if err != nil {
		log.Printf("[EDGE] chat body read error (%s): %v", edgeClientIP(r), err)
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": "Invalid request body"})
		return
	}
	if int64(len(rawBody)) > maxChatBodyBytes {
		log.Printf("[EDGE] chat body too large (%d bytes, %s)", len(rawBody), edgeClientIP(r))
		writeJSON(w, http.StatusRequestEntityTooLarge, map[string]any{"error": map[string]any{"message": "Request vuot qua gioi han 64MB.", "type": "payload_too_large"}})
		return
	}

	mw := newUsageMeterWriter(w, tokenLedger, ownerKey)
	defer mw.Finish()

	var payload map[string]any
	if err := json.Unmarshal(rawBody, &payload); err != nil {
		r.Body = io.NopCloser(bytes.NewReader(rawBody))
		if role == "user" {
			forwardToPy(mw, r, pyProxy, ownerKey)
		} else {
			pyProxy.ServeHTTP(mw, r)
		}
		return
	}

	wantStream, _ := payload["stream"].(bool)
	modelName, _ := payload["model"].(string)
	if modelName == "" {
		modelName = "local-model"
	}

	// Code Mode smart route:
	// - Explicit ON: model == "local-gguf-codemode" OR header X-MI50-CodeMode: on
	// - Explicit OFF: header X-MI50-CodeMode: off
	// - Auto mode (~/.mi50_codemode_config.json mode="auto"): chi kich hoat khi request KHONG co tools rieng
	//   (bao ve DeepSeek Harness!) va noi dung khop ten service dang bat trong ~/.mi50_codemode_services.json.
	if shouldRouteCodeMode(r, modelName, payload) {
		cmURL := strings.TrimSpace(os.Getenv("MI50_CODEMODE_URL"))
		if cmURL == "" {
			cmURL = "http://127.0.0.1:8091"
		}
		var resp *http.Response
		var err error
		cmBackoffs := []time.Duration{100 * time.Millisecond, 300 * time.Millisecond, 700 * time.Millisecond}
		for attempt := 0; attempt < 3; attempt++ {
			if r.Context().Err() != nil {
				err = r.Context().Err()
				break
			}
			upReq, reqErr := http.NewRequestWithContext(r.Context(), http.MethodPost, strings.TrimRight(cmURL, "/")+"/v1/chat/completions", bytes.NewReader(rawBody))
			if reqErr != nil {
				writeJSON(mw, http.StatusInternalServerError, map[string]any{"error": map[string]any{"message": reqErr.Error(), "type": "codemode_error"}})
				return
			}
			upReq.Header.Set("Content-Type", "application/json")
			if strat := strings.TrimSpace(r.Header.Get("X-MI50-CodeMode-Strategy")); strat != "" {
				upReq.Header.Set("X-MI50-CodeMode-Strategy", strat)
			}
			resp, err = llamaCli.Do(upReq)
			if err == nil {
				if (resp.StatusCode == http.StatusBadGateway || resp.StatusCode == http.StatusServiceUnavailable || resp.StatusCode == http.StatusGatewayTimeout) && attempt < 2 && r.Context().Err() == nil {
					_ = resp.Body.Close()
					time.Sleep(cmBackoffs[attempt])
					continue
				}
				break
			}
			if attempt < 2 && r.Context().Err() == nil {
				time.Sleep(cmBackoffs[attempt])
			}
		}
		if err != nil {
			writeJSON(mw, http.StatusServiceUnavailable, map[string]any{"error": map[string]any{"message": "MI50 Code Mode (:8091) chua bat. Chay: bash ~/Run_LLM_ON_MI50/MI50_CodeMode/install_codemode.sh", "type": "codemode_unavailable"}})
			return
		}
		defer resp.Body.Close()
		setCORS(mw)
		if ct := resp.Header.Get("Content-Type"); ct != "" {
			mw.Header().Set("Content-Type", ct)
		} else if wantStream {
			mw.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
		} else {
			mw.Header().Set("Content-Type", "application/json; charset=utf-8")
		}
		if wantStream {
			mw.Header().Set("Cache-Control", "no-cache")
			mw.Header().Set("X-Accel-Buffering", "no")
		}
		mw.WriteHeader(resp.StatusCode)
		if wantStream {
			buf := make([]byte, 4096)
			for {
				n, rerr := resp.Body.Read(buf)
				if n > 0 {
					_, _ = mw.Write(buf[:n])
					mw.Flush()
				}
				if rerr != nil {
					break
				}
			}
			return
		}
		_, _ = io.Copy(mw, resp.Body)
		return
	}

	if wantStream {
		payload["stream"] = true
		sOpts, _ := payload["stream_options"].(map[string]any)
		if sOpts == nil {
			sOpts = map[string]any{}
		}
		sOpts["include_usage"] = true
		payload["stream_options"] = sOpts
	}
	injectActiveModelRules(payload)
	acCfg := loadAutoContConfig()
	if shouldBypassAutoCont(r) {
		acCfg.Enabled = false
	}
	outBody, _ := json.Marshal(payload)

	if !wantStream {
		if acCfg.Enabled && acCfg.AutoCompact {
			maybeCompactPayload(r.Context(), llamaBase, payload, acCfg, 0)
		}
		st, ct, rawResp, err := runAutoContinueNonStream(r.Context(), llamaBase, payload, acCfg)
		if err != nil {
			log.Printf("[EDGE] llama dial/post error (%s, stream=false, body=%dB): %v", edgeClientIP(r), len(outBody), err)
			writeJSON(mw, http.StatusServiceUnavailable, map[string]any{
				"error": map[string]any{
					"message": "Model AI (llama-server :1234) chua khoi dong hoac dang nap model. Hay vao Web chon Model -> Khoi dong!",
					"type":    "server_unavailable",
				},
			})
			return
		}
		if st >= 400 {
			log.Printf("[EDGE] llama HTTP %d (%s, stream=false, dt=%s)", st, edgeClientIP(r), time.Since(startedAt).Round(time.Millisecond))
		}
		setCORS(mw)
		if ct != "" {
			mw.Header().Set("Content-Type", ct)
		} else {
			mw.Header().Set("Content-Type", "application/json; charset=utf-8")
		}
		mw.WriteHeader(st)
		_, _ = mw.Write(rawResp)
		return
	}

	// Streaming path: decoupled RAM buffer producer so GPU generates at 100% continuous speed
	// with zero network backpressure, instant RAM replay/sync, and seamless Auto-Continue on max_tokens.
	fp := computeChatFingerprint(ownerKey, modelName, payload)
	reqJobID := strings.TrimSpace(r.Header.Get("X-MI50-Job-Id"))
	payloadCopy := make(map[string]any, len(payload))
	for k, v := range payload {
		payloadCopy[k] = v
	}
	job, reused := ramStore.FindOrCreate(reqJobID, fp, modelName, func(upCtx context.Context, j *ramStreamJob) {
		runLlamaAutoContStream(upCtx, llamaBase, payloadCopy, ramStore, j, acCfg)
	})
	if reused {
		log.Printf("[RAM-BUF] Harness/Client RAM sync HIT job=%s (%s, model=%s)", job.id, edgeClientIP(r), modelName)
	}
	streamRamJobToClient(r.Context(), mw, mw, ramStore, job, reused, 1500*time.Millisecond, ramStore.orphanGr)
}

func newPyReverseProxy(pyURL *url.URL) *httputil.ReverseProxy {
	pyProxy := httputil.NewSingleHostReverseProxy(pyURL)
	pyProxy.FlushInterval = -1
	pyProxy.Transport = httpCli.Transport
	pyProxy.ErrorHandler = func(w http.ResponseWriter, r *http.Request, err error) {
		log.Printf("[EDGE] pyProxy error %s %s (%s): %v", r.Method, r.URL.Path, edgeClientIP(r), err)
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{
			"error": map[string]any{
				"message": "Relay Hub (:8001) dang khoi dong hoac ban, vui long thu lai sau vai giay.",
				"type":    "backend_unavailable",
			},
		})
	}
	return pyProxy
}

func newEdgeMux(pyProxy *httputil.ReverseProxy, llamaAddr, pyAddr string) *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		pyOk := false
		hc := &http.Client{Timeout: 1200 * time.Millisecond}
		if resp, err := hc.Get(strings.TrimRight(pyAddr, "/") + "/health"); err == nil {
			_ = resp.Body.Close()
			pyOk = resp.StatusCode >= 200 && resp.StatusCode < 500
		}
		code := http.StatusOK
		st := "ok"
		if !pyOk {
			code = http.StatusServiceUnavailable
			st = "py_hub_down"
		}
		writeJSON(w, code, map[string]any{
			"ok":         pyOk,
			"status":     st,
			"py_hub_ok":  pyOk,
			"service":    "mi50-go-edge+relay-hub",
			"llama":      llamaAddr,
			"py_hub":     pyAddr,
			"ram_buffer": ramStore.Stats(),
		})
	})
	mux.HandleFunc("/login_key", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Redirect(w, r, "/login", http.StatusFound)
			return
		}
		if !acDB.IsInitialized() {
			http.Redirect(w, r, "/setup", http.StatusFound)
			return
		}
		cip := edgeClientIP(r)
		if ok, _, _ := loginLimiter.CheckAllowed(cip); !ok {
			http.Redirect(w, r, "/login?err=rate", http.StatusFound)
			return
		}
		_ = r.ParseForm()
		k := strings.TrimSpace(r.FormValue("api_key"))
		if k != "" {
			if e, ok := tokenLedger.Get(k); ok && e.Enabled {
				loginLimiter.RecordSuccess(cip)
				issueChildCookie(w, e.Key)
				http.Redirect(w, r, "/", http.StatusFound)
				return
			}
		}
		loginLimiter.RecordFailure(cip)
		http.Redirect(w, r, "/login?err=key", http.StatusFound)
	})
	mux.HandleFunc("/logout", func(w http.ResponseWriter, r *http.Request) {
		if ck, err := r.Cookie("mi50_key_sess"); err == nil && ck.Value != "" {
			keySessMu.Lock()
			delete(keySessions, ck.Value)
			keySessMu.Unlock()
		}
		http.SetCookie(w, &http.Cookie{Name: "mi50_key_sess", Value: "", Path: "/", MaxAge: -1})
		pyProxy.ServeHTTP(w, r)
	})
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodOptions {
			setCORS(w)
			w.WriteHeader(http.StatusNoContent)
			return
		}
		cleanPath := strings.TrimRight(r.URL.Path, "/")
		if cleanPath == "" {
			cleanPath = "/"
		}
		if cleanPath == "/" {
			if !acDB.IsInitialized() {
				pyProxy.ServeHTTP(w, r)
				return
			}
			if qk := strings.TrimSpace(r.URL.Query().Get("key")); qk != "" {
				if e, ok := tokenLedger.Get(qk); ok && e.Enabled {
					issueChildCookie(w, e.Key)
					http.Redirect(w, r, "/", http.StatusFound)
					return
				}
			}
		}

		role, ownerKey := resolveCallerAuth(r, strings.TrimRight(pyAddr, "/"))
		if cleanPath == "/api/whoami" || cleanPath == "/api/tokens" || strings.HasPrefix(cleanPath, "/api/tokens/") {
			handleLedgerAPI(w, r, tokenLedger, role, ownerKey)
			return
		}
		if r.Method == http.MethodPost && strings.HasSuffix(cleanPath, "/v1/chat/completions") {
			handleDirectChat(w, r, strings.TrimRight(llamaAddr, "/"), strings.TrimRight(pyAddr, "/"), pyProxy)
			return
		}
		if strings.HasSuffix(cleanPath, "/v1/models") {
			if !acDB.IsInitialized() || role == "" || ownerKey == "" {
				writeJSON(w, http.StatusUnauthorized, map[string]any{"error": map[string]any{"message": "Bat buoc su dung API Key da khai bao trong Danh sach API Key (.txt)!", "type": "invalid_api_key"}})
				return
			}
		}
		if role == "user" {
			if cleanPath == "/api/hub/command" || cleanPath == "/api/hub/change_password" || cleanPath == "/api/hub/cancel" {
				writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "error": "Tai khoan con khong co quyen dieu khien mo hinh hoac he thong"})
				return
			}
			forwardToPy(w, r, pyProxy, ownerKey)
			return
		}
		pyProxy.ServeHTTP(w, r)
	})
	return mux
}

func main() {
	listenAddr := flag.String("listen", "", "Listen address (default :8000 or $PORT)")
	pyAddr := flag.String("py", os.Getenv("PY_HUB_URL"), "Python Relay Hub URL (default http://127.0.0.1:8001)")
	llamaAddr := flag.String("llama", os.Getenv("LLAMA_URL"), "Local llama-server URL (default http://127.0.0.1:1234)")
	flag.Parse()

	if *listenAddr == "" {
		p := strings.TrimSpace(os.Getenv("PORT"))
		if p != "" {
			if !strings.HasPrefix(p, ":") {
				p = ":" + p
			}
			*listenAddr = p
		} else {
			*listenAddr = ":8000"
		}
	}
	if *pyAddr == "" {
		*pyAddr = "http://127.0.0.1:8001"
	}
	if *llamaAddr == "" {
		*llamaAddr = "http://127.0.0.1:1234"
	}

	pyURL, err := url.Parse(*pyAddr)
	if err != nil {
		log.Fatalf("Invalid py URL: %v", err)
	}
	pyProxy := newPyReverseProxy(pyURL)

	secrets.load()
	tokenLedger = NewTokenLedger("")

	mux := newEdgeMux(pyProxy, *llamaAddr, *pyAddr)

	srv := &http.Server{
		Addr:              *listenAddr,
		Handler:           mux,
		ReadHeaderTimeout: 30 * time.Second,
		WriteTimeout:      0,
		IdleTimeout:       0, // Avoid closing persistent sockets out from under cloudflared
	}
	log.Printf("[OK] MI50 Go+Python Hybrid Edge chay tai %s (SSE -> %s | Control -> %s)", *listenAddr, *llamaAddr, *pyAddr)
	log.Fatal(srv.ListenAndServe())
}
