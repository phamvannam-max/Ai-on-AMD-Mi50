#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MI50 Code Mode Middleware (100% Python chuan, khong can pip install):
  - Cong 1 (127.0.0.1:8090): Internal Secret-Injecting Proxy (/internal-proxy/<service>/<path>)
      * Chi chap nhan token tam thoi X-MI50-CM-Token do chinh Orchestrator cap cho tung job Deno.
      * Chi goi toi service co trong whitelist ~/.mi50_codemode_services.json (chan traversal, chan redirect ngoai whitelist).
      * Tu dong chen API Key that tu ~/.mi50_codemode_secrets.env (che giau secret khoi sandbox & LLM).
  - Cong 2 (127.0.0.1:8091): Code Mode Orchestrator OpenAI API (/v1/chat/completions)
      * Ho tro 4 chien luoc (strategy):
          - "two_step"      : Cloudflare Progressive Discovery (search_tools + execute_code) — tot cho >8 service / 100s endpoint.
          - "direct_sdk"    : Typed Inline SDK (bo qua search_tools, chen chu ky TS gon) — tiet kiem 1 vong LLM.
          - "direct_return" : Zero-Summary Fast-Path (script tra {"__cm_final": true, "answer": "..."}) — chi 1 vong LLM.
          - "auto"          : Tu chon direct_sdk neu <=8 service, nguoc lai two_step (Cloudflare crossover rule).
      * Chay Deno sandbox co lap: CHI --allow-net=127.0.0.1:8090, --no-check (nhanh), tat read/write/env, RAM<=256MB, timeout=10s.
      * Ho tro reasoning_effort ("low" mac dinh khi sinh code de tranh dot het token suy nghi tren Qwen4); tu fallback neu model khong ho tro.
      * Ep temperature=0.15, top_p=0.9 khi sinh code; cat stdout<=3000 ky tu; tu sua loi <=2 lan.
