package main

import (
	"bufio"
	"crypto/hmac"
	"crypto/rand"
	"embed"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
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

//go:embed web/index.html
var webFS embed.FS

type authConfig struct {
	Enabled bool
	User    string
	Pass    string
	APIKey  string
}

type failState struct {
	Count       int
	LockedUntil time.Time
}

type keySession struct {
	Key string
	Exp time.Time
}

var (
	authCfg     authConfig
	tokenLedger *TokenLedger
	sessions    = map[string]time.Time{}
	keySessions = map[string]keySession{}
	failMap     = map[string]failState{}
	authMu      sync.Mutex
	llamaURL, _ = url.Parse("http://127.0.0.1:1234")
	pyCtrlURL, _ = url.Parse("http://127.0.0.1:8001")
)

const loginHTML = `<!DOCTYPE html>
<html lang="vi"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dang nhap — MI50 AI Local Gateway</title>
<style>
  body{margin:0;background:#0f172a;color:#f1f5f9;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;}
  .box{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:24px;width:360px;}
  h2{margin:0 0 8px;color:#38bdf8;}
  label{display:block;font-size:13px;color:#94a3b8;margin:10px 0 4px;}
  input{width:100%;padding:9px;border-radius:8px;border:1px solid #334155;background:#0b1220;color:#fff;box-sizing:border-box;}
  button{width:100%;margin-top:16px;padding:10px;border:0;border-radius:8px;background:#0284c7;color:#fff;font-weight:700;cursor:pointer;}
  .err{color:#f87171;font-size:13px;margin-top:8px;}
  .hint{margin-top:14px;font-size:12px;color:#94a3b8;background:#0b1220;padding:10px;border-radius:8px;}
</style></head><body>
<div class="box">
  <h2>MI50 AI Local Gateway</h2>
  <div style="font-size:13px;color:#94a3b8;">Che do bao mat public (Cloudflare / Internet)</div>
  <form method="POST" action="/login">
    <label>Tai khoan:</label><input name="username" placeholder="Nhap tai khoan..." required>
    <label>Mat khau:</label><input name="password" type="password" placeholder="Nhap mat khau..." required>
    <button type="submit">Dang nhap</button>
    __ERR__
  </form>
  <div class="hint">Thong tin dang nhap duoc cau hinh trong <code>~/.mi50_gateway_auth.env</code> tren may Ubuntu.</div>
  <hr style="border:0;border-top:1px solid #334155;margin:16px 0;">
  <div style="font-size:13px;font-weight:700;color:#fde68a;margin-bottom:6px;">Tai khoan con (Dang nhap bang API Key)</div>
  <form method="POST" action="/login_key">
    <input name="api_key" placeholder="Dan API Key (sk-mi50-...) de xem token &amp; su dung..." required>
    <button type="submit" style="background:#16a34a;">Vao bang API Key</button>
  </form>
</div></body></html>`

func loadAuthConfig() authConfig {
	home, _ := os.UserHomeDir()
	envPath := os.Getenv("MI50_AUTH_ENV")
	if envPath == "" {
		envPath = filepath.Join(home, ".mi50_gateway_auth.env")
	}
	cfg := authConfig{
		User:   os.Getenv("HUB_ADMIN_USER"),
		Pass:   os.Getenv("HUB_ADMIN_PASS"),
		APIKey: os.Getenv("HUB_API_KEY"),
	}
	if f, err := os.Open(envPath); err == nil {
		defer f.Close()
		sc := bufio.NewScanner(f)
		for sc.Scan() {
			ln := strings.TrimSpace(sc.Text())
			if ln == "" || strings.HasPrefix(ln, "#") {
				continue
			}
			ln = strings.TrimPrefix(ln, "export ")
			parts := strings.SplitN(ln, "=", 2)
			if len(parts) != 2 {
				continue
			}
			k := strings.TrimSpace(parts[0])
			v := strings.Trim(strings.TrimSpace(parts[1]), `"'`)
			switch k {
			case "HUB_ADMIN_USER":
				cfg.User = v
			case "HUB_ADMIN_PASS":
				cfg.Pass = v
			case "HUB_API_KEY":
				cfg.APIKey = v
			}
		}
	}
	if cfg.User == "" {
		cfg.User = "admin"
	}
	if cfg.APIKey == "" {
		cfg.APIKey = cfg.Pass
	}
	cfg.Enabled = cfg.Pass != ""
	return cfg
}

func eqConst(a, b string) bool {
	return hmac.Equal([]byte(a), []byte(b))
}

func newToken() string {
	b := make([]byte, 24)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func issueChildCookie(w http.ResponseWriter, apiKey string) {
	tok := newToken()
	authMu.Lock()
	keySessions[tok] = keySession{Key: apiKey, Exp: time.Now().Add(7 * 24 * time.Hour)}
	authMu.Unlock()
	http.SetCookie(w, &http.Cookie{Name: "mi50_key_sess", Value: tok, Path: "/", HttpOnly: true, SameSite: http.SameSiteLaxMode, MaxAge: 7 * 86400})
}

func resolveAuth(r *http.Request) (string, string) {
	authHdr := strings.TrimSpace(r.Header.Get("Authorization"))
	if strings.HasPrefix(authHdr, "Bearer ") {
		tok := strings.TrimSpace(strings.TrimPrefix(authHdr, "Bearer "))
		if tok != "" {
			if authCfg.Enabled && (eqConst(tok, authCfg.APIKey) || eqConst(tok, authCfg.Pass)) {
				return "admin", ""
			}
			if tokenLedger != nil {
				if _, ok := tokenLedger.Get(tok); ok {
					return "user", tok
				}
			}
			if !authCfg.Enabled && !strings.HasPrefix(tok, "sk-mi50-") {
				return "admin", ""
			}
			return "", ""
		}
	}
	if ck, err := r.Cookie("mi50_key_sess"); err == nil && ck.Value != "" && tokenLedger != nil {
		authMu.Lock()
		ks, ok := keySessions[ck.Value]
		if ok && time.Now().After(ks.Exp) {
			delete(keySessions, ck.Value)
			ok = false
		}
		authMu.Unlock()
		if ok {
			if _, exists := tokenLedger.Get(ks.Key); exists {
				return "user", ks.Key
			}
		}
	}
	if !authCfg.Enabled {
		return "admin", ""
	}
	if c, err := r.Cookie("mi50_session"); err == nil && c.Value != "" {
		authMu.Lock()
		exp, ok := sessions[c.Value]
		if ok && time.Now().After(exp) {
			delete(sessions, c.Value)
			ok = false
		}
		authMu.Unlock()
		if ok {
			return "admin", ""
		}
	}
	return "", ""
}

func setCORS(w http.ResponseWriter) {
	w.Header().Set("Access-Control-Allow-Origin", "*")
	w.Header().Set("Access-Control-Allow-Headers", "Content-Type, Authorization")
	w.Header().Set("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	setCORS(w)
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func clientIP(r *http.Request) string {
	if cf := strings.TrimSpace(r.Header.Get("CF-Connecting-IP")); cf != "" {
		return cf
	}
	if xf := strings.TrimSpace(r.Header.Get("X-Forwarded-For")); xf != "" {
		return strings.TrimSpace(strings.Split(xf, ",")[0])
	}
	return strings.Split(r.RemoteAddr, ":")[0]
}

func handleLogin(w http.ResponseWriter, r *http.Request) {
	if !authCfg.Enabled {
		http.Redirect(w, r, "/", http.StatusFound)
		return
	}
	if r.Method == http.MethodGet {
		errHTML := ""
		if r.URL.Query().Get("err") == "key" {
			errHTML = `<div class="err">API Key khong hop le hoac da bi tam khoa!</div>`
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		_, _ = io.WriteString(w, strings.ReplaceAll(loginHTML, "__ERR__", errHTML))
		return
	}
	if r.Method != http.MethodPost {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}
	ip := clientIP(r)
	authMu.Lock()
	fs := failMap[ip]
	if time.Now().Before(fs.LockedUntil) {
		authMu.Unlock()
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = io.WriteString(w, strings.ReplaceAll(loginHTML, "__ERR__", `<div class="err">Nhap sai qua nhieu lan, hay thu lai sau 15 phut.</div>`))
		return
	}
	authMu.Unlock()

	_ = r.ParseForm()
	u := strings.TrimSpace(r.FormValue("username"))
	p := r.FormValue("password")
	if eqConst(u, authCfg.User) && eqConst(p, authCfg.Pass) {
		tok := newToken()
		authMu.Lock()
		delete(failMap, ip)
		sessions[tok] = time.Now().Add(7 * 24 * time.Hour)
		authMu.Unlock()
		http.SetCookie(w, &http.Cookie{Name: "mi50_session", Value: tok, Path: "/", HttpOnly: true, MaxAge: 7 * 86400})
		http.Redirect(w, r, "/", http.StatusFound)
		return
	}

	authMu.Lock()
	fs.Count++
	if fs.Count >= 5 {
		fs.LockedUntil = time.Now().Add(15 * time.Minute)
		fs.Count = 0
	}
	failMap[ip] = fs
	authMu.Unlock()
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.WriteHeader(http.StatusUnauthorized)
	_, _ = io.WriteString(w, strings.ReplaceAll(loginHTML, "__ERR__", `<div class="err">Sai tai khoan hoac mat khau!</div>`))
}

func makeReverseProxy(target *url.URL, stripPrefix string) *httputil.ReverseProxy {
	proxy := httputil.NewSingleHostReverseProxy(target)
	proxy.FlushInterval = -1 // Zero-latency SSE token streaming flush
	proxy.Transport = &http.Transport{
		MaxIdleConns:        128,
		MaxIdleConnsPerHost: 64,
		IdleConnTimeout:     90 * time.Second,
		DisableCompression:  true,
	}
	origDirector := proxy.Director
	proxy.Director = func(req *http.Request) {
		origDirector(req)
		if stripPrefix != "" && strings.HasPrefix(req.URL.Path, stripPrefix) {
			req.URL.Path = strings.TrimPrefix(req.URL.Path, stripPrefix)
			if !strings.HasPrefix(req.URL.Path, "/") {
				req.URL.Path = "/" + req.URL.Path
			}
		}
		req.Host = target.Host
	}
	proxy.ModifyResponse = func(resp *http.Response) error {
		resp.Header.Set("Access-Control-Allow-Origin", "*")
		resp.Header.Set("Access-Control-Allow-Headers", "Content-Type, Authorization")
		resp.Header.Set("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
		if strings.Contains(strings.ToLower(resp.Header.Get("Content-Type")), "text/event-stream") {
			resp.Header.Set("Cache-Control", "no-cache")
			resp.Header.Set("X-Accel-Buffering", "no")
		}
		return nil
	}
	proxy.ErrorHandler = func(w http.ResponseWriter, r *http.Request, err error) {
		writeJSON(w, http.StatusBadGateway, map[string]any{
			"error": map[string]any{
				"message": fmt.Sprintf("Backend %s chua san sang (%v)", target.Host, err),
				"type":    "backend_offline",
			},
		})
	}
	return proxy
}

func main() {
	listenAddr := flag.String("listen", os.Getenv("MI50_GATEWAY_LISTEN"), "Listen address (default :8000)")
	llamaAddr := flag.String("llama", os.Getenv("MI50_LLAMA_URL"), "Local llama-server URL (default http://127.0.0.1:1234)")
	ctrlAddr := flag.String("ctrl", os.Getenv("MI50_CTRL_URL"), "Python HW controller URL (default http://127.0.0.1:8001)")
	flag.Parse()

	if *listenAddr == "" {
		*listenAddr = ":8000"
	}
	if *llamaAddr != "" {
		if u, err := url.Parse(*llamaAddr); err == nil {
			llamaURL = u
		}
	}
	if *ctrlAddr != "" {
		if u, err := url.Parse(*ctrlAddr); err == nil {
			pyCtrlURL = u
		}
	}

	authCfg = loadAuthConfig()
	tokenLedger = NewTokenLedger("")
	indexBytes, err := webFS.ReadFile("web/index.html")
	if err != nil {
		log.Fatalf("embed index.html failed: %v", err)
	}

	llamaProxy := makeReverseProxy(llamaURL, "")
	ctrlProxy := makeReverseProxy(pyCtrlURL, "")

	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":           true,
			"service":      "mi50-go-gateway",
			"auth_enabled": authCfg.Enabled,
			"llama_target": llamaURL.String(),
			"ctrl_target":  pyCtrlURL.String(),
		})
	})
	mux.HandleFunc("/api/gateway/info", func(w http.ResponseWriter, r *http.Request) {
		role, ownerKey := resolveAuth(r)
		if role == "" {
			writeJSON(w, http.StatusUnauthorized, map[string]any{"error": "Unauthorized"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":           true,
			"engine":       "go+python",
			"auth_enabled": authCfg.Enabled,
			"auth_user":    authCfg.User,
			"role":         role,
			"api_key":      ownerKey,
		})
	})
	mux.HandleFunc("/login", handleLogin)
	mux.HandleFunc("/login_key", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Redirect(w, r, "/login", http.StatusFound)
			return
		}
		_ = r.ParseForm()
		k := strings.TrimSpace(r.FormValue("api_key"))
		if k != "" {
			if e, ok := tokenLedger.Get(k); ok && e.Enabled {
				issueChildCookie(w, e.Key)
				http.Redirect(w, r, "/", http.StatusFound)
				return
			}
		}
		http.Redirect(w, r, "/login?err=key", http.StatusFound)
	})
	mux.HandleFunc("/logout", func(w http.ResponseWriter, r *http.Request) {
		if ck, err := r.Cookie("mi50_key_sess"); err == nil && ck.Value != "" {
			authMu.Lock()
			delete(keySessions, ck.Value)
			authMu.Unlock()
		}
		http.SetCookie(w, &http.Cookie{Name: "mi50_session", Value: "", Path: "/", MaxAge: -1})
		http.SetCookie(w, &http.Cookie{Name: "mi50_key_sess", Value: "", Path: "/", MaxAge: -1})
		http.Redirect(w, r, "/login", http.StatusFound)
	})

	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		setCORS(w)
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		p := strings.TrimRight(r.URL.Path, "/")
		if p == "" {
			p = "/"
		}
		if p == "/" {
			if qk := strings.TrimSpace(r.URL.Query().Get("key")); qk != "" {
				if e, ok := tokenLedger.Get(qk); ok && e.Enabled {
					issueChildCookie(w, e.Key)
					http.Redirect(w, r, "/", http.StatusFound)
					return
				}
			}
		}

		role, ownerKey := resolveAuth(r)
		if p == "/api/whoami" || p == "/api/tokens" || strings.HasPrefix(p, "/api/tokens/") {
			handleLedgerAPI(w, r, tokenLedger, role, ownerKey)
			return
		}
		if role == "" {
			if strings.HasPrefix(p, "/v1/") || strings.HasPrefix(p, "/api/") {
				writeJSON(w, http.StatusUnauthorized, map[string]any{"error": "Unauthorized"})
				return
			}
			http.Redirect(w, r, "/login", http.StatusFound)
			return
		}

		if strings.HasPrefix(p, "/v1/") {
			if role == "user" {
				if code, msg := tokenLedger.CheckAllowed(ownerKey); code != 0 {
					writeJSON(w, code, map[string]any{"error": map[string]any{"message": msg, "type": "token_limit_or_disabled"}})
					return
				}
			}
			mw := newUsageMeterWriter(w, tokenLedger, ownerKey)
			defer mw.Finish()
			llamaProxy.ServeHTTP(mw, r)
			return
		}
		if strings.HasPrefix(p, "/api/") {
			if role == "user" && (p == "/api/command" || r.Method != http.MethodGet) {
				writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "error": "Tai khoan con khong co quyen chon mo hinh hoac dieu khien phan cung"})
				return
			}
			ctrlProxy.ServeHTTP(w, r)
			return
		}
		if p == "/" || p == "/index.html" {
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			_, _ = w.Write(indexBytes)
			return
		}
		http.NotFound(w, r)
	})

	srv := &http.Server{
		Addr:              *listenAddr,
		Handler:           mux,
		ReadHeaderTimeout: 15 * time.Second,
		WriteTimeout:      0, // Allow long SSE inference streams
		IdleTimeout:       120 * time.Second,
	}
	log.Printf("[OK] MI50 Go Gateway lang nghe tai %s (Auth=%v | llama=%s | py_ctrl=%s)", *listenAddr, authCfg.Enabled, llamaURL, pyCtrlURL)
	log.Fatal(srv.ListenAndServe())
}