"""

import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
PROXY_HOST = "127.0.0.1"
PROXY_PORT = int(os.environ.get("MI50_CM_PROXY_PORT", "8090"))
API_HOST = "127.0.0.1"
API_PORT = int(os.environ.get("MI50_CM_API_PORT", "8091"))
LLAMA_CHAT_URL = os.environ.get("MI50_CM_LLAMA_URL", "http://127.0.0.1:1234/v1/chat/completions")

SERVICES_FILE = os.environ.get("MI50_CM_SERVICES_FILE", os.path.join(HOME, ".mi50_codemode_services.json"))
SECRETS_FILE = os.environ.get("MI50_CM_SECRETS_FILE", os.path.join(HOME, ".mi50_codemode_secrets.env"))
CONFIG_FILE = os.environ.get("MI50_CM_CONFIG_FILE", os.path.join(HOME, ".mi50_codemode_config.json"))
DENO_CACHE_DIR = os.environ.get("MI50_CM_DENO_DIR", os.path.join(tempfile.gettempdir(), "mi50_deno_cache"))

MAX_STDOUT_CHARS = 3000
MAX_STDERR_CHARS = 1200
MAX_TOOL_ROUNDS = 5
MAX_SELF_CORRECTIONS = 2
MIN_CODE_MAX_TOKENS = 2048
DENO_TIMEOUT_SEC = 10
DENO_MAX_RAM_MB = 256
CODE_TEMP = 0.15
CODE_TOP_P = 0.9
DIRECT_SDK_THRESHOLD = 8

VALID_STRATEGIES = ("auto", "two_step", "direct_sdk", "direct_return")
VALID_EFFORTS = ("low", "high", "xhigh", "")

_TOKEN_LOCK = threading.Lock()
_ACTIVE_TOKENS = {}  # token -> expiry epoch


class _ReuseHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def find_deno_bin() -> str:
    cands = [
        shutil.which("deno") or "",
        os.path.join(HOME, ".deno", "bin", "deno"),
        os.path.join(HOME, ".deno", "bin", "deno.exe"),
    ]
    return next((p for p in cands if p and os.path.isfile(p)), "")


def load_cm_config() -> dict:
    defaults = {"enabled": True, "mode": "auto", "strategy": "auto", "reasoning_effort": "low"}
    try:
        if os.path.isfile(CONFIG_FILE):
            d = json.load(open(CONFIG_FILE, "r", encoding="utf-8"))
            if isinstance(d, dict):
                mode = str(d.get("mode") or "auto").strip().lower()
                if mode not in ("auto", "opt_in", "off"):
                    mode = "auto"
                strat = str(d.get("strategy") or "auto").strip().lower()
                if strat not in VALID_STRATEGIES:
                    strat = "auto"
                eff = str(d.get("reasoning_effort") if d.get("reasoning_effort") is not None else "low").strip().lower()
                if eff not in VALID_EFFORTS:
                    eff = "low"
                return {
                    "enabled": bool(d.get("enabled", True)) and mode != "off",
                    "mode": mode,
                    "strategy": strat,
                    "reasoning_effort": eff,
                }
    except Exception:
        pass
    return defaults


def resolve_strategy(requested: str, services: dict) -> str:
    s = str(requested or "").strip().lower()
    if s not in VALID_STRATEGIES:
        s = "auto"
    if s == "auto":
        return "direct_sdk" if 0 < len(services) <= DIRECT_SDK_THRESHOLD else "two_step"
    return s


def load_services() -> dict:
    try:
        if os.path.isfile(SERVICES_FILE):
            d = json.load(open(SERVICES_FILE, "r", encoding="utf-8"))
            svcs = d.get("services") if isinstance(d, dict) else {}
            if isinstance(svcs, dict):
                return {k: v for k, v in svcs.items() if isinstance(v, dict) and v.get("enabled", True)}
    except Exception:
        pass
    return {}


def load_secrets() -> dict:
    out = {}
    try:
        if not os.path.isfile(SECRETS_FILE):
            return out
        with open(SECRETS_FILE, "r", encoding="utf-8") as f:
            for ln in f:
                s = ln.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    out[k] = v
    except Exception:
        pass
    return out


def redact_secrets(text: str, secrets_map: dict = None) -> str:
    out = str(text or "")
    smap = secrets_map if secrets_map is not None else load_secrets()
    for val in smap.values():
        if val and len(val) >= 6:
            out = out.replace(val, "[REDACTED_KEY]")
    return out


def truncate_text(text: str, limit: int = MAX_STDOUT_CHARS) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    half = max(1, limit // 2 - 40)
    return s[:half] + f"\n... [da cat {len(s) - limit} ky tu] ...\n" + s[-half:]


def mint_job_token(ttl_sec: int = 20) -> str:
    tok = secrets.token_hex(24)
    now = time.time()
    with _TOKEN_LOCK:
        expired = [k for k, exp in _ACTIVE_TOKENS.items() if exp < now]
        for k in expired:
            _ACTIVE_TOKENS.pop(k, None)
        _ACTIVE_TOKENS[tok] = now + ttl_sec
    return tok


def revoke_job_token(tok: str):
    with _TOKEN_LOCK:
        _ACTIVE_TOKENS.pop(tok, None)


def is_valid_job_token(tok: str) -> bool:
    if not tok:
        return False
    with _TOKEN_LOCK:
        exp = _ACTIVE_TOKENS.get(tok)
        return bool(exp and exp >= time.time())


def search_tools(keyword: str = "", services: dict = None) -> dict:
    """Progressive Discovery: chi tra chu ky ham & mo ta ngan cua dich vu khop tu khoa."""
    svcs = services if services is not None else load_services()
    kw = str(keyword or "").strip().lower()
    hits = []
    for name, cfg in svcs.items():
        hay = (name + " " + str(cfg.get("description", "")) + " " + " ".join(cfg.get("endpoints") or []) + " " + " ".join(cfg.get("keywords") or [])).lower()
        if not kw or kw in hay:
            hits.append({
                "service": name,
                "proxy_prefix": f"http://{PROXY_HOST}:{PROXY_PORT}/internal-proxy/{name}",
                "description": str(cfg.get("description", "")),
                "endpoints": list(cfg.get("endpoints") or [])[:15],
            })
    return {
        "count": len(hits),
        "usage": "Dung bien co san PROXY_BASE va cmFetch(service, path, opts) trong execute_code(). Khong bao gio dung API key that.",
        "services": hits[:12],
    }


def build_compact_sdk_stub(services: dict, max_services: int = 10) -> str:
    """Tao chu ky SDK TS sieu gon de chen thang vao prompt (tiet kiem 1 vong search_tools)."""
    lines = ["// Available services via: await cmFetch(service, path, init?) -> Response"]
    for name, cfg in list(services.items())[:max_services]:
        desc = str(cfg.get("description") or "").replace("\n", " ").strip()
        lines.append(f"service '{name}': {desc}")
        for ep in list(cfg.get("endpoints") or [])[:12]:
            lines.append(f"  - {ep}")
    return "\n".join(lines)


def build_proxy_target(service_name: str, sub_path: str, query: str = "", services: dict = None) -> tuple:
    """Xac thuc whitelist & ghep URL dich an toan (chan path traversal '..' va host la)."""
    svcs = services if services is not None else load_services()
    if not re.match(r"^[a-zA-Z0-9_-]+$", str(service_name or "")):
        return None, None, (400, "Ten service khong hop le.")
    cfg = svcs.get(service_name)
    if not cfg:
        return None, None, (403, f"Service '{service_name}' khong nam trong whitelist.")
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    parsed_b = urllib.parse.urlparse(base_url)
    if parsed_b.scheme not in ("http", "https") or not parsed_b.netloc:
        return None, None, (500, f"base_url cua service '{service_name}' khong hop le.")
    clean_sub = "/" + str(sub_path or "").lstrip("/")
    if ".." in urllib.parse.unquote(clean_sub).split("/"):
        return None, None, (400, "Duong dan khong duoc chua '..'.")
    if parsed_b.path and parsed_b.path != "/":
        full_path = parsed_b.path.rstrip("/") + clean_sub
    else:
        full_path = clean_sub
    target = f"{parsed_b.scheme}://{parsed_b.netloc}{full_path}"
    if query:
        target += f"?{query}"
    return target, cfg, None


def build_deno_cmd(script_path: str, deno_bin: str = "deno", proxy_port: int = PROXY_PORT, no_check: bool = True) -> list:
    """Lenh chay Deno co lap toi da: CHI cho phep ket noi 127.0.0.1:<proxy_port>, KHONG read/write/env."""
    cmd = [deno_bin, "run"]
    if no_check:
        cmd.append("--no-check")
    cmd.extend([
        f"--allow-net={PROXY_HOST}:{proxy_port}",
        "--no-prompt",
        f"--v8-flags=--max-old-space-size={DENO_MAX_RAM_MB}",
        script_path,
    ])
    return cmd


def _wrap_script_with_proxy(user_script: str, job_token: str, proxy_port: int = PROXY_PORT) -> str:
    prefix = (
        f'const PROXY_BASE = "http://{PROXY_HOST}:{proxy_port}/internal-proxy";\n'
        f'const __CM_TOKEN = {json.dumps(job_token)};\n'
        "async function cmFetch(service, path, init = {}) {\n"
        "  const headers = new Headers(init.headers || {});\n"
        '  headers.set("X-MI50-CM-Token", __CM_TOKEN);\n'
        '  const clean = path.startsWith("/") ? path : "/" + path;\n'
        "  return await fetch(`${PROXY_BASE}/${service}${clean}`, { ...init, headers });\n"
        "}\n"
        "// --- USER CODE ---\n"
    )
    return prefix + str(user_script or "")


def execute_code_in_deno(script: str, timeout_sec: int = DENO_TIMEOUT_SEC, proxy_port: int = PROXY_PORT, no_check: bool = True) -> dict:
    deno_bin = find_deno_bin()
    if not deno_bin:
        return {
            "ok": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": "Chua cai Deno tren may chu. Hay chay: bash ~/Run_LLM_ON_MI50/MI50_CodeMode/install_codemode.sh",
            "duration_ms": 0,
        }
    os.makedirs(DENO_CACHE_DIR, exist_ok=True)
    job_tok = mint_job_token(ttl_sec=timeout_sec + 10)
    wrapped = _wrap_script_with_proxy(script, job_tok, proxy_port=proxy_port)
    fd, tmp_path = tempfile.mkstemp(prefix="mi50_cm_", suffix=".ts")
    t0 = time.perf_counter()
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(wrapped)
        cmd = build_deno_cmd(tmp_path, deno_bin=deno_bin, proxy_port=proxy_port, no_check=no_check)
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            stdin=subprocess.DEVNULL,
            env={
                "PATH": os.environ.get("PATH", ""),
                "NO_COLOR": "1",
                "DENO_NO_UPDATE_CHECK": "1",
                "DENO_DIR": DENO_CACHE_DIR,
            },
        )
        dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        smap = load_secrets()
        out_txt = truncate_text(redact_secrets(proc.stdout, smap), MAX_STDOUT_CHARS)
        err_txt = truncate_text(redact_secrets(proc.stderr, smap), MAX_STDERR_CHARS)
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": out_txt,
            "stderr": err_txt,
            "duration_ms": dt_ms,
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "exit_code": -9,
            "stdout": "",
            "stderr": f"Script vuot qua timeout {timeout_sec}s va da bi ngat.",
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
    except Exception as e:
        return {
            "ok": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": redact_secrets(str(e)),
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
    finally:
        revoke_job_token(job_tok)
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _extract_direct_final(stdout_txt: str):
    """Neu script tra JSON co {"__cm_final": true, "answer": "..."} thi tra thang ket qua, bo qua vong tong hop LLM."""
    s = str(stdout_txt or "").strip()
    if not s:
        return None
    for cand in (s, s.splitlines()[-1].strip()):
        if cand.startswith("{") and cand.endswith("}"):
            try:
                obj = json.loads(cand)
                if isinstance(obj, dict) and obj.get("__cm_final") is True and "answer" in obj:
                    ans = obj["answer"]
                    return ans if isinstance(ans, str) else json.dumps(ans, ensure_ascii=False)
            except Exception:
                continue
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def make_proxy_handler(services_fn=load_services, secrets_fn=load_secrets):
    class InternalProxyHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _handle_proxy(self):
            p = urllib.parse.urlparse(self.path)
            if p.path == "/internal-health":
                self._send_json(200, {"ok": True, "service": "mi50-codemode-proxy"})
                return
            if not p.path.startswith("/internal-proxy/"):
                self._send_json(404, {"error": "Chi cho phep /internal-proxy/<service>/<path>"})
                return
            tok = self.headers.get("X-MI50-CM-Token", "").strip()
            if not is_valid_job_token(tok):
                self._send_json(403, {"error": "Thieu hoac sai token X-MI50-CM-Token"})
                return
            rest = p.path[len("/internal-proxy/"):]
            parts = rest.split("/", 1)
            svc_name = parts[0]
            sub_path = "/" + (parts[1] if len(parts) > 1 else "")
            target_url, cfg, err = build_proxy_target(svc_name, sub_path, p.query, services=services_fn())
            if err:
                self._send_json(err[0], {"error": err[1]})
                return
            clen = int(self.headers.get("Content-Length", "0") or 0)
            req_body = self.rfile.read(min(clen, 4 * 1024 * 1024)) if clen > 0 else None
            headers = {"User-Agent": "MI50-CodeMode-Proxy/1.1"}
            if ct := self.headers.get("Content-Type"):
                headers["Content-Type"] = ct
            smap = secrets_fn()
            sec_env = str(cfg.get("secret_env") or "").strip()
            auth_hdr = str(cfg.get("auth_header") or "").strip()
            auth_pre = str(cfg.get("auth_prefix") or "")
            if sec_env and auth_hdr:
                real_key = smap.get(sec_env) or os.environ.get(sec_env, "")
                if not real_key:
                    self._send_json(500, {"error": f"Thieu secret '{sec_env}' trong Vault."})
                    return
                headers[auth_hdr] = f"{auth_pre}{real_key}"

            try:
                req = urllib.request.Request(target_url, data=req_body, headers=headers, method=self.command)
                with _NO_REDIRECT_OPENER.open(req, timeout=8) as resp:
                    data = resp.read(2 * 1024 * 1024)
                    self.send_response(resp.status)
                    self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
            except urllib.error.HTTPError as he:
                data = redact_secrets(he.read(65536).decode("utf-8", errors="replace"), smap).encode("utf-8")
                self.send_response(he.code)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self._send_json(502, {"error": redact_secrets(f"Proxy upstream error: {e}", smap)})

        def do_GET(self):
            self._handle_proxy()

        def do_POST(self):
            self._handle_proxy()

        def do_PUT(self):
            self._handle_proxy()

        def do_PATCH(self):
            self._handle_proxy()

        def do_DELETE(self):
            self._handle_proxy()

    return InternalProxyHandler


TOOL_SEARCH = {
    "type": "function",
    "function": {
        "name": "search_tools",
        "description": "Tim danh sach API dich vu duoc phep goi (tra ve ten service, mo ta ngan, endpoints).",
        "parameters": {
            "type": "object",
            "properties": {"keyword": {"type": "string", "description": "Tu khoa loc dich vu (de trong de xem tat ca)."}},
        },
    },
}

TOOL_EXEC = {
    "type": "function",
    "function": {
        "name": "execute_code",
        "description": "Chay TypeScript/JS trong Deno Sandbox co lap. Co san async cmFetch(service, path, init?). Loc/tinh toan ngay trong code va console.log() ket qua gon (<=3000 ky tu).",
        "parameters": {
            "type": "object",
            "properties": {"script": {"type": "string", "description": "Ma JS/TS hop le cho Deno."}},
            "required": ["script"],
        },
    },
}

SYSTEM_TWO_STEP = (
    "Ban dang chay Code Mode (two_step + Deno Sandbox).\n"
    "1. Goi search_tools(keyword) de tim service va endpoints.\n"
    "2. Goi execute_code(script) dung cmFetch(service, path, init?) de tai & loc/tinh toan JSON lon ngay trong sandbox.\n"
    "3. Chi console.log() ket qua da loc gon (<= 3000 ky tu), khong in toan bo JSON tho.\n"
    "4. Neu stderr bao loi, sua script va thu lai (toi da 2 lan)."
)

SYSTEM_DIRECT_SDK = (
    "Ban dang chay Code Mode (direct_sdk + Deno Sandbox).\n"
    "1. Dung ngay execute_code(script) voi async cmFetch(service, path, init?) de goi nhieu endpoint, join, loc va tinh toan ngay trong code.\n"
    "2. Khong bao gio tu chen hay hoi API key. Chi console.log() ket qua gon (<= 3000 ky tu).\n"
    "3. Neu stderr bao loi, sua script va thu lai (toi da 2 lan).\n"
)

SYSTEM_DIRECT_RETURN = (
    "Ban dang chay Code Mode (direct_return + Deno Sandbox).\n"
    "1. Dung ngay execute_code(script) voi async cmFetch(service, path, init?) de goi API, join, loc va tinh toan chinh xac trong code.\n"
    "2. Khong bao gio tu chen hay hoi API key.\n"
    '3. Khi da tinh xong dap an cuoi cung, in DUNG 1 dong JSON: console.log(JSON.stringify({ __cm_final: true, answer: "<cau tra loi ngan gon, chinh xac>" })). He thong se tra thang cho nguoi dung khong can luot LLM thu 2.\n'
    "4. Neu stderr bao loi, sua script va thu lai (toi da 2 lan).\n"
)


def _call_llama(messages: list, tools: list = None, temperature: float = CODE_TEMP, max_tokens: int = MIN_CODE_MAX_TOKENS, reasoning_effort: str = "low") -> tuple:
    body = {
        "model": "local",
        "messages": messages,
        "temperature": temperature,
        "top_p": CODE_TOP_P,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if reasoning_effort in ("low", "high", "xhigh"):
        body["reasoning_effort"] = reasoning_effort
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"

    t0 = time.perf_counter()
    backoffs = (0.5, 1.5, 3.0)
    last_err = None
    for attempt in range(3):
        raw = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(LLAMA_CHAT_URL, data=raw, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                return json.loads(resp.read().decode("utf-8")), (time.perf_counter() - t0) * 1000.0
        except urllib.error.HTTPError as he:
            err_body = he.read(4096).decode("utf-8", errors="replace")
            if "reasoning_effort" in body and ("reasoning_effort" in err_body.lower() or "template" in err_body.lower()):
                body.pop("reasoning_effort", None)
                continue
            if he.code in (502, 503, 504) and attempt < 2:
                last_err = RuntimeError(f"llama-server HTTP {he.code}: {err_body[:300]}")
                time.sleep(backoffs[attempt])
                continue
            raise RuntimeError(f"llama-server HTTP {he.code}: {err_body[:300]}")
        except (urllib.error.URLError, ConnectionResetError, TimeoutError) as ne:
            last_err = ne
            if attempt < 2:
                time.sleep(backoffs[attempt])
                continue
            raise RuntimeError(f"llama-server connection error: {ne}")
    raise RuntimeError(f"llama-server call failed: {last_err}")


def _acc_usage(acc: dict, resp_obj: dict):
    u = resp_obj.get("usage") or {}
    acc["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
    acc["completion_tokens"] += int(u.get("completion_tokens") or 0)
    acc["total_tokens"] += int(u.get("total_tokens") or 0)
    ptd = u.get("prompt_tokens_details") or {}
    acc["cached_tokens"] += int(ptd.get("cached_tokens") or 0)


def run_codemode_completion(req_payload: dict, strategy_override: str = "") -> dict:
    """Chay vong lap Code Mode va tra OpenAI response JSON kemUsage tong + mi50_codemode_meta."""
    cfg = load_cm_config()
    if not cfg.get("enabled", True):
        return {
            "error": {
                "message": "Code Mode dang TAT trong ~/.mi50_codemode_config.json (enabled=false).",
                "type": "codemode_disabled",
            }
        }
    t_total0 = time.perf_counter()
    svcs = load_services()
    req_strat = strategy_override or str(req_payload.get("codemode_strategy") or cfg.get("strategy") or "auto")
    strategy = resolve_strategy(req_strat, svcs)
    effort = str(req_payload.get("reasoning_effort") if req_payload.get("reasoning_effort") in VALID_EFFORTS else cfg.get("reasoning_effort", "low"))

    if strategy == "two_step":
        sys_prompt = SYSTEM_TWO_STEP
        tools_list = [TOOL_SEARCH, TOOL_EXEC]
    else:
        sdk_stub = build_compact_sdk_stub(svcs)
        base_sys = SYSTEM_DIRECT_RETURN if strategy == "direct_return" else SYSTEM_DIRECT_SDK
        sys_prompt = base_sys + "\n" + sdk_stub
        tools_list = [TOOL_EXEC]

    orig_msgs = list(req_payload.get("messages") or [])
    messages = [{"role": "system", "content": sys_prompt}] + orig_msgs
    raw_max_tok = int(req_payload.get("max_tokens") or 0)
    max_tok = raw_max_tok if raw_max_tok > 0 else MIN_CODE_MAX_TOKENS

    usage_acc = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0}
    meta = {
        "strategy_requested": req_strat,
        "strategy": strategy,
        "reasoning_effort": effort,
        "rounds": 0,
        "sandbox_runs": 0,
        "self_corrections": 0,
        "llm_ms": 0.0,
        "sandbox_ms": 0.0,
        "direct_return_hit": False,
        "services_count": len(svcs),
    }

    err_retries = 0
    bumped_once = False
    last_resp = {}

    for _round in range(MAX_TOOL_ROUNDS):
        last_resp, lms = _call_llama(messages, tools=tools_list, temperature=CODE_TEMP, max_tokens=max_tok, reasoning_effort=effort)
        meta["rounds"] += 1
        meta["llm_ms"] += lms
        _acc_usage(usage_acc, last_resp)

        choice = (last_resp.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            # Chi nang san max_tokens 1 lan neu bi cat length ma khong co content/tool_calls (tranh ep 2048 cho chat thuong)
            if (not bumped_once) and choice.get("finish_reason") == "length" and not str(msg.get("content") or "").strip() and max_tok < MIN_CODE_MAX_TOKENS:
                bumped_once = True
                max_tok = MIN_CODE_MAX_TOKENS
                continue
            break
        messages.append(msg)
        direct_ans = None
        for tc in tool_calls:
            fn = tc.get("function") or {}
            fname = str(fn.get("name") or "")
            tc_id = str(tc.get("id") or f"call_{secrets.token_hex(4)}")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            if fname == "search_tools":
                res_obj = search_tools(args.get("keyword", ""), services=svcs)
            elif fname == "execute_code":
                meta["sandbox_runs"] += 1
                res_obj = execute_code_in_deno(str(args.get("script") or ""))
                meta["sandbox_ms"] += float(res_obj.get("duration_ms") or 0.0)
                if not res_obj.get("ok"):
                    err_retries += 1
                    meta["self_corrections"] += 1
                    if err_retries > MAX_SELF_CORRECTIONS:
                        res_obj["note"] = "Da dat gioi han tu sua loi (2 lan). Hay bao cao loi ngan gon cho nguoi dung."
                elif strategy == "direct_return":
                    direct_ans = _extract_direct_final(res_obj.get("stdout", ""))
            else:
                res_obj = {"error": f"Tool khong ho tro: {fname}"}
            messages.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "name": fname,
                "content": json.dumps(res_obj, ensure_ascii=False),
            })

        if direct_ans is not None:
            meta["direct_return_hit"] = True
            last_resp = {
                "id": f"chatcmpl-cm-{secrets.token_hex(6)}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": "local-gguf-codemode",
                "choices": [{
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": direct_ans},
                }],
            }
            break
    else:
        # Het MAX_TOOL_ROUNDS ma van chua xong -> luot cuoi tong hop khong kem tool
        last_resp, lms = _call_llama(
            messages,
            tools=None,
            temperature=float(req_payload.get("temperature") or 0.2),
            max_tokens=max_tok,
            reasoning_effort=effort,
        )
        meta["rounds"] += 1
        meta["llm_ms"] += lms
        _acc_usage(usage_acc, last_resp)

    meta["llm_ms"] = round(meta["llm_ms"], 1)
    meta["sandbox_ms"] = round(meta["sandbox_ms"], 1)
    meta["total_ms"] = round((time.perf_counter() - t_total0) * 1000.0, 1)
    if isinstance(last_resp, dict):
        last_resp["usage"] = {
            "prompt_tokens": usage_acc["prompt_tokens"],
            "completion_tokens": usage_acc["completion_tokens"],
            "total_tokens": usage_acc["total_tokens"],
            "prompt_tokens_details": {"cached_tokens": usage_acc["cached_tokens"]},
        }
        last_resp["mi50_codemode_meta"] = meta
    return last_resp


def _format_sse_from_completion(resp_obj: dict) -> list:
    cid = resp_obj.get("id") or f"chatcmpl-cm-{secrets.token_hex(6)}"
    created = int(resp_obj.get("created") or time.time())
    choice = (resp_obj.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = str(msg.get("content") or msg.get("reasoning_content") or "")
    chunk1 = {
        "id": cid, "object": "chat.completion.chunk", "created": created, "model": "local-gguf-codemode",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}],
    }
    chunk2 = {
        "id": cid, "object": "chat.completion.chunk", "created": created, "model": "local-gguf-codemode",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    if resp_obj.get("usage"):
        chunk2["usage"] = resp_obj["usage"]
    if resp_obj.get("mi50_codemode_meta"):
        chunk2["mi50_codemode_meta"] = resp_obj["mi50_codemode_meta"]
    return [
        f"data: {json.dumps(chunk1, ensure_ascii=False)}\n\n".encode("utf-8"),
        f"data: {json.dumps(chunk2, ensure_ascii=False)}\n\n".encode("utf-8"),
        b"data: [DONE]\n\n",
    ]


class CodeModeAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code: int, obj: dict):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            cfg = load_cm_config()
            deno = find_deno_bin()
            svcs = load_services()
            self._send_json(200, {
                "ok": True,
                "service": "mi50-codemode",
                "enabled": bool(cfg.get("enabled", True)),
                "mode": cfg.get("mode", "auto"),
                "strategy": cfg.get("strategy", "auto"),
                "effective_strategy": resolve_strategy(cfg.get("strategy", "auto"), svcs),
                "reasoning_effort": cfg.get("reasoning_effort", "low"),
                "deno_installed": bool(deno),
                "proxy_url": f"http://{PROXY_HOST}:{PROXY_PORT}",
                "services_count": len(svcs),
            })
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        if not self.path.rstrip("/").endswith("/v1/chat/completions"):
            self._send_json(404, {"error": "Not found"})
            return
        clen = int(self.headers.get("Content-Length", "0") or 0)
        try:
            payload = json.loads(self.rfile.read(clen).decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "Invalid JSON body"})
            return
        strat_hdr = self.headers.get("X-MI50-CodeMode-Strategy", "").strip().lower()
        want_stream = bool(payload.get("stream", False))
        if not want_stream:
            try:
                res = run_codemode_completion(payload, strategy_override=strat_hdr)
                code = 403 if ("error" in res and res["error"].get("type") == "codemode_disabled") else 200
                self._send_json(code, res)
            except Exception as e:
                self._send_json(502, {"error": {"message": redact_secrets(str(e)), "type": "codemode_error"}})
            return

        # Stream SSE kem keepalive 3s chong timeout Cloudflare 524
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        done_ev = threading.Event()
        box = {"res": None, "err": None}

        def _work():
            try:
                box["res"] = run_codemode_completion(payload, strategy_override=strat_hdr)
            except Exception as e:
                box["err"] = str(e)
            finally:
                done_ev.set()

        threading.Thread(target=_work, daemon=True).start()
        try:
            while not done_ev.wait(timeout=3.0):
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
            if box["err"]:
                err_c = {"error": {"message": redact_secrets(box["err"]), "type": "codemode_error"}}
                self.wfile.write(f"data: {json.dumps(err_c, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode("utf-8"))
            else:
                for chunk in _format_sse_from_completion(box["res"] or {}):
                    self.wfile.write(chunk)
            self.wfile.flush()
        except Exception:
            pass


def main():
    proxy_srv = _ReuseHTTPServer((PROXY_HOST, PROXY_PORT), make_proxy_handler())
    api_srv = _ReuseHTTPServer((API_HOST, API_PORT), CodeModeAPIHandler)
    t_proxy = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
    t_proxy.start()
    print(f"[MI50-CodeMode] Internal Proxy: http://{PROXY_HOST}:{PROXY_PORT}/internal-proxy/<service>/<path>", flush=True)
    print(f"[MI50-CodeMode] Orchestrator  : http://{API_HOST}:{API_PORT}/v1/chat/completions (deno={'OK' if find_deno_bin() else 'MISSING'})", flush=True)
    try:
        api_srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
