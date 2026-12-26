#!/usr/bin/env python3
"""
relay_server.py - Trang Web Trung Gian (Hub) ket noi Laptop <-> May Ubuntu MI50 qua Internet.
- Khong can thu vien ngoai (100% Python chuan).
- KHONG co mat khau mac dinh. Bat buoc dat trong ~/.mi50_hub_secrets.env (chmod 600):
    HUB_ADMIN_PASS, HUB_UBUNTU_PASS, HUB_API_KEY (thieu 1 bien -> hub tu choi khoi dong).
    HUB_SESSION_TTL (giay, mac dinh 43200) = han dang nhap cua phien Laptop.
- Ho tro: Dang nhap, xem VRAM GPU MI50, gui/nhan du lieu 2 chieu, dieu khien model,
  va chuyen tiep OpenAI API (/v1/chat/completions) cho DeepSeek Harness / Hermes.
"""

import json
import os
import hmac
import secrets
import select
import socket
import sys
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HUB_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HUB_ROOT not in sys.path:
    sys.path.insert(0, _HUB_ROOT)
from mi50_shared import PyTokenLedger, EncryptedAccountDB, LoginRateLimiter

PORT = int(os.environ.get("PORT", 8000))
TOKEN_LEDGER = PyTokenLedger()
AC_DB = EncryptedAccountDB()
LOGIN_LIMITER = LoginRateLimiter()
KEY_SESSIONS = {}  # cookie_tok -> {"api_key": ..., "exp": float}

_ub_env = os.environ.get("HUB_UBUNTU_PASS", "").strip()
_adm_env = os.environ.get("HUB_ADMIN_PASS", "").strip()
_api_env = os.environ.get("HUB_API_KEY", "").strip()
USERS = {
    "ubuntu": {"password": _ub_env or secrets.token_hex(16), "role": "ubuntu"},
}
API_BEARER_KEY = _api_env or _adm_env
SESSION_TTL = int(os.environ.get("HUB_SESSION_TTL", "43200"))   # chi ap dung cho phien Laptop


def _eq(a: str, b: str) -> bool:
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def _pw_ok(user: str, pw: str) -> bool:
    u = str(user or "").strip()
    if u == "ubuntu":
        ub_db_u, ub_db_p = AC_DB.get_ubuntu_secret()
        if ub_db_p and _eq(ub_db_p, pw):
            return True
        return _eq(USERS["ubuntu"]["password"], pw)
    if AC_DB.is_initialized():
        return AC_DB.verify_admin(u, pw)
    return False


def _new_session(user: str, role_override: str = "") -> str:
    tok = secrets.token_hex(24)
    role = role_override or (USERS[user]["role"] if user in USERS else "laptop")
    sess = {"user": user, "role": role}
    if role == "laptop" and SESSION_TTL > 0:
        sess["exp"] = time.time() + SESSION_TTL
    with LOCK:
        SESSIONS[tok] = sess
    return tok


def _get_session(tok: str):
    with LOCK:
        sess = SESSIONS.get(tok)
        if sess and sess.get("exp") and time.time() > sess["exp"]:
            SESSIONS.pop(tok, None)
            return None
        return sess

LOCK = threading.Lock()
SESSIONS = {}          # token -> {"user": ..., "role": ...}
LOGIN_FAILS = {}       # ip -> {"count": int, "locked_until": float}
WEB_LAST_REQUEST = 0.0
WEB_FORCE_SYNC = True
TELEMETRY_INTERVAL = max(5.0, min(10.0, float(os.environ.get("HUB_TELEMETRY_INTERVAL", "8.0"))))
UBUNTU_STATE = {       # Trang thai moi nhat tu may Ubuntu gui len
    "last_seen": 0,
    "ip": "",
    "gpus": [],
    "models": [],
    "llama_status": "unknown",
    "active_model": "",
    "active_info": {},
    "default_model": {"enabled": False, "model_path": "", "model_name": "", "ctx_size": 0, "kv_type": ""},
    "logs": "Chua co log.",
    "has_engine": False,
    "installed_engines": {},
    "download_msg": "",
    "download_pct": 0.0,
    "download_running": False,
    "download_filename": "",
    "download_schedules": [],
    "hf_sources": [],
    "rules_skills": None,
    "system_compute": {},
    "p2p_topo": {},
    "companions": {"ngrams": [], "mmprojs": []},
    "model_benchmarks": [],
    "gpu_mode": "smart",
    "inferring": False,
}
MESSAGES = []          # Luong du lieu 2 chieu Laptop <-> Ubuntu
TASK_QUEUE = []        # Hang doi lenh cho Ubuntu lay ve xu ly
TASK_RESULTS = {}      # task_id -> {"done": bool, "event": threading.Event, "result": dict, "chunks": list}
CANCEL_QUEUE = []      # Danh sach task_id bi client huy can bao Ubuntu dung ngay
ACTIVE_CHAT_IDS = []   # Cac chat_completions task_id dang cho/chay de ho tro huy toan cuc


def _apply_telemetry(data: dict):
    """Cap nhat UBUNTU_STATE tu heartbeat hoac telemetry dinh kem khi sinh xong token (goi trong LOCK)."""
    UBUNTU_STATE.update({
        "last_seen": time.time(),
        "ip": data.get("ip", UBUNTU_STATE.get("ip", "")),
        "gpus": data.get("gpus", UBUNTU_STATE.get("gpus", [])),
        "model_dirs": data.get("model_dirs", UBUNTU_STATE.get("model_dirs", [])),
        "models": data.get("models", UBUNTU_STATE.get("models", [])),
        "llama_status": data.get("llama_status", UBUNTU_STATE.get("llama_status", "unknown")),
        "active_model": data.get("active_model", UBUNTU_STATE.get("active_model", "")),
        "active_info": data.get("active_info", UBUNTU_STATE.get("active_info", {})),
        "default_model": data.get("default_model", UBUNTU_STATE.get("default_model", {"enabled": False})),
        "network": data.get("network", UBUNTU_STATE.get("network", {"mode": "dhcp"})),
        "cloudflare": data.get("cloudflare", UBUNTU_STATE.get("cloudflare", {"installed": False, "active": False, "public_url": ""})),
        "logs": data.get("logs", UBUNTU_STATE.get("logs", "")),
        "has_engine": data.get("has_engine", UBUNTU_STATE.get("has_engine", False)),
        "installed_engines": data.get("installed_engines", UBUNTU_STATE.get("installed_engines", {})),
        "download_msg": data.get("download_msg", UBUNTU_STATE.get("download_msg", "")),
        "download_pct": data.get("download_pct", UBUNTU_STATE.get("download_pct", 0.0)),
        "download_running": data.get("download_running", UBUNTU_STATE.get("download_running", False)),
        "download_filename": data.get("download_filename", UBUNTU_STATE.get("download_filename", "")),
        "download_schedules": data.get("download_schedules", UBUNTU_STATE.get("download_schedules", [])),
        "hf_sources": data.get("hf_sources", UBUNTU_STATE.get("hf_sources", [])),
        "rules_skills": data.get("rules_skills", UBUNTU_STATE.get("rules_skills", None)),
        "system_compute": data.get("system_compute", UBUNTU_STATE.get("system_compute", {})),
        "p2p_topo": data.get("p2p_topo", UBUNTU_STATE.get("p2p_topo", {})),
        "companions": data.get("companions", UBUNTU_STATE.get("companions", {"ngrams": [], "mmprojs": []})),
        "model_benchmarks": data.get("model_benchmarks", UBUNTU_STATE.get("model_benchmarks", [])),
        "gpu_mode": data.get("gpu_mode", UBUNTU_STATE.get("gpu_mode", "smart")),
    })


def _issue_child_cookie(api_key: str) -> str:
    tok = secrets.token_hex(24)
    with LOCK:
        KEY_SESSIONS[tok] = {"api_key": api_key, "exp": time.time() + 7 * 86400}
    return tok


def check_auth(headers, required_role=None):
    cookie_hdr = headers.get("Cookie", "")
    if cookie_hdr:
        c = SimpleCookie()
        try:
            c.load(cookie_hdr)
        except Exception:
            c = SimpleCookie()
        if "hub_token" in c:
            tok = c["hub_token"].value
            sess = _get_session(tok)
            if sess and (required_role is None or sess["role"] == required_role or sess["role"] == "laptop"):
                return sess
        if required_role is None and "mi50_key_sess" in c:
            ktok = c["mi50_key_sess"].value
            with LOCK:
                ks = KEY_SESSIONS.get(ktok)
                if ks and time.time() > ks.get("exp", 0):
                    KEY_SESSIONS.pop(ktok, None)
                    ks = None
            if ks:
                e = TOKEN_LEDGER.get(ks["api_key"])
                if e:
                    return {"user": f"key:{e['key']}", "role": "user", "api_key": e["key"], "note": e["note"]}
    auth = headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        sess_b = _get_session(token)
        if sess_b:
            return sess_b
        if required_role is None:
            e = TOKEN_LEDGER.get(token)
            if e:
                return {"user": f"key:{e['key']}", "role": "user", "api_key": e["key"], "note": e["note"]}
        if API_BEARER_KEY and _eq(token, API_BEARER_KEY):
            return {"user": "api_client", "role": "laptop"}
    return None


def _auth_role_and_key(headers):
    sess = check_auth(headers)
    if not sess:
        return "", ""
    if sess.get("role") == "user":
        return "user", sess.get("api_key", "")
    return "admin", ""


def _meter_usage_from_chunk(owner_key: str, obj: dict):
    if not owner_key or not isinstance(obj, dict):
        return
    u = obj.get("usage")
    tim = obj.get("timings")
    in_t = ca_t = out_t = 0
    if isinstance(u, dict):
        in_t = int(u.get("prompt_tokens") or 0)
        out_t = int(u.get("completion_tokens") or 0)
        ptd = u.get("prompt_tokens_details")
        if isinstance(ptd, dict):
            ca_t = int(ptd.get("cached_tokens") or 0)
        elif u.get("cache_n") is not None:
            ca_t = int(u.get("cache_n") or 0)
        if ca_t > in_t and in_t > 0:
            ca_t = in_t
        if ca_t > 0 and in_t >= ca_t:
            in_t -= ca_t
    if isinstance(tim, dict):
        if in_t == 0 and tim.get("prompt_n"):
            in_t = int(tim.get("prompt_n") or 0)
        if ca_t == 0 and tim.get("cache_n"):
            ca_t = int(tim.get("cache_n") or 0)
        if out_t == 0 and tim.get("predicted_n"):
            out_t = int(tim.get("predicted_n") or 0)
    if in_t > 0 or ca_t > 0 or out_t > 0:
        TOKEN_LEDGER.record_usage(owner_key, in_t, ca_t, out_t)


def _client_disconnected(sock) -> bool:
    """Kiem tra nhanh socket TCP tu client da dong (EOF/RST) hay chua ma khong block."""
    if sock is None:
        return False
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if not r:
            return False
        data = sock.recv(1, socket.MSG_PEEK)
        return data == b""
    except (BlockingIOError, InterruptedError):
        return False
    except Exception:
        return True


def _mark_task_cancelled(task_id: str):
    """Huy task o queue va xep lenh abort xuong Ubuntu MI50 ngay."""
    with LOCK:
        TASK_QUEUE[:] = [t for t in TASK_QUEUE if t.get("id") != task_id]
        TASK_RESULTS.pop(task_id, None)
        if task_id in ACTIVE_CHAT_IDS:
            ACTIVE_CHAT_IDS.remove(task_id)
        if task_id not in CANCEL_QUEUE:
            CANCEL_QUEUE.append(task_id)


def enqueue_task(task_type: str, payload: dict, timeout: float = 120.0, client_sock=None):
    task_id = secrets.token_hex(8)
    ev = threading.Event()
    with LOCK:
        TASK_RESULTS[task_id] = {"done": False, "event": ev, "result": None}
        TASK_QUEUE.append({"id": task_id, "type": task_type, "payload": payload})
        if task_type == "chat_completions":
            ACTIVE_CHAT_IDS.append(task_id)

    deadline = time.time() + timeout
    while not ev.is_set() and time.time() < deadline:
        if ev.wait(timeout=1.0):
            break
        if _client_disconnected(client_sock):
            _mark_task_cancelled(task_id)
            return False, {"error": {"message": "Client da ngat ket noi (da gui lenh dung xuong MI50).", "type": "client_cancelled"}}

    if not ev.is_set():
        _mark_task_cancelled(task_id)
        return False, {"error": {"message": "Ubuntu khong phan hoi (offline hoac qua thoi gian cho).", "type": "timeout_error"}}

    with LOCK:
        res = TASK_RESULTS.pop(task_id, {}).get("result")
        if task_id in ACTIVE_CHAT_IDS:
            ACTIVE_CHAT_IDS.remove(task_id)
    if res is None:
        return False, {"error": {"message": "Ubuntu tra ket qua rong.", "type": "server_error"}}
    return True, res


SETUP_HTML = """<!DOCTYPE html>
<html lang="vi"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Khoi tao lan dau — MI50 Control Hub</title>
<style>
  body{margin:0;background:#0f172a;color:#f1f5f9;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;}
  .box{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:24px;width:390px;}
  h2{margin:0 0 8px;color:#38bdf8;}
  label{display:block;font-size:13px;color:#94a3b8;margin:10px 0 4px;}
  input{width:100%;padding:9px;border-radius:8px;border:1px solid #334155;background:#0b1220;color:#fff;box-sizing:border-box;}
  button{width:100%;margin-top:16px;padding:10px;border:0;border-radius:8px;background:#16a34a;color:#fff;font-weight:700;cursor:pointer;}
  .hint{margin-top:14px;font-size:12px;color:#94a3b8;background:#0b1220;padding:10px;border-radius:8px;}
  .err{color:#f87171;font-size:13px;margin-top:8px;}
</style></head><body>
<div class="box">
  <h2>Khoi tao Tai khoan Lan dau</h2>
  <div style="font-size:13px;color:#fbbf24;">Chua co file ma hoa <code>ac.db</code> (hoac vua khoi phuc mac dinh). Bat buoc tao Tai khoan &amp; Mat khau quan tri!</div>
  <form method="POST" action="/setup">
    <label>Ten tai khoan quan tri (>= 3 ky tu):</label><input name="username" placeholder="vd: quantri_ai" required minlength="3">
    <label>Mat khau moi (>= 6 ky tu):</label><input name="password" type="password" placeholder="Nhap mat khau..." required minlength="6">
    <label>Nhap lai mat khau lan 2:</label><input name="confirm_password" type="password" placeholder="Nhap lai mat khau..." required minlength="6">
    <button type="submit">Tao Tai khoan &amp; Luu ma hoa ac.db</button>
    __ERR__
  </form>
  <div class="hint">Thong tin duoc ma hoa AES-CTR+HMAC trong <code>ac.db</code>. Xoa file <code>ac.db</code> se khoi phuc trang thai khoi tao mac dinh.</div>
</div></body></html>
"""

LOGIN_HTML = """<!DOCTYPE html>
<html lang="vi"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dang nhap — MI50 Relay Hub</title>
<style>
  body{margin:0;background:#0f172a;color:#f1f5f9;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;}
  .box{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:24px;width:370px;}
  h2{margin:0 0 8px;color:#38bdf8;}
  label{display:block;font-size:13px;color:#94a3b8;margin:10px 0 4px;}
  input{width:100%;padding:9px;border-radius:8px;border:1px solid #334155;background:#0b1220;color:#fff;box-sizing:border-box;}
  button{width:100%;margin-top:16px;padding:10px;border:0;border-radius:8px;background:#0284c7;color:#fff;font-weight:700;cursor:pointer;}
  .hint{margin-top:14px;font-size:12px;color:#94a3b8;background:#0b1220;padding:10px;border-radius:8px;}
  .err{color:#f87171;font-size:13px;margin-top:8px;}
</style></head><body>
<div class="box">
  <h2>MI50 Relay Hub</h2>
  <div style="font-size:13px;color:#94a3b8;">Bao mat chong spam &amp; xac thuc ac.db</div>
  <form method="POST" action="/login">
    <label>Tai khoan:</label><input name="username" placeholder="Nhap tai khoan quan tri..." required>
    <label>Mat khau:</label><input name="password" type="password" placeholder="Nhap mat khau..." required>
    <button type="submit">Dang nhap</button>
    __ERR__
  </form>
  <div class="hint">
    Dang nhap bang tai khoan da luu trong file ma hoa <code>ac.db</code> (xoa <code>ac.db</code> de dat lai tu dau).
  </div>
  <hr style="border:0;border-top:1px solid #334155;margin:16px 0;">
  <div style="font-size:13px;font-weight:700;color:#fde68a;margin-bottom:6px;">Tai khoan con (Dang nhap bang API Key)</div>
  <form method="POST" action="/login_key">
    <input name="api_key" placeholder="Dan API Key da khai bao trong .txt..." required>
    <button type="submit" style="background:#16a34a;">Vao bang API Key</button>
  </form>
</div></body></html>
"""

DASH_HTML = r"""<!DOCTYPE html>
<html lang="vi"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MI50 Relay Hub — Discord Console</title>
<style>
  :root{
    --dc-rail:#1e1f22; --dc-side:#2b2d31; --dc-user:#232428; --dc-main:#313338;
    --dc-card:#2b2d31; --dc-sub:#1e1f22; --dc-hover:#35373c; --dc-active:#404249;
    --bd:#3f4147; --tx:#f2f3f5; --mu:#949ba4; --ac:#5865f2; --ac2:#38bdf8;
    --ok:#23a55a; --er:#da373c; --warn:#f0b232;
  }
  *{box-sizing:border-box;font-family:'gg sans','Segoe UI',system-ui,-apple-system,sans-serif;}
  html,body{margin:0;padding:0;height:100%;background:var(--dc-main);color:var(--tx);overflow:hidden;}
  /* Discord 3-Column App Shell */
  .dc-app{display:flex;height:100vh;width:100vw;overflow:hidden;}
  .dc-rail{width:64px;flex-shrink:0;background:var(--dc-rail);display:flex;flex-direction:column;align-items:center;padding:12px 0;gap:10px;border-right:1px solid #16171a;z-index:30;}
  .dc-srv{width:46px;height:46px;border-radius:16px;background:linear-gradient(135deg,#5865f2,#38bdf8);color:#fff;font-weight:900;font-size:13px;display:flex;align-items:center;justify-content:center;cursor:pointer;box-shadow:0 4px 14px rgba(88,101,242,.45);transition:border-radius .2s,transform .15s;letter-spacing:.3px;}
  .dc-srv:hover{border-radius:12px;transform:translateY(-1px);}
  .dc-rail-sep{width:30px;height:2px;background:#35363c;border-radius:2px;}
  .dc-rail-btn{width:44px;height:44px;border-radius:50%;background:#313338;color:#b5bac1;border:0;display:flex;align-items:center;justify-content:center;font-size:17px;cursor:pointer;transition:all .18s ease;padding:0;}
  .dc-rail-btn:hover,.dc-rail-btn.active{border-radius:14px;background:var(--ac);color:#fff;}
  .dc-rail-btn.green:hover,.dc-rail-btn.green.active{background:var(--ok);color:#fff;}

  /* Left Channel Sidebar */
  .dc-sidebar{width:258px;flex-shrink:0;background:var(--dc-side);display:flex;flex-direction:column;border-right:1px solid #1e1f22;z-index:25;}
  .dc-side-hd{height:50px;padding:0 14px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #1e1f22;background:var(--dc-side);flex-shrink:0;}
  .dc-side-title{font-size:15px;font-weight:800;color:#fff;letter-spacing:.2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
  .dc-channels{flex:1;overflow-y:auto;padding:10px 8px;display:flex;flex-direction:column;gap:2px;}
  .dc-channels::-webkit-scrollbar{width:5px;}
  .dc-channels::-webkit-scrollbar-thumb{background:#1e1f22;border-radius:99px;}
  .dc-cat{font-size:11px;font-weight:800;color:var(--mu);text-transform:uppercase;letter-spacing:.55px;padding:12px 8px 4px;user-select:none;}
  .dc-cat:first-child{padding-top:2px;}
  .dc-ch{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:6px;color:#949ba4;font-size:13.5px;font-weight:600;cursor:pointer;transition:background .12s,color .12s;user-select:none;border:0;background:transparent;width:100%;text-align:left;}
  .dc-ch:hover{background:var(--dc-hover);color:#dbdee1;}
  .dc-ch.active{background:var(--dc-active);color:#ffffff;font-weight:700;}
  .dc-ch .hash{font-size:16px;font-weight:700;color:#80848e;width:18px;text-align:center;flex-shrink:0;}
  .dc-ch.active .hash{color:#ffffff;}
  .dc-ch .ch-pill{margin-left:auto;font-size:10px;padding:1px 6px;border-radius:99px;background:rgba(35,165,90,.2);color:#4ade80;font-weight:800;}
  .dc-ch.danger{color:#f87171;}
  .dc-ch.danger:hover,.dc-ch.danger.active{background:rgba(218,55,60,.22);color:#fecaca;}

  /* Bottom Discord User Panel */
  .dc-userbar{background:var(--dc-user);padding:9px 10px;border-top:1px solid #1e1f22;display:flex;flex-direction:column;gap:6px;flex-shrink:0;}
  .dc-user-row{display:flex;align-items:center;justify-content:space-between;gap:6px;}
  .dc-dot{width:10px;height:10px;border-radius:50%;background:var(--ok);display:inline-block;flex-shrink:0;box-shadow:0 0 8px rgba(35,165,90,.7);}
  .dc-dot.off{background:var(--er);box-shadow:none;}

  /* Right Main Stage */
  .dc-main{flex:1;min-width:0;display:flex;flex-direction:column;background:var(--dc-main);height:100vh;overflow:hidden;}
  .dc-topbar{height:50px;flex-shrink:0;padding:0 16px;display:flex;align-items:center;justify-content:space-between;gap:10px;border-bottom:1px solid #1e1f22;background:var(--dc-main);}
  .dc-top-left{display:flex;align-items:center;gap:10px;min-width:0;overflow:hidden;}
  .dc-menu-btn{display:none;background:#2b2d31;color:#fff;border:1px solid var(--bd);border-radius:6px;padding:5px 10px;font-size:15px;cursor:pointer;}
  .dc-top-hash{font-size:20px;font-weight:800;color:#80848e;}
  .dc-top-title{font-size:15.5px;font-weight:800;color:#fff;white-space:nowrap;}
  .dc-top-sep{width:1px;height:20px;background:#3f4147;flex-shrink:0;}
  .dc-top-sub{font-size:12.5px;color:#b5bac1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
  .dc-content{flex:1;overflow-y:auto;padding:16px 20px 28px;}
  .dc-content::-webkit-scrollbar{width:8px;}
  .dc-content::-webkit-scrollbar-thumb{background:#1a1b1e;border-radius:99px;}
  .dc-view{display:none;max-width:1180px;margin:0 auto;}
  .dc-view.active{display:block;animation:dcFade .14s ease;}
  @keyframes dcFade{from{opacity:.5;transform:translateY(3px);}to{opacity:1;transform:none;}}
  .dc-backdrop{display:none;position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:20;}

  /* Surface Components */
  .card{background:var(--dc-card);border:1px solid var(--bd);border-radius:10px;padding:16px;margin-bottom:14px;}
  .card-sub{background:var(--dc-sub);border:1px solid var(--bd);border-radius:8px;padding:12px;}
  h1{margin:0;font-size:18px;color:#fff;}
  h2{margin:0 0 12px;font-size:15px;color:#f2f3f5;border-bottom:1px solid var(--bd);padding-bottom:8px;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;}
  .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;}
  .grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:12px;}
  .gpu{background:var(--dc-sub);border:1px solid var(--bd);border-radius:10px;padding:13px;}
  .bar{background:#111214;height:10px;border-radius:99px;overflow:hidden;margin:6px 0;}
  .fill{height:100%;background:linear-gradient(90deg,#5865f2,#23a55a);}
  input,select,textarea{width:100%;padding:8px 10px;border-radius:6px;border:1px solid #1e1f22;background:#1e1f22;color:#f2f3f5;font-size:13px;}
  input:focus,select:focus,textarea:focus{outline:1px solid var(--ac);}
  button{padding:8px 14px;border:0;border-radius:6px;font-weight:700;cursor:pointer;font-size:13px;transition:filter .15s;}
  button:hover{filter:brightness(1.08);}
  .bp{background:#5865f2;color:#fff;} .bd{background:#da373c;color:#fff;} .bo{background:#23a55a;color:#fff;} .bs{background:#4e5058;color:#fff;}
  .badge{padding:3px 9px;border-radius:99px;font-size:11.5px;font-weight:800;}
  .on{background:rgba(35,165,90,.22);color:#4ade80;} .off{background:rgba(218,55,60,.22);color:#f87171;} .warn{background:rgba(240,178,50,.22);color:#fbbf24;}
  .msgbox{background:#1e1f22;border:1px solid var(--bd);border-radius:8px;padding:10px;max-height:280px;overflow-y:auto;font-size:13px;}
  .mitem{margin-bottom:6px;padding-bottom:6px;border-bottom:1px solid #2b2d31;}
  code{background:#1e1f22;padding:2px 6px;border-radius:4px;color:#7dd3fc;font-family:Consolas,monospace;font-size:12.5px;}
  .chlog{background:#1e1f22;border:1px solid var(--bd);border-radius:10px;padding:14px;height:calc(100vh - 285px);min-height:360px;overflow-y:auto;font-size:14px;display:flex;flex-direction:column;gap:6px;}
  .cm{margin:2px 0;padding:10px 13px;border-radius:10px;white-space:pre-wrap;word-break:break-word;max-width:88%;line-height:1.5;}
  .cm.u{background:#5865f2;color:#fff;align-self:flex-end;}
  .cm.a{background:#2b2d31;border:1px solid var(--bd);align-self:flex-start;}
  .cm.r{color:#949ba4;font-size:12px;font-style:italic;align-self:flex-start;}
  .cm.e{background:rgba(218,55,60,.22);color:#fca5a5;align-self:flex-start;}
  table.toktbl{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px;}
  table.toktbl th,table.toktbl td{border-bottom:1px solid var(--bd);padding:8px 6px;text-align:left;vertical-align:middle;}
  table.toktbl th{color:var(--mu);font-weight:700;}
  .ios-wrap{display:inline-flex;align-items:center;gap:8px;cursor:pointer;user-select:none;font-size:12px;font-weight:700;color:#dbdee1;}
  .ios-sw{position:relative;display:inline-block;width:44px;height:24px;flex-shrink:0;}
  .ios-sw input{opacity:0;width:0;height:0;position:absolute;}
  .ios-slider{position:absolute;inset:0;background:#4e5058;border-radius:999px;transition:background .2s ease;}
  .ios-slider::before{content:"";position:absolute;width:20px;height:20px;left:2px;top:2px;background:#fff;border-radius:50%;box-shadow:0 2px 4px rgba(0,0,0,.35);transition:transform .2s cubic-bezier(.4,0,.2,1);}
  .ios-sw input:checked + .ios-slider{background:#23a55a;}
  .ios-sw input:checked + .ios-slider::before{transform:translateX(20px);}
  .ios-st{font-size:11px;min-width:30px;color:#949ba4;}
  .ios-st.on{color:#4ade80;}
  .mode-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px;margin-top:8px;}
  .mode-card{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:9px 11px;border-radius:8px;border:1px solid var(--bd);background:#1e1f22;transition:border-color .2s,background .2s;}
  .mode-card.active{border-color:#23a55a;background:rgba(35,165,90,.12);}
  .iso-tabs{display:none;flex-wrap:wrap;gap:6px;align-items:center;}
  .iso-tab{background:#2b2d31;color:#dbdee1;border:1px solid var(--bd);border-radius:6px;padding:6px 10px;font-size:12px;font-weight:700;cursor:pointer;}
  .iso-tab.active{background:#5865f2;color:#fff;border-color:#818cf8;}
  .cmd-toast{margin-bottom:12px;padding:9px 12px;border-radius:8px;border:1px solid #f0b232;background:rgba(240,178,50,.12);font-size:13px;color:#fde68a;white-space:pre-wrap;}
  .cmd-toast:empty{display:none;}
  .mi50-modal{position:fixed;inset:0;background:rgba(2,6,23,.82);backdrop-filter:blur(4px);display:none;align-items:center;justify-content:center;z-index:9999;padding:16px;}
  .mi50-modal-box{max-width:520px;width:100%;background:#2b2d31;border:2px solid #23a55a;border-radius:14px;padding:26px 24px;text-align:center;box-shadow:0 24px 60px rgba(0,0,0,.65);}
  .mi50-modal-box.err{border-color:#da373c;}
  .mi50-modal-title{font-size:21px;font-weight:800;color:#4ade80;margin-bottom:10px;}
  .mi50-modal-box.err .mi50-modal-title{color:#f87171;}
  .mi50-modal-body{font-size:14px;color:#dbdee1;line-height:1.65;margin-bottom:20px;word-break:break-word;}
  .mi50-modal-ok{background:#23a55a;color:#fff;font-size:15px;font-weight:800;padding:11px 42px;border-radius:8px;border:0;cursor:pointer;}
  .mi50-load-ov{position:fixed;inset:0;background:rgba(2,6,23,.86);backdrop-filter:blur(6px);display:none;align-items:center;justify-content:center;z-index:10000;padding:16px;}
  .mi50-load-box{max-width:500px;width:100%;background:#2b2d31;border:2px solid #5865f2;border-radius:16px;padding:28px 24px;text-align:center;box-shadow:0 24px 70px rgba(0,0,0,.55);}
  .mi50-spin-wrap{position:relative;width:94px;height:94px;margin:0 auto 14px;display:flex;align-items:center;justify-content:center;}
  .mi50-spin{position:absolute;inset:0;border-radius:50%;border:6px solid #1e1f22;border-top-color:#5865f2;border-right-color:#23a55a;animation:mi50spin 1s linear infinite;}
  @keyframes mi50spin{to{transform:rotate(360deg);}}
  .mi50-load-pct{font-size:24px;font-weight:800;color:#fff;}
  .mi50-load-bar{height:12px;background:#1e1f22;border-radius:999px;overflow:hidden;margin:12px 0 10px;border:1px solid var(--bd);}
  .mi50-load-fill{height:100%;width:0%;background:linear-gradient(90deg,#5865f2,#38bdf8,#23a55a);transition:width .35s ease;}

  @media (max-width: 900px){
    .dc-rail{display:none;}
    .dc-sidebar{position:fixed;left:-275px;top:0;bottom:0;transition:left .22s ease;box-shadow:6px 0 28px rgba(0,0,0,.6);}
    .dc-sidebar.open{left:0;}
    .dc-backdrop.open{display:block;}
    .dc-menu-btn{display:inline-flex;align-items:center;justify-content:center;}
    .dc-top-sub,.dc-top-sep{display:none;}
    .dc-content{padding:12px 12px 24px;}
  }
</style></head><body>
<div id="mi50LoadOverlay" class="mi50-load-ov">
  <div id="mi50LoadBox" class="mi50-load-box" style="border:2px solid #23a55a;">
    <div class="mi50-spin-wrap"><div id="mi50LoadSpin" class="mi50-spin"></div><div id="mi50LoadPct" class="mi50-load-pct">0%</div></div>
    <div id="mi50LoadTitle" style="font-size:19px;font-weight:800;color:#4ade80;margin-bottom:6px;">START LLM — DANG LOAD MO HINH...</div>
    <div id="mi50LoadName" style="font-size:14px;font-weight:700;color:#f2f3f5;word-break:break-word;"></div>
    <div class="mi50-load-bar"><div id="mi50LoadFill" class="mi50-load-fill"></div></div>
    <div id="mi50LoadStage" style="font-size:13px;color:#dbdee1;margin-bottom:6px;">Dang khoi tao tien trinh...</div>
    <div id="mi50LoadMeta" style="font-size:12px;color:#949ba4;margin-bottom:10px;"></div>
    <div id="mi50LoadNotice" style="font-size:12px;color:#4ade80;background:rgba(35,165,90,.14);border:1px solid rgba(35,165,90,.45);border-radius:8px;padding:8px 10px;">
      Vui long cho hoan tat (100%). He thong tam khoa thao tac dung/chuyen model de tranh treo GPU/ROCm.
    </div>
    <button id="mi50LoadForceBtn" class="bd" type="button" style="display:none;margin-top:12px;" onclick="forceUnlockLoadStop()">Qua lau? Ep huy nap (Emergency Stop)</button>
  </div>
</div>
<div id="mi50Modal" class="mi50-modal">
  <div id="mi50ModalBox" class="mi50-modal-box">
    <div id="mi50ModalTitle" class="mi50-modal-title">DA LOAD XONG MO HINH!</div>
    <div id="mi50ModalBody" class="mi50-modal-body"></div>
    <button class="mi50-modal-ok" type="button" onclick="closeLoadModal()">OK</button>
  </div>
</div>

<div class="dc-app">
  <!-- Discord Server Rail -->
  <div class="dc-rail">
    <div class="dc-srv" title="MI50 AI Local Server" onclick="selectDiscordChannel('view_gpu')">MI50</div>
    <div class="dc-rail-sep"></div>
    <button class="dc-rail-btn active" id="rail_view_gpu" title="Tong quan GPU MI50" onclick="selectDiscordChannel('view_gpu')">&#128421;</button>
    <button class="dc-rail-btn green admin-only" id="rail_view_models" title="Mo hinh AI &amp; Engine" onclick="selectDiscordChannel('view_models')">&#9889;</button>
    <button class="dc-rail-btn" id="rail_view_chat" title="Chat thu AI Local" onclick="selectDiscordChannel('view_chat')">&#128172;</button>
    <button class="dc-rail-btn admin-only" id="rail_view_bench" title="Bao cao toc do tok/s" onclick="selectDiscordChannel('view_bench')">&#128200;</button>
    <button class="dc-rail-btn admin-only" id="rail_view_download" title="Tai Model &amp; Collections" onclick="selectDiscordChannel('view_download')">&#11015;</button>
    <button class="dc-rail-btn" id="rail_view_api" title="Link API &amp; Harness" onclick="selectDiscordChannel('view_api')">&#128279;</button>
    <button class="dc-rail-btn admin-only" id="rail_view_net" title="Mang &amp; Cloudflare" onclick="selectDiscordChannel('view_net')">&#127760;</button>
  </div>

  <div id="dcBackdrop" class="dc-backdrop" onclick="toggleMobileSidebar(false)"></div>

  <!-- Discord Left Channel Menu -->
  <aside id="dcSidebar" class="dc-sidebar">
    <div class="dc-side-hd">
      <div class="dc-side-title">MI50 Relay Hub</div>
      <span id="ubBadge" class="badge off" style="font-size:10.5px;">OFFLINE</span>
    </div>
    <nav class="dc-channels">
      <div class="dc-cat">Tong quan &amp; Phan cung</div>
      <button type="button" class="dc-ch active" data-ch="view_gpu" onclick="selectDiscordChannel('view_gpu')"><span class="hash">#</span><span>tong-quan-gpu</span></button>

      <div class="dc-cat">Dieu khien AI &amp; Chat</div>
      <button type="button" class="dc-ch admin-only" data-ch="view_models" onclick="selectDiscordChannel('view_models')"><span class="hash">#</span><span>mo-hinh-ai-engine</span><span class="ch-pill">LIVE</span></button>
      <button type="button" class="dc-ch" data-ch="view_chat" onclick="selectDiscordChannel('view_chat')"><span class="hash">#</span><span>chat-thu-ai</span></button>
      <button type="button" class="dc-ch admin-only" data-ch="view_bench" onclick="selectDiscordChannel('view_bench')"><span class="hash">#</span><span>bao-cao-toc-do-toks</span></button>

      <div class="dc-cat admin-only">Quan ly Kho Model</div>
      <button type="button" class="dc-ch admin-only" data-ch="view_default" onclick="selectDiscordChannel('view_default')"><span class="hash">#</span><span>mac-dinh-khi-boot</span></button>
      <button type="button" class="dc-ch admin-only" data-ch="view_download" onclick="selectDiscordChannel('view_download')"><span class="hash">#</span><span>tai-model-collections</span></button>
      <button type="button" class="dc-ch admin-only" data-ch="view_storage" onclick="selectDiscordChannel('view_storage')"><span class="hash">#</span><span>thu-muc-va-xoa-model</span></button>

      <div class="dc-cat">API, Rules &amp; Key</div>
      <button type="button" class="dc-ch" data-ch="view_api" onclick="selectDiscordChannel('view_api')"><span class="hash">#</span><span>api-harness-hermes</span></button>
      <button type="button" class="dc-ch admin-only" data-ch="view_rules" onclick="selectDiscordChannel('view_rules')"><span class="hash">#</span><span>rules-va-skills-md</span></button>
      <button type="button" class="dc-ch" data-ch="view_keys" onclick="selectDiscordChannel('view_keys')"><span class="hash">#</span><span>danh-sach-api-key</span></button>

      <div class="dc-cat admin-only">He thong Ubuntu</div>
      <button type="button" class="dc-ch admin-only" data-ch="view_net" onclick="selectDiscordChannel('view_net')"><span class="hash">#</span><span>mang-lan-cloudflare</span></button>
      <button type="button" class="dc-ch admin-only" data-ch="view_admin" onclick="selectDiscordChannel('view_admin')"><span class="hash">#</span><span>mat-khau-va-chat-2c</span></button>
      <button type="button" class="dc-ch admin-only danger" data-ch="view_power" onclick="selectDiscordChannel('view_power')"><span class="hash">!</span><span>nguon-may-chu</span></button>
    </nav>

    <!-- Discord Bottom User Status Bar -->
    <div class="dc-userbar">
      <div class="dc-user-row">
        <div style="display:flex;align-items:center;gap:7px;min-width:0;">
          <span id="dcStatusDot" class="dc-dot off"></span>
          <span id="roleBadge" class="badge on" style="font-size:10.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">ADMIN</span>
        </div>
        <a href="/logout" style="text-decoration:none;"><button class="bs" style="padding:4px 9px;font-size:11.5px;">Dang xuat</button></a>
      </div>
      <div id="ubInfo" style="font-size:11px;color:#949ba4;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">Dang cho may Ubuntu ket noi...</div>
    </div>
  </aside>

  <!-- Discord Main Content Stage -->
  <main class="dc-main">
    <header class="dc-topbar">
      <div class="dc-top-left">
        <button type="button" class="dc-menu-btn" onclick="toggleMobileSidebar(true)">&#9776;</button>
        <span class="dc-top-hash">#</span>
        <span id="dcTopTitle" class="dc-top-title">tong-quan-gpu</span>
        <span class="dc-top-sep"></span>
        <span id="userReadonlyModel" class="dc-top-sub">Dang dong bo trang thai MI50...</span>
      </div>
      <div class="row admin-only" style="gap:6px;flex-shrink:0;">
        <button type="button" class="bo" style="padding:5px 11px;font-size:12px;" onclick="selectDiscordChannel('view_models')">&#9654; Dieu khien Model</button>
      </div>
    </header>

    <div class="dc-content">
      <div id="liveActivityBanner" style="display:none;margin-bottom:12px;padding:11px 14px;border-radius:8px;border:2px solid #f0b232;background:rgba(240,178,50,.14);font-size:13px;line-height:1.6;"></div>
      <div id="cmdStatus" class="cmd-toast"></div>

      <!-- CHANNEL 1: TONG QUAN & GPU -->
      <section id="view_gpu" class="dc-view active">
        <div class="card">
          <h2><span>Trang thai GPU MI50 tren may Ubuntu</span><button type="button" class="bp admin-only" style="padding:5px 12px;font-size:12px;" onclick="selectDiscordChannel('view_models')">Chon &amp; Chay Model &rarr;</button></h2>
          <div style="font-size:13px;margin-bottom:12px;line-height:1.75;background:#1e1f22;padding:11px 13px;border-radius:8px;border:1px solid var(--bd);">
            <b>Model dang chay:</b> <code id="activeModel">--</code><br>
            <b>VRAM dang su dung (Thuc te):</b> <code id="vramActiveInfo">--</code><br>
            <b>Mac dinh khi mo may:</b> <code id="defModelInfo">Chua dat (khong tu chay khi boot)</code>
          </div>
          <div id="sysComputeBar" style="margin-bottom:12px;padding:9px 11px;border-radius:8px;border:1px solid #5865f2;background:rgba(88,101,242,.12);font-size:12.5px;color:#e0e7ff;">
            He thong phan cung: Dang kiem tra CPU / RAM / GPU...
          </div>
          <div id="gpuList" class="grid2">Chua co du lieu tu Ubuntu...</div>
        </div>

        <div class="card admin-only">
          <h2><span>Che do phan bo GPU MI50</span><code id="gpuModeSummary" style="color:#7dd3fc;">1. Tu dong (Mac dinh)</code></h2>
          <div class="row" style="align-items:center;gap:8px;flex-wrap:wrap;">
            <select id="gpuModeSel" style="flex:1;min-width:260px;" onchange="onGpuModeSelectChange('gpuModeSel','gpuIsoTabs',true)">
              <option value="smart" selected>1. Tu dong (Vua 16GB -&gt; GPU 1 | Nang -&gt; nhieu GPU) (Mac dinh)</option>
              <option value="all">2. Chia theo ti le VRAM trong cua card roi (Tu tran RAM CPU neu thieu)</option>
              <option value="isolate">3. Co lap GPU (Chi chon 1 trong cac GPU dang cam)</option>
            </select>
          </div>
          <div id="gpuIsoTabs" style="display:none;margin-top:8px;"></div>
        </div>
      </section>

      <!-- CHANNEL 2: MO HINH AI & ENGINE -->
      <section id="view_models" class="dc-view admin-only">
        <div class="card" style="border-color:#23a55a;">
          <h2>
            <span>Chon Mo hinh AI &amp; Engine tang toc MI50</span>
            <div class="row" style="gap:8px;">
              <button type="button" class="bo" onclick="startRemote()">&#9654; Start LLM (Chay Model nay)</button>
              <button type="button" style="background:#d97706;color:#fff;" onclick="stopRemote()">&#9208; Stop LLM (Dung &amp; Xa VRAM)</button>
            </div>
          </h2>

          <div class="grid2">
            <div>
              <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px;gap:6px;flex-wrap:wrap;">
                <label style="font-size:12px;color:#b5bac1;font-weight:700;">Chon Model chay ngay:</label>
                <div class="row" style="gap:6px;">
                  <button id="btnPickTrad" type="button" class="bp" style="padding:4px 10px;font-size:11.5px;" onclick="setModelPickMode('traditional')">1. Truyen thong (GGUF don)</button>
                  <button id="btnPickCol" type="button" class="bs" style="padding:4px 10px;font-size:11.5px;border:1px solid #38bdf8;color:#7dd3fc;" onclick="setModelPickMode('collections')">2. Loai [Collections] (ISTA-DASLab)</button>
                </div>
              </div>
              <select id="modelSel" onchange="updateHubVramInfo()"></select>
              <div id="collectionFilesPanel" style="display:none;margin-top:8px;padding:9px 11px;border-radius:8px;border:1px solid #38bdf8;background:#1e1f22;font-size:12px;line-height:1.6;">
                <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px;gap:6px;flex-wrap:wrap;">
                  <b style="color:#7dd3fc;">Che do [Collections] &mdash; Toan bo file dinh kem cua Model:</b>
                  <button type="button" class="bs" style="padding:2px 8px;font-size:11px;border:1px solid #23a55a;color:#4ade80;" onclick="openHfCollectionsPanel()">+ Mo Kho tai Collections</button>
                </div>
                <div id="colMainFileInfo" style="color:#e2e8f0;margin-bottom:6px;">File 1 (Model chinh): --</div>
                <div style="margin-bottom:6px;">
                  <label style="display:block;font-size:11.5px;color:#fde68a;margin-bottom:3px;">File 2 (Bang N-gram / Shard 00002 bat buoc &mdash; Tu dong tao symlink khi chay):</label>
                  <select id="colNgramSel" style="width:100%;" onchange="renderCollectionBindStatus()"></select>
                  <div id="colBindStatus" style="margin-top:4px;font-size:11.5px;"></div>
                </div>
                <div>
                  <label style="display:block;font-size:11.5px;color:#949ba4;margin-bottom:3px;">File 3 (Vision mmproj — Tuy chon cho doc anh):</label>
                  <select id="colMmprojSel" style="width:100%;"></select>
                </div>
              </div>

              <div class="row" style="margin-top:8px;">
                <select id="ctxSel" style="flex:1;" onchange="updateHubVramInfo()">
                  <option value="auto" selected>Auto theo layers×kv_heads×head_dim (Full GPU)</option>
                  <option value="auto_ram">Auto gop VRAM + 1/2 RAM he thong (Mo rong)</option>
                  <option value="262144">262144 (256K)</option>
                  <option value="196608">196608 (192K)</option>
                  <option value="131072">131072 (128K)</option>
                  <option value="98304">98304 (96K)</option>
                  <option value="65536">65536 (64K)</option>
                  <option value="49152">49152 (48K)</option>
                  <option value="32768">32768 (32K)</option>
                  <option value="16384">16384 (16K)</option>
                  <option value="8192">8192 (8K)</option>
                  <option value="4096">4096 (4K)</option>
                </select>
                <select id="kvSel" style="width:116px;" onchange="updateHubVramInfo()">
                  <option value="">KV: Auto</option>
                  <option value="q4_0">q4_0</option>
                  <option value="q8_0">q8_0</option>
                  <option value="f16">f16</option>
                </select>
                <select id="parallelSel" style="width:176px;" onchange="updateHubVramInfo()" title="Toi uu 1 den 3 Agent song song tren 2x MI50 (-np)">
                  <option value="1" selected>1 Agent (Full Context)</option>
                  <option value="2">2 Agent song song (-np 2)</option>
                  <option value="3">3 Agent song song (-np 3)</option>
                </select>
              </div>
              <div id="hubVramInfo" style="margin-top:8px;font-size:12px;color:#7dd3fc;"></div>
              <div id="hubPreRunAdvice" style="margin-top:6px;"></div>

              <div class="card-sub" style="margin-top:10px;">
                <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px;flex-wrap:wrap;gap:6px;">
                  <div style="font-size:12px;font-weight:700;color:#7dd3fc;">Che do Engine AI (Gat ON/OFF &mdash; Tat mode moi se quay ve Mode 1 cu):</div>
                  <div class="row" style="gap:8px;align-items:center;">
                    <label class="ios-wrap" style="padding:3px 9px;border:1px solid #23a55a;border-radius:999px;background:rgba(35,165,90,.18);" title="Giam xung dot ACE queue tren MI50 ROCm 6.3 (+36% den +91% tok/s)">
                      <span style="color:#86efac;font-weight:700;font-size:11.5px;">HBM2 Turbo Q=2</span>
                      <span class="ios-sw"><input id="turboQ2Sw" type="checkbox" checked onchange="document.getElementById('lblTurboQ2').innerText=this.checked?'BAT':'TAT';document.getElementById('lblTurboQ2').className='ios-st'+(this.checked?' on':'');"><span class="ios-slider"></span></span>
                      <span id="lblTurboQ2" class="ios-st on">BAT</span>
                    </label>
                    <span id="engActivePill" class="badge on" style="font-size:11px;">Mode 1: Upstream (Mac dinh)</span>
                  </div>
                </div>
                <div class="mode-grid">
                  <div id="mc_rocm_gfx906" class="mode-card active">
                    <div><div style="font-size:12px;font-weight:700;color:#f2f3f5;">1. ROCm Upstream (Mode cu) <span id="engSt_rocm_gfx906" style="font-size:10px;color:#4ade80;"></span></div><div style="font-size:11px;color:#949ba4;">An toan, ho tro Qwen4 + moi model moi</div></div>
                    <label class="ios-sw"><input id="engMode_rocm_gfx906" type="checkbox" checked onchange="selectEngineMode('rocm_gfx906',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="mc_gfx906_iacop" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;color:#34d399;">2. Fork iacopPBK (Mode moi) <span id="engSt_gfx906_iacop" style="font-size:10px;color:#fbbf24;"></span></div><div style="font-size:11px;color:#949ba4;">HIP DPP + Wave64 MMVQ (model doi cu)</div></div>
                    <label class="ios-sw"><input id="engMode_gfx906_iacop" type="checkbox" onchange="selectEngineMode('gfx906_iacop',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="mc_gfx906_furnace" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;color:#38bdf8;">3. Fork Furnace (Khuyen dung) <span id="engSt_gfx906_furnace" style="font-size:10px;color:#fbbf24;"></span></div><div style="font-size:11px;color:#949ba4;">rocBLAS-free (+91% Qwen4, +94% Muse-30B)</div></div>
                    <label class="ios-sw"><input id="engMode_gfx906_furnace" type="checkbox" onchange="selectEngineMode('gfx906_furnace',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="mc_vulkan" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;color:#f2f3f5;">4. Vulkan RADV Du phong <span id="engSt_vulkan" style="font-size:10px;color:#949ba4;"></span></div><div style="font-size:11px;color:#949ba4;">Mesa RADV chong PageFault</div></div>
                    <label class="ios-sw"><input id="engMode_vulkan" type="checkbox" onchange="selectEngineMode('vulkan',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="mc_cpu_only" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;color:#fde68a;">5. Chay CPU + RAM <span id="engSt_cpu_only" style="font-size:10px;color:#949ba4;"></span></div><div style="font-size:11px;color:#949ba4;">Khong dung VGA roi (-ngl 0)</div></div>
                    <label class="ios-sw"><input id="engMode_cpu_only" type="checkbox" onchange="selectEngineMode('cpu_only',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="mc_vllm_tp" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;color:#f2f3f5;">6. vLLM Tensor Parallel <span id="engSt_vllm_tp" style="font-size:10px;color:#949ba4;"></span></div><div style="font-size:11px;color:#fbbf24;">Chi Safetensors/AWQ (KHONG .gguf)</div></div>
                    <label class="ios-sw"><input id="engMode_vllm_tp" type="checkbox" onchange="selectEngineMode('vllm_tp',this)"><span class="ios-slider"></span></label>
                  </div>
                </div>
              </div>
            </div>

            <div style="display:flex;flex-direction:column;gap:10px;">
              <div class="card-sub">
                <div style="font-size:12.5px;font-weight:700;color:#7dd3fc;margin-bottom:8px;">Tham so Split, Sampling &amp; Bang thong PCIe</div>
                <div class="row">
                  <select id="splitModeSel" style="flex:1;">
                    <option value="layer" selected>Split: Layer (Mac dinh an toan cho MI50)</option>
                    <option value="row">Split: Row (Khong ho tro tren MI50 VMM=no)</option>
                  </select>
                  <select id="cacheReuseSel" style="width:165px;">
                    <option value="512" selected>Cache Reuse: 512</option>
                    <option value="256">Cache Reuse: 256</option>
                    <option value="0">Cache Reuse: Tat (0)</option>
                  </select>
                  <label class="ios-wrap" style="padding:4px 8px;border:1px solid var(--bd);border-radius:6px;background:#2b2d31;">
                    <span>FlashAttn</span>
                    <span class="ios-sw"><input id="faSel" type="checkbox" checked onchange="document.getElementById('lblFa').innerText=this.checked?'BAT':'TAT';document.getElementById('lblFa').className='ios-st'+(this.checked?' on':'');updateHubVramInfo();"><span class="ios-slider"></span></span>
                    <span id="lblFa" class="ios-st on">BAT</span>
                  </label>
                </div>
                <div class="row" style="margin-top:8px;gap:8px;flex-wrap:wrap;">
                  <label style="font-size:12px;color:#7dd3fc;">Temp:<input id="tempInp" type="number" step="0.05" min="0" max="2" value="1.0" style="width:66px;margin-left:4px;"></label>
                  <label style="font-size:12px;color:#7dd3fc;">Top-P:<input id="topPInp" type="number" step="0.01" min="0" max="1" value="0.95" style="width:68px;margin-left:4px;"></label>
                  <label style="font-size:12px;color:#7dd3fc;">Top-K:<input id="topKInp" type="number" step="1" min="0" max="500" value="64" style="width:66px;margin-left:4px;"></label>
                  <label style="font-size:12px;color:#fde68a;">Reasoning:
                    <select id="reasonSel" style="width:115px;margin-left:4px;" onchange="updateHubVramInfo()">
                      <option value="low">low</option>
                      <option value="medium">medium</option>
                      <option value="high">high</option>
                      <option value="xhigh" selected>xhigh</option>
                    </select>
                  </label>
                </div>
                <div class="row" style="margin-top:8px;">
                  <label style="font-size:12px;color:#7dd3fc;font-weight:700;">PCIe dong bo:</label>
                  <select id="pcieBwSel" style="flex:1;min-width:200px;" onchange="updatePcieBwNotice('pcieBwSel','pcieBwNotice')">
                    <option value="auto" selected>Tu dong lay khe thap nhat (Khuyen dung)</option>
                    <option value="x16">PCIe x16 (Full toc do)</option>
                    <option value="x8">PCIe x8 (Dong bo chung)</option>
                    <option value="x4">PCIe x4 (Khi cam card khe x4 / riser)</option>
                  </select>
                </div>
                <div id="pcieBwNotice" style="margin-top:6px;padding:7px 9px;border-radius:6px;border:1px solid var(--bd);background:#2b2d31;font-size:11.5px;line-height:1.55;color:#dbdee1;"></div>
              </div>

              <div class="card-sub" style="border-color:#5865f2;">
                <div class="row" style="justify-content:space-between;margin-bottom:6px;">
                  <b style="font-size:12.5px;color:#fde68a;">Rules &amp; Skills (.md) cho Model dang chon</b>
                  <label class="ios-wrap"><span>Ap dung</span><span class="ios-sw"><input id="selRuleEnSw" type="checkbox" checked onchange="document.getElementById('lblSelRuleEn').innerText=this.checked?'BAT':'TAT';document.getElementById('lblSelRuleEn').className='ios-st'+(this.checked?' on':'');"><span class="ios-slider"></span></span><span id="lblSelRuleEn" class="ios-st on">BAT</span></label>
                </div>
                <div style="font-size:11.5px;color:#949ba4;margin-bottom:6px;">Model: <code id="selRuleModelBadge">--</code></div>
                <select id="selRulePickSel" style="width:100%;margin-bottom:8px;"><option value="">-- Khong dung Rule --</option></select>
                <div id="selSkillsPickBox" class="row" style="gap:6px;flex-wrap:wrap;font-size:12px;color:#dbdee1;margin-bottom:8px;">Chua co file Skill .md nao.</div>
                <div class="row">
                  <button class="bo" type="button" onclick="saveInlineModelRule('main')">Luu &amp; Ap dung (MODEL_RULES_MAP.md)</button>
                </div>
                <div id="selRulesStatusMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
                <div id="selRulesMapList" style="margin-top:8px;overflow-x:auto;"></div>
              </div>
            </div>
          </div>
        </div>

        <div class="card">
          <h2><span>Log Server llama.cpp truc tiep</span></h2>
          <pre id="hubLogBox" style="background:#1e1f22;border:1px solid var(--bd);border-radius:8px;padding:10px;font-size:12px;max-height:220px;overflow:auto;color:#dbdee1;margin:0;white-space:pre-wrap;">Dang tai log...</pre>
        </div>
      </section>

      <!-- CHANNEL 3: CHAT THU AI -->
      <section id="view_chat" class="dc-view">
        <div class="card" style="margin-bottom:0;">
          <h2>
            <span class="row" style="gap:10px;"><span>Chat thu AI Local</span><span id="chVerdict" class="badge off">CHUA THU</span></span>
            <div class="row" style="min-width:250px;">
              <span style="font-size:12px;color:#fde68a;">API Key:</span>
              <select id="chApiKeySel" style="width:auto;min-width:190px;"></select>
            </div>
          </h2>
          <div style="font-size:12px;color:var(--mu);margin-bottom:8px;" id="chStat"></div>
          <div id="chLog" class="chlog"></div>
          <div class="row" style="margin-top:10px;align-items:stretch;">
            <textarea id="chInput" rows="2" style="flex:1;min-width:200px;" placeholder="Nhan tin cho AI Local... (Enter = gui, Shift+Enter = xuong dong)"></textarea>
            <button class="bo" id="chSend" onclick="chatSend()">Gui</button>
            <button class="bd" id="chStop" onclick="chatStop()" style="display:none;">Dung</button>
            <button class="bp" onclick="chatQuick()">Test nhanh</button>
            <button class="bs" onclick="chatClear()">Xoa</button>
          </div>
        </div>
      </section>

      <!-- CHANNEL 4: BAO CAO TOC DO TOK/S -->
      <section id="view_bench" class="dc-view admin-only">
        <div class="card">
          <h2>
            <span class="row" style="gap:10px;"><span>Bao cao Toc do Sinh Token (tok/s) theo tung Mo hinh</span><span id="benchCountBadge" class="badge on">0 ket qua</span></span>
            <div class="row" style="gap:8px;">
              <button class="bp" type="button" onclick="copyBenchReportMd()">Copy Bao cao (.md)</button>
              <button class="bd" type="button" onclick="clearBenchmarksRemote()">Xoa lich su test</button>
            </div>
          </h2>
          <div style="font-size:12px;color:var(--mu);margin-bottom:8px;">Tu dong ghi nhan moi khi ban bam <b>Test nhanh</b> hoac chat thu AI | File luu: <code>~/.mi50_model_benchmarks.md</code> <span id="benchStatusMsg" style="color:#fbbf24;margin-left:8px;"></span></div>
          <div style="overflow-x:auto;">
            <table class="toktbl">
              <thead>
                <tr>
                  <th>Mo hinh</th>
                  <th>Gen (tok/s)</th>
                  <th>Prefill (tok/s)</th>
                  <th>Output (tok)</th>
                  <th>Context</th>
                  <th>KV</th>
                  <th>Engine</th>
                  <th>GPU / Split</th>
                  <th>Thoi gian do</th>
                </tr>
              </thead>
              <tbody id="benchTableBody"><tr><td colspan="9" style="color:var(--mu);">Chua co ket qua test nao — hay chay model va bam <b>Test nhanh</b> o kenh Chat thu AI.</td></tr></tbody>
            </table>
          </div>
        </div>
      </section>

      <!-- CHANNEL 5: MO HINH MAC DINH KHI BOOT -->
      <section id="view_default" class="dc-view admin-only">
        <div class="card">
          <h2>
            <span>Mo Hinh Mac Dinh Moi Khi Mo May (Dong bo Web &amp; Local)</span>
            <div class="row" style="gap:10px;">
              <label class="ios-wrap">
                <span>Tu chay khi mo may</span>
                <span class="ios-sw"><input id="defAutoSw" type="checkbox" onchange="onDefAutoToggle(this)"><span class="ios-slider"></span></span>
                <span id="lblDefAuto" class="ios-st">TAT</span>
              </label>
              <button class="bo" onclick="setDefaultRemote(true)">Luu cau hinh mac dinh</button>
            </div>
          </h2>

          <div class="card-sub" style="margin-bottom:10px;">
            <div class="row" style="justify-content:space-between;margin-bottom:6px;">
              <span style="font-size:12px;color:#fde68a;font-weight:700;">Che do GPU mac dinh: <code id="defGpuModeSummary" style="color:#7dd3fc;">1. Tu dong (Mac dinh)</code></span>
            </div>
            <select id="defGpuModeSel" onchange="onGpuModeSelectChange('defGpuModeSel','defGpuIsoTabs',false)">
              <option value="smart" selected>1. Tu dong (Vua 16GB -&gt; GPU 1 | Nang -&gt; nhieu GPU) (Mac dinh)</option>
              <option value="all">2. Chia theo ti le VRAM trong cua card roi (Tu tran RAM CPU neu thieu)</option>
              <option value="isolate">3. Co lap GPU (Chi chon 1 trong cac GPU dang cam)</option>
            </select>
            <div id="defGpuIsoTabs" style="display:none;margin-top:8px;"></div>
          </div>

          <div class="grid2">
            <div>
              <label style="display:block;font-size:12px;color:#b5bac1;margin-bottom:4px;">Chon Model mac dinh khi khoi dong:</label>
              <select id="defModelSel" onchange="updateDefVramInfo()"></select>
              <div class="row" style="margin-top:8px;">
                <select id="defCtxSel" style="flex:1;" onchange="updateDefVramInfo()">
                  <option value="auto" selected>Auto theo layers×kv_heads×head_dim (Full GPU)</option>
                  <option value="auto_ram">Auto gop VRAM + 1/2 RAM he thong (Mo rong)</option>
                  <option value="262144">262144 (256K)</option>
                  <option value="196608">196608 (192K)</option>
                  <option value="131072">131072 (128K)</option>
                  <option value="98304">98304 (96K)</option>
                  <option value="65536">65536 (64K)</option>
                  <option value="49152">49152 (48K)</option>
                  <option value="32768">32768 (32K)</option>
                  <option value="16384">16384 (16K)</option>
                  <option value="8192">8192 (8K)</option>
                  <option value="4096">4096 (4K)</option>
                </select>
                <select id="defKvSel" style="width:116px;" onchange="updateDefVramInfo()">
                  <option value="">KV: Auto</option>
                  <option value="q8_0">q8_0</option>
                  <option value="q4_0">q4_0</option>
                  <option value="f16">f16</option>
                </select>
                <select id="defParallelSel" style="width:176px;" onchange="updateDefVramInfo()">
                  <option value="1" selected>1 Agent (Full Context)</option>
                  <option value="2">2 Agent song song (-np 2)</option>
                  <option value="3">3 Agent song song (-np 3)</option>
                </select>
              </div>
              <div class="row" style="margin-top:6px;">
                <select id="defSplitModeSel" style="flex:1;">
                  <option value="layer" selected>Split: Layer (Mac dinh an toan)</option>
                  <option value="row">Split: Row</option>
                </select>
                <select id="defCacheReuseSel" style="width:165px;">
                  <option value="512" selected>Cache Reuse: 512</option>
                  <option value="256">Cache Reuse: 256</option>
                  <option value="0">Cache Reuse: Tat (0)</option>
                </select>
                <label class="ios-wrap" style="padding:4px 8px;border:1px solid var(--bd);border-radius:6px;background:#1e1f22;">
                  <span>FlashAttn</span>
                  <span class="ios-sw"><input id="defFaSel" type="checkbox" checked onchange="document.getElementById('lblDefFa').innerText=this.checked?'BAT':'TAT';document.getElementById('lblDefFa').className='ios-st'+(this.checked?' on':'');updateDefVramInfo();"><span class="ios-slider"></span></span>
                  <span id="lblDefFa" class="ios-st on">BAT</span>
                </label>
              </div>

              <div class="card-sub" style="margin-top:8px;">
                <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px;flex-wrap:wrap;gap:6px;">
                  <div style="font-size:12px;font-weight:700;color:#7dd3fc;">Engine mac dinh khi boot:</div>
                  <label class="ios-wrap" style="padding:3px 9px;border:1px solid #23a55a;border-radius:999px;background:rgba(35,165,90,.18);">
                    <span style="color:#86efac;font-weight:700;font-size:11.5px;">HBM2 Turbo Q=2</span>
                    <span class="ios-sw"><input id="defTurboQ2Sw" type="checkbox" checked onchange="document.getElementById('lblDefTurboQ2').innerText=this.checked?'BAT':'TAT';document.getElementById('lblDefTurboQ2').className='ios-st'+(this.checked?' on':'');"><span class="ios-slider"></span></span>
                    <span id="lblDefTurboQ2" class="ios-st on">BAT</span>
                  </label>
                </div>
                <div class="mode-grid">
                  <div id="dmc_rocm_gfx906" class="mode-card active">
                    <div><div style="font-size:12px;font-weight:700;">1. ROCm Upstream <span id="defEngSt_rocm_gfx906" style="font-size:10px;color:#4ade80;"></span></div><div style="font-size:11px;color:#949ba4;">Mode cu mac dinh</div></div>
                    <label class="ios-sw"><input id="defEngMode_rocm_gfx906" type="checkbox" checked onchange="selectDefEngineMode('rocm_gfx906',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="dmc_gfx906_iacop" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;color:#34d399;">2. Fork iacopPBK <span id="defEngSt_gfx906_iacop" style="font-size:10px;color:#fbbf24;"></span></div><div style="font-size:11px;color:#949ba4;">DPP + Wave64 MMVQ</div></div>
                    <label class="ios-sw"><input id="defEngMode_gfx906_iacop" type="checkbox" onchange="selectDefEngineMode('gfx906_iacop',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="dmc_gfx906_furnace" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;color:#38bdf8;">3. Fork Furnace <span id="defEngSt_gfx906_furnace" style="font-size:10px;color:#fbbf24;"></span></div><div style="font-size:11px;color:#949ba4;">rocBLAS-free Qwen/MoE</div></div>
                    <label class="ios-sw"><input id="defEngMode_gfx906_furnace" type="checkbox" onchange="selectDefEngineMode('gfx906_furnace',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="dmc_vulkan" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;">4. Vulkan RADV <span id="defEngSt_vulkan" style="font-size:10px;color:#949ba4;"></span></div><div style="font-size:11px;color:#949ba4;">Mesa RADV</div></div>
                    <label class="ios-sw"><input id="defEngMode_vulkan" type="checkbox" onchange="selectDefEngineMode('vulkan',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="dmc_cpu_only" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;color:#fde68a;">5. Chay CPU + RAM <span id="defEngSt_cpu_only" style="font-size:10px;color:#949ba4;"></span></div><div style="font-size:11px;color:#949ba4;">-ngl 0</div></div>
                    <label class="ios-sw"><input id="defEngMode_cpu_only" type="checkbox" onchange="selectDefEngineMode('cpu_only',this)"><span class="ios-slider"></span></label>
                  </div>
                  <div id="dmc_vllm_tp" class="mode-card">
                    <div><div style="font-size:12px;font-weight:700;">6. vLLM TP <span id="defEngSt_vllm_tp" style="font-size:10px;color:#949ba4;"></span></div><div style="font-size:11px;color:#fbbf24;">Chi AWQ/GPTQ</div></div>
                    <label class="ios-sw"><input id="defEngMode_vllm_tp" type="checkbox" onchange="selectDefEngineMode('vllm_tp',this)"><span class="ios-slider"></span></label>
                  </div>
                </div>
              </div>
              <div id="defVramInfo" style="margin-top:8px;font-size:12px;color:#7dd3fc;"></div>
              <div id="defPreRunAdvice" style="margin-top:6px;"></div>
            </div>

            <div style="display:flex;flex-direction:column;gap:10px;">
              <div class="card-sub">
                <div class="row" style="margin-bottom:8px;">
                  <label for="defDelayInp" style="font-size:12px;color:#b5bac1;white-space:nowrap;">Cho sau khi nhan card (giay):</label>
                  <input id="defDelayInp" type="number" min="0" max="600" value="30" style="width:90px;">
                  <span style="font-size:11px;color:#949ba4;">(Mac dinh: 30s)</span>
                </div>
                <div class="row" style="gap:8px;flex-wrap:wrap;margin-bottom:8px;">
                  <label style="font-size:12px;color:#7dd3fc;">Temp:<input id="defTempInp" type="number" step="0.05" min="0" max="2" value="1.0" style="width:66px;margin-left:4px;"></label>
                  <label style="font-size:12px;color:#7dd3fc;">Top-P:<input id="defTopPInp" type="number" step="0.01" min="0" max="1" value="0.95" style="width:68px;margin-left:4px;"></label>
                  <label style="font-size:12px;color:#7dd3fc;">Top-K:<input id="defTopKInp" type="number" step="1" min="0" max="500" value="64" style="width:66px;margin-left:4px;"></label>
                  <label style="font-size:12px;color:#fde68a;">Reasoning:
                    <select id="defReasonSel" style="width:115px;margin-left:4px;" onchange="updateDefVramInfo()">
                      <option value="low">low</option>
                      <option value="medium">medium</option>
                      <option value="high">high</option>
                      <option value="xhigh" selected>xhigh</option>
                    </select>
                  </label>
                </div>
                <div class="row">
                  <label style="font-size:12px;color:#7dd3fc;font-weight:700;">PCIe mac dinh:</label>
                  <select id="defPcieBwSel" style="flex:1;min-width:190px;" onchange="updatePcieBwNotice('defPcieBwSel','defPcieBwNotice')">
                    <option value="auto" selected>Tu dong dong bo khe thap nhat</option>
                    <option value="x16">PCIe x16</option>
                    <option value="x8">PCIe x8</option>
                    <option value="x4">PCIe x4</option>
                  </select>
                </div>
                <div id="defPcieBwNotice" style="margin-top:6px;padding:7px 9px;border-radius:6px;border:1px solid var(--bd);background:#2b2d31;font-size:11.5px;color:#dbdee1;"></div>
              </div>

              <div class="card-sub" style="border-color:#5865f2;">
                <div class="row" style="justify-content:space-between;margin-bottom:6px;">
                  <b style="font-size:12.5px;color:#fde68a;">Rules &amp; Skills (.md) cho Model mac dinh</b>
                  <label class="ios-wrap"><span>Ap dung</span><span class="ios-sw"><input id="defRuleEnSw" type="checkbox" checked onchange="document.getElementById('lblDefRuleEn').innerText=this.checked?'BAT':'TAT';document.getElementById('lblDefRuleEn').className='ios-st'+(this.checked?' on':'');"><span class="ios-slider"></span></span><span id="lblDefRuleEn" class="ios-st on">BAT</span></label>
                </div>
                <div style="font-size:11.5px;color:#949ba4;margin-bottom:6px;">Model mac dinh: <code id="defRuleModelBadge">--</code></div>
                <select id="defRulePickSel" style="width:100%;margin-bottom:8px;"><option value="">-- Khong dung Rule --</option></select>
                <div id="defSkillsPickBox" class="row" style="gap:6px;flex-wrap:wrap;font-size:12px;color:#dbdee1;margin-bottom:8px;">Chua co file Skill .md nao.</div>
                <div class="row">
                  <button class="bo" type="button" onclick="saveInlineModelRule('def')">Luu &amp; Ap dung cho Model mac dinh</button>
                </div>
                <div id="defRulesStatusMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- CHANNEL 6: TAI MODEL & COLLECTIONS -->
      <section id="view_download" class="dc-view admin-only">
        <div class="card" style="border-color:#23a55a;">
          <h2><span>Tai Model .gguf/.GGUF truc tiep tu Link / HuggingFace (Xac nhan 'yes')</span></h2>
          <div class="grid2">
            <div style="grid-column:span 2;">
              <input id="dlUrlInp" placeholder="Link bat buoc duoi .gguf/.GGUF (vd: https://huggingface.co/.../resolve/main/model.gguf)">
            </div>
            <div><input id="dlNameInp" placeholder="Ten file tuy chon (phai ket thuc .gguf/.GGUF)"></div>
            <div><input id="dlTokenInp" type="password" placeholder="HF Token (chi dien neu repo bi khoa)"></div>
            <div><input id="dlDateInp" placeholder="Hen ngay tai (yyyy/mm/dd - de trong = tai ngay)"></div>
            <div><input id="dlTimeInp" placeholder="Hen gio tai (hh/mm - vd: 23/30)"></div>
            <div><input id="dlConfirmYesInp" placeholder="Nhap chuoi xac nhan: yes"></div>
            <div class="row"><button class="bo" type="button" onclick="downloadModelRemote()">Tai ngay / Dat lich tai (.gguf)</button></div>
          </div>
          <div class="bar" id="dlBarWrap" style="display:none;margin-top:8px;"><div class="fill" id="dlBarFill" style="width:0%;"></div></div>
          <div id="dlStatusMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
          <div id="dlSchedBox" style="margin-top:8px;"></div>
        </div>

        <div id="hfColBody" class="card" style="border-color:#38bdf8;">
          <h2><span>Kho Model theo Nha phat trien / HuggingFace Collections (ISTA-DASLab &amp; Khac)</span></h2>
          <div class="card-sub" style="font-size:12px;line-height:1.65;color:#dbdee1;margin-bottom:10px;">
            <b style="color:#fde68a;">Huong dan nhanh:</b> Chon nguon (vd <code>ISTA-DASLab</code>) hoac them link <code>/collections</code> &rarr; bam <b>Quet Model moi</b> &rarr; he thong tu dong chon du file dinh kem (shard <code>00002</code> / bang <code>n-gram</code>) &rarr; nhap <code>yes</code> de tai tron bo vao <code>~/models/</code>.
          </div>
          <div class="row" style="margin-bottom:8px;gap:6px;flex-wrap:wrap;">
            <select id="hfSrcSel" style="flex:1;min-width:220px;" onchange="hfScanSourceRepos()"></select>
            <button class="bp" type="button" onclick="hfScanSourceRepos()">Quet Model moi</button>
            <button class="bd" type="button" onclick="hfRemoveCurrentSource()">Xoa nguon nay</button>
          </div>
          <div class="row" style="margin-bottom:10px;gap:6px;flex-wrap:wrap;">
            <input id="hfNewUrlInp" style="flex:2;min-width:230px;" placeholder="Them link nha phat trien (vd: https://huggingface.co/ISTA-DASLab/collections)">
            <input id="hfNewNameInp" style="flex:1;min-width:140px;" placeholder="Ten hien thi tuy chon">
            <button class="bs" type="button" onclick="hfAddSource()">+ Them nguon</button>
          </div>
          <div class="grid2" style="margin-bottom:8px;">
            <div>
              <label style="font-size:12px;color:#b5bac1;display:block;margin-bottom:4px;">Chon Model (Repo GGUF):</label>
              <select id="hfRepoSel" onchange="hfInspectSelectedRepo()"><option value="">-- Bam Quet Model moi --</option></select>
            </div>
            <div>
              <label style="font-size:12px;color:#b5bac1;display:block;margin-bottom:4px;">Chon ban Quant chinh (.gguf):</label>
              <select id="hfVariantSel" onchange="hfRenderAttachments()"><option value="">-- Chon Model truoc --</option></select>
            </div>
          </div>
          <div id="hfAttachBox" style="padding:9px 10px;border-radius:8px;border:1px dashed #38bdf8;background:#1e1f22;font-size:12px;line-height:1.65;color:#dbdee1;margin-bottom:8px;display:none;"></div>
          <div class="grid2">
            <div><input id="hfSchedDateInp" placeholder="Hen ngay tai (yyyy/mm/dd - de trong = tai ngay)"></div>
            <div><input id="hfSchedTimeInp" placeholder="Hen gio tai (hh/mm - vd: 23/30)"></div>
            <div><input id="hfTokenColInp" type="password" placeholder="HF Token (chi dien neu repo bi khoa)"></div>
            <div><input id="hfConfirmYesInp" placeholder="Nhap chuoi xac nhan: yes"></div>
          </div>
          <div class="row" style="margin-top:8px;">
            <button class="bo" type="button" onclick="hfDownloadBundle()">Tai tron bo da chon / Dat lich tai vao ~/models/</button>
            <span id="hfColStatusMsg" style="font-size:12px;color:#fbbf24;"></span>
          </div>
        </div>
      </section>

      <!-- CHANNEL 7: THU MUC & XOA MODEL -->
      <section id="view_storage" class="dc-view admin-only">
        <div class="card">
          <h2><span>Thu muc quet Model .gguf tren Ubuntu</span></h2>
          <div id="dirChips" class="row" style="margin-bottom:10px;"></div>
          <div class="row">
            <input id="newDirInp" style="flex:1;" placeholder="Them thu muc quet model (vd: ~/models)">
            <button class="bp" type="button" onclick="addDirRemote()">+ Them thu muc</button>
          </div>
        </div>

        <div class="card" style="border-color:#da373c;">
          <h2 style="color:#fca5a5;"><span>Xoa Mo hinh trong may (An Xoa 5 lan + nhap "Xac nhan xoa")</span></h2>
          <div class="row">
            <select id="delModelSel" style="flex:1;min-width:220px;" onchange="resetDeleteCount()"></select>
            <button id="btnDelModelStep" class="bd" type="button" onclick="stepDeleteModel()">Xoa Mo hinh nay (0/5)</button>
            <button class="bs" type="button" onclick="resetDeleteCount()">Huy</button>
          </div>
          <div id="delConfirmBox" class="row" style="display:none;margin-top:8px;">
            <input id="delConfirmInp" style="flex:1;" placeholder='Nhap chinh xac chuoi: Xac nhan xoa'>
            <button class="bd" type="button" onclick="execDeleteModelRemote()">Thuc thi XOA VINH VIEN</button>
          </div>
          <div id="delModelMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
        </div>
      </section>

      <!-- CHANNEL 8: API & HARNESS -->
      <section id="view_api" class="dc-view">
        <div class="card">
          <h2>
            <span>Link API &amp; Khai bao DeepSeek Harness / Hermes</span>
            <select id="harnessSrcSel" style="width:auto;min-width:220px;font-size:12px;" onchange="updateHarnessGuide(LAST_UBUNTU_STATE, this.value)">
              <option value="auto" selected>Nguon tinh: Tu dong (Dang chay / Vua chon)</option>
              <option value="selected">Theo muc: Chon Model</option>
              <option value="default">Theo muc: Mo hinh Mac dinh</option>
              <option value="active">Theo Server dang chay</option>
            </select>
          </h2>
          <div style="font-size:13px;line-height:1.95;">
            <div class="row" style="margin-bottom:4px;">
              <span>- <b>Base URL (Ngoai mang / Cloudflare):</b> <code id="hubApiUrl">...</code></span>
              <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('hubApiUrl')">Copy</button>
            </div>
            <div class="row" style="margin-bottom:4px;">
              <span>- <b>Base URL (Trong mang LAN - Nhanh &amp; khong timeout 100s):</b> <code id="lanApiUrl">http://&lt;IP-LAN&gt;:1234/v1</code></span>
              <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('lanApiUrl')">Copy</button>
            </div>
            <div class="row" style="margin-bottom:4px;">
              <span>- <b>Protocol (<code>api</code>):</b> <code id="harnessProtoVal">openai-completions</code></span>
              <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('harnessProtoVal')">Copy</button>
            </div>
            <div class="row" style="display:none;margin-bottom:4px;">
              <span>- <b>API Key:</b> <code id="guideApiKeyVal">(Lay API Key trong kenh Danh sach API Key)</code></span>
              <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('guideApiKeyVal')">Copy</button>
            </div>
            <div class="row" style="margin-bottom:4px;">
              <span>- <b>Model ID:</b> <code id="harnessModelId">local-model</code></span>
              <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('harnessModelId')">Copy</button>
            </div>
          </div>

          <div class="card-sub" style="margin-top:10px;border-color:#5865f2;font-size:13px;line-height:1.85;">
            <div style="margin-bottom:4px;"><b style="color:#fde68a;">Thong so khai bao trong Harness (<span id="harnessSrcLabel">dong bo theo server MI50</span>):</b></div>
            <div class="row" style="margin-bottom:4px;">
              <span>- <b>contextWindow:</b> <code id="harnessCtxVal">98304</code></span>
              <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('harnessCtxVal')">Copy</button>
            </div>
            <div class="row" style="margin-bottom:4px;">
              <span>- <b>maxTokens (Output toi da):</b> <code id="harnessMaxTokVal">8192</code></span>
              <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('harnessMaxTokVal')">Copy</button>
            </div>
            <div class="row" style="margin-bottom:4px;">
              <span>- <b>Sampling &amp; Reasoning:</b> <code id="harnessSampVal">{"temperature":1.0,"top_p":0.95,"top_k":64,"reasoning_effort":"xhigh"}</code></span>
              <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('harnessSampVal')">Copy</button>
            </div>
            <div>- <b>Kiem tra compaction-basic:</b> <span id="harnessBudgetCheck" style="color:#4ade80;">Hop le</span></div>
            <div class="row" style="justify-content:space-between;align-items:center;margin-top:10px;margin-bottom:6px;">
              <span style="font-size:12px;color:#b5bac1;">YAML mau cho <code>cordis.patch.yml</code>:</span>
              <button class="bp" style="padding:4px 12px;font-size:12px;" onclick="copyHubText('harnessYamlBox')">Copy YAML mau</button>
            </div>
            <pre id="harnessYamlBox" style="background:#111214;border:1px solid var(--bd);border-radius:8px;padding:10px;font-size:12px;overflow:auto;color:#dbdee1;margin:0;white-space:pre;"></pre>
          </div>
        </div>
      </section>

      <!-- CHANNEL 9: RULES & SKILLS (.MD) -->
      <section id="view_rules" class="dc-view admin-only">
        <div class="card">
          <h2><span>Rules &amp; Skills (.md) theo tung Model</span></h2>
          <div style="font-size:12px;color:var(--mu);margin-bottom:10px;">File anh xa: <code id="rulesMapPath">~/mi50_rules_skills/MODEL_RULES_MAP.md</code> &nbsp;|&nbsp; Trang thai: <code id="rulesActiveInfo">Chua bat</code></div>

          <div class="card-sub" style="border-color:#5865f2;margin-bottom:12px;">
            <div class="row" style="justify-content:space-between;margin-bottom:8px;">
              <b style="font-size:13px;color:#fde68a;">Gan Rule (.md) &amp; Skills (.md) cho Model (luu MODEL_RULES_MAP.md)</b>
              <label class="ios-wrap"><span>Ap dung</span><span class="ios-sw"><input id="ruleMapEnSw" type="checkbox" checked onchange="document.getElementById('lblRuleMapEn').innerText=this.checked?'BAT':'TAT';document.getElementById('lblRuleMapEn').className='ios-st'+(this.checked?' on':'');"><span class="ios-slider"></span></span><span id="lblRuleMapEn" class="ios-st on">BAT</span></label>
            </div>
            <div class="grid2">
              <div>
                <label style="font-size:12px;color:#b5bac1;display:block;margin-bottom:4px;">Chon Model ap dung:</label>
                <select id="ruleMapModelSel" onchange="onRuleMapModelPick()"><option value="*">* (Mac dinh chung cho moi Model)</option></select>
              </div>
              <div>
                <label style="font-size:12px;color:#b5bac1;display:block;margin-bottom:4px;">Chon Rule chinh (.md):</label>
                <select id="ruleMapRuleSel"><option value="">-- Khong dung Rule --</option></select>
              </div>
            </div>
            <div style="margin-top:8px;">
              <div style="font-size:12px;color:#7dd3fc;margin-bottom:4px;"><b>Tick chon Skills dinh kem (.md):</b></div>
              <div id="ruleMapSkillsBox" class="row" style="gap:8px;flex-wrap:wrap;font-size:12px;color:#dbdee1;">Chua co file Skill .md nao.</div>
            </div>
            <div class="row" style="margin-top:10px;">
              <button class="bo" type="button" onclick="saveModelRuleMap()">Luu &amp; Ap dung cho Model nay (MODEL_RULES_MAP.md)</button>
              <span id="rulesStatusMsg" style="font-size:12px;color:#fbbf24;"></span>
            </div>
            <div id="rulesMapTableBox" style="margin-top:10px;overflow-x:auto;"></div>
          </div>

          <div class="card-sub">
            <div class="row" style="justify-content:space-between;margin-bottom:8px;">
              <b style="font-size:13px;color:#7dd3fc;">Tao / Sua file Rule (.md) va Skill (.md) truc tiep tren Web</b>
              <div class="row" style="gap:6px;">
                <select id="mdDocKindSel" style="width:140px;" onchange="onMdKindChange()">
                  <option value="rule">Loai: Rule (.md)</option>
                  <option value="skill">Loai: Skill (.md)</option>
                </select>
                <select id="mdDocPickSel" style="width:185px;" onchange="onMdPickChange()">
                  <option value="">-- Tao file .md moi --</option>
                </select>
              </div>
            </div>
            <div class="row" style="margin-bottom:8px;">
              <input id="mdDocNameInp" style="flex:1;" placeholder="Ten file .md (vd: qwen4_coder.md hoac vietnamese_skill.md)">
              <button class="bp" type="button" onclick="saveMdDocRemote()">Luu file .md</button>
              <button class="bd" type="button" onclick="deleteMdDocRemote()">Xoa file .md</button>
            </div>
            <textarea id="mdDocContentInp" rows="8" style="width:100%;font-family:Consolas,monospace;font-size:12.5px;" placeholder="# Noi dung Rule hoac Skill dang Markdown (.md)..."></textarea>
          </div>
        </div>
      </section>

      <!-- CHANNEL 10: DANH SACH API KEY -->
      <section id="view_keys" class="dc-view">
        <div class="card" id="tokenCard">
          <h2><span>Danh sach API Key, Ghi chu &amp; Gioi han Token (.txt)</span><code id="tokFilePath">~/.mi50_api_tokens.txt</code></h2>
          <div class="admin-only card-sub" style="margin-bottom:12px;">
            <div class="grid2">
              <div>
                <label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">Ten ghi chu (vd: Ban A - DeepSeek Harness):</label>
                <input id="tokNoteInp" placeholder="Nhap ten nguoi dung / ghi chu...">
              </div>
              <div>
                <label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">Ten API tuy chon (de trong = tu tao sk-mi50-...):</label>
                <input id="tokCustomInp" placeholder="sk-mi50-... (hoac ten key tuy chon)">
              </div>
              <div>
                <label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">Gioi han tong Token (0 = Khong gioi han):</label>
                <input id="tokLimitInp" type="number" min="0" value="0" placeholder="0 = Khong gioi han">
              </div>
            </div>
            <div class="row" style="margin-top:10px;">
              <button class="bo" type="button" onclick="createTokenKey()">+ Tao API Key moi</button>
              <button class="bp" type="button" onclick="window.open('/api/tokens/export.txt','_blank')">Tai file .txt</button>
              <button class="bs" type="button" onclick="refreshTokens()">Lam moi</button>
            </div>
            <div id="tokStatusMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
          </div>
          <div style="overflow-x:auto;">
            <table class="toktbl">
              <thead>
                <tr>
                  <th>API Key &amp; Link</th>
                  <th>Ten ghi chu</th>
                  <th>Input</th>
                  <th>Cache</th>
                  <th>Output</th>
                  <th>Tong / Gioi han</th>
                  <th>Trang thai</th>
                </tr>
              </thead>
              <tbody id="tokTableBody"><tr><td colspan="7" style="color:var(--mu);">Dang tai du lieu token...</td></tr></tbody>
            </table>
          </div>
        </div>
      </section>

      <!-- CHANNEL 11: MANG LAN & CLOUDFLARE -->
      <section id="view_net" class="dc-view admin-only">
        <div class="card">
          <h2>
            <span class="row" style="gap:10px;"><span>Cau hinh Mang IP Tinh / IP Dong</span><span id="netModeBadge" class="badge on">IP DONG (DHCP)</span></span>
            <span style="font-size:12px;color:var(--mu);">IP: <code id="netCurIp">--</code></span>
          </h2>
          <div class="grid2">
            <div><label style="font-size:12px;color:var(--mu);">Card mang (Interface):</label><input id="netIfaceInp" placeholder="eth0 / enp3s0"></div>
            <div><label style="font-size:12px;color:var(--mu);">IP Tinh (CIDR, vd: 192.168.1.50/24):</label><input id="netCidrInp" placeholder="192.168.1.50/24"></div>
            <div><label style="font-size:12px;color:var(--mu);">Gateway (Router):</label><input id="netGwInp" placeholder="192.168.1.1"></div>
            <div><label style="font-size:12px;color:var(--mu);">DNS (cach nhau dau phay):</label><input id="netDnsInp" value="8.8.8.8,1.1.1.1"></div>
          </div>
          <div class="row" style="margin-top:10px;">
            <button class="bp" type="button" onclick="applyNetworkRemote('static')">Ap dung IP Tinh</button>
            <button class="bs" type="button" onclick="applyNetworkRemote('dhcp')">Khoi phuc IP Dong (DHCP)</button>
            <span id="netStatusMsg" style="font-size:13px;color:#fbbf24;"></span>
          </div>
        </div>

        <div class="card">
          <h2>
            <span class="row" style="gap:10px;"><span>Cloudflare Tunnel</span><span id="cfBadge" class="badge off">CHUA KET NOI / BO QUA</span></span>
            <button class="bs" type="button" style="padding:4px 10px;font-size:12px;" onclick="applyCloudflare('skip')">Bo qua (Chi dung LAN)</button>
          </h2>
          <div style="font-size:12px;color:var(--mu);margin-bottom:10px;">Public Link hien tai: <code id="cfPubLink">Chua cai (chi dung IP LAN)</code></div>
          <div class="card-sub" style="font-size:12px;color:#bae6fd;line-height:1.6;margin-bottom:10px;">
            <b>Install and Run (Cloudflare 2026)</b> &mdash; Service URL bat buoc <code>http://127.0.0.1:8000</code>, Path de trong. Dan lenh Buoc 2 (<code>sudo cloudflared service install &lt;TOKEN&gt;</code>) hoac Token vao o ben duoi.
          </div>
          <div class="grid2">
            <div><label style="font-size:12px;color:var(--mu);">Ten mien cong khai:</label><input id="cfDomainInp" placeholder="vd: llm.tenmiencuaban.com"></div>
            <div><label style="font-size:12px;color:var(--mu);">Lenh Buoc 2 / Buoc 3 hoac Token:</label><input id="cfCmdInp" placeholder="sudo cloudflared service install ... hoac Token"></div>
          </div>
          <div style="margin-top:8px;">
            <label style="font-size:12px;color:var(--mu);">Che do ket noi Tunnel:</label>
            <select id="cfRunModeSel">
              <option value="service">2: Install as service (systemd tu bat lai - Khuyen dung)</option>
              <option value="manual">3: Or, run tunnel (manual --token)</option>
            </select>
          </div>
          <div class="row" style="margin-top:10px;">
            <button class="bo" type="button" onclick="applyCloudflare('setup')">Cai rieng &amp; Ket noi Cloudflare qua Terminal</button>
            <button class="bs" type="button" onclick="applyCloudflare('skip')">Bo qua (Tat Cloudflare)</button>
            <button id="btnCfWipeStep" class="bd" type="button" onclick="stepWipeCf()">Xoa trang Cloudflare (0/5)</button>
            <button class="bs" type="button" onclick="resetWipeCf()">Huy</button>
          </div>
          <div id="cfWipeBox" class="row" style="display:none;margin-top:8px;">
            <input id="cfWipeConfirmInp" type="text" style="flex:1;" placeholder="Nhap chinh xac: yes">
            <button class="bd" type="button" onclick="execWipeCf()">Thuc thi XOA TRANG Cloudflare</button>
          </div>
          <div id="cfStatusMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
        </div>
      </section>

      <!-- CHANNEL 12: MAT KHAU & CHAT 2 CHIEU -->
      <section id="view_admin" class="dc-view admin-only">
        <div class="card">
          <h2><span>Doi mat khau tai khoan quan tri (ac.db)</span></h2>
          <div class="grid2">
            <input id="oldPass" type="password" placeholder="Mat khau hien tai">
            <input id="newPass" type="password" placeholder="Mat khau moi (>= 6 ky tu)">
            <input id="confirmPass" type="password" placeholder="Nhap lai mat khau moi lan 2">
          </div>
          <div class="row" style="margin-top:10px;">
            <button class="bp" onclick="changePass()">Cap nhat mat khau</button>
            <span id="passMsg" style="font-size:13px;color:#fbbf24;"></span>
          </div>
        </div>

        <div class="card">
          <h2><span>Truyen du lieu / Chat 2 chieu (Laptop &lt;-&gt; Ubuntu)</span></h2>
          <div class="msgbox" id="msgBox"></div>
          <div class="row" style="margin-top:10px;">
            <input id="txtMsg" type="text" style="flex:1;" placeholder="Nhap tin nhan truyen cho Ubuntu hoac hoi AI...">
            <button class="bs" onclick="sendData()">Gui du lieu sang Ubuntu</button>
            <button class="bo" onclick="askAI()">Hoi AI (qua MI50)</button>
          </div>
        </div>
      </section>

      <!-- CHANNEL 13: NGUON MAY CHU -->
      <section id="view_power" class="dc-view admin-only">
        <div class="card" style="border-color:#da373c;">
          <h2 style="color:#fca5a5;"><span>Dieu khien Nguon May Chu (Khoi dong lai / Tat may)</span></h2>
          <div style="font-size:12.5px;color:#dbdee1;margin-bottom:10px;">Luu y an toan: Bam du <b>3 lan (3/3)</b> vao nut can dung, sau do nhap chinh xac <code>yes</code> de Xac nhan.</div>
          <div class="row">
            <button id="btnPwrReboot" class="bo" type="button" onclick="stepSystemPower('reboot')">Khoi dong lai may (0/3)</button>
            <button id="btnPwrShutdown" class="bd" type="button" onclick="stepSystemPower('shutdown')">Tat may chu (0/3)</button>
            <button class="bs" type="button" onclick="resetSystemPower()">Huy</button>
          </div>
          <div id="pwrConfirmBox" class="row" style="display:none;margin-top:8px;">
            <input id="pwrConfirmInp" type="text" style="flex:1;" placeholder="Nhap chinh xac: yes">
            <button class="bd" type="button" onclick="execSystemPower()">Xac nhan thuc thi</button>
          </div>
          <div id="pwrStatusMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
        </div>
      </section>
    </div>
  </main>
</div>

<script>
document.getElementById('hubApiUrl').innerText = window.location.origin + '/v1';
function copyHubText(elId) {
  const el = document.getElementById(elId);
  if (!el) return;
  const txt = el.innerText || el.textContent || '';
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(() => {
      const st = document.getElementById('cmdStatus');
      if (st) st.innerText = '[OK] Da copy vao clipboard!';
    }).catch(() => {});
  }
}
let LAST_UBUNTU_STATE = null;
let HARNESS_LAST_INTERACT = '';
function _calcAutoMaxTokens(cw) {
  if (cw >= 262144) return 32768;
  if (cw >= 131072) return 16384;
  if (cw >= 81920) return 8192;
  if (cw > 65536) return Math.max(1024, Math.min(8192, cw - 65536 - 2048));
  return Math.max(1024, Math.min(4096, Math.floor(cw / 4)));
}
function _resolveCtxFromControls(selModelId, selCtxId) {
  const mp = (document.getElementById(selModelId) || {}).value || '';
  const ctxVal = (document.getElementById(selCtxId) || {}).value || 'auto';
  const m = (HUB_MODELS || []).find(x => x.path === mp);
  const name = m ? m.name : (mp ? mp.split('/').pop() : '');
  let cw = 0;
  if (ctxVal && ctxVal !== 'auto' && ctxVal !== '0') cw = parseInt(ctxVal, 10) || 0;
  else if (m && m.auto_ctx) cw = parseInt(m.auto_ctx, 10) || 0;
  return { name, cw };
}
function updateHarnessGuide(ubuntu, forceSrc) {
  if (ubuntu) LAST_UBUNTU_STATE = ubuntu;
  ubuntu = ubuntu || LAST_UBUNTU_STATE || {};
  const ai = (ubuntu && ubuntu.active_info) || {};
  const dm = (ubuntu && ubuntu.default_model) || {};
  const ip = (ubuntu && ubuntu.ip) || window.location.hostname || '127.0.0.1';
  const port = ai.port || 1234;
  const srcSelVal = forceSrc || (document.getElementById('harnessSrcSel') || {}).value || 'auto';
  let effSrc = srcSelVal;
  if (effSrc === 'auto') {
    effSrc = HARNESS_LAST_INTERACT || (ai.ctx_size ? 'active' : (dm.enabled ? 'default' : 'selected'));
  }
  let modelName = (ubuntu && ubuntu.active_model) || 'local-model';
  let cw = parseInt(ai.ctx_size || 0, 10) || 0;
  let npSlots = Math.max(1, Math.min(3, parseInt(ai.parallel_slots || 1, 10) || 1));
  let srcLabel = 'dong bo theo Server dang chay';
  let tV = parseFloat((document.getElementById('tempInp') || {}).value ?? '1.0');
  let pV = parseFloat((document.getElementById('topPInp') || {}).value ?? '0.95');
  let kV = parseInt((document.getElementById('topKInp') || {}).value ?? '64', 10);
  let rV = ((document.getElementById('reasonSel') || {}).value || 'xhigh').trim();
  if (effSrc === 'selected') {
    const r = _resolveCtxFromControls('modelSel', 'ctxSel');
    if (r.name) modelName = r.name;
    if (r.cw) cw = r.cw;
    npSlots = Math.max(1, Math.min(3, parseInt((document.getElementById('parallelSel') || {}).value || '1', 10) || 1));
    srcLabel = 'tu tinh theo muc Chon Model';
  } else if (effSrc === 'default') {
    const r = _resolveCtxFromControls('defModelSel', 'defCtxSel');
    modelName = r.name || dm.model_name || modelName;
    cw = r.cw || parseInt(dm.ctx_size || 0, 10) || cw;
    npSlots = Math.max(1, Math.min(3, parseInt((document.getElementById('defParallelSel') || {}).value || String(dm.parallel_slots || 1), 10) || 1));
    tV = parseFloat((document.getElementById('defTempInp') || {}).value ?? String(dm.temperature ?? 1.0));
    pV = parseFloat((document.getElementById('defTopPInp') || {}).value ?? String(dm.top_p ?? 0.95));
    kV = parseInt((document.getElementById('defTopKInp') || {}).value ?? String(dm.top_k ?? 64), 10);
    rV = ((document.getElementById('defReasonSel') || {}).value || dm.reasoning_effort || 'xhigh').trim();
    srcLabel = 'tu tinh theo Mo hinh Mac dinh';
  }
  if (!cw) cw = 98304;
  if (npSlots > 1) {
    cw = Math.max(4096, Math.floor(cw / npSlots));
    srcLabel += ` | ${npSlots} Agent song song (moi Agent ~${Math.round(cw/1024)}K)`;
  }
  const mt = _calcAutoMaxTokens(cw);
  const headroom = 65536;
  const pb = cw - mt - headroom;
  const extUrl = ((window.PUBLIC_CF_URL || '').replace(/\/+$/, '') || window.location.origin) + '/v1';
  const lanUrl = `http://${ip}:${port}/v1`;
  const hubEl = document.getElementById('hubApiUrl');
  const lanEl = document.getElementById('lanApiUrl');
  const midEl = document.getElementById('harnessModelId');
  const cwEl = document.getElementById('harnessCtxVal');
  const mtEl = document.getElementById('harnessMaxTokVal');
  const lblEl = document.getElementById('harnessSrcLabel');
  const sampEl = document.getElementById('harnessSampVal');
  const chkEl = document.getElementById('harnessBudgetCheck');
  const yamlEl = document.getElementById('harnessYamlBox');
  const gkEl = document.getElementById('guideApiKeyVal');
  if (hubEl) hubEl.innerText = extUrl;
  if (lanEl) lanEl.innerText = lanUrl;
  if (midEl) midEl.innerText = modelName;
  if (cwEl) cwEl.innerText = String(cw);
  if (mtEl) mtEl.innerText = String(mt);
  if (lblEl) lblEl.innerText = srcLabel;
  if (sampEl) sampEl.innerText = JSON.stringify({temperature: isNaN(tV) ? 1.0 : tV, top_p: isNaN(pV) ? 0.95 : pV, top_k: isNaN(kV) ? 64 : kV, reasoning_effort: rV});
  const selKey = ((document.getElementById('chApiKeySel') || {}).value || '').trim();
  if (gkEl && selKey && (HUB_WHOAMI.role === 'admin' || !HUB_WHOAMI.api_key)) gkEl.innerText = selKey;
  if (chkEl) {
    if (pb > 0) {
      chkEl.style.color = '#4ade80';
      chkEl.innerText = `${cw} - ${mt} - ${headroom} = ${pb} (> 0: Hop le, khong loi compaction)`;
    } else {
      chkEl.style.color = '#f87171';
      chkEl.innerText = `${cw} - ${mt} - ${headroom} = ${pb} (<= 0: Thieu budget! Hay tang Context len >= 98304 (96K))`;
    }
  }
  if (yamlEl) {
    yamlEl.textContent = [
      'custon:',
      '  displayName: Nam Mi50 online',
      '  apiKeyEnv: CUSTON_API_KEY',
      '  api: openai-completions',
      `  baseURL: ${extUrl}`,
      '  models:',
      `    - id: ${modelName}`,
      `      contextWindow: ${cw}`,
      `      maxTokens: ${mt}`,
      '      input:',
      '        - text',
      'custom_lan:',
      '  displayName: Mi50 LAN',
      '  apiKeyEnv: CUSTOM_API_KEY',
      '  api: openai-completions',
      `  baseURL: ${lanUrl}`,
      '  models:',
      `    - id: ${modelName}`,
      `      contextWindow: ${cw}`,
      `      maxTokens: ${mt}`,
      '      input:',
      '        - text',
    ].join('\n');
  }
}
const CH = {hist: [], ctrl: null, busy: false};
function chAdd(cls, text) {
  const el = document.createElement('div');
  el.className = 'cm ' + cls;
  el.textContent = text;
  const box = document.getElementById('chLog');
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
  return el;
}
function chVerdict(kind, label, stat) {
  const b = document.getElementById('chVerdict');
  b.className = 'badge ' + (kind === 'ok' ? 'on' : (kind === 'warn' ? 'warn' : 'off'));
  b.innerText = label;
  document.getElementById('chStat').innerText = stat || '';
}
function chBusy(on) {
  CH.busy = on;
  document.getElementById('chSend').disabled = on;
  document.getElementById('chStop').style.display = on ? '' : 'none';
}
function chPopUser() {
  if (CH.hist.length && CH.hist[CH.hist.length - 1].role === 'user') CH.hist.pop();
}
async function _hubJsonSafe(r) {
  const txt = await r.text();
  try { return JSON.parse(txt); } catch (_) {
    if (r.status === 401 || (r.url && r.url.includes('/login'))) { window.location = '/login'; }
    throw new Error('HTTP ' + r.status + ' (Cloudflare/Hub tam gian doan, hay F5/thu lai sau 2s)');
  }
}
async function chPrecheck() {
  try {
    const sr = await fetch('/api/hub/state');
    if (sr.status === 401) { window.location = '/login'; return 'Het phien dang nhap'; }
    const st = await _hubJsonSafe(sr);
    if (!sr.ok) return st.error || ('HTTP ' + sr.status);
    if (!st.ubuntu_online) return 'May Ubuntu dang OFFLINE (agent chua ket noi Hub).';
    if (st.ubuntu.llama_status !== 'ready') return 'Model chua san sang (trang thai: ' + st.ubuntu.llama_status + '). Hay bam Chay Model o muc 3.';
    return '';
  } catch (e) { return 'Khong doc duoc trang thai Hub: ' + e.message; }
}
function chatStop() { if (CH.ctrl) CH.ctrl.abort(); }
function chatClear() {
  if (CH.busy) return;
  CH.hist = [];
  document.getElementById('chLog').innerHTML = '';
  chVerdict('off', 'CHUA THU', '');
}
function chatQuick() {
  if (CH.busy) return;
  chatClear();
  chatSend('Hay tra loi 1 cau ngan: 12 nhan 12 bang bao nhieu?');
}
async function chatSend(override) {
  if (CH.busy) return;
  const inp = document.getElementById('chInput');
  const txt = (override || inp.value).trim();
  if (!txt) return;
  if (!override) inp.value = '';
  chAdd('u', txt);
  CH.hist.push({role: 'user', content: txt});
  chBusy(true);
  const wait = chAdd('r', 'Dang kiem tra server...');
  const t0 = performance.now();
  let timer = null, ans = '', reas = '', usage = null, tim = null, model = '', err = '', aborted = false;
  CH.ctrl = new AbortController();
  const eat = (obj) => {
    if (obj.model) model = obj.model;
    if (obj.usage) usage = obj.usage;
    if (obj.timings) tim = obj.timings;
    const ch = obj.choices && obj.choices[0];
    if (ch) {
      const dt = ch.delta || ch.message || {};
      ans += dt.content || '';
      reas += dt.reasoning_content || '';
    } else if (obj.error || obj.message) {
      err = typeof obj.error === 'string' ? obj.error : ((obj.error && obj.error.message) || obj.message || JSON.stringify(obj));
    }
  };
  try {
    const pre = await chPrecheck();
    if (pre) throw new Error(pre);
    const chKey = ((document.getElementById('chApiKeySel') || {}).value || '').trim();
    if (!chKey) throw new Error('Bat buoc tao & chon it nhat 1 API Key trong Danh sach API Key (.txt) o tren!');
    timer = setInterval(() => { wait.textContent = 'Dang cho MI50 tra loi... ' + Math.round((performance.now() - t0) / 1000) + 's'; }, 500);
    const _tV = parseFloat((document.getElementById('tempInp') || {}).value ?? '1.0');
    const _pV = parseFloat((document.getElementById('topPInp') || {}).value ?? '0.95');
    const _kV = parseInt((document.getElementById('topKInp') || {}).value ?? '64', 10);
    const _rV = ((document.getElementById('reasonSel') || {}).value || 'xhigh').trim();
    const r = await fetch('/v1/chat/completions', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + chKey},
      signal: CH.ctrl.signal,
      body: JSON.stringify({
        model: 'local', messages: CH.hist.slice(-20), max_tokens: 8192, stream: true,
        temperature: isNaN(_tV) ? 1.0 : _tV,
        top_p: isNaN(_pV) ? 0.95 : _pV,
        top_k: isNaN(_kV) ? 64 : _kV,
        reasoning_effort: _rV,
        chat_template_kwargs: {reasoning_effort: _rV}
      })
    });
    if (r.status === 401) { window.location = '/login'; return; }
    if (!r.ok) {
      let msg = 'HTTP ' + r.status;
      try { const j = await r.json(); msg = (j.error && j.error.message) || j.error || msg; } catch (_) {}
      throw new Error(msg);
    }
    const ct = (r.headers.get('content-type') || '').toLowerCase();
    if (ct.includes('text/event-stream') && r.body) {
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      let buf = '';
      while (true) {
        const rd = await reader.read();
        if (rd.done) break;
        buf += dec.decode(rd.value, {stream: true});
        const lines = buf.split('\n');
        buf = lines.pop();
        for (const ln of lines) {
          const s = ln.trim();
          if (!s.startsWith('data:')) continue;
          const p = s.slice(5).trim();
          if (!p || p === '[DONE]') continue;
          try { eat(JSON.parse(p)); } catch (_) {}
        }
      }
    } else {
      eat(await r.json());
    }
    if (!r.ok && !ans && !err) err = 'HTTP ' + r.status;
  } catch (e) {
    aborted = e.name === 'AbortError';
    err = aborted ? 'Da dung boi nguoi dung' : e.message;
  } finally {
    if (timer) clearInterval(timer);
    wait.remove();
    chBusy(false);
  }
  const total = (performance.now() - t0) / 1000;
  if (err) {
    chPopUser();
    chAdd('e', (aborted ? '' : '[LOI] ') + err);
    chVerdict(aborted ? 'off' : 'bad', aborted ? 'DA DUNG' : 'LOI', 'Sau ' + total.toFixed(1) + 's');
    return;
  }
  if (reas) chAdd('r', '[Suy nghi] ' + (reas.length > 600 ? reas.slice(0, 600) + '...' : reas));
  if (!ans) {
    chPopUser();
    chAdd('e', '(AI khong tra noi dung. Co the het max_tokens khi dang suy nghi, hay hoi ngan hon.)');
    chVerdict('warn', 'CHAM / THIEU', total.toFixed(1) + 's');
    return;
  }
  chAdd('a', ans);
  CH.hist.push({role: 'assistant', content: ans});
  const pout = usage && usage.completion_tokens;
  const pin = usage && usage.prompt_tokens;
  const cacheN = (tim && typeof tim.cache_n === 'number') ? tim.cache_n : 0;
  const promptNew = (tim && typeof tim.prompt_n === 'number') ? tim.prompt_n : (pin || 0);
  const cacheTot = cacheN + promptNew;
  const cachePct = cacheTot > 0 ? Math.round((cacheN / cacheTot) * 100) : 0;
  const tps = (tim && tim.predicted_per_second) ? tim.predicted_per_second : (pout ? pout / total : 0);
  const pps = (tim && tim.prompt_per_second) ? tim.prompt_per_second : 0;
  const slow = (tps && tps < 15) || total > 60;
  chVerdict(slow ? 'warn' : 'ok', slow ? 'CHAM' : 'TOT',
    total.toFixed(1) + 's | sinh ' + (tps ? tps.toFixed(1) : '?') + ' tok/s | doc prompt ' + (pps ? pps.toFixed(0) : '?') +
    ' tok/s | Prefix Cache: ' + cacheN + '/' + cacheTot + ' (' + cachePct + '%) | vao/ra ' +
    (pin == null ? '?' : pin) + '/' + (pout == null ? '?' : pout) + (model ? ' | ' + model : ''));
  if (tps > 0 && HUB_WHOAMI.role === 'admin') {
    const aiNow = HUB_ACTIVE_INFO || {};
    const mNameRec = (LAST_UBUNTU_STATE && LAST_UBUNTU_STATE.active_model) || model || 'unknown';
    fetch('/api/hub/command', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        type: 'record_benchmark',
        model_name: mNameRec,
        gen_tps: Number(tps.toFixed(2)),
        prompt_tps: Number((pps || 0).toFixed(1)),
        output_tokens: pout || 0,
        prompt_tokens: pin || 0,
        ctx_size: aiNow.ctx_size || 0,
        kv_type: aiNow.kv_type || '',
        hip_gpus: aiNow.hip_gpus || '',
        split_mode: aiNow.split_mode || 'layer',
        engine_mode: aiNow.engine_mode || 'rocm_gfx906',
        source: override ? 'quick_test' : 'chat_test'
      })
    }).then(() => refresh()).catch(() => {});
  }
  refreshTokens();
}
let LAST_MODEL_BENCHMARKS = [];
function renderModelBenchmarks(items) {
  LAST_MODEL_BENCHMARKS = Array.isArray(items) ? items : [];
  const bd = document.getElementById('benchCountBadge');
  if (bd) bd.innerText = `${LAST_MODEL_BENCHMARKS.length} ket qua`;
  const tb = document.getElementById('benchTableBody');
  if (!tb) return;
  if (!LAST_MODEL_BENCHMARKS.length) {
    tb.innerHTML = '<tr><td colspan="9" style="color:var(--mu);">Chua co ket qua test nao — hay chay model va bam <b>Test nhanh</b> o muc 4 de tu dong ghi nhan.</td></tr>';
    return;
  }
  const ENG_SHORT = {
    rocm_gfx906: 'Upstream',
    gfx906_iacop: 'iacopPBK',
    gfx906_furnace: 'Furnace',
    vulkan: 'Vulkan',
    cpu_only: 'CPU',
    vllm_tp: 'vLLM',
  };
  tb.innerHTML = LAST_MODEL_BENCHMARKS.map(it => {
    const gt = Number(it.gen_tps || 0);
    const col = gt >= 30 ? '#4ade80' : (gt >= 15 ? '#7dd3fc' : '#fbbf24');
    const pt = it.prompt_tps ? Number(it.prompt_tps).toFixed(0) : '-';
    const cx = (it.ctx_size && it.ctx_size >= 1024) ? `${Math.round(it.ctx_size / 1024)}K` : (it.ctx_size || '-');
    const engTag = ENG_SHORT[it.engine_mode] || (it.engine_mode || 'Upstream');
    return `<tr>
      <td><code>${escHtml(it.model_name || '?')}</code></td>
      <td style="font-weight:800;color:${col};">${gt.toFixed(1)} tok/s</td>
      <td>${pt}</td>
      <td>${it.output_tokens || 0}</td>
      <td>${cx}</td>
      <td><code>${escHtml(it.kv_type || '-')}</code></td>
      <td><code>${escHtml(engTag)}</code></td>
      <td><code>${escHtml(it.hip_gpus || 'all')} / ${escHtml(it.split_mode || 'layer')}</code></td>
      <td style="font-size:11px;color:#94a3b8;">${escHtml(it.tested_at || '-')}</td>
    </tr>`;
  }).join('');
}
function copyBenchReportMd() {
  const rows = LAST_MODEL_BENCHMARKS || [];
  const md = [
    '# Bao cao Toc do Sinh Token (tok/s) - MI50 AI Local',
    '',
    '| Mo hinh | Gen (tok/s) | Prefill (tok/s) | Output (tok) | Context | KV | Engine | GPU / Split | Thoi gian |',
    '| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |',
    ...rows.map(it => {
      const cx = (it.ctx_size && it.ctx_size >= 1024) ? `${Math.round(it.ctx_size / 1024)}K` : (it.ctx_size || '-');
      return `| \`${it.model_name || '?'}\` | **${Number(it.gen_tps || 0).toFixed(1)}** | ${it.prompt_tps ? Number(it.prompt_tps).toFixed(0) : '-'} | ${it.output_tokens || 0} | ${cx} | \`${it.kv_type || '-'}\` | \`${it.engine_mode || 'rocm_gfx906'}\` | \`${it.hip_gpus || 'all'}/${it.split_mode || 'layer'}\` | ${it.tested_at || '-'} |`;
    })
  ].join('\n');
  copyRawStr(md, 'Da copy Bao cao toc do (.md) vao clipboard!');
  const st = document.getElementById('benchStatusMsg');
  if (st) st.innerText = '[OK] Da copy Bao cao Markdown (.md)!';
}
async function clearBenchmarksRemote() {
  if (!confirm('Xoa toan bo lich su bao cao toc do tok/s cac mo hinh?')) return;
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'clear_benchmarks'})});
  const d = await r.json();
  const st = document.getElementById('benchStatusMsg');
  if (st) st.innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  refresh();
}
let HUB_WHOAMI = {role: 'admin', note: 'Admin', api_key: ''};
function fmtNum(n) { return Number(n || 0).toLocaleString('en-US'); }
function copyRawStr(txt, msg) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(txt).then(() => {
      const el = document.getElementById('tokStatusMsg') || document.getElementById('cmdStatus');
      if (el) el.innerText = '[OK] ' + (msg || 'Da copy!');
    }).catch(() => {});
  }
}
async function initWhoAmI() {
  try {
    const r = await fetch('/api/whoami');
    if (r.ok) HUB_WHOAMI = await _hubJsonSafe(r);
  } catch (_) {}
  const isAdm = HUB_WHOAMI.role === 'admin';
  document.querySelectorAll('.admin-only').forEach(el => { el.style.display = isAdm ? '' : 'none'; });
  const rb = document.getElementById('roleBadge');
  if (rb) {
    rb.className = 'badge ' + (isAdm ? 'on' : 'warn');
    rb.innerText = isAdm ? 'ADMIN (DIEU PHOI MODEL)' : ('TAI KHOAN CON: ' + (HUB_WHOAMI.note || 'User'));
  }
  const gk = document.getElementById('guideApiKeyVal');
  if (gk && !isAdm && HUB_WHOAMI.api_key) gk.innerText = HUB_WHOAMI.api_key;
  let savedCh = 'view_gpu';
  try { savedCh = localStorage.getItem('mi50_dc_ch') || (isAdm ? 'view_gpu' : 'view_chat'); } catch (_) {}
  if (!isAdm && !['view_gpu', 'view_chat', 'view_api', 'view_keys'].includes(savedCh)) savedCh = 'view_chat';
  selectDiscordChannel(savedCh);
}
async function refreshTokens() {
  try {
    const r = await fetch('/api/tokens');
    if (!r.ok) return;
    const d = await _hubJsonSafe(r);
    const fp = document.getElementById('tokFilePath');
    if (fp && d.ledger_file) fp.innerText = d.ledger_file;
    const isAdm = (d.role || HUB_WHOAMI.role) === 'admin';
    const tb = document.getElementById('tokTableBody');
    const keys = d.keys || [];
    const chSel = document.getElementById('chApiKeySel');
    if (chSel) {
      const prevK = chSel.value;
      const actKeys = keys.filter(x => x.enabled);
      chSel.innerHTML = actKeys.length
        ? actKeys.map(x => `<option value="${String(x.key).replace(/"/g,'&quot;')}">${x.note || x.key} (${String(x.key).slice(0,14)}...)</option>`).join('')
        : '<option value="">-- Chua co API Key hoat dong --</option>';
      if (prevK && actKeys.some(x => x.key === prevK)) chSel.value = prevK;
    }
    if (!tb) return;
    if (!keys.length) {
      tb.innerHTML = '<tr><td colspan="7" style="color:var(--mu);">Chua co API Key con nao. Hay tao o khung tren.</td></tr>';
      return;
    }
    tb.innerHTML = keys.map(e => {
      const escK = String(e.key).replace(/'/g, "\\'");
      const pubBase = (window.PUBLIC_CF_URL || '').replace(/\/+$/, '') || window.location.origin;
      const shareUrl = pubBase + '/?key=' + encodeURIComponent(e.key);
      const escU = shareUrl.replace(/'/g, "\\'");
      const limStr = e.token_limit > 0 ? fmtNum(e.token_limit) : 'Khong gioi han';
      const overLim = e.token_limit > 0 && e.total_tokens >= e.token_limit;
      const pctStr = e.token_limit > 0 ? (' (' + Math.min(100, Math.round(e.total_tokens / e.token_limit * 100)) + '%)') : '';
      const stBadge = !e.enabled ? '<span class="badge off">KHOA</span>' : (overLim ? '<span class="badge off">HET HAN MUC</span>' : '<span class="badge on">HOAT DONG</span>');
      const admBtns = isAdm
        ? `<div class="row" style="gap:4px;margin-top:4px;">
             <button class="bs" style="padding:3px 7px;font-size:11px;" onclick="editTokenLimit('${escK}',${e.token_limit})">Sua han</button>
             <button class="bs" style="padding:3px 7px;font-size:11px;" onclick="toggleTokenKey('${escK}',${!e.enabled})">${e.enabled ? 'Khoa' : 'Mo'}</button>
             <button class="bs" style="padding:3px 7px;font-size:11px;" onclick="resetTokenUsage('${escK}')">Reset 0</button>
             <button class="bd" style="padding:3px 7px;font-size:11px;" onclick="deleteTokenKey('${escK}')">Xoa</button>
           </div>`
        : '';
      return `<tr>
        <td><code>${e.key}</code>
          <div class="row" style="gap:4px;margin-top:4px;">
            <button class="bs" style="padding:2px 6px;font-size:11px;" onclick="copyRawStr('${escK}','Da copy API Key')">Copy Key</button>
            <button class="bp" style="padding:2px 6px;font-size:11px;" onclick="copyRawStr('${escU}','Da copy Link dang nhap cho nguoi dung')">Copy Link Gui</button>
          </div>
        </td>
        <td><b>${e.note || ''}</b></td>
        <td>${fmtNum(e.input_tokens)}</td>
        <td style="color:#7dd3fc;">${fmtNum(e.cache_tokens)}</td>
        <td style="color:#4ade80;">${fmtNum(e.output_tokens)}</td>
        <td><b>${fmtNum(e.total_tokens)}</b> / ${limStr}${pctStr}</td>
        <td>${stBadge}${admBtns}</td>
      </tr>`;
    }).join('');
  } catch (_) {}
}
async function createTokenKey() {
  const note = document.getElementById('tokNoteInp').value.trim();
  const key = document.getElementById('tokCustomInp').value.trim();
  const token_limit = parseInt(document.getElementById('tokLimitInp').value || '0', 10) || 0;
  const r = await fetch('/api/tokens/create', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({key, note, token_limit})});
  const d = await r.json();
  document.getElementById('tokStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  if (d.ok) { document.getElementById('tokNoteInp').value=''; document.getElementById('tokCustomInp').value=''; }
  refreshTokens();
}
async function editTokenLimit(key, curLim) {
  const v = prompt('Nhap gioi han tong token moi (0 = Khong gioi han):', String(curLim || 0));
  if (v === null) return;
  const token_limit = Math.max(0, parseInt(v, 10) || 0);
  const r = await fetch('/api/tokens/update', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({key, token_limit})});
  const d = await r.json();
  document.getElementById('tokStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  refreshTokens();
}
async function toggleTokenKey(key, enabled) {
  const r = await fetch('/api/tokens/update', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({key, enabled})});
  const d = await r.json();
  document.getElementById('tokStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  refreshTokens();
}
async function resetTokenUsage(key) {
  if (!confirm('Dat lai luong token da dung cua key nay ve 0?')) return;
  const r = await fetch('/api/tokens/update', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({key, reset_usage: true})});
  const d = await r.json();
  document.getElementById('tokStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  refreshTokens();
}
async function deleteTokenKey(key) {
  if (!confirm('Xoa API Key nay khoi he thong?')) return;
  const r = await fetch('/api/tokens/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({key})});
  const d = await r.json();
  document.getElementById('tokStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  refreshTokens();
}
document.getElementById('chInput').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); chatSend(); }
});
let HUB_MODELS = [], HUB_GPUS = [], HUB_ACTIVE_INFO = {}, HUB_GPU_MODE = 'all', HUB_COMPANIONS = {ngrams: [], mmprojs: []}, MODEL_PICK_MODE = 'traditional';
let DEF_SYNCED_SIG = '', ACTIVE_SYNCED_SIG = '', GPU_MODE_SYNCED = '', DEL_CLICKS = 0, NET_SYNCED = false, ACTIVE_ENGINE_MODE = 'rocm_gfx906', DEF_ENGINE_MODE = 'rocm_gfx906', PENDING_LOAD_MODEL = '';
function showLoadModal(title, bodyText, isErr) {
  const ov = document.getElementById('mi50Modal'), bx = document.getElementById('mi50ModalBox');
  const tt = document.getElementById('mi50ModalTitle'), bd = document.getElementById('mi50ModalBody');
  if (!ov || !bx || !tt || !bd) return;
  bx.classList.toggle('err', !!isErr);
  tt.innerText = title || (isErr ? 'LOI NAP MO HINH' : 'DA LOAD XONG MO HINH!');
  bd.innerText = bodyText || '';
  ov.style.display = 'flex';
}
function closeLoadModal() {
  const ov = document.getElementById('mi50Modal');
  if (ov) ov.style.display = 'none';
}
const ENGINE_MODE_LIST = ['rocm_gfx906', 'gfx906_iacop', 'gfx906_furnace', 'vulkan', 'cpu_only', 'vllm_tp'];
const ENGINE_MODE_TITLES = {
  rocm_gfx906: 'Mode 1: Upstream (Mac dinh)',
  gfx906_iacop: 'Mode 2: Fork iacopPBK (DPP + MMVQ)',
  gfx906_furnace: 'Mode 3: Fork Furnace (Qwen/MoE)',
  vulkan: 'Mode 4: Vulkan RADV',
  cpu_only: 'Mode 5: CPU + RAM',
  vllm_tp: 'Mode 6: vLLM Tensor Parallel',
};
function renderInstalledEngineBadges(inst) {
  if (!inst || typeof inst !== 'object') return;
  ENGINE_MODE_LIST.forEach(m => {
    const ok = !!inst[m];
    const txt = ok ? '[DA CAI]' : '[CHUA BUILD]';
    const col = ok ? '#4ade80' : '#fbbf24';
    ['engSt_' + m, 'defEngSt_' + m].forEach(id => {
      const el = document.getElementById(id);
      if (el) { el.innerText = txt; el.style.color = col; }
    });
  });
}
function selectDefEngineMode(mode, el) {
  if (el && !el.checked) {
    mode = (mode === 'rocm_gfx906') ? 'rocm_gfx906' : 'rocm_gfx906';
  }
  DEF_ENGINE_MODE = ENGINE_MODE_LIST.includes(mode) ? mode : 'rocm_gfx906';
  ENGINE_MODE_LIST.forEach(m => {
    const inp = document.getElementById('defEngMode_' + m);
    const card = document.getElementById('dmc_' + m);
    if (inp) inp.checked = (m === DEF_ENGINE_MODE);
    if (card) card.classList.toggle('active', m === DEF_ENGINE_MODE);
  });
}
const DC_CHANNEL_TITLES = {
  view_gpu: 'tong-quan-gpu',
  view_models: 'mo-hinh-ai-engine',
  view_chat: 'chat-thu-ai',
  view_bench: 'bao-cao-toc-do-toks',
  view_default: 'mac-dinh-khi-boot',
  view_download: 'tai-model-collections',
  view_storage: 'thu-muc-va-xoa-model',
  view_api: 'api-harness-hermes',
  view_rules: 'rules-va-skills-md',
  view_keys: 'danh-sach-api-key',
  view_net: 'mang-lan-cloudflare',
  view_admin: 'mat-khau-va-chat-2c',
  view_power: 'nguon-may-chu',
};
function toggleMobileSidebar(open) {
  const sb = document.getElementById('dcSidebar');
  const bd = document.getElementById('dcBackdrop');
  if (sb) sb.classList.toggle('open', !!open);
  if (bd) bd.classList.toggle('open', !!open);
}
function selectDiscordChannel(chId) {
  const target = document.getElementById(chId);
  if (!target) return;
  document.querySelectorAll('.dc-view').forEach(v => v.classList.toggle('active', v.id === chId));
  document.querySelectorAll('.dc-ch').forEach(btn => btn.classList.toggle('active', btn.dataset.ch === chId));
  document.querySelectorAll('.dc-rail-btn').forEach(btn => btn.classList.toggle('active', btn.id === ('rail_' + chId)));
  const tEl = document.getElementById('dcTopTitle');
  if (tEl) tEl.innerText = DC_CHANNEL_TITLES[chId] || chId;
  try { localStorage.setItem('mi50_dc_ch', chId); } catch (_) {}
  toggleMobileSidebar(false);
}
function toggleSectionIos(bodyId, chkEl, lblId) {
  const b = document.getElementById(bodyId), lbl = document.getElementById(lblId);
  if (!b) return;
  const vis = !!(chkEl && chkEl.checked);
  b.style.display = vis ? 'block' : 'none';
  if (lbl) { lbl.innerText = vis ? 'HIEN' : 'AN'; lbl.className = 'ios-st' + (vis ? ' on' : ''); }
}
function selectEngineMode(mode, el) {
  if (el && !el.checked) {
    mode = 'rocm_gfx906';
  }
  ACTIVE_ENGINE_MODE = ENGINE_MODE_LIST.includes(mode) ? mode : 'rocm_gfx906';
  ENGINE_MODE_LIST.forEach(m => {
    const inp = document.getElementById('engMode_' + m);
    const card = document.getElementById('mc_' + m);
    if (inp) inp.checked = (m === ACTIVE_ENGINE_MODE);
    if (card) card.classList.toggle('active', m === ACTIVE_ENGINE_MODE);
  });
  const pill = document.getElementById('engActivePill');
  if (pill) {
    pill.innerText = ENGINE_MODE_TITLES[ACTIVE_ENGINE_MODE] || ACTIVE_ENGINE_MODE;
    pill.className = 'badge ' + (ACTIVE_ENGINE_MODE === 'rocm_gfx906' ? 'on' : 'warn');
  }
}
function toggleSection(bodyId, btnId, hideTxt, showTxt) {
  const b = document.getElementById(bodyId), btn = document.getElementById(btnId);
  if (!b) return;
  const vis = b.style.display === 'none' || !b.style.display;
  b.style.display = vis ? 'block' : 'none';
  if (btn && btn.type !== 'checkbox') btn.innerText = vis ? hideTxt : showTxt;
}
function resetDeleteCount() {
  DEL_CLICKS = 0;
  const btn = document.getElementById('btnDelModelStep');
  const box = document.getElementById('delConfirmBox');
  const inp = document.getElementById('delConfirmInp');
  if (btn) btn.innerText = 'Xoa Mo hinh nay (0/5)';
  if (box) box.style.display = 'none';
  if (inp) inp.value = '';
}
function stepDeleteModel() {
  const mp = (document.getElementById('delModelSel') || {}).value || '';
  if (!mp) { alert('Chua chon model can xoa!'); return; }
  DEL_CLICKS += 1;
  const btn = document.getElementById('btnDelModelStep');
  if (DEL_CLICKS < 5) {
    if (btn) btn.innerText = `Xoa Mo hinh nay (${DEL_CLICKS}/5)`;
    return;
  }
  if (btn) btn.innerText = 'Da an du 5/5! Hay nhap xac nhan ben duoi';
  const box = document.getElementById('delConfirmBox');
  if (box) box.style.display = 'flex';
}
async function execDeleteModelRemote() {
  const model_path = (document.getElementById('delModelSel') || {}).value || '';
  const confirm_text = (document.getElementById('delConfirmInp') || {}).value.trim();
  if (DEL_CLICKS < 5) { alert('Can an nut xoa du 5 lan!'); return; }
  if (confirm_text !== 'Xac nhan xoa') { alert('Phai nhap chinh xac chuoi: Xac nhan xoa'); return; }
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'delete_model', model_path, click_count: DEL_CLICKS, confirm_text})});
  const d = await _hubJsonSafe(r);
  document.getElementById('delModelMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  resetDeleteCount();
  refresh();
}
function _getEffectiveHubGpus(modeOverride) {
  if (!HUB_GPUS.length) return [];
  const gm = modeOverride || HUB_GPU_MODE || 'smart';
  const mIso = String(gm).match(/^gpu(\d+)$/);
  if (mIso) {
    const idx = parseInt(mIso[1], 10);
    const hit = HUB_GPUS.find(g => Number(g.index) === idx) || HUB_GPUS[idx] || HUB_GPUS[HUB_GPUS.length - 1];
    return hit ? [hit] : HUB_GPUS;
  }
  return HUB_GPUS;
}
function _ctxLabel(c) {
  return `${c} (${Math.round(c / 1024)}K)`;
}
function _pickCtxPreset(selCtxId, ctxVal) {
  const sel = document.getElementById(selCtxId);
  if (!sel) return;
  const sVal = String(ctxVal);
  if (!Array.from(sel.options).some(o => o.value === sVal)) {
    const o = document.createElement('option');
    o.value = sVal; o.text = _ctxLabel(ctxVal);
    sel.appendChild(o);
  }
  sel.value = sVal;
  if (selCtxId === 'ctxSel') updateHubVramInfo(); else updateDefVramInfo();
}
function _calcExactSpec(m, totalVram, numGpus, ramFreeGb, kvKey, wantFa) {
  const bytesPerGb = 1024 ** 3;
  const layers = (m && m.layers) ? Number(m.layers) : 48;
  const kvHeads = (m && m.kv_heads) ? Number(m.kv_heads) : 8;
  const headDim = (m && m.head_dim) ? Number(m.head_dim) : 128;
  const modelGb = m ? Number(m.size_gb || 0) : 0;
  const maxModelCtx = (m && m.max_model_ctx) ? Number(m.max_model_ctx) : 262144;
  const extraBuf = wantFa ? 0.0 : 1.0;
  // Giu trong toi thieu 500 MB (0.5 GB) moi card GPU de tranh tran sang RAM khi dung nguyen GPU hoac song song
  const reserveGb = 0.5 * numGpus;
  const computeBufGb = (0.5 * numGpus) + extraBuf;
  const overheadGb = reserveGb + computeBufGb;
  const availVramGb = totalVram - modelGb - overheadGb;
  const halfRamGb = Math.max(0, (ramFreeGb || 0) * 0.5);
  const availWithHalfRam = availVramGb + halfRamGb;
  const kvBytesMap = { f16: 2.0, q8_0: 1.0, q4_0: 0.5 };
  const calcFor = (k) => {
    const bpt = 2 * layers * kvHeads * headDim * (kvBytesMap[k] || 1.0);
    const maxVramTok = availVramGb > 0 ? Math.floor((availVramGb * bytesPerGb) / bpt) : 0;
    const maxRamTok = availWithHalfRam > 0 ? Math.floor((availWithHalfRam * bytesPerGb) / bpt) : 0;
    return { bpt, kbPerTok: bpt / 1024.0, mbPer1k: (bpt * 1024) / (1024 ** 2), gbPer1k: (bpt * 1024) / bytesPerGb, maxVramTok, maxRamTok };
  };
  const cur = calcFor(kvKey);
  const capVram = Math.min(cur.maxVramTok, maxModelCtx);
  const vramTiers = [];
  const maxK = Math.floor(capVram / 1024);
  if (maxK >= 24) {
    // Moc giong bo nho: thap nhat 24K, moi nac +32K (24, 56, 88, 120, 152, 184, 216, 248...)
    // Chi hien thi toi da 5 gia tri tu moc Auto cao nhat giam dan -32K ve huong 24K
    const topStepK = 24 + Math.floor((maxK - 24) / 32) * 32;
    for (let i = 0; i < 5; i++) {
      const kVal = topStepK - (i * 32);
      if (kVal < 24) break;
      vramTiers.push(kVal * 1024);
    }
  } else if (capVram >= 4096) {
    vramTiers.push(Math.floor(capVram / 1024) * 1024);
  }
  const capRam = Math.min(cur.maxRamTok, maxModelCtx);
  const ramTiers = [];
  const baseFloor = Math.max(4096, capVram);
  if (capRam > baseFloor + 1024) {
    const span = capRam - baseFloor;
    [0.33, 0.66, 0.95].forEach(frac => {
      const c = Math.floor((baseFloor + span * frac) / 1024) * 1024;
      if (c > baseFloor && c <= capRam && !ramTiers.includes(c)) ramTiers.push(c);
    });
  }
  const bestVram = vramTiers[0] || 4096;
  const bestRam = ramTiers.length ? ramTiers[ramTiers.length - 1] : bestVram;
  return {
    layers, kvHeads, headDim, modelGb, maxModelCtx, reserveGb, computeBufGb, overheadGb, availVramGb, halfRamGb, availWithHalfRam,
    cur, f16: calcFor('f16'), q8_0: calcFor('q8_0'), q4_0: calcFor('q4_0'),
    vramTiers, ramTiers, bestVram, bestRam
  };
}
function _renderVramPreview(selModelId, selCtxId, selKvId, infoId) {
  const el = document.getElementById(infoId);
  const mp = (document.getElementById(selModelId) || {}).value || '';
  const ctxVal = (document.getElementById(selCtxId) || {}).value || 'auto';
  const kvVal = (document.getElementById(selKvId) || {}).value || '';
  const m = HUB_MODELS.find(x => x.path === mp);
  const effGm = _effectiveGpuMode(selModelId === 'defModelSel' ? 'defGpuModeSel' : 'gpuModeSel') || HUB_GPU_MODE || 'smart';
  const useGpus = (effGm === 'smart' && m && m.auto_gpus === '1')
    ? [HUB_GPUS[1] || HUB_GPUS[HUB_GPUS.length - 1]].filter(Boolean)
    : _getEffectiveHubGpus(effGm);
  const totalVram = useGpus.reduce((s, g) => s + (g.vram_total_mib || 0), 0) / 1024.0;
  const numGpus = Math.max(1, useGpus.length);
  const ramFreeGb = Number((LAST_UBUNTU_STATE && LAST_UBUNTU_STATE.system_compute && LAST_UBUNTU_STATE.system_compute.ram_free_gb) || 0);
  const faEl = document.getElementById(selCtxId === 'defCtxSel' ? 'defFaSel' : 'faSel');
  const wantFa = faEl ? !!faEl.checked : true;
  const ctxList = [262144, 196608, 131072, 98304, 65536, 49152, 32768, 16384, 8192, 4096];
  const ctxSel = document.getElementById(selCtxId);
  if (m && ctxSel) {
    const kvKey = kvVal || m.auto_kv || 'q8_0';
    const sp = _calcExactSpec(m, totalVram, numGpus, ramFreeGb, kvKey, wantFa);
    ctxSel.dataset.autoVram = String(sp.bestVram);
    ctxSel.dataset.autoRam = String(sp.bestRam);
    Array.from(ctxSel.options).forEach(opt => {
      if (opt.value === 'auto') {
        const kvG = (sp.bestVram / 1024.0) * sp.cur.gbPer1k;
        opt.text = `Auto VRAM: ${_ctxLabel(sp.bestVram)} (~${(sp.modelGb + kvG + sp.overheadGb).toFixed(1)}G, Full GPU)`;
        return;
      }
      if (opt.value === 'auto_ram') {
        const kvG = (sp.bestRam / 1024.0) * sp.cur.gbPer1k;
        opt.text = `Auto + 1/2 RAM: ${_ctxLabel(sp.bestRam)} (~${(sp.modelGb + kvG + sp.overheadGb).toFixed(1)}G)`;
        return;
      }
      const c = parseInt(opt.value, 10);
      if (ctxList.includes(c)) {
        const kvGb = (c / 1024.0) * sp.cur.gbPer1k;
        const estTotal = sp.modelGb + kvGb + sp.overheadGb;
        let tag = '';
        if (sp.availVramGb > 0 && c <= sp.cur.maxVramTok) tag = 'Full GPU';
        else if (c <= sp.cur.maxRamTok) tag = 'Tran 1/2 RAM';
        else tag = 'Vuot 1/2 RAM';
        opt.text = `${_ctxLabel(c)} ~ ${estTotal.toFixed(1)} GB (${kvGb.toFixed(1)}G KV | ${tag})`;
      }
    });
    if (el) {
      const mPct = totalVram > 0 ? Math.round((sp.modelGb / totalVram) * 100) : 0;
      const oPct = totalVram > 0 ? Math.round((sp.overheadGb / totalVram) * 100) : 0;
      const aPct = totalVram > 0 ? Math.max(0, Math.round((sp.availVramGb / totalVram) * 100)) : 0;
      const vLabels = ['Auto Max (N)', 'N - 32K', 'N - 64K', 'N - 96K', 'N - 128K'];
      const npEl = document.getElementById(selModelId === 'defModelSel' ? 'defParallelSel' : 'parallelSel');
      const npSlots = Math.max(1, Math.min(3, parseInt((npEl && npEl.value) || '1', 10) || 1));
      const npPerSlotNote = npSlots > 1
        ? ` | <b style="color:#4ade80;">${npSlots} Agent song song (-np ${npSlots}):</b> Moi Agent dung ~<b>${Math.round((sp.bestVram / npSlots) / 1024)}K</b> (tu tong ${Math.round(sp.bestVram/1024)}K VRAM, khong tang them VRAM)`
        : '';
      const modeVramTag = numGpus >= 2
        ? `Song song ${numGpus} GPU (Chia deu VRAM | Giu trong &ge;${Math.round(sp.reserveGb * 1024)} MB an toan)`
        : `Nguyen 1 GPU (Giu trong &ge;500 MB VRAM tranh tran RAM)`;
      const vBtns = sp.vramTiers.length
        ? sp.vramTiers.map((c, i) => {
            const kvG = (c / 1024.0) * sp.cur.gbPer1k;
            const useG = sp.modelGb + kvG + sp.computeBufGb;
            const leftG = Math.max(sp.reserveGb, totalVram - useG);
            const perGpuNote = numGpus >= 2 ? ` (~${(useG / numGpus).toFixed(1)}G/GPU)` : '';
            const perAgNote = npSlots > 1 ? ` &rarr; ${Math.round((c / npSlots)/1024)}K/Agent` : '';
            return `<button type="button" class="bs" style="padding:4px 8px;font-size:11px;border:1px solid #22c55e;color:#4ade80;" onclick="_pickCtxPreset('${selCtxId}',${c})">${vLabels[i] || ('Muc '+(i+1))}: <b>${Math.round(c/1024)}K</b>${perAgNote} | VRAM <b>${useG.toFixed(1)}/${totalVram.toFixed(0)}G</b>${perGpuNote} (Trong ${leftG.toFixed(1)}G)</button>`;
          }).join(' ')
        : '<span style="color:#f87171;">OOM VRAM (Model + Du phong 500MB/GPU vuot VRAM — dung muc Tran RAM ben duoi)</span>';
      const rLabels = ['Tran RAM 1 (Nhe)', 'Tran RAM 2 (Vua)', 'Tran RAM 3 (Max 1/2 RAM)'];
      const rBtns = sp.ramTiers.length
        ? sp.ramTiers.map((c, i) => {
            const kvG = (c / 1024.0) * sp.cur.gbPer1k;
            const spill = Math.max(0.1, (sp.modelGb + kvG + sp.overheadGb) - totalVram);
            return `<button type="button" class="bs" style="padding:3px 8px;font-size:11px;border:1px solid #f59e0b;color:#fde68a;" onclick="_pickCtxPreset('${selCtxId}',${c})">${rLabels[i]}: <b>${Math.round(c/1024)}K</b> (${c}) [+${spill.toFixed(1)}G RAM]</button>`;
          }).join(' ')
        : '<span style="color:#94a3b8;">Khong co muc tran RAM phu hop (hoac RAM trong thap).</span>';
      const cmpRow = (lbl, obj) => `<tr><td><b>${lbl}</b></td><td>${obj.kbPerTok.toFixed(1)} KB/tok (${obj.mbPer1k.toFixed(1)} MB/1K)</td><td><b>${obj.maxVramTok.toLocaleString()}</b></td><td><b>${obj.maxRamTok.toLocaleString()}</b></td></tr>`;
      el.innerHTML = `<div style="padding:8px 10px;border-radius:8px;border:1px solid #334155;background:#0f172a;line-height:1.65;">
        <div><b>Phan bo VRAM (${totalVram.toFixed(1)}G / ${numGpus} GPU):</b> Model <b>${sp.modelGb}G</b> (${mPct}%) | Du phong an toan <b>${Math.round(sp.reserveGb * 1024)} MB</b> + Buffer <b>${sp.computeBufGb.toFixed(1)}G</b> (${oPct}%) | KV kha dung: <b style="color:${sp.availVramGb > 0 ? '#4ade80' : '#f87171'};">${sp.availVramGb.toFixed(2)}G</b> (${aPct}%) | <b>1/2 RAM trong:</b> <b style="color:#fde68a;">+${sp.halfRamGb.toFixed(1)}G</b></div>
        <div style="font-size:11.5px;color:#94a3b8;">Che do: <b style="color:#7dd3fc;">${modeVramTag}</b> | GGUF: ${sp.layers}L × ${sp.kvHeads} KV heads × ${sp.headDim} dim | KV (${kvKey}): <b>${sp.cur.kbPerTok.toFixed(1)} KB/tok</b> | Max an toan VRAM: <b>${sp.cur.maxVramTok.toLocaleString()} tok</b>${npPerSlotNote}</div>
        <div style="margin-top:6px;"><b style="color:#4ade80;">5 muc Context Window (Moc 24K + 32K, tu Auto Max giam dan -32K | Giu trong &ge;500 MB/GPU):</b><div class="row" style="gap:5px;margin-top:4px;flex-wrap:wrap;">${vBtns}</div></div>
        <div style="margin-top:6px;"><b style="color:#fde68a;">3 muc Tran sang RAM he thong (Dung toi da 1/2 RAM trong = ${sp.halfRamGb.toFixed(1)} GB):</b><div class="row" style="gap:5px;margin-top:4px;flex-wrap:wrap;">${rBtns}</div></div>
        <table class="toktbl" style="margin-top:7px;font-size:11px;"><thead><tr><th>KV Quant</th><th>Chi phi KV</th><th>Max VRAM (tok)</th><th>Max VRAM + 1/2 RAM (tok)</th></tr></thead><tbody>${cmpRow('FP16 (2.0B)', sp.f16)}${cmpRow('Q8_0 (1.0B)', sp.q8_0)}${cmpRow('Q4_0 (0.5B)', sp.q4_0)}</tbody></table>
      </div>`;
    }
    _renderPreRunAdvice(selModelId === 'defModelSel' ? 'def' : 'main', m, sp, ctxVal, kvKey, wantFa, totalVram);
  } else {
    if (el) el.innerText = '';
    const advEl = document.getElementById(selModelId === 'defModelSel' ? 'defPreRunAdvice' : 'hubPreRunAdvice');
    if (advEl) advEl.innerHTML = '';
  }
}
function applyRecommendedParams(scope, recCtx, recKv, recReason) {
  const isDef = scope === 'def';
  const ctxId = isDef ? 'defCtxSel' : 'ctxSel';
  const kvEl = document.getElementById(isDef ? 'defKvSel' : 'kvSel');
  const rEl = document.getElementById(isDef ? 'defReasonSel' : 'reasonSel');
  const faEl = document.getElementById(isDef ? 'defFaSel' : 'faSel');
  const lblFa = document.getElementById(isDef ? 'lblDefFa' : 'lblFa');
  if (kvEl) kvEl.value = recKv;
  if (rEl) rEl.value = recReason;
  if (faEl && !faEl.checked) {
    faEl.checked = true;
    if (lblFa) { lblFa.innerText = 'BAT'; lblFa.className = 'ios-st on'; }
  }
  _pickCtxPreset(ctxId, recCtx);
}
function _renderPreRunAdvice(scope, m, sp, ctxVal, kvKey, wantFa, totalVram) {
  const box = document.getElementById(scope === 'def' ? 'defPreRunAdvice' : 'hubPreRunAdvice');
  if (!box || !m || !sp) return;
  const rEl = document.getElementById(scope === 'def' ? 'defReasonSel' : 'reasonSel');
  const reasonVal = (rEl && rEl.value) ? rEl.value : 'xhigh';
  const maxModelCtx = sp.maxModelCtx || 131072;
  let selCtx = sp.bestVram;
  if (ctxVal === 'auto') selCtx = sp.bestVram;
  else if (ctxVal === 'auto_ram') selCtx = sp.bestRam;
  else {
    const p = parseInt(ctxVal, 10);
    if (p > 0) selCtx = p;
  }
  let recKv = 'q8_0';
  if (sp.f16.maxVramTok >= Math.min(65536, maxModelCtx)) recKv = 'f16';
  else if (sp.q8_0.maxVramTok >= Math.min(32768, maxModelCtx)) recKv = 'q8_0';
  else recKv = 'q4_0';
  const recKvSpec = sp[recKv] || sp.q8_0;
  const capRec = Math.min(Math.floor(recKvSpec.maxVramTok * 0.90), maxModelCtx);
  const stdTiers = [131072, 98304, 65536, 49152, 32768, 16384, 8192, 4096];
  let recCtx = stdTiers.find(t => t <= capRec) || Math.max(4096, Math.floor(capRec / 1024) * 1024);
  if (!recCtx || recCtx < 4096) recCtx = 4096;
  const recReason = 'high';
  const warns = [];
  if ((kvKey === 'q8_0' || kvKey === 'q4_0') && sp.f16.maxVramTok >= Math.min(selCtx, maxModelCtx)) {
    warns.push(`<b>KV Cache (${kvKey}) giam toc tren MI50 (gfx906):</b> VRAM con du cho <b>f16</b> (chua toi da ~${Math.floor(sp.f16.maxVramTok / 1024)}K tok). Dung <code>${kvKey}</code> ep FlashAttention giai nen mem, lam cham hoi thoai dai &rarr; <b>Khuyen dung KV: f16</b>.`);
  }
  if (selCtx > maxModelCtx) {
    warns.push(`<b>Context vuot gioi han model:</b> Dang chon <b>${selCtx.toLocaleString()}</b> &gt; <code>n_ctx_train (${maxModelCtx.toLocaleString()})</code> — vua ton VRAM vua de giam toc do &amp; chat luong &rarr; <b>Nen ha &le; ${maxModelCtx.toLocaleString()}</b>.`);
  }
  if (reasonVal === 'xhigh') {
    warns.push(`<b>Reasoning Effort = xhigh rat cham:</b> Sinh luong token suy nghi an gap 2&ndash;4 lan (co the 3.000&ndash;5.000 tok/luot), khien cam giac toc do tu ~20&ndash;25 tok/s tut con ~7&ndash;10 tok/s &rarr; <b>Chat/Code thuong ngay nen dung <code>medium</code> hoac <code>high</code></b> (chi bat <code>xhigh</code> cho bai toan cuc kho).`);
  }
  if (sp.availVramGb > 0 && selCtx > sp.cur.maxVramTok) {
    warns.push(`<b>Tran sang RAM CPU:</b> Context <b>${selCtx.toLocaleString()}</b> vuot suc chua VRAM GPU (${sp.cur.maxVramTok.toLocaleString()} tok), toc do se cham hon 3&ndash;5 lan &rarr; Nen chon muc trong <b>Full GPU</b>.`);
  }
  if (!wantFa) {
    warns.push(`<b>FlashAttention dang TAT:</b> Ton them ~1 GB VRAM va cham hon ro ret khi Context dai &rarr; <b>Nen BAT FlashAttn (-fa)</b>.`);
  }
  const isMoE = /a\d+b|moe|mixtral/i.test((m.name || '') + ' ' + (m.path || ''));
  const tipHtml = (!isMoE && Number(m.size_gb || 0) >= 14)
    ? `<div style="margin-top:4px;font-size:11.5px;color:#93c5fd;">&#8505; <b>Luu y model Dense (${m.size_gb}G):</b> Khi hoi thoai dai (&gt;25K&ndash;35K token), toc do doc KV Cache giam tu nhien tu ~20&ndash;25 tok/s xuong ~12&ndash;16 tok/s (binh thuong, khong phai loi card). Mo chat moi khi doi chu de se nhanh tro lai.</div>`
    : '';
  const isOk = warns.length === 0;
  const bdCol = isOk ? '#22c55e' : '#f59e0b';
  const hdCol = isOk ? '#4ade80' : '#fde68a';
  const hdTxt = isOk
    ? '&#9989; Thong so da toi uu cho MI50 — San sang chay toc do cao!'
    : `&#9888; Khuyen cao hieu nang truoc khi chay (${warns.length} luu y quan trong)`;
  const warnList = warns.length
    ? `<ul style="margin:5px 0 6px 16px;padding:0;font-size:11.5px;color:#fde68a;line-height:1.6;">${warns.map(w => `<li>${w}</li>`).join('')}</ul>`
    : '';
  const recKvGb = ((recCtx / 1024.0) * recKvSpec.gbPer1k);
  const recTotGb = sp.modelGb + recKvGb + sp.overheadGb;
  box.innerHTML = `<div style="padding:9px 11px;border-radius:8px;border:1px solid ${bdCol};background:#0b1220;line-height:1.55;">
    <div style="font-size:12px;font-weight:700;color:${hdCol};">${hdTxt}</div>
    ${warnList}
    <div style="margin-top:5px;padding:6px 8px;border-radius:6px;background:#0f172a;border:1px solid #334155;font-size:11.5px;color:#e2e8f0;">
      <b>Thong so khuyen nghi cho model nay:</b>
      Context = <code style="color:#4ade80;">${recCtx.toLocaleString()} (${Math.round(recCtx / 1024)}K)</code> (~${recTotGb.toFixed(1)}G / ${totalVram.toFixed(0)}G VRAM) |
      KV = <code style="color:#4ade80;">${recKv}</code> |
      Reasoning = <code style="color:#4ade80;">${recReason}</code> (hoac <code>medium</code> neu muon chat nhanh) |
      FlashAttn = <code style="color:#4ade80;">BAT</code>
      <div class="row" style="gap:6px;margin-top:6px;flex-wrap:wrap;">
        <button type="button" class="bo" style="padding:4px 10px;font-size:11.5px;" onclick="applyRecommendedParams('${scope}',${recCtx},'${recKv}','${recReason}')">Ap dung thong so khuyen nghi (high)</button>
        <button type="button" class="bs" style="padding:4px 10px;font-size:11.5px;border:1px solid #38bdf8;color:#7dd3fc;" onclick="applyRecommendedParams('${scope}',${recCtx},'${recKv}','medium')">Ap dung che do Chat Nhanh (medium)</button>
      </div>
    </div>
    ${tipHtml}
  </div>`;
}
function _parsePcieWidth(lk) {
  const m = String(lk || '').toLowerCase().match(/x(\d+)/);
  return m ? parseInt(m[1], 10) : 16;
}
function updatePcieBwNotice(selId, boxId) {
  const box = document.getElementById(boxId);
  if (!box) return;
  const mode = (document.getElementById(selId) || {}).value || 'auto';
  const gpus = (HUB_GPUS || []).filter(g => g.healthy !== false && (g.vram_total_mib || 0) > 0);
  if (!gpus.length) {
    box.innerHTML = '<b>Bang thong PCIe hien tai:</b> Chua co du lieu GPU tu Ubuntu.';
    return;
  }
  const widths = gpus.map(g => _parsePcieWidth(g.link));
  const minW = Math.min(...widths), maxW = Math.max(...widths);
  const perCard = gpus.map((g, i) => `GPU ${i}: <b>${g.link || ('x' + widths[i])}</b>`).join(' | ');
  const autoBw = minW <= 4 ? 'x4' : (minW <= 8 ? 'x8' : 'x16');
  const effBw = mode === 'auto' ? autoBw : mode;
  let why = '';
  let borderCol = '#334155';
  if (gpus.length >= 2 && minW !== maxW) {
    if (effBw === 'x16') {
      borderCol = '#ef4444';
      why = `<span style="color:#f87171;"><b>Canh bao:</b> May dang lech bang thong (cao nhat <b>x${maxW}</b>, thap nhat <b>x${minW}</b>) nhung ban dang ep <b>PCIe x16</b>! Card x${maxW} se day du lieu qua nhanh lam nghen card x${minW}, de gay giat hoac treo GPU (Page Fault). Hay chon <b>Tu dong</b> hoac <b>PCIe x${minW}</b>.</span>`;
    } else {
      borderCol = '#f59e0b';
      why = `<span style="color:#fde68a;"><b>Vi sao dong bo ve PCIe ${effBw}:</b> Phat hien lech khe PCIe (cao nhat <b>x${maxW}</b>, thap nhat <b>x${minW}</b>). Khi chia lop model qua nhieu card, card nhanh (x${maxW}) luon phai cho card cham nhat (x${minW}) truyen xong du lieu. Lay bang thong thap nhat (<b>${effBw}</b>, tat P2P &amp; giam batch 1024/256) giup dong bo du lieu on dinh, tranh nghen hang doi PCIe va loi Memory Access Fault.</span>`;
    }
  } else if (mode !== 'auto' && mode !== autoBw) {
    borderCol = '#38bdf8';
    why = `<span style="color:#7dd3fc;"><b>Che do thu cong (${effBw}):</b> Tat ca card hien dang chay <b>PCIe x${minW}</b>, ban dang chon dong bo chung o muc <b>PCIe ${effBw}</b> (${effBw === 'x4' ? 'batch 1024/256, tat P2P' : (effBw === 'x8' ? 'batch 1536/384' : 'batch 2048/512')}).</span>`;
  } else {
    borderCol = '#22c55e';
    why = `<span style="color:#4ade80;"><b>Vi sao dung PCIe ${effBw}:</b> ${gpus.length >= 2 ? `Ca ${gpus.length} card MI50 deu dat bang thong dong deu <b>PCIe x${minW}</b>` : `Card MI50 dang chay <b>PCIe x${minW}</b>`}, khong bi lech khe -> he thong khai thac toi da bang thong <b>PCIe ${effBw}</b> (${effBw === 'x4' ? 'batch 1024/256' : 'batch 2048/512'}).</span>`;
  }
  box.style.borderColor = borderCol;
  const p2p = (LAST_UBUNTU_STATE && LAST_UBUNTU_STATE.p2p_topo) || {};
  const p2pCol = p2p.p2p_ready ? '#4ade80' : '#fde68a';
  const p2pTxt = p2p.summary || 'Dang cho du lieu P2P / Topology tu Ubuntu...';
  const p2pBar = `<div style="margin-top:5px;padding-top:5px;border-top:1px dashed #334155;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;"><span><b>mode-mi50 P2P / Topo:</b> <span style="color:${p2pCol};font-weight:700;">${escHtml(p2pTxt)}</span></span><button type="button" class="bs" style="padding:2px 8px;font-size:11px;border:1px solid #38bdf8;color:#7dd3fc;" onclick="checkP2pRemote()">Kiem tra P2P / Topo</button></div>`;
  box.innerHTML = `<div><b>Bang thong hien tai:</b> ${perCard} &nbsp;|&nbsp; <b>Ap dung chung:</b> <code style="color:#fde68a;">PCIe ${effBw}${mode === 'auto' ? ' (Tu dong theo khe thap nhat)' : ' (Thu cong)'}</code></div><div style="margin-top:3px;">${why}</div>${p2pBar}`;
}
async function checkP2pRemote() {
  const st = document.getElementById('cmdStatus');
  if (st) st.innerText = 'Dang chay check_mi50_p2p.sh tren Ubuntu...';
  try {
    const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'check_p2p'})});
    const d = await r.json();
    if (st) st.innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
    showLoadModal('BAO CAO P2P & TOPOLOGY (mode-mi50)', d.report || d.message || 'Khong co du lieu', !d.ok);
    refresh();
  } catch (e) {
    if (st) st.innerText = '[LOI] ' + e.message;
  }
}
let ISO_GPU_MAIN = 'gpu1';
let ISO_GPU_DEF = 'gpu1';
let GPU_MODE_LOCK_UNTIL = 0;
function _effectiveGpuMode(selId) {
  const v = (document.getElementById(selId) || {}).value || 'smart';
  if (v === 'isolate') return selId === 'defGpuModeSel' ? ISO_GPU_DEF : ISO_GPU_MAIN;
  return (v === 'all' || v === 'smart') ? v : 'smart';
}
function _gpuModeLabelText(gm) {
  if (gm === 'all') return '2. Chia theo ti le VRAM card roi';
  if (/^gpu\d+$/.test(gm)) {
    const idx = parseInt(gm.slice(3), 10);
    const g = (HUB_GPUS || []).find((x, i) => (x.index ?? i) === idx);
    const bdf = g && g.bdf ? String(g.bdf).replace(/^0000:/, '') : '';
    const lk = g && g.link ? g.link : '';
    const extra = [bdf, lk].filter(Boolean).join(' | ');
    return `3. CO LAP: CHI DUNG GPU ${idx}${extra ? ' (' + extra + ')' : ''}`;
  }
  return '1. Tu dong (Mac dinh)';
}
function _updateGpuSummaryStyle(isMain, gm) {
  const sm = document.getElementById(isMain ? 'gpuModeSummary' : 'defGpuModeSummary');
  if (!sm) return;
  sm.innerText = _gpuModeLabelText(gm);
  sm.style.color = /^gpu\d+$/.test(gm) ? '#4ade80' : '#7dd3fc';
}
function renderIsoGpuTabs(tabsId, isMain) {
  const box = document.getElementById(tabsId);
  if (!box) return;
  const gpus = (HUB_GPUS || []).filter(g => g.healthy !== false && (g.vram_total_mib || 0) > 0);
  const curIso = isMain ? ISO_GPU_MAIN : ISO_GPU_DEF;
  if (!gpus.length) {
    box.innerHTML = '<div style="padding:8px 10px;border-radius:8px;border:1px solid #334155;background:#0f172a;font-size:12px;color:#94a3b8;">Chua nhan du lieu GPU tu Ubuntu.</div>';
    return;
  }
  if (!gpus.some((g, i) => ('gpu' + (g.index ?? i)) === curIso)) {
    const defIdx = gpus[gpus.length - 1].index ?? (gpus.length - 1);
    if (isMain) ISO_GPU_MAIN = 'gpu' + defIdx; else ISO_GPU_DEF = 'gpu' + defIdx;
  }
  const activeKey = isMain ? ISO_GPU_MAIN : ISO_GPU_DEF;
  const cardsHtml = gpus.map((g, i) => {
    const idx = g.index ?? i;
    const k = 'gpu' + idx;
    const isSel = (k === activeKey);
    const shortBdf = String(g.bdf || '').replace(/^0000:/, '');
    const totGb = ((g.vram_total_mib || 0) / 1024.0).toFixed(1);
    const freeGb = Math.max(0, ((g.vram_total_mib || 0) - (g.vram_used_mib || 0)) / 1024.0).toFixed(1);
    const tmp = (g.temp_c !== undefined && g.temp_c !== null) ? `${g.temp_c}°C` : '--';
    const lk = g.link || 'PCIe';
    const stTag = isSel
      ? `<span style="color:#4ade80;font-weight:700;">&#9989; DANG CO LAP (DUOC CHON)</span>`
      : `<span style="color:#94a3b8;">&#9208; Bo qua (Bam de chon card nay)</span>`;
    const bd = isSel ? '2px solid #22c55e' : '1px solid #334155';
    const bg = isSel ? '#052e16' : '#0f172a';
    return `<button type="button" onclick="pickIsoGpu('${k}',${isMain})" style="flex:1;min-width:210px;text-align:left;padding:8px 10px;border-radius:8px;border:${bd};background:${bg};color:#f8fafc;cursor:pointer;">
      <div style="font-size:12px;margin-bottom:3px;">${stTag}</div>
      <div style="font-size:13px;font-weight:700;color:${isSel ? '#86efac' : '#cbd5e1'};">GPU ${idx}${shortBdf ? ' (' + shortBdf + ')' : ''}</div>
      <div style="font-size:11px;color:#94a3b8;margin-top:2px;">VRAM: ${totGb} GB (Trong ${freeGb} GB) | ${lk} | ${tmp}</div>
    </button>`;
  }).join('');
  const activeIdx = activeKey.replace(/^gpu/, '');
  box.innerHTML = `<div style="padding:8px 10px;border-radius:8px;border:1px solid #22c55e;background:#07131f;">
    <div style="font-size:11.5px;color:#86efac;font-weight:700;margin-bottom:6px;">Chon card GPU de co lap (Hien dang co lap duy nhat <code style="color:#fde68a;">GPU ${activeIdx}</code> &mdash; cac card khac se nghi):</div>
    <div class="row" style="gap:8px;flex-wrap:wrap;">${cardsHtml}</div>
  </div>`;
}
function pickIsoGpu(gpuKey, isMain) {
  if (isMain) {
    ISO_GPU_MAIN = gpuKey;
    GPU_MODE_LOCK_UNTIL = Date.now() + 12000;
    renderIsoGpuTabs('gpuIsoTabs', true);
    _updateGpuSummaryStyle(true, gpuKey);
    setGpuModeRemote(gpuKey);
  } else {
    ISO_GPU_DEF = gpuKey;
    renderIsoGpuTabs('defGpuIsoTabs', false);
    _updateGpuSummaryStyle(false, gpuKey);
    updateDefVramInfo();
  }
}
function onGpuModeSelectChange(selId, tabsId, isMain) {
  const sel = document.getElementById(selId);
  const tabs = document.getElementById(tabsId);
  const v = sel ? sel.value : 'smart';
  if (tabs) tabs.style.display = (v === 'isolate') ? 'block' : 'none';
  if (v === 'isolate') renderIsoGpuTabs(tabsId, isMain);
  const eff = _effectiveGpuMode(selId);
  _updateGpuSummaryStyle(isMain, eff);
  if (isMain) {
    GPU_MODE_LOCK_UNTIL = Date.now() + 12000;
    setGpuModeRemote(eff);
  } else {
    updateDefVramInfo();
  }
}
function _syncGpuModeControl(selId, tabsId, gm, isMain) {
  const sel = document.getElementById(selId);
  const tabs = document.getElementById(tabsId);
  const norm = (!gm || gm === 'equal') ? 'smart' : gm;
  if (/^gpu\d+$/.test(norm)) {
    if (isMain) ISO_GPU_MAIN = norm; else ISO_GPU_DEF = norm;
    if (sel) sel.value = 'isolate';
    if (tabs) { tabs.style.display = 'block'; renderIsoGpuTabs(tabsId, isMain); }
  } else {
    if (sel) sel.value = (norm === 'all') ? 'all' : 'smart';
    if (tabs) tabs.style.display = 'none';
  }
  _updateGpuSummaryStyle(isMain, norm);
}
function setModelPickMode(mode) {
  MODEL_PICK_MODE = (mode === 'collections') ? 'collections' : 'traditional';
  const b1 = document.getElementById('btnPickTrad');
  const b2 = document.getElementById('btnPickCol');
  const p = document.getElementById('collectionFilesPanel');
  if (b1) {
    b1.className = MODEL_PICK_MODE === 'traditional' ? 'bp' : 'bs';
    b1.style.border = MODEL_PICK_MODE === 'traditional' ? '1px solid #38bdf8' : '1px solid #334155';
  }
  if (b2) {
    b2.className = MODEL_PICK_MODE === 'collections' ? 'bo' : 'bs';
    b2.style.border = MODEL_PICK_MODE === 'collections' ? '1px solid #4ade80' : '1px solid #38bdf8';
    b2.style.color = MODEL_PICK_MODE === 'collections' ? '#ffffff' : '#7dd3fc';
  }
  if (p) p.style.display = MODEL_PICK_MODE === 'collections' ? 'block' : 'none';
  const sel = document.getElementById('modelSel');
  if (sel) sel.dataset.sig = '';
  _rebuildModelSelOptions();
  updateHubVramInfo();
}
function openHfCollectionsPanel() {
  selectDiscordChannel('view_download');
  const el = document.getElementById('hfColBody');
  if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
}
function _rebuildModelSelOptions() {
  const sel = document.getElementById('modelSel');
  if (!sel || !HUB_MODELS.length) return;
  const activePath = (HUB_ACTIVE_INFO && HUB_ACTIVE_INFO.model_path && LAST_UBUNTU_STATE && LAST_UBUNTU_STATE.llama_status !== 'stopped') ? HUB_ACTIVE_INFO.model_path : '';
  const list = HUB_MODELS.filter(m => MODEL_PICK_MODE === 'collections' ? !!m.is_collection : !m.is_collection);
  const useList = list.length ? list : HUB_MODELS;
  const prev = sel.value;
  sel.innerHTML = '';
  useList.forEach(m => {
    const o = document.createElement('option');
    o.value = m.path;
    const autoTag = m.auto_ctx ? ` | Auto: ${Math.round(m.auto_ctx/1024)}K, ${m.auto_kv}, ~${m.auto_est_vram_gb || '?'}GB` : '';
    const runTag = (activePath && m.path === activePath) ? '[DANG CHAY] ' : '';
    const colTag = m.is_collection ? (m.part2_ok ? '[Collections OK] ' : '[Collections: Chon N-gram] ') : '';
    o.text = `${runTag}${colTag}${m.name} (${m.size_gb} GB${autoTag})`;
    sel.appendChild(o);
  });
  if (prev && useList.some(m => m.path === prev)) sel.value = prev;
  else if (activePath && useList.some(m => m.path === activePath)) sel.value = activePath;
  renderCollectionFilesPanel();
}
function _colModelFamily(fname) {
  const base = String(fname || '').replace(/\.gguf$/i, '');
  const parts = base.split(/-(?:GSQ|RCO|IQ\d|Q\d_|UD-|BF16|F16|00001)/i);
  return (parts[0] || base).replace(/[-_]+$/, '');
}
function _colNgramModeTag(fname) {
  const m = String(fname || '').match(/ngram[-_]([A-Za-z0-9_]+)\.gguf$/i);
  return m ? m[1].toUpperCase() : 'N-GRAM';
}
function renderCollectionBindStatus() {
  const st = document.getElementById('colBindStatus');
  if (!st) return;
  const mp = (document.getElementById('modelSel') || {}).value || '';
  const m = (HUB_MODELS || []).find(x => x.path === mp);
  const nVal = ((document.getElementById('colNgramSel') || {}).value || '').trim();
  if (!m) { st.innerHTML = ''; return; }
  const fam = _colModelFamily(m.name);
  if (!nVal) {
    st.innerHTML = `<span style="color:#fbbf24;">&#9888; Chua co file N-gram nao khop voi ho <b>${escHtml(fam)}</b> &mdash; Hay tai bang N-gram tuong ung trong Kho Collections!</span>`;
    return;
  }
  const ngName = nVal.split('/').pop();
  const ngMode = _colNgramModeTag(ngName);
  st.innerHTML = `<span style="color:#4ade80;">&#128279; Rang buoc cheo hop le: <code>${escHtml(m.name)}</code> &#8644; <code>${escHtml(ngName)}</code> (Ho <b>${escHtml(fam)}</b> | Mode <b>${escHtml(ngMode)}</b>)</span>`;
}
function renderCollectionFilesPanel() {
  const p = document.getElementById('collectionFilesPanel');
  if (!p) return;
  if (MODEL_PICK_MODE !== 'collections') { p.style.display = 'none'; return; }
  p.style.display = 'block';
  const mp = (document.getElementById('modelSel') || {}).value || '';
  const m = (HUB_MODELS || []).find(x => x.path === mp);
  const fam = m ? _colModelFamily(m.name) : '';
  const famLow = fam.toLowerCase();
  const info = document.getElementById('colMainFileInfo');
  if (info) {
    if (m) {
      const folderName = String(m.path || '').split('/').slice(-2, -1)[0] || '';
      const quantMatch = String(m.name || '').match(/(IQ\d_[A-Z0-9_]+|Q\d_[A-Z0-9_]+)/i);
      const quantTag = quantMatch ? quantMatch[1].toUpperCase() : 'GGUF';
      const p2St = m.part2_ok
        ? `<span style="color:#4ade80;">&#9989; Symlink 00002 san sang</span>`
        : `<span style="color:#fbbf24;">&#9888; Chua co 00002 &mdash; chon File 2 ben duoi de tu gan</span>`;
      info.innerHTML = `<div><b>File 1 (Model chinh):</b> Ho Model <code style="color:#fde68a;">${escHtml(fam)}</code> | Quant <code style="color:#7dd3fc;">${escHtml(quantTag)}</code> | Thu muc: <code>${escHtml(folderName)}</code></div>
        <div style="margin-top:2px;">Ten file day du: <code style="color:#4ade80;">${escHtml(m.name)}</code> (<b>${m.size_gb} GB</b>) &mdash; ${p2St}</div>`;
    } else {
      info.innerHTML = '<b>File 1 (Model chinh):</b> Chua co model [Collections] nao &mdash; hay bam <b>Mo Kho tai Collections</b> de tai.';
    }
  }
  const nSel = document.getElementById('colNgramSel');
  const mSel = document.getElementById('colMmprojSel');
  const allNgrams = (HUB_COMPANIONS && HUB_COMPANIONS.ngrams) || [];
  const allMmprojs = (HUB_COMPANIONS && HUB_COMPANIONS.mmprojs) || [];
  // Rang buoc cheo File 1 <-> File 2 theo ho Model cua File 1
  const matchedNgrams = famLow
    ? allNgrams.filter(x => String(x.name || '').toLowerCase().includes(famLow))
    : allNgrams;
  const matchedMmprojs = famLow
    ? allMmprojs.filter(x => String(x.name || '').toLowerCase().includes(famLow))
    : allMmprojs;
  if (nSel) {
    const sigN = `${famLow}|` + matchedNgrams.map(x => `${x.path}:${x.size_gb}`).join('|');
    if (nSel.dataset.sig !== sigN) {
      const prevN = nSel.value;
      nSel.dataset.sig = sigN;
      nSel.innerHTML = matchedNgrams.length
        ? matchedNgrams.map(x => {
            const md = _colNgramModeTag(x.name);
            return `<option value="${escHtml(x.path)}">&#9989; [KHOP ${escHtml(fam)} | Mode: ${escHtml(md)}] ${escHtml(x.name)} (${x.size_gb} GB)</option>`;
          }).join('')
        : `<option value="">-- Khong co file N-gram nao khop ho ${escHtml(fam || 'Model')} (Hay tai tu Kho Collections) --</option>`;
      if (prevN && matchedNgrams.some(x => x.path === prevN)) nSel.value = prevN;
      else if (m && m.part2_target && matchedNgrams.some(x => x.path === m.part2_target)) nSel.value = m.part2_target;
    }
  }
  if (mSel) {
    const sigM = `${famLow}|` + matchedMmprojs.map(x => `${x.path}:${x.size_gb}`).join('|');
    if (mSel.dataset.sig !== sigM) {
      const prevM = mSel.value;
      mSel.dataset.sig = sigM;
      mSel.innerHTML = '<option value="">(Khong dung Vision / chi chay Text)</option>' +
        matchedMmprojs.map(x => `<option value="${escHtml(x.path)}">&#128247; [KHOP ${escHtml(fam)}] ${escHtml(x.name)} (${x.size_gb} GB)</option>`).join('');
      if (prevM && matchedMmprojs.some(x => x.path === prevM)) mSel.value = prevM;
    }
  }
  renderCollectionBindStatus();
}
function updateHubVramInfo() { _renderVramPreview('modelSel', 'ctxSel', 'kvSel', 'hubVramInfo'); renderCollectionFilesPanel(); updatePcieBwNotice('pcieBwSel', 'pcieBwNotice'); syncInlineRulePicker('main'); HARNESS_LAST_INTERACT = 'selected'; updateHarnessGuide(LAST_UBUNTU_STATE); }
function updateDefVramInfo() { _renderVramPreview('defModelSel', 'defCtxSel', 'defKvSel', 'defVramInfo'); updatePcieBwNotice('defPcieBwSel', 'defPcieBwNotice'); syncInlineRulePicker('def'); HARNESS_LAST_INTERACT = 'default'; updateHarnessGuide(LAST_UBUNTU_STATE); }
async function refresh() {
  let r, d;
  try {
    r = await fetch('/api/hub/state');
    if (r.status === 401) { window.location = '/login'; return; }
    if (!r.ok) {
      let msg = 'HTTP ' + r.status;
      try { const j = await r.json(); msg = (j.error && j.error.message) || j.error || msg; } catch (_) {}
      throw new Error(msg);
    }
    d = await _hubJsonSafe(r);
  } catch (e) {
    const b = document.getElementById('ubBadge');
    if (b) { b.className = 'badge off'; b.innerText = 'TAM MAT KET NOI'; }
    return;
  }
  const online = d.ubuntu_online;
  const b = document.getElementById('ubBadge');
  b.className = 'badge ' + (online ? 'on' : 'off');
  b.innerText = online ? `ONLINE` : 'OFFLINE';
  const dot = document.getElementById('dcStatusDot');
  if (dot) dot.className = 'dc-dot' + (online ? '' : ' off');
  document.getElementById('ubInfo').innerText = online ? `IP Ubuntu: ${d.ubuntu.ip} | So card MI50: ${d.ubuntu.gpus.length}` : 'May Ubuntu chua ket noi len Web Hub.';
  const ai = d.ubuntu.active_info || {};
  HUB_ACTIVE_INFO = ai;
  const actCtxTag = ai.ctx_size ? ` | Context: ${ai.ctx_size} (${Math.round(ai.ctx_size/1024)}K)` : '';
  const actKvTag = ai.kv_type ? ` | KV: ${ai.kv_type}` : '';
  const actGpuTag = ai.hip_gpus ? ` | GPU: ${ai.hip_gpus}` : '';
  const actNpTag = (ai.parallel_slots && ai.parallel_slots > 1) ? ` | ${ai.parallel_slots} Agent song song (~${Math.round((ai.ctx_per_agent || Math.floor((ai.ctx_size||0)/ai.parallel_slots))/1024)}K/Agent)` : '';
  const actQ2Tag = ai.hbm_turbo_q2 ? ' | Turbo Q=2' : '';
  const actOptTag = `${actNpTag}${actQ2Tag}${ai.split_mode && ai.split_mode !== 'layer' ? ' | Split: ' + ai.split_mode : ''}${ai.cache_reuse ? ' | CacheReuse: ' + ai.cache_reuse : ''}`;
  document.getElementById('activeModel').innerText = d.ubuntu.active_model
    ? `${d.ubuntu.active_model} (${d.ubuntu.llama_status})${actCtxTag}${actKvTag}${actGpuTag}${actOptTag}`
    : 'Chua co model nao';
  if (OVERLAY_PHASE !== 'stop') {
    if (d.ubuntu.llama_status === 'loading' && !IS_MODEL_LOADING) {
      const mObjL = (HUB_MODELS || []).find(x => d.ubuntu.active_model && x.name === d.ubuntu.active_model);
      PENDING_LOAD_MODEL = d.ubuntu.active_model || 'model';
      startLoadLock(d.ubuntu.active_model || 'Model', mObjL ? mObjL.size_gb : 12, mObjL ? mObjL.auto_est_vram_gb : 0);
    } else if (OVERLAY_PHASE === 'start' && (PENDING_LOAD_MODEL || IS_MODEL_LOADING) && (d.ubuntu.llama_status === 'running' || d.ubuntu.llama_status === 'ready') && d.ubuntu.active_model && (Date.now() - LOAD_LOCK.t0) > 2500) {
      const doneName = d.ubuntu.active_model;
      PENDING_LOAD_MODEL = '';
      finishLoadLock(true, 'START LLM — DA LOAD XONG MO HINH!', `Model: ${doneName}${actCtxTag}${actKvTag}${actGpuTag}\nTrang thai: SAN SANG (${d.ubuntu.llama_status}) — ban co the bat dau chat hoac ket noi Harness ngay!`, false);
    } else if (OVERLAY_PHASE === 'start' && IS_MODEL_LOADING && d.ubuntu.llama_status === 'stopped' && (Date.now() - LOAD_LOCK.t0) > 15000) {
      PENDING_LOAD_MODEL = '';
      finishLoadLock(true, 'KHONG NAP DUOC MO HINH', 'Server model da dung dot ngot trong luc nap. Hay xem muc Log ben duoi de biet chi tiet!', true);
    }
  }
  const roM = document.getElementById('userReadonlyModel');
  if (roM) roM.innerText = d.ubuntu.active_model ? `Mo hinh dang chay: ${d.ubuntu.active_model} (${d.ubuntu.llama_status})${actCtxTag}` : 'Chua co mo hinh nao dang chay';
  HUB_GPUS = d.ubuntu.gpus || [];
  renderInstalledEngineBadges(d.ubuntu.installed_engines || {});
  const srvGpuMode = (d.ubuntu.gpu_mode && d.ubuntu.gpu_mode !== 'equal') ? d.ubuntu.gpu_mode : 'smart';
  if (Date.now() < GPU_MODE_LOCK_UNTIL && srvGpuMode !== GPU_MODE_SYNCED) {
    // Giu nguyen lua chon nguoi dung trong luc doi Ubuntu luu policy & gui telemetry moi
    HUB_GPU_MODE = GPU_MODE_SYNCED || srvGpuMode;
    if ((document.getElementById('gpuModeSel') || {}).value === 'isolate') {
      renderIsoGpuTabs('gpuIsoTabs', true);
      _updateGpuSummaryStyle(true, ISO_GPU_MAIN);
    }
  } else {
    if (srvGpuMode === GPU_MODE_SYNCED) GPU_MODE_LOCK_UNTIL = 0;
    HUB_GPU_MODE = srvGpuMode;
    if (GPU_MODE_SYNCED !== HUB_GPU_MODE) {
      _syncGpuModeControl('gpuModeSel', 'gpuIsoTabs', HUB_GPU_MODE, true);
      GPU_MODE_SYNCED = HUB_GPU_MODE;
    } else if ((document.getElementById('gpuModeSel') || {}).value === 'isolate') {
      renderIsoGpuTabs('gpuIsoTabs', true);
      _updateGpuSummaryStyle(true, ISO_GPU_MAIN);
    }
  }
  const usedVramGb = HUB_GPUS.reduce((s, g) => s + (g.vram_used_mib || 0), 0) / 1024.0;
  const totVramGb = HUB_GPUS.reduce((s, g) => s + (g.vram_total_mib || 0), 0) / 1024.0;
  const vPct = totVramGb > 0 ? Math.round((usedVramGb / totVramGb) * 100) : 0;
  const estDetail = ai.model_gb ? ` [Du toan: Model ${ai.model_gb}G + KV ${ai.kv_gb || 0}G = ~${ai.est_vram_gb || 0}G]` : '';
  document.getElementById('vramActiveInfo').innerText = HUB_GPUS.length
    ? `${usedVramGb.toFixed(2)} / ${totVramGb.toFixed(2)} GB (${vPct}%)${estDetail}`
    : '--';
  const dm = d.ubuntu.default_model || {};
  document.getElementById('defModelInfo').innerText = (dm.enabled && dm.model_name)
    ? `${dm.model_name} | Context: ${dm.ctx_size ? dm.ctx_size + ' (' + Math.round(dm.ctx_size/1024) + 'K)' : 'Auto'} | KV: ${dm.kv_type || 'Auto'} | GPU: ${dm.gpu_mode || HUB_GPU_MODE} | T=${dm.temperature ?? 1.0} P=${dm.top_p ?? 0.95} K=${dm.top_k ?? 64} Reas=${dm.reasoning_effort || 'xhigh'}`
    : 'Chua dat (khong tu chay khi boot)';
  document.getElementById('hubLogBox').innerText = d.ubuntu.logs || 'Chua co log.';
  const dcEl = document.getElementById('dirChips');
  if (dcEl && Array.isArray(d.ubuntu.model_dirs)) {
    dcEl.innerHTML = d.ubuntu.model_dirs.map(p => `<span class="badge bs" style="display:inline-flex;gap:6px;align-items:center;"><code>${p}</code><button class="bd" style="padding:1px 6px;font-size:11px;" onclick="removeDirRemote('${p.replace(/'/g,"\\'")}')">x</button></span>`).join('');
  }
  const nw = d.ubuntu.network || {};
  const nb = document.getElementById('netModeBadge');
  const ni = document.getElementById('netCurIp');
  if (nb) {
    nb.className = 'badge ' + (nw.mode === 'static' ? 'warn' : 'on');
    nb.innerText = nw.mode === 'static' ? 'IP TINH (STATIC)' : 'IP DONG (DHCP)';
  }
  if (ni) ni.innerText = nw.cidr || nw.current_ip || d.ubuntu.ip || '--';
  if (!NET_SYNCED && nw.iface) {
    NET_SYNCED = true;
    if (document.getElementById('netIfaceInp')) document.getElementById('netIfaceInp').value = nw.iface || '';
    if (document.getElementById('netCidrInp') && !document.getElementById('netCidrInp').value) document.getElementById('netCidrInp').value = nw.cidr || '';
    if (document.getElementById('netGwInp') && !document.getElementById('netGwInp').value) document.getElementById('netGwInp').value = nw.gateway || '';
  }
  const cf = d.ubuntu.cloudflare || {};
  window.PUBLIC_CF_URL = cf.public_url || '';
  const cfb = document.getElementById('cfBadge');
  const cfp = document.getElementById('cfPubLink');
  if (cfb) {
    cfb.className = 'badge ' + (cf.active ? 'on' : 'off');
    cfb.innerText = cf.active ? 'DANG KET NOI CLOUDFLARE' : 'CHUA KET NOI / BO QUA';
  }
  if (cfp) cfp.innerText = cf.public_url ? `${cf.public_url} (API: ${cf.public_url}/v1)` : (cf.active ? 'Dang chay HTTP2 (chua luu ten mien)' : 'Chua cai (chi dung IP LAN)');
  const dlTxt = document.getElementById('dlStatusMsg');
  const dlWrap = document.getElementById('dlBarWrap');
  const dlFill = document.getElementById('dlBarFill');
  if (dlTxt && d.ubuntu.download_msg !== undefined) dlTxt.innerText = d.ubuntu.download_msg || '';
  if (dlWrap && dlFill) {
    const dlRun = !!d.ubuntu.download_running;
    const dlPct = Number(d.ubuntu.download_pct || 0);
    dlWrap.style.display = (dlRun || dlPct > 0) ? 'block' : 'none';
    dlFill.style.width = Math.max(0, Math.min(100, dlPct)) + '%';
  }
  const ms = d.ubuntu.models || [];
  HUB_MODELS = ms;
  HUB_COMPANIONS = d.ubuntu.companions || {ngrams: [], mmprojs: []};

  let gh = '';
  HUB_GPUS.forEach((g, i) => {
    const pct = g.vram_total_mib ? Math.round(g.vram_used_mib / g.vram_total_mib * 100) : 0;
    const mIsoG = String(HUB_GPU_MODE || '').match(/^gpu(\d+)$/);
    const isIso = mIsoG ? (Number(mIsoG[1]) !== (g.index ?? i)) : false;
    const isoTag = isIso ? ' <span class="badge warn" style="font-size:11px;">DANG CO LAP</span>' : '';
    gh += `<div class="gpu" style="${isIso ? 'opacity:0.65;border-color:#f59e0b;' : ''}"><b>GPU ${i} (${g.bdf})</b>${isoTag} <span style="float:right;color:#94a3b8;font-size:12px;">${g.link}</span>
      <div class="bar"><div class="fill" style="width:${pct}%"></div></div>
      <div style="font-size:13px;">VRAM: <b>${(g.vram_used_mib/1024).toFixed(2)}/${(g.vram_total_mib/1024).toFixed(2)} GB</b> | ${g.temp_c}°C | ${g.power_w}W</div></div>`;
  });
  document.getElementById('gpuList').innerHTML = gh || '<div style="color:#94a3b8;">Khong phat hien VGA roi — he thong san sang chay bang <b>Che do 4: CPU + RAM</b>!</div>';
  const sc = d.ubuntu.system_compute || {};
  const scBar = document.getElementById('sysComputeBar');
  if (scBar) {
    const gpuTxt = HUB_GPUS.length ? `${HUB_GPUS.length} card GPU (${totVramGb.toFixed(0)} GB VRAM)` : '<span style="color:#fde68a;">Khong co VGA roi (Dung Che do 4: CPU + RAM)</span>';
    scBar.innerHTML = `<b>Phan cung may chu:</b> ${sc.os || 'Linux'} (${sc.arch || 'x86_64'}) &nbsp;|&nbsp; <b>CPU:</b> ${sc.cpu_cores || '?'} luong &nbsp;|&nbsp; <b>RAM He thong:</b> ${sc.ram_used_gb ?? '?'} / ${sc.ram_total_gb ?? '?'} GB (Trong ${sc.ram_free_gb ?? '?'} GB) &nbsp;|&nbsp; <b>GPU:</b> ${gpuTxt}`;
  }

  try { renderDownloadSchedules(d.ubuntu.download_schedules || []); } catch (e) { console.error(e); }
  try { renderModelBenchmarks(d.ubuntu.model_benchmarks || []); } catch (e) { console.error(e); }
  try { syncHfSourcesUI(d.ubuntu.hf_sources || []); } catch (e) { console.error(e); }
  try { syncRulesSkillsUI(d.ubuntu.rules_skills || null, ms); } catch (e) { console.error(e); }
  try { renderLiveActivityBanner(d.ubuntu, usedVramGb); } catch (e) { console.error(e); }
  try { updateHarnessGuide(d.ubuntu); } catch (e) { console.error(e); }
  const activePath = (ai.model_path && d.ubuntu.llama_status !== 'stopped') ? ai.model_path : '';
  const sigBase = ms.map(m => `${m.path}:${m.auto_ctx||''}:${m.auto_ngl||''}:${m.auto_est_vram_gb||''}:${m.part2_ok?1:0}`).join('|');
  const mSelEl = document.getElementById('modelSel');
  const mSelSig = `${sigBase}|MODE:${MODEL_PICK_MODE}|ACT:${activePath}`;
  if (mSelEl && mSelEl.dataset.sig !== mSelSig && ms.length > 0) {
    mSelEl.dataset.sig = mSelSig;
    _rebuildModelSelOptions();
  }
  ['defModelSel', 'delModelSel'].forEach(selId => {
    const sel = document.getElementById(selId);
    if (!sel) return;
    if (sel.dataset.sig !== sigBase && ms.length > 0) {
      const prev = sel.value;
      sel.dataset.sig = sigBase;
      sel.innerHTML = '';
      ms.forEach(m => {
        const o = document.createElement('option');
        o.value = m.path;
        const autoTag = m.auto_ctx ? ` | Auto: ${Math.round(m.auto_ctx/1024)}K, ${m.auto_kv}, ~${m.auto_est_vram_gb || '?'}GB` : '';
        o.text = `${m.name} (${m.size_gb} GB${autoTag})`;
        sel.appendChild(o);
      });
      if (prev && ms.some(m => m.path === prev)) sel.value = prev;
    }
  });
  const actSig = activePath
    ? `${activePath}|${ai.ctx_size||0}|${ai.kv_type||''}|${ai.flash_attn===false?0:1}|${ai.hbm_turbo_q2?1:0}|${ai.reasoning_effort||''}|${ai.temperature??''}|${ai.top_p??''}|${ai.top_k??''}|${ai.split_mode||''}|${ai.parallel_slots||1}|${ai.cache_reuse??''}|${ai.engine_mode||''}`
    : '';
  if (!actSig) {
    ACTIVE_SYNCED_SIG = '';
  } else if (ACTIVE_SYNCED_SIG !== actSig && ms.some(m => m.path === activePath)) {
    ACTIVE_SYNCED_SIG = actSig;
    const actMObj = ms.find(m => m.path === activePath);
    if (actMObj && !!actMObj.is_collection && MODEL_PICK_MODE !== 'collections') {
      setModelPickMode('collections');
    } else if (actMObj && !actMObj.is_collection && MODEL_PICK_MODE !== 'traditional') {
      setModelPickMode('traditional');
    }
    const msel = document.getElementById('modelSel');
    if (msel) msel.value = activePath;
    const csel = document.getElementById('ctxSel');
    if (csel && ai.ctx_size > 0) {
      const cStr = String(ai.ctx_size);
      if (!Array.from(csel.options).some(o => o.value === cStr)) {
        const opt = document.createElement('option');
        opt.value = cStr;
        opt.text = `${_ctxLabel(ai.ctx_size)} (Dang chay)`;
        csel.appendChild(opt);
      }
      csel.value = cStr;
    }
    const ksel = document.getElementById('kvSel');
    if (ksel && ai.kv_type && Array.from(ksel.options).some(o => o.value === ai.kv_type)) ksel.value = ai.kv_type;
    const faEl = document.getElementById('faSel');
    const lblFa = document.getElementById('lblFa');
    if (faEl && ai.flash_attn !== undefined) {
      faEl.checked = !!ai.flash_attn;
      if (lblFa) { lblFa.innerText = faEl.checked ? 'BAT' : 'TAT'; lblFa.className = 'ios-st' + (faEl.checked ? ' on' : ''); }
    }
    const tqEl = document.getElementById('turboQ2Sw');
    const lblTq = document.getElementById('lblTurboQ2');
    if (tqEl && ai.hbm_turbo_q2 !== undefined) {
      tqEl.checked = !!ai.hbm_turbo_q2;
      if (lblTq) { lblTq.innerText = tqEl.checked ? 'BAT' : 'TAT'; lblTq.className = 'ios-st' + (tqEl.checked ? ' on' : ''); }
    }
    const smEl = document.getElementById('splitModeSel');
    if (smEl && ai.split_mode) smEl.value = ai.split_mode;
    const npEl = document.getElementById('parallelSel');
    if (npEl && ai.parallel_slots && Array.from(npEl.options).some(o => o.value === String(ai.parallel_slots))) npEl.value = String(ai.parallel_slots);
    const crEl = document.getElementById('cacheReuseSel');
    if (crEl && ai.cache_reuse !== undefined && Array.from(crEl.options).some(o => o.value === String(ai.cache_reuse))) crEl.value = String(ai.cache_reuse);
    if (ai.engine_mode) selectEngineMode(ai.engine_mode);
    const tEl = document.getElementById('tempInp'), pEl = document.getElementById('topPInp'), kEl = document.getElementById('topKInp'), rEl = document.getElementById('reasonSel');
    if (tEl && ai.temperature !== null && ai.temperature !== undefined) tEl.value = String(ai.temperature);
    if (pEl && ai.top_p !== null && ai.top_p !== undefined) pEl.value = String(ai.top_p);
    if (kEl && ai.top_k !== null && ai.top_k !== undefined) kEl.value = String(ai.top_k);
    if (rEl && ai.reasoning_effort && Array.from(rEl.options).some(o => o.value === ai.reasoning_effort)) rEl.value = ai.reasoning_effort;
  }
  const dmSig = `${dm.enabled ? 1 : 0}|${dm.model_path || ''}|${dm.ctx_size || 0}|${dm.kv_type || ''}|${dm.parallel_slots || 1}|${dm.hbm_turbo_q2 === false ? 0 : 1}|${dm.temperature ?? 1.0}|${dm.top_p ?? 0.95}|${dm.top_k ?? 64}|${dm.reasoning_effort || 'xhigh'}`;
  const swDef = document.getElementById('defAutoSw');
  const lblDef = document.getElementById('lblDefAuto');
  const inpDelay = document.getElementById('defDelayInp');
  if (swDef && document.activeElement !== swDef) {
    swDef.checked = !!dm.enabled;
    if (lblDef) { lblDef.innerText = dm.enabled ? 'BAT' : 'TAT'; lblDef.className = 'ios-st' + (dm.enabled ? ' on' : ''); }
  }
  if (inpDelay && document.activeElement !== inpDelay && dm.boot_delay_sec !== undefined) {
    inpDelay.value = String(dm.boot_delay_sec);
  }
  if (!dm.enabled) {
    DEF_SYNCED_SIG = '0|||';
  } else if (dm.enabled && dm.model_path && DEF_SYNCED_SIG !== dmSig && ms.some(m => m.path === dm.model_path)) {
    DEF_SYNCED_SIG = dmSig;
    const ds = document.getElementById('defModelSel');
    const dc = document.getElementById('defCtxSel');
    const dk = document.getElementById('defKvSel');
    const dgm = document.getElementById('defGpuModeSel');
    const dsm = document.getElementById('defSplitModeSel');
    const dcr = document.getElementById('defCacheReuseSel');
    const dfa = document.getElementById('defFaSel');
    const ldfa = document.getElementById('lblDefFa');
    if (ds) ds.value = dm.model_path;
    if (dc) dc.value = dm.ctx_size ? String(dm.ctx_size) : 'auto';
    if (dk) dk.value = dm.kv_type || '';
    if (dm.gpu_mode) _syncGpuModeControl('defGpuModeSel', 'defGpuIsoTabs', dm.gpu_mode, false);
    if (dsm && dm.split_mode) dsm.value = dm.split_mode;
    const dnp = document.getElementById('defParallelSel');
    if (dnp && dm.parallel_slots && Array.from(dnp.options).some(o => o.value === String(dm.parallel_slots))) dnp.value = String(dm.parallel_slots);
    if (dcr && dm.cache_reuse !== undefined) dcr.value = String(dm.cache_reuse);
    if (dfa && dm.flash_attn !== undefined) {
      dfa.checked = !!dm.flash_attn;
      if (ldfa) { ldfa.innerText = dfa.checked ? 'BAT' : 'TAT'; ldfa.className = 'ios-st' + (dfa.checked ? ' on' : ''); }
    }
    const dtq = document.getElementById('defTurboQ2Sw');
    const ldtq = document.getElementById('lblDefTurboQ2');
    if (dtq && dm.hbm_turbo_q2 !== undefined) {
      dtq.checked = !!dm.hbm_turbo_q2;
      if (ldtq) { ldtq.innerText = dtq.checked ? 'BAT' : 'TAT'; ldtq.className = 'ios-st' + (dtq.checked ? ' on' : ''); }
    }
    if (dm.engine_mode) selectDefEngineMode(dm.engine_mode);
    const dt = document.getElementById('defTempInp'), dp = document.getElementById('defTopPInp'), dk2 = document.getElementById('defTopKInp'), dr = document.getElementById('defReasonSel');
    if (dt && dm.temperature !== undefined) dt.value = String(dm.temperature);
    if (dp && dm.top_p !== undefined) dp.value = String(dm.top_p);
    if (dk2 && dm.top_k !== undefined) dk2.value = String(dm.top_k);
    if (dr && dm.reasoning_effort) dr.value = dm.reasoning_effort;
    const dpb = document.getElementById('defPcieBwSel');
    if (dpb && dm.pcie_bw_mode) dpb.value = dm.pcie_bw_mode;
  }
  updateHubVramInfo();
  updateDefVramInfo();

  let mh = '';
  (d.messages || []).forEach(m => {
    mh += `<div class="mitem"><b style="color:#38bdf8;">[${m.sender}]</b> <span style="color:#94a3b8;font-size:11px;">${m.time}</span>: ${m.text}</div>`;
  });
  const mb = document.getElementById('msgBox');
  mb.innerHTML = mh || '<div style="color:#94a3b8;">Chua co tin nhan nao.</div>';
}
async function sendData() {
  const txt = document.getElementById('txtMsg').value.trim(); if (!txt) return;
  document.getElementById('txtMsg').value = '';
  await fetch('/api/hub/message', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({text: txt})});
  refresh();
}
async function askAI() {
  const txt = document.getElementById('txtMsg').value.trim(); if (!txt) return;
  document.getElementById('txtMsg').value = '';
  const chKey = ((document.getElementById('chApiKeySel') || {}).value || '').trim();
  if (!chKey) { document.getElementById('cmdStatus').innerText = '[LOI] Hay tao API Key trong Danh sach API Key (.txt) truoc!'; return; }
  document.getElementById('cmdStatus').innerText = 'Dang gui cau hoi xuong MI50 (SSE)...';
  const r = await fetch('/v1/chat/completions', {method:'POST', headers:{'Content-Type':'application/json', 'Authorization': 'Bearer ' + chKey}, body: JSON.stringify({model:'local', messages:[{role:'user', content: txt}], max_tokens: 512, stream: true})});
  let ans = '';
  const ctype = (r.headers.get('content-type') || '').toLowerCase();
  if (ctype.includes('text/event-stream') && r.body) {
    const reader = r.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const lines = buf.split('\n');
      buf = lines.pop();
      for (const ln of lines) {
        const s = ln.trim();
        if (!s.startsWith('data:')) continue;
        const p = s.slice(5).trim();
        if (!p || p === '[DONE]') continue;
        try {
          const obj = JSON.parse(p);
          const ch = obj.choices && obj.choices[0];
          const dt = (ch && (ch.delta || ch.message)) || {};
          ans += dt.content || dt.reasoning_content || '';
        } catch (_) {}
      }
    }
  } else {
    const d = await _hubJsonSafe(r);
    ans = d.choices ? (d.choices[0].message.content || d.choices[0].message.reasoning_content || '') : ((d.error && d.error.message) || JSON.stringify(d));
  }
  await fetch('/api/hub/message', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({text: '[AI tra loi] ' + (ans || '(rong)')})});
  document.getElementById('cmdStatus').innerText = 'Da nhan phan hoi tu MI50!';
  refresh();
}
async function setGpuModeRemote(mode) {
  HUB_GPU_MODE = mode;
  GPU_MODE_SYNCED = mode;
  GPU_MODE_LOCK_UNTIL = Date.now() + 12000;
  updateHubVramInfo();
  updateDefVramInfo();
  document.getElementById('cmdStatus').innerText = 'Dang luu che do GPU: ' + _gpuModeLabelText(mode) + '...';
  try {
    const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'set_gpu_mode', gpu_mode: mode})});
    const d = await r.json();
    document.getElementById('cmdStatus').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || JSON.stringify(d));
    if (d.ok && d.gpu_mode) {
      HUB_GPU_MODE = d.gpu_mode;
      GPU_MODE_SYNCED = d.gpu_mode;
      GPU_MODE_LOCK_UNTIL = Date.now() + 4000;
    } else {
      GPU_MODE_LOCK_UNTIL = 0;
    }
  } catch (e) {
    GPU_MODE_LOCK_UNTIL = 0;
    document.getElementById('cmdStatus').innerText = '[LOI] Luu che do GPU that bai: ' + e.message;
  }
  refresh();
}
let IS_MODEL_LOADING = false;
let OVERLAY_PHASE = ''; // 'stop' (Vang) | 'start' (Xanh la) | ''
let LOAD_LOCK = { t0: 0, estSec: 30, sizeGb: 0, estVramGb: 0, timer: null, pollTimer: null, pct: 0, name: '' };
function _applyOverlayTheme(theme) {
  const isStop = (theme === 'stop');
  const bx = document.getElementById('mi50LoadBox');
  const sp = document.getElementById('mi50LoadSpin');
  const fEl = document.getElementById('mi50LoadFill');
  const tt = document.getElementById('mi50LoadTitle');
  const nt = document.getElementById('mi50LoadNotice');
  if (bx) {
    bx.style.border = isStop ? '2px solid #f59e0b' : '2px solid #22c55e';
    bx.style.boxShadow = isStop ? '0 0 28px rgba(245,158,11,0.35)' : '0 0 28px rgba(34,197,94,0.35)';
  }
  if (sp) {
    sp.style.borderTopColor = isStop ? '#fbbf24' : '#4ade80';
    sp.style.borderRightColor = isStop ? '#f59e0b' : '#22c55e';
  }
  if (fEl) {
    fEl.style.background = isStop ? 'linear-gradient(90deg,#b45309,#f59e0b,#fbbf24)' : 'linear-gradient(90deg,#15803d,#22c55e,#4ade80)';
  }
  if (tt) tt.style.color = isStop ? '#fbbf24' : '#4ade80';
  if (nt) {
    nt.style.color = isStop ? '#fbbf24' : '#4ade80';
    nt.style.background = isStop ? 'rgba(245,158,11,.14)' : 'rgba(34,197,94,.14)';
    nt.style.borderColor = isStop ? 'rgba(245,158,11,.45)' : 'rgba(34,197,94,.45)';
    nt.innerText = isStop
      ? 'STOP LLM: Dang dung mo hinh & xa VRAM ve ~0 MB. Vui long cho hoan tat...'
      : 'START LLM: Dang nap mo hinh vao GPU MI50 (100%). Tam khoa dung/chuyen model de tranh treo ROCm.';
  }
}
function _setOverlayUi(titleTxt, nameTxt, pctTxt, fillPct, stageTxt, metaTxt, theme) {
  const ov = document.getElementById('mi50LoadOverlay');
  const tt = document.getElementById('mi50LoadTitle');
  const nm = document.getElementById('mi50LoadName');
  const pEl = document.getElementById('mi50LoadPct');
  const fEl = document.getElementById('mi50LoadFill');
  const stEl = document.getElementById('mi50LoadStage');
  const mtEl = document.getElementById('mi50LoadMeta');
  if (ov) ov.style.display = 'flex';
  if (theme) _applyOverlayTheme(theme);
  if (tt && titleTxt !== null) tt.innerText = titleTxt;
  if (nm && nameTxt !== null) nm.innerText = nameTxt;
  if (pEl && pctTxt !== null) pEl.innerText = pctTxt;
  if (fEl && fillPct !== null) fEl.style.width = Math.max(0, Math.min(100, fillPct)) + '%';
  if (stEl && stageTxt !== null) stEl.innerText = stageTxt;
  if (mtEl && metaTxt !== null) mtEl.innerText = metaTxt;
}
async function _waitVramZeroAndDelay(oldModelName, newModelName) {
  IS_MODEL_LOADING = true;
  OVERLAY_PHASE = 'stop';
  if (LOAD_LOCK.timer) { clearInterval(LOAD_LOCK.timer); LOAD_LOCK.timer = null; }
  if (LOAD_LOCK.pollTimer) { clearInterval(LOAD_LOCK.pollTimer); LOAD_LOCK.pollTimer = null; }
  const stepPrefix = newModelName ? 'STOP LLM (1/3) — DUNG MO HINH CU & XA VRAM' : 'STOP LLM — DANG DUNG MO HINH & XA VRAM';
  _setOverlayUi(
    stepPrefix,
    oldModelName || 'Model dang chay',
    'STOP', 15,
    'Dang gui lenh Stop LLM & giai phong VRAM ve ~0 MB...',
    'Vui long cho VRAM ha ve ~0 MB truoc khi tiep tuc.',
    'stop'
  );
  try {
    await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'stop_model'})});
  } catch (_) {}
  let usedMib = 99999;
  let statusNow = 'running';
  const tStart = Date.now();
  for (let i = 0; i < 25; i++) {
    await new Promise(r => setTimeout(r, 600));
    try {
      const sr = await fetch('/api/hub/state');
      if (sr.ok) {
        const sd = await _hubJsonSafe(sr);
        const gs = (sd && sd.ubuntu && sd.ubuntu.gpus) || [];
        usedMib = gs.reduce((s, g) => s + (g.vram_used_mib || 0), 0);
        statusNow = (sd && sd.ubuntu && sd.ubuntu.llama_status) || 'stopped';
      }
    } catch (_) {}
    const pct = Math.min(95, 25 + i * 5);
    _setOverlayUi(
      stepPrefix,
      oldModelName || 'Model dang chay',
      `${Math.round(usedMib)}M`, pct,
      `Dang xa VRAM ve ~0 MB... (Trang thai: ${statusNow})`,
      `VRAM hien tai: ${Math.round(usedMib)} MB | Da cho: ${((Date.now() - tStart) / 1000).toFixed(1)}s`,
      'stop'
    );
    if (statusNow === 'stopped' && usedMib <= 512) break;
  }
  const vramDoneTxt = `STOP LLM xong! (VRAM da ve ${Math.round(usedMib)} MB ~ 0 MB)`;
  if (!newModelName) {
    _setOverlayUi('STOP LLM — DA DUNG MO HINH & XA VRAM XONG!', oldModelName || 'Server GPU MI50', '0 MB', 100, vramDoneTxt, 'GPU MI50 da ranh, ban co the Start LLM moi bat ky luc nao.', 'stop');
    await new Promise(r => setTimeout(r, 1200));
    IS_MODEL_LOADING = false;
    OVERLAY_PHASE = '';
    const ov = document.getElementById('mi50LoadOverlay');
    if (ov) ov.style.display = 'none';
    return;
  }
  // Buoc 2/3: Cho on dinh dung 2 giay truoc khi Start LLM moi (van giu mau Vang cua Stop phase)
  for (let sec = 2; sec >= 1; sec--) {
    _setOverlayUi(
      'STOP LLM XONG (2/3) — CHO 2 GIAY TRUOC KHI START LLM',
      `${oldModelName || 'Model cu'}  ->  ${newModelName}`,
      `${sec}s`, 100,
      `${vramDoneTxt} | Cho ${sec}s truoc khi load mo hinh moi...`,
      `Chuan bi Start LLM: ${newModelName}`,
      'stop'
    );
    await new Promise(r => setTimeout(r, 1000));
  }
  OVERLAY_PHASE = 'start';
  _setOverlayUi(
    'START LLM (3/3) — DANG LOAD MO HINH MOI...',
    newModelName,
    '3%', 3,
    `Dang bat dau Start LLM: ${newModelName}...`,
    'VRAM da san sang (~0 MB).',
    'start'
  );
}
function startLoadLock(modelName, sizeGb, estVramGb, customTitle) {
  IS_MODEL_LOADING = true;
  OVERLAY_PHASE = 'start';
  const est = Math.max(12, Math.round((sizeGb || 12) * 2.1 + 8));
  LOAD_LOCK.t0 = Date.now();
  LOAD_LOCK.estSec = est;
  LOAD_LOCK.sizeGb = sizeGb || 0;
  LOAD_LOCK.estVramGb = estVramGb || ((sizeGb || 12) * 1.15);
  LOAD_LOCK.pct = 3;
  LOAD_LOCK.name = modelName || 'Model .gguf';
  const ov = document.getElementById('mi50LoadOverlay');
  const tt = document.getElementById('mi50LoadTitle');
  const nm = document.getElementById('mi50LoadName');
  const fb = document.getElementById('mi50LoadForceBtn');
  _applyOverlayTheme('start');
  if (tt) tt.innerText = customTitle || 'START LLM — DANG LOAD MO HINH...';
  if (nm) nm.innerText = LOAD_LOCK.name + (sizeGb ? ` (${sizeGb} GB)` : '');
  if (fb) fb.style.display = 'none';
  if (ov) ov.style.display = 'flex';
  if (LOAD_LOCK.timer) clearInterval(LOAD_LOCK.timer);
  if (LOAD_LOCK.pollTimer) clearInterval(LOAD_LOCK.pollTimer);
  LOAD_LOCK.timer = setInterval(tickLoadLock, 350);
  LOAD_LOCK.pollTimer = setInterval(() => { if (IS_MODEL_LOADING && OVERLAY_PHASE === 'start' && !document.hidden) refresh(); }, 2500);
  tickLoadLock();
}
function tickLoadLock() {
  if (!IS_MODEL_LOADING) return;
  const elS = (Date.now() - LOAD_LOCK.t0) / 1000;
  const timePct = Math.min(94, Math.round((1 - Math.exp(-elS / (LOAD_LOCK.estSec * 0.55))) * 96));
  const usedVram = (HUB_GPUS || []).reduce((s, g) => s + (g.vram_used_mib || 0), 0) / 1024.0;
  const vramPct = (LOAD_LOCK.estVramGb > 1 && usedVram > 0.5) ? Math.min(95, Math.round((usedVram / LOAD_LOCK.estVramGb) * 92)) : 0;
  LOAD_LOCK.pct = Math.max(LOAD_LOCK.pct, Math.min(96, Math.max(timePct, vramPct)));
  const pEl = document.getElementById('mi50LoadPct');
  const fEl = document.getElementById('mi50LoadFill');
  const stEl = document.getElementById('mi50LoadStage');
  const mtEl = document.getElementById('mi50LoadMeta');
  const fb = document.getElementById('mi50LoadForceBtn');
  if (pEl) pEl.innerText = LOAD_LOCK.pct + '%';
  if (fEl) fEl.style.width = LOAD_LOCK.pct + '%';
  if (stEl) {
    if (LOAD_LOCK.pct < 18) stEl.innerText = 'Dang giai phong VRAM cu & chuan bi ROCm...';
    else if (LOAD_LOCK.pct < 68) stEl.innerText = 'Dang nap trong so Model vao VRAM MI50...';
    else if (LOAD_LOCK.pct < 88) stEl.innerText = 'Dang cap phat KV Cache & Context Window...';
    else stEl.innerText = 'Dang kiem tra cong /health san sang phuc vu...';
  }
  if (mtEl) mtEl.innerText = `Da qua: ${Math.floor(elS)}s / Du kien ~${LOAD_LOCK.estSec}s | VRAM dang dung: ${usedVram.toFixed(1)} GB`;
  if (fb && elS > Math.max(90, LOAD_LOCK.estSec * 2.5)) fb.style.display = 'inline-block';
}
function finishLoadLock(showResult, title, body, isErr) {
  IS_MODEL_LOADING = false;
  OVERLAY_PHASE = '';
  if (LOAD_LOCK.timer) { clearInterval(LOAD_LOCK.timer); LOAD_LOCK.timer = null; }
  if (LOAD_LOCK.pollTimer) { clearInterval(LOAD_LOCK.pollTimer); LOAD_LOCK.pollTimer = null; }
  const pEl = document.getElementById('mi50LoadPct');
  const fEl = document.getElementById('mi50LoadFill');
  if (!isErr && pEl && fEl) { pEl.innerText = '100%'; fEl.style.width = '100%'; }
  setTimeout(() => {
    const ov = document.getElementById('mi50LoadOverlay');
    if (ov) ov.style.display = 'none';
    if (showResult) showLoadModal(title, body, !!isErr);
  }, isErr ? 50 : 250);
}
async function forceUnlockLoadStop() {
  if (!confirm('Ep huy nap model giua chung va xa VRAM ngay bay gio?')) return;
  finishLoadLock(false);
  PENDING_LOAD_MODEL = '';
  await stopRemote(true);
}
async function startRemote() {
  if (IS_MODEL_LOADING) { alert('Dang nap mo hinh vao VRAM, vui long cho nap xong!'); return; }
  const mp = document.getElementById('modelSel').value;
  const ctxEl = document.getElementById('ctxSel');
  const ctxVal = ctxEl ? ctxEl.value : 'auto';
  const resolvedCtx = ctxVal === 'auto' ? 0 : (ctxVal === 'auto_ram' ? parseInt(ctxEl.dataset.autoRam || '0', 10) : parseInt(ctxVal, 10));
  const kvVal = document.getElementById('kvSel').value;
  const gmVal = _effectiveGpuMode('gpuModeSel') || HUB_GPU_MODE || 'smart';
  const smVal = (document.getElementById('splitModeSel') || {}).value || 'layer';
  const npVal = Math.max(1, Math.min(3, parseInt((document.getElementById('parallelSel') || {}).value || '1', 10) || 1));
  const crVal = parseInt((document.getElementById('cacheReuseSel') || {}).value ?? '512', 10);
  const faEl = document.getElementById('faSel');
  const faVal = faEl ? (faEl.type === 'checkbox' ? faEl.checked : faEl.value !== '0') : true;
  const tqEl = document.getElementById('turboQ2Sw');
  const tqVal = tqEl ? !!tqEl.checked : true;
  document.getElementById('cmdStatus').innerText = 'Dang ngat model cu & nap model moi len MI50...';
  const tVal = parseFloat((document.getElementById('tempInp') || {}).value ?? '1.0');
  const pVal = parseFloat((document.getElementById('topPInp') || {}).value ?? '0.95');
  const kVal = parseInt((document.getElementById('topKInp') || {}).value ?? '64', 10);
  const rVal = ((document.getElementById('reasonSel') || {}).value || 'xhigh').trim();
  const pbwVal = ((document.getElementById('pcieBwSel') || {}).value || 'auto').trim();
  const payload = { type: 'start_model', model_path: mp, ctx_size: resolvedCtx, gpu_mode: gmVal, split_mode: smVal, parallel_slots: npVal, cache_reuse: isNaN(crVal) ? 512 : crVal, flash_attn: faVal, hbm_turbo_q2: tqVal, engine_mode: ACTIVE_ENGINE_MODE, pcie_bw_mode: pbwVal, temperature: isNaN(tVal) ? 1.0 : tVal, top_p: isNaN(pVal) ? 0.95 : pVal, top_k: isNaN(kVal) ? 64 : kVal, reasoning_effort: rVal };
  if (kvVal) payload.kv_type = kvVal;
  if (MODEL_PICK_MODE === 'collections') {
    const ngVal = ((document.getElementById('colNgramSel') || {}).value || '').trim();
    const mmVal = ((document.getElementById('colMmprojSel') || {}).value || '').trim();
    if (ngVal) payload.ngram_path = ngVal;
    if (mmVal) payload.mmproj_path = mmVal;
  }
  const bn = (mp || '').split('/').pop();
  const mObj = (HUB_MODELS || []).find(x => x.path === mp);
  const oldModelName = (LAST_UBUNTU_STATE && LAST_UBUNTU_STATE.active_model && LAST_UBUNTU_STATE.llama_status !== 'stopped') ? LAST_UBUNTU_STATE.active_model : '';
  const curUsedMib = (HUB_GPUS || []).reduce((s, g) => s + (g.vram_used_mib || 0), 0);
  const needStopFirst = Boolean(oldModelName || curUsedMib > 600);
  if (needStopFirst) {
    document.getElementById('cmdStatus').innerText = `Dang dung mo hinh cu (${oldModelName || 'GPU'}) -> xa VRAM ve ~0 MB -> cho 2s -> load ${bn}...`;
    await _waitVramZeroAndDelay(oldModelName || 'Mo hinh dang chay', bn);
  }
  PENDING_LOAD_MODEL = bn;
  startLoadLock(bn, mObj ? mObj.size_gb : 12, mObj ? mObj.auto_est_vram_gb : 0, needStopFirst ? 'START LLM (3/3) — DANG LOAD MO HINH MOI...' : 'START LLM — DANG LOAD MO HINH...');
  let d = {};
  try {
    const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)});
    d = await r.json();
  } catch (e) {
    d = { ok: false, message: 'Loi ket noi: ' + e.message };
  }
  document.getElementById('cmdStatus').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || JSON.stringify(d));
  if (!d.ok) {
    PENDING_LOAD_MODEL = '';
    finishLoadLock(true, 'KHONG NAP DUOC MO HINH', d.message || JSON.stringify(d), true);
  } else if (d.message && !/dang nap/i.test(d.message)) {
    PENDING_LOAD_MODEL = '';
    finishLoadLock(true, 'DA LOAD XONG MO HINH!', d.message, false);
  }
  refresh();
}
async function stopRemote(forceStop) {
  if (IS_MODEL_LOADING && !forceStop) {
    const stEl = document.getElementById('mi50LoadStage');
    if (stEl) stEl.innerText = `Dang nap mo hinh (${LOAD_LOCK.pct}%) — vui long cho nap xong 100% moi dung!`;
    return;
  }
  const oldModelName = (LAST_UBUNTU_STATE && LAST_UBUNTU_STATE.active_model) ? LAST_UBUNTU_STATE.active_model : 'Model dang chay';
  document.getElementById('cmdStatus').innerText = 'Dang dung server & xa VRAM ve ~0 MB...';
  if (!forceStop) {
    await _waitVramZeroAndDelay(oldModelName, '');
    document.getElementById('cmdStatus').innerText = '[OK] Da dung server & xa VRAM ve ~0 MB.';
  } else {
    const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'stop_model'})});
    const d = await r.json();
    document.getElementById('cmdStatus').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || JSON.stringify(d));
  }
  refresh();
}
async function onDefAutoToggle(el) {
  const on = !!(el && el.checked);
  const lbl = document.getElementById('lblDefAuto');
  if (lbl) { lbl.innerText = on ? 'BAT' : 'TAT'; lbl.className = 'ios-st' + (on ? ' on' : ''); }
  if (on) { await setDefaultRemote(true); } else { await setDefaultRemote(false); }
}
async function setDefaultRemote(forceEnabled) {
  const mp = (document.getElementById('defModelSel') || document.getElementById('modelSel')).value;
  const dCtxEl = document.getElementById('defCtxSel') || document.getElementById('ctxSel');
  const ctxVal = dCtxEl ? dCtxEl.value : 'auto';
  const defResolvedCtx = ctxVal === 'auto' ? 0 : (ctxVal === 'auto_ram' ? parseInt((dCtxEl && dCtxEl.dataset.autoRam) || '0', 10) : parseInt(ctxVal, 10));
  const kvVal = (document.getElementById('defKvSel') || document.getElementById('kvSel')).value;
  const gmVal = _effectiveGpuMode('defGpuModeSel') || HUB_GPU_MODE || 'smart';
  const smVal = (document.getElementById('defSplitModeSel') || document.getElementById('splitModeSel') || {}).value || 'layer';
  const npVal = Math.max(1, Math.min(3, parseInt((document.getElementById('defParallelSel') || document.getElementById('parallelSel') || {}).value || '1', 10) || 1));
  const crVal = parseInt(((document.getElementById('defCacheReuseSel') || document.getElementById('cacheReuseSel') || {}).value ?? '512'), 10);
  const faEl = document.getElementById('defFaSel') || document.getElementById('faSel');
  const faVal = faEl ? (faEl.type === 'checkbox' ? faEl.checked : faEl.value !== '0') : true;
  const dtqEl = document.getElementById('defTurboQ2Sw') || document.getElementById('turboQ2Sw');
  const dtqVal = dtqEl ? !!dtqEl.checked : true;
  const swDef = document.getElementById('defAutoSw');
  const wantEn = (typeof forceEnabled === 'boolean') ? forceEnabled : (swDef ? swDef.checked : true);
  const delayRaw = parseInt(((document.getElementById('defDelayInp') || {}).value ?? '30'), 10);
  const delaySec = isNaN(delayRaw) ? 30 : Math.max(0, Math.min(600, delayRaw));
  const dtVal = parseFloat((document.getElementById('defTempInp') || {}).value ?? '1.0');
  const dpVal = parseFloat((document.getElementById('defTopPInp') || {}).value ?? '0.95');
  const dkVal = parseInt((document.getElementById('defTopKInp') || {}).value ?? '64', 10);
  const drVal = ((document.getElementById('defReasonSel') || {}).value || 'xhigh').trim();
  const dpbwVal = ((document.getElementById('defPcieBwSel') || {}).value || 'auto').trim();
  const payload = { type: 'set_default_model', enabled: wantEn, boot_delay_sec: delaySec, model_path: mp, ctx_size: defResolvedCtx, kv_type: kvVal, gpu_mode: gmVal, split_mode: smVal, parallel_slots: npVal, cache_reuse: isNaN(crVal) ? 512 : crVal, flash_attn: faVal, hbm_turbo_q2: dtqVal, engine_mode: DEF_ENGINE_MODE, pcie_bw_mode: dpbwVal, temperature: isNaN(dtVal) ? 1.0 : dtVal, top_p: isNaN(dpVal) ? 0.95 : dpVal, top_k: isNaN(dkVal) ? 64 : dkVal, reasoning_effort: drVal };
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)});
  const d = await r.json();
  document.getElementById('cmdStatus').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || JSON.stringify(d));
  DEF_SYNCED_SIG = '';
  refresh();
}
async function clearDefaultRemote() {
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'clear_default_model'})});
  const d = await r.json();
  document.getElementById('cmdStatus').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || JSON.stringify(d));
  DEF_SYNCED_SIG = '';
  refresh();
}
async function addDirRemote() {
  const path = (document.getElementById('newDirInp') || {}).value.trim();
  if (!path) return;
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'add_model_dir', path})});
  const d = await _hubJsonSafe(r);
  document.getElementById('cmdStatus').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  document.getElementById('newDirInp').value = '';
  refresh();
}
async function removeDirRemote(path) {
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'remove_model_dir', path})});
  const d = await _hubJsonSafe(r);
  document.getElementById('cmdStatus').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  refresh();
}
function renderLiveActivityBanner(u, usedVramGb) {
  const b = document.getElementById('liveActivityBanner');
  if (!b || !u) return;
  const dlRun = !!u.download_running;
  const dlPct = Number(u.download_pct || 0);
  const dlFn = u.download_filename || '';
  const dlList = u.download_schedules || [];
  const activeDl = dlList.find(x => x.status === 'downloading');
  const pendCnt = dlList.filter(x => x.status === 'scheduled').length;
  const aiActive = (u.llama_status === 'ready' || u.llama_status === 'running' || u.llama_status === 'loading') && !!u.active_model;
  if (!dlRun && !aiActive) { b.style.display = 'none'; return; }
  let parts = [];
  if (dlRun) {
    const aid = activeDl ? String(activeDl.id || '').replace(/'/g, "\\'") : '';
    const pauseBtn = aid ? ` <button class="bd" style="padding:4px 10px;font-size:12px;margin-left:8px;" onclick="dlSchedAction('${aid}','pause')">Tam dung tai an toan</button>` : '';
    parts.push(`<div><b style="color:#fde68a;">⚠ DANG TAI MODEL:</b> <code>${dlFn || (activeDl && activeDl.filename) || 'Model .gguf'}</code> — <b>${dlPct.toFixed(1)}%</b>${pendCnt ? ` (+${pendCnt} file dang cho)` : ''}${pauseBtn}<br><span style="font-size:12px;color:#fed7aa;">Chu y: KHONG rut dien dot ngot khi dang tai! Luon bam <b>Tam dung tai an toan</b> de luu nguyen ven file <code>.part</code> truoc khi tat may.</span></div>`);
  }
  if (aiActive) {
    parts.push(`<div style="${dlRun ? 'margin-top:6px;padding-top:6px;border-top:1px solid rgba(255,255,255,.15);' : ''}"><b style="color:#4ade80;">● AI DANG HOAT DONG (${String(u.llama_status).toUpperCase()}):</b> <code>${u.active_model}</code> — VRAM dang dung: <b>${(usedVramGb || 0).toFixed(2)} GB</b>. <span style="font-size:12px;color:#bae6fd;">Luu y tranh doi model hoac tat may khi dang co nguoi dung / Agent chay!</span></div>`);
  }
  b.style.borderColor = dlRun ? '#f59e0b' : '#22c55e';
  b.style.background = dlRun ? 'rgba(245,158,11,.14)' : 'rgba(34,197,94,.12)';
  b.innerHTML = parts.join('');
  b.style.display = 'block';
}
function renderDownloadSchedules(list) {
  const box = document.getElementById('dlSchedBox');
  if (!box) return;
  if (!Array.isArray(list) || !list.length) { box.innerHTML = ''; return; }
  const cDl = list.filter(x => x.status === 'downloading').length;
  const cWait = list.filter(x => x.status === 'scheduled').length;
  const cPause = list.filter(x => x.status === 'paused_user' || x.status === 'paused_shutdown').length;
  const cDone = list.filter(x => x.status === 'done').length;
  const hdr = `<div style="padding:7px 9px;margin-bottom:6px;border-radius:8px;border:1px solid #38bdf8;background:rgba(56,189,248,.10);font-size:12px;color:#e0f2fe;">
    <b>Tong hang doi: ${list.length} file</b> &nbsp;|&nbsp; Dang tai: <b style="color:#fde68a;">${cDl}</b> &nbsp;|&nbsp; Dang cho: <b>${cWait}</b> &nbsp;|&nbsp; Tam dung: <b style="color:#fb923c;">${cPause}</b> &nbsp;|&nbsp; Xong: <b style="color:#4ade80;">${cDone}</b>
    <span style="color:#94a3b8;font-size:11px;display:block;margin-top:2px;">File luu: <code>~/.mi50_download_schedule.json</code> (fsync moi 16MB chong hong file khi mat dien)</span>
  </div>`;
  box.innerHTML = hdr + list.slice().reverse().map(it => {
    const id = String(it.id || '').replace(/'/g, "\\'");
    const st = it.status || 'scheduled';
    const isPausedShut = st === 'paused_shutdown';
    const isPausedUser = st === 'paused_user';
    const isPaused = isPausedShut || isPausedUser;
    const badge = st === 'done' ? '<span class="badge on">XONG</span>' : (st === 'downloading' ? '<span class="badge warn">DANG TAI</span>' : (isPausedShut ? '<span class="badge warn">TAM DUNG DO TAT MAY</span>' : (isPausedUser ? '<span class="badge warn">DA TAM DUNG AN TOAN</span>' : (st === 'error' ? '<span class="badge off">LOI</span>' : '<span class="badge bs">HEN GIO / CHO</span>'))));
    const warnRow = isPausedShut
      ? `<div style="margin-top:4px;color:#fde68a;font-size:12px;">May vua tat chu dong khi dang co lich tai. Ban co muon tiep tuc tai hay hen gio tai lai khong?</div>`
      : (isPausedUser ? `<div style="margin-top:4px;color:#7dd3fc;font-size:12px;">File <code>.part</code> da duoc luu nguyen ven tren SSD. Bam <b>Tai tiep</b> de noi tiep tu dung vi tri cu.</div>` : '');
    let btns = '';
    if (st === 'downloading') {
      btns = `<div class="row" style="gap:6px;margin-top:5px;"><button class="bd" style="padding:3px 10px;font-size:11px;" onclick="dlSchedAction('${id}','pause')">Tam dung tai an toan</button></div>`;
    } else if (isPaused || st === 'scheduled' || st === 'error') {
      btns = `<div class="row" style="gap:6px;margin-top:5px;">
           <button class="bo" style="padding:3px 10px;font-size:11px;" onclick="dlSchedAction('${id}','resume_now')">Tai tiep ngay</button>
           <button class="bp" style="padding:3px 9px;font-size:11px;" onclick="dlSchedReschedule('${id}')">Hen gio lai (yyyy/mm/dd hh/mm)</button>
           <button class="bd" style="padding:3px 9px;font-size:11px;" onclick="dlSchedAction('${id}','delete')">Xoa</button>
         </div>`;
    } else {
      btns = `<div class="row" style="gap:6px;margin-top:5px;"><button class="bs" style="padding:2px 8px;font-size:11px;" onclick="dlSchedAction('${id}','delete')">Xoa khoi danh sach</button></div>`;
    }
    return `<div style="padding:8px;margin-bottom:6px;border-radius:8px;border:1px solid ${st === 'downloading' ? '#38bdf8' : (isPaused ? '#f59e0b' : '#334155')};background:${isPaused ? 'rgba(245,158,11,.10)' : '#0f172a'};font-size:12px;">
      <div class="row" style="justify-content:space-between;"><b>${it.filename || ''}</b>${badge}</div>
      <div style="color:#94a3b8;margin-top:2px;">Lich: <code>${it.scheduled_at || 'Tai ngay'}</code> | ${it.message || ''}</div>
      ${warnRow}${btns}
    </div>`;
  }).join('');
}
async function dlSchedAction(id, action, sched_date, sched_time) {
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'download_schedule_action', id, action, sched_date: sched_date || '', sched_time: sched_time || ''})});
  const d = await _hubJsonSafe(r);
  document.getElementById('dlStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  refresh();
}
async function dlSchedReschedule(id) {
  const ds = prompt('Nhap Ngay tai lai (dinh dang yyyy/mm/dd, vd: 2026/12/24):', '');
  if (ds === null) return;
  const ts = prompt('Nhap Gio tai lai (dinh dang hh/mm, vd: 23/30):', '');
  if (ts === null) return;
  await dlSchedAction(id, 'reschedule', ds.trim(), ts.trim());
}
let RULES_STATE = { rules: [], skills: [], model_map: [] };
function syncRulesSkillsUI(rs, models) {
  if (!rs) return;
  RULES_STATE = rs;
  const mp = document.getElementById('rulesMapPath');
  if (mp && rs.map_file) mp.innerText = rs.map_file;
  const ai = document.getElementById('rulesActiveInfo');
  if (ai) {
    ai.innerText = rs.active_compiled_bytes > 0
      ? `DANG BAT (${rs.active_compiled_bytes} bytes trong ~/.mi50_active_rules.md — RAM cached)`
      : 'Chua bat / Khong co Rules cho model hien tai';
  }
  const msel = document.getElementById('ruleMapModelSel');
  if (msel && Array.isArray(models)) {
    const mSig = models.map(m => m.name).join('|');
    if (msel.dataset.sig !== mSig) {
      const prev = msel.value || '*';
      msel.dataset.sig = mSig;
      msel.innerHTML = `<option value="*">* (Mac dinh chung cho moi Model)</option>` + models.map(m => `<option value="${String(m.name).replace(/"/g,'&quot;')}">${m.name}</option>`).join('');
      if (prev && (prev === '*' || models.some(m => m.name === prev))) msel.value = prev;
    }
  }
  const rsel = document.getElementById('ruleMapRuleSel');
  const rSig = (rs.rules || []).map(x => x.name).join('|');
  if (rsel && rsel.dataset.sig !== rSig) {
    const prevR = rsel.value;
    rsel.dataset.sig = rSig;
    rsel.innerHTML = `<option value="">-- Khong dung Rule --</option>` + (rs.rules || []).map(x => `<option value="${String(x.name).replace(/"/g,'&quot;')}">${x.name} (${x.bytes}B)</option>`).join('');
    if (prevR) rsel.value = prevR;
  }
  const sbox = document.getElementById('ruleMapSkillsBox');
  const sSig = (rs.skills || []).map(x => x.name).join('|');
  if (sbox && sbox.dataset.sig !== sSig) {
    const checkedNow = new Set(Array.from(document.querySelectorAll('.ruleSkillChk:checked')).map(c => c.value));
    sbox.dataset.sig = sSig;
    sbox.innerHTML = (rs.skills || []).length
      ? rs.skills.map(x => `<label style="display:inline-flex;align-items:center;gap:5px;padding:4px 8px;border:1px solid #334155;border-radius:6px;background:#0f172a;cursor:pointer;"><input type="checkbox" class="ruleSkillChk" value="${String(x.name).replace(/"/g,'&quot;')}" ${checkedNow.has(x.name) ? 'checked' : ''} style="width:auto;"> <code>${x.name}</code></label>`).join('')
      : '<span style="color:#94a3b8;">Chua co file Skill .md nao (hay tao ben duoi).</span>';
  }
  const psel = document.getElementById('mdDocPickSel');
  const kind = (document.getElementById('mdDocKindSel') || {}).value || 'rule';
  const pool = kind === 'skill' ? (rs.skills || []) : (rs.rules || []);
  const pSig = kind + '|' + pool.map(x => x.name + ':' + x.bytes).join('|');
  if (psel && psel.dataset.sig !== pSig) {
    const prevP = psel.value;
    psel.dataset.sig = pSig;
    psel.innerHTML = `<option value="">-- Tao file .md moi --</option>` + pool.map(x => `<option value="${String(x.name).replace(/"/g,'&quot;')}">${x.name} (${x.bytes}B)</option>`).join('');
    if (prevP && pool.some(x => x.name === prevP)) psel.value = prevP;
  }
  const tbox = document.getElementById('rulesMapTableBox');
  if (tbox) {
    const rows = rs.model_map || [];
    const tblHtml = !rows.length
      ? '<div style="font-size:12px;color:#94a3b8;">Chua co Model nao duoc gan Rules/Skills trong MODEL_RULES_MAP.md.</div>'
      : `<table class="toktbl"><thead><tr><th>Model</th><th>Trang thai</th><th>Rule (.md)</th><th>Skills dinh kem (.md)</th><th>Thao tac</th></tr></thead><tbody>` + rows.map(r => {
          const em = String(r.model || '').replace(/'/g, "\\'");
          return `<tr>
            <td><code>${r.model}</code></td>
            <td>${r.enabled ? '<span class="badge on">BAT</span>' : '<span class="badge off">TAT</span>'}</td>
            <td><code>${r.rule || '-'}</code></td>
            <td>${(r.skills || []).length ? r.skills.map(s => `<code>${s}</code>`).join(', ') : '-'}</td>
            <td><button class="bs" style="padding:2px 7px;font-size:11px;" onclick="editModelRuleMap('${em}')">Sua</button> <button class="bd" style="padding:2px 7px;font-size:11px;" onclick="deleteModelRuleMap('${em}')">Xoa</button></td>
          </tr>`;
        }).join('') + `</tbody></table>`;
    tbox.innerHTML = tblHtml;
    const selList = document.getElementById('selRulesMapList');
    if (selList) selList.innerHTML = tblHtml;
  }
  syncInlineRulePicker('main');
  syncInlineRulePicker('def');
}
function _getModelBasename(selId) {
  const v = (document.getElementById(selId) || {}).value || '';
  return v ? v.split('/').pop() : '*';
}
function syncInlineRulePicker(kind) {
  const isMain = kind === 'main';
  const mName = _getModelBasename(isMain ? 'modelSel' : 'defModelSel');
  const badge = document.getElementById(isMain ? 'selRuleModelBadge' : 'defRuleModelBadge');
  if (badge) badge.innerText = mName;
  const rsel = document.getElementById(isMain ? 'selRulePickSel' : 'defRulePickSel');
  const sbox = document.getElementById(isMain ? 'selSkillsPickBox' : 'defSkillsPickBox');
  const sw = document.getElementById(isMain ? 'selRuleEnSw' : 'defRuleEnSw');
  const lbl = document.getElementById(isMain ? 'lblSelRuleEn' : 'lblDefRuleEn');
  const rules = (RULES_STATE && RULES_STATE.rules) || [];
  const skills = (RULES_STATE && RULES_STATE.skills) || [];
  const row = ((RULES_STATE && RULES_STATE.model_map) || []).find(r => r.model === mName);
  const sigKey = mName + '|' + rules.map(x => x.name).join(',') + '|' + skills.map(x => x.name).join(',') + '|' + (row ? `${row.enabled}:${row.rule}:${(row.skills||[]).join(',')}` : 'none');
  if (rsel && rsel.dataset.inlinesig === sigKey) return;
  if (rsel) {
    rsel.dataset.inlinesig = sigKey;
    rsel.innerHTML = `<option value="">-- Khong dung Rule --</option>` + rules.map(x => `<option value="${String(x.name).replace(/"/g,'&quot;')}">${x.name} (${x.bytes}B)</option>`).join('');
    rsel.value = (row && row.rule) ? row.rule : '';
  }
  if (sw) {
    sw.checked = row ? !!row.enabled : true;
    if (lbl) { lbl.innerText = sw.checked ? 'BAT' : 'TAT'; lbl.className = 'ios-st' + (sw.checked ? ' on' : ''); }
  }
  if (sbox) {
    const skSet = new Set((row && row.skills) || []);
    const cls = isMain ? 'selSkillChk' : 'defSkillChk';
    sbox.innerHTML = skills.length
      ? skills.map(x => `<label style="display:inline-flex;align-items:center;gap:4px;padding:3px 7px;border:1px solid #334155;border-radius:6px;background:#0f172a;cursor:pointer;"><input type="checkbox" class="${cls}" value="${String(x.name).replace(/"/g,'&quot;')}" ${skSet.has(x.name) ? 'checked' : ''} style="width:auto;"> <code>${x.name}</code></label>`).join('')
      : '<span style="color:#94a3b8;">Chua co file Skill .md nao (tao o muc 4B ben duoi).</span>';
  }
}
async function saveInlineModelRule(kind) {
  const isMain = kind === 'main';
  const model = _getModelBasename(isMain ? 'modelSel' : 'defModelSel');
  const enabled = !!(document.getElementById(isMain ? 'selRuleEnSw' : 'defRuleEnSw') || {}).checked;
  const rule = (document.getElementById(isMain ? 'selRulePickSel' : 'defRulePickSel') || {}).value || '';
  const cls = isMain ? '.selSkillChk:checked' : '.defSkillChk:checked';
  const skills = Array.from(document.querySelectorAll(cls)).map(c => c.value);
  const stEl = document.getElementById(isMain ? 'selRulesStatusMsg' : 'defRulesStatusMsg');
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'rules_map_save', model, enabled, rule, skills})});
  const d = await _hubJsonSafe(r);
  if (stEl) stEl.innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  refresh();
}
function editModelRuleMap(modelKey) {
  const msel = document.getElementById('ruleMapModelSel');
  if (msel) { msel.value = modelKey; onRuleMapModelPick(); }
}
function onRuleMapModelPick() {
  const mk = (document.getElementById('ruleMapModelSel') || {}).value || '*';
  const row = (RULES_STATE.model_map || []).find(r => r.model === mk);
  const sw = document.getElementById('ruleMapEnSw'), lbl = document.getElementById('lblRuleMapEn'), rsel = document.getElementById('ruleMapRuleSel');
  if (sw) { sw.checked = row ? !!row.enabled : true; if (lbl) { lbl.innerText = sw.checked ? 'BAT' : 'TAT'; lbl.className = 'ios-st' + (sw.checked ? ' on' : ''); } }
  if (rsel) rsel.value = (row && row.rule) ? row.rule : '';
  const skSet = new Set((row && row.skills) || []);
  document.querySelectorAll('.ruleSkillChk').forEach(c => { c.checked = skSet.has(c.value); });
}
function onMdKindChange() {
  const psel = document.getElementById('mdDocPickSel');
  if (psel) psel.dataset.sig = '';
  syncRulesSkillsUI(RULES_STATE, HUB_MODELS);
  document.getElementById('mdDocNameInp').value = '';
  document.getElementById('mdDocContentInp').value = '';
}
function onMdPickChange() {
  const kind = (document.getElementById('mdDocKindSel') || {}).value || 'rule';
  const name = (document.getElementById('mdDocPickSel') || {}).value || '';
  const pool = kind === 'skill' ? (RULES_STATE.skills || []) : (RULES_STATE.rules || []);
  const doc = pool.find(x => x.name === name);
  document.getElementById('mdDocNameInp').value = doc ? doc.name : '';
  document.getElementById('mdDocContentInp').value = doc ? (doc.content || '') : '';
}
async function saveMdDocRemote() {
  const kind = (document.getElementById('mdDocKindSel') || {}).value || 'rule';
  const name = (document.getElementById('mdDocNameInp') || {}).value.trim();
  const content = (document.getElementById('mdDocContentInp') || {}).value;
  if (!name) { alert('Hay nhap ten file .md (vd: qwen4_coder.md)!'); return; }
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'rules_save_doc', kind, name, content})});
  const d = await _hubJsonSafe(r);
  document.getElementById('rulesStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  refresh();
}
async function deleteMdDocRemote() {
  const kind = (document.getElementById('mdDocKindSel') || {}).value || 'rule';
  const name = (document.getElementById('mdDocNameInp') || {}).value.trim();
  if (!name || !confirm(`Xoa vinh vien file ${name}?`)) return;
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'rules_delete_doc', kind, name})});
  const d = await _hubJsonSafe(r);
  document.getElementById('rulesStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  if (d.ok) { document.getElementById('mdDocNameInp').value = ''; document.getElementById('mdDocContentInp').value = ''; }
  refresh();
}
async function saveModelRuleMap() {
  const model = (document.getElementById('ruleMapModelSel') || {}).value || '*';
  const enabled = !!(document.getElementById('ruleMapEnSw') || {}).checked;
  const rule = (document.getElementById('ruleMapRuleSel') || {}).value || '';
  const skills = Array.from(document.querySelectorAll('.ruleSkillChk:checked')).map(c => c.value);
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'rules_map_save', model, enabled, rule, skills})});
  const d = await _hubJsonSafe(r);
  document.getElementById('rulesStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  refresh();
}
async function deleteModelRuleMap(model) {
  if (!confirm(`Bo gan Rules/Skills cho '${model}'?`)) return;
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'rules_map_delete', model})});
  const d = await _hubJsonSafe(r);
  document.getElementById('rulesStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  refresh();
}
let HF_SOURCES_LIST = [];
let HF_CURRENT_BUNDLE = null;
function syncHfSourcesUI(list) {
  if (!Array.isArray(list) || !list.length) return;
  HF_SOURCES_LIST = list;
  const sel = document.getElementById('hfSrcSel');
  if (!sel) return;
  const sig = list.map(x => `${x.id}:${x.url}`).join('|');
  if (sel.dataset.sig === sig) return;
  const prev = sel.value;
  sel.dataset.sig = sig;
  sel.innerHTML = list.map(x => `<option value="${String(x.url).replace(/"/g,'&quot;')}" data-id="${String(x.id).replace(/"/g,'&quot;')}">${x.name} — ${x.url}</option>`).join('');
  if (prev && list.some(x => x.url === prev)) sel.value = prev;
}
async function hfAddSource() {
  const url = (document.getElementById('hfNewUrlInp') || {}).value.trim();
  const name = (document.getElementById('hfNewNameInp') || {}).value.trim();
  if (!url) { alert('Hay dan link HuggingFace cua nha phat trien (vd: https://huggingface.co/ISTA-DASLab/collections)!'); return; }
  document.getElementById('hfColStatusMsg').innerText = 'Dang them nguon...';
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'hf_source_add', url, name})});
  const d = await _hubJsonSafe(r);
  document.getElementById('hfColStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  if (d.ok) {
    document.getElementById('hfNewUrlInp').value = '';
    document.getElementById('hfNewNameInp').value = '';
    if (d.sources) syncHfSourcesUI(d.sources);
    if (d.source && document.getElementById('hfSrcSel')) {
      document.getElementById('hfSrcSel').value = d.source.url;
      hfScanSourceRepos();
    }
  }
}
async function hfRemoveCurrentSource() {
  const sel = document.getElementById('hfSrcSel');
  const opt = sel && sel.options[sel.selectedIndex];
  const id = opt ? (opt.dataset.id || '') : '';
  if (!id) return;
  if (!confirm('Xoa nguon nha phat trien nay khoi danh sach?')) return;
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'hf_source_remove', id})});
  const d = await _hubJsonSafe(r);
  document.getElementById('hfColStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  if (d.sources) { sel.dataset.sig = ''; syncHfSourcesUI(d.sources); }
}
async function hfScanSourceRepos() {
  const url = (document.getElementById('hfSrcSel') || {}).value || '';
  if (!url) return;
  document.getElementById('hfColStatusMsg').innerText = 'Dang quet danh sach Model GGUF moi nhat tu HuggingFace...';
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'hf_source_repos', url})});
  const d = await _hubJsonSafe(r);
  if (!d.ok) { document.getElementById('hfColStatusMsg').innerText = '[LOI] ' + (d.message || ''); return; }
  const repos = d.repos || [];
  const rsel = document.getElementById('hfRepoSel');
  if (rsel) {
    rsel.innerHTML = repos.length
      ? repos.map(x => `<option value="${String(x.id).replace(/"/g,'&quot;')}">${x.id}${x.updated ? ' (' + x.updated + ')' : ''}</option>`).join('')
      : '<option value="">-- Khong thay repo GGUF nao --</option>';
  }
  document.getElementById('hfColStatusMsg').innerText = `[OK] Tim thay ${repos.length} model GGUF.`;
  if (repos.length) hfInspectSelectedRepo();
}
async function hfInspectSelectedRepo() {
  const repo_id = (document.getElementById('hfRepoSel') || {}).value || '';
  if (!repo_id) return;
  document.getElementById('hfColStatusMsg').innerText = `Dang phan tich file & file dinh kem cua ${repo_id}...`;
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'hf_repo_inspect', repo_id})});
  const d = await _hubJsonSafe(r);
  if (!d.ok) { document.getElementById('hfColStatusMsg').innerText = '[LOI] ' + (d.message || ''); return; }
  HF_CURRENT_BUNDLE = d;
  const vsel = document.getElementById('hfVariantSel');
  const vars = d.variants || [];
  if (vsel) {
    vsel.innerHTML = vars.length
      ? vars.map((v, i) => `<option value="${i}">${v.basename} (${v.size_gb} GB${v.split_shards.length ? ' + ' + v.split_shards.length + ' manh' : ''}${v.needs_ngram ? ' + bang n-gram' : ''})</option>`).join('')
      : '<option value="">-- Khong co file .gguf chinh --</option>';
  }
  document.getElementById('hfColStatusMsg').innerText = `[OK] Da doc ${vars.length} ban Quant tu ${repo_id}.`;
  hfRenderAttachments();
}
function hfRenderAttachments() {
  const box = document.getElementById('hfAttachBox');
  if (!box || !HF_CURRENT_BUNDLE) return;
  const idx = parseInt((document.getElementById('hfVariantSel') || {}).value || '0', 10);
  const v = (HF_CURRENT_BUNDLE.variants || [])[idx];
  if (!v) { box.style.display = 'none'; return; }
  let html = `<div style="color:#fde68a;font-weight:700;margin-bottom:4px;">File chinh + File dinh kem tu dong chon cho <code>${v.basename}</code>:</div>`;
  html += `<div>✔ <b>File chinh (Bat buoc):</b> <code>${v.basename}</code> (${v.size_gb} GB VRAM)</div>`;
  if (v.split_shards && v.split_shards.length) {
    const totShard = v.split_shards.reduce((s, x) => s + (x.size_gb || 0), 0);
    html += `<div style="color:#4ade80;">✔ <b>Tu dong dinh kem ${v.split_shards.length} manh chia nho bat buoc (+${totShard.toFixed(2)} GB):</b> ${v.split_shards.map(x => `<code>${x.basename}</code>`).join(', ')}</div>`;
  }
  if (v.needs_ngram && (HF_CURRENT_BUNDLE.ngram_files || []).length) {
    const ngOpts = HF_CURRENT_BUNDLE.ngram_files.map((ng, j) => `<option value="${j}" ${ng.basename.includes('BF16') ? 'selected' : ''}>${ng.basename} (${ng.size_gb} GB — nam tren SSD, khong ton VRAM)</option>`).join('');
    html += `<div style="margin-top:6px;color:#4ade80;">✔ <b>Tu dong dinh kem bang n-gram bat buoc (tu tao symlink <code>${v.ngram_symlink_name}</code>):</b><br><select id="hfNgramSel" style="margin-top:4px;width:100%;" onchange="hfUpdateBundleTotal()">${ngOpts}</select></div>`;
  } else if (!v.split_shards || !v.split_shards.length) {
    html += `<div style="color:#94a3b8;">Model 1 file don hoan chinh — khong can file dinh kem bat buoc.</div>`;
  }
  const opts = HF_CURRENT_BUNDLE.optional_files || [];
  if (opts.length) {
    html += `<div style="margin-top:6px;color:#7dd3fc;"><b>File tuy chon (Vision / Doc anh):</b> ` + opts.map((o, k) => `<label style="display:inline-flex;align-items:center;gap:4px;margin-right:10px;cursor:pointer;"><input type="checkbox" class="hfOptChk" value="${k}" style="width:auto;" onchange="hfUpdateBundleTotal()"> <code>${o.basename}</code> (${o.size_gb} GB)</label>`).join('') + `</div>`;
  }
  html += `<div id="hfBundleTotalBar" style="margin-top:8px;padding:7px 9px;border-radius:8px;border:1px solid #38bdf8;background:rgba(56,189,248,.12);color:#f8fafc;font-weight:700;"></div>`;
  box.innerHTML = html;
  box.style.display = 'block';
  hfUpdateBundleTotal();
}
function hfUpdateBundleTotal() {
  const bar = document.getElementById('hfBundleTotalBar');
  if (!bar || !HF_CURRENT_BUNDLE) return;
  const idx = parseInt((document.getElementById('hfVariantSel') || {}).value || '0', 10);
  const v = (HF_CURRENT_BUNDLE.variants || [])[idx];
  if (!v) return;
  let cnt = 1, vramGb = Number(v.size_gb || 0), ssdGb = 0;
  (v.split_shards || []).forEach(s => { cnt++; vramGb += Number(s.size_gb || 0); });
  if (v.needs_ngram && (HF_CURRENT_BUNDLE.ngram_files || []).length) {
    const ngIdx = parseInt((document.getElementById('hfNgramSel') || {}).value || '0', 10);
    const ng = HF_CURRENT_BUNDLE.ngram_files[ngIdx] || HF_CURRENT_BUNDLE.ngram_files[0];
    if (ng) { cnt++; ssdGb += Number(ng.size_gb || 0); }
  }
  document.querySelectorAll('.hfOptChk:checked').forEach(chk => {
    const o = (HF_CURRENT_BUNDLE.optional_files || [])[parseInt(chk.value, 10)];
    if (o) { cnt++; vramGb += Number(o.size_gb || 0); }
  });
  const tot = vramGb + ssdGb;
  bar.innerHTML = `TONG PHAI TAI VE: <span style="color:#fde68a;">${cnt} file</span> | Tong dung luong: <span style="color:#4ade80;">${tot.toFixed(2)} GB</span> (VRAM GPU: ${vramGb.toFixed(2)} GB${ssdGb > 0 ? ' | Bang n-gram SSD: ' + ssdGb.toFixed(2) + ' GB' : ''})`;
}
async function hfDownloadBundle() {
  if (!HF_CURRENT_BUNDLE) { alert('Hay chon Model va ban Quant truoc!'); return; }
  const confirmTxt = (document.getElementById('hfConfirmYesInp') || {}).value.trim().toLowerCase();
  if (confirmTxt !== 'yes') { alert('Bat buoc nhap chuoi "yes" vao o xac nhan truoc khi tai!'); return; }
  const idx = parseInt((document.getElementById('hfVariantSel') || {}).value || '0', 10);
  const v = (HF_CURRENT_BUNDLE.variants || [])[idx];
  if (!v) return;
  const files = [{ url: v.url, filename: v.basename, post_symlinks: [] }];
  (v.split_shards || []).forEach(s => files.push({ url: s.url, filename: s.basename, post_symlinks: [] }));
  if (v.needs_ngram && (HF_CURRENT_BUNDLE.ngram_files || []).length) {
    const ngIdx = parseInt((document.getElementById('hfNgramSel') || {}).value || '0', 10);
    const ng = HF_CURRENT_BUNDLE.ngram_files[ngIdx] || HF_CURRENT_BUNDLE.ngram_files[0];
    if (ng) files.push({ url: ng.url, filename: ng.basename, post_symlinks: v.ngram_symlink_name ? [v.ngram_symlink_name] : [] });
  }
  document.querySelectorAll('.hfOptChk:checked').forEach(chk => {
    const o = (HF_CURRENT_BUNDLE.optional_files || [])[parseInt(chk.value, 10)];
    if (o) files.push({ url: o.url, filename: o.basename, post_symlinks: [] });
  });
  const sched_date = (document.getElementById('hfSchedDateInp') || {}).value.trim();
  const sched_time = (document.getElementById('hfSchedTimeInp') || {}).value.trim();
  const hf_token = (document.getElementById('hfTokenColInp') || {}).value.trim();
  document.getElementById('hfColStatusMsg').innerText = `Dang dua tron bo ${files.length} file vao hang doi tai...`;
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'hf_bundle_download', repo_id: HF_CURRENT_BUNDLE.repo_id, files, sched_date, sched_time, hf_token, confirm: confirmTxt})});
  const d = await _hubJsonSafe(r);
  document.getElementById('hfColStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || '');
  if (d.ok) {
    if (document.getElementById('hfConfirmYesInp')) document.getElementById('hfConfirmYesInp').value = '';
    if (document.getElementById('hfSchedDateInp')) document.getElementById('hfSchedDateInp').value = '';
    if (document.getElementById('hfSchedTimeInp')) document.getElementById('hfSchedTimeInp').value = '';
  }
  refresh();
}
async function downloadModelRemote() {
  const url = (document.getElementById('dlUrlInp') || {}).value.trim();
  if (!url) { alert('Hay dan link HuggingFace hoac link tai .gguf/.GGUF!'); return; }
  const cleanPath = url.split('?')[0].split('#')[0].replace(/\/+$/, '');
  if (!cleanPath.toLowerCase().endsWith('.gguf')) {
    alert('Link tai bat buoc phai ket thuc bang duoi .gguf hoac .GGUF!');
    return;
  }
  const filename = (document.getElementById('dlNameInp') || {}).value.trim();
  if (filename && !filename.toLowerCase().endsWith('.gguf')) {
    alert('Ten file tuy chon cung bat buoc ket thuc bang .gguf hoac .GGUF!');
    return;
  }
  const confirmTxt = (document.getElementById('dlConfirmYesInp') || {}).value.trim().toLowerCase();
  if (confirmTxt !== 'yes') {
    alert('Bat buoc nhap chuoi "yes" vao o xac nhan truoc khi tai model!');
    return;
  }
  const hf_token = (document.getElementById('dlTokenInp') || {}).value.trim();
  const sched_date = (document.getElementById('dlDateInp') || {}).value.trim();
  const sched_time = (document.getElementById('dlTimeInp') || {}).value.trim();
  document.getElementById('dlStatusMsg').innerText = (sched_date || sched_time) ? 'Dang luu lich tai model...' : 'Dang kiem tra link & them vao hang doi tai...';
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'download_model', url, filename, hf_token, confirm: confirmTxt, sched_date, sched_time})});
  const d = await _hubJsonSafe(r);
  document.getElementById('dlStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  if (d.ok) {
    if (document.getElementById('dlConfirmYesInp')) document.getElementById('dlConfirmYesInp').value = '';
    if (document.getElementById('dlDateInp')) document.getElementById('dlDateInp').value = '';
    if (document.getElementById('dlTimeInp')) document.getElementById('dlTimeInp').value = '';
  }
  refresh();
}
async function applyNetworkRemote(mode) {
  const iface = (document.getElementById('netIfaceInp') || {}).value.trim();
  const cidr = (document.getElementById('netCidrInp') || {}).value.trim();
  const gateway = (document.getElementById('netGwInp') || {}).value.trim();
  const dns = (document.getElementById('netDnsInp') || {}).value.trim() || '8.8.8.8,1.1.1.1';
  if (mode === 'static') {
    if (!cidr || !gateway) { alert('Hay nhap du IP Tinh (vd: 192.168.1.50/24) va Gateway!'); return; }
    if (!confirm(`Xac nhan dat IP Tinh ${cidr} (GW ${gateway}) cho card ${iface}? Neu sai dai mang co the mat ket noi.`)) return;
  } else {
    if (!confirm('Chuyen he thong ve IP Dong (DHCP tu dong)?')) return;
  }
  document.getElementById('netStatusMsg').innerText = 'Dang ap dung cau hinh mang...';
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'set_network', mode, iface, cidr, gateway, dns})});
  const d = await _hubJsonSafe(r);
  document.getElementById('netStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  NET_SYNCED = false;
  refresh();
}
async function applyCloudflare(action) {
  const domain = (document.getElementById('cfDomainInp') || {}).value.trim();
  const cmd_or_token = (document.getElementById('cfCmdInp') || {}).value.trim();
  const run_mode = (document.getElementById('cfRunModeSel') || {}).value || 'service';
  if (action === 'setup' && !cmd_or_token) { alert('Hay dan Token hoac cau lenh Buoc 2 / Buoc 3 Cloudflare!'); return; }
  if (action !== 'setup' && !confirm('Bo qua Cloudflare Tunnel va chi su dung IP LAN?')) return;
  document.getElementById('cfStatusMsg').innerText = action === 'setup' ? 'Dang cai dat & ket noi Cloudflare qua terminal...' : 'Dang tat / bo qua Cloudflare...';
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'set_cloudflare', action, domain, cmd_or_token, run_mode})});
  const d = await _hubJsonSafe(r);
  document.getElementById('cfStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  refresh();
  refreshTokens();
}
let CF_WIPE_CLICKS = 0;
function resetWipeCf() {
  CF_WIPE_CLICKS = 0;
  const b = document.getElementById('btnCfWipeStep'), box = document.getElementById('cfWipeBox'), inp = document.getElementById('cfWipeConfirmInp');
  if (b) b.innerText = 'Xoa trang Cloudflare (0/5)';
  if (box) box.style.display = 'none';
  if (inp) inp.value = '';
}
function stepWipeCf() {
  if (CF_WIPE_CLICKS < 5) CF_WIPE_CLICKS++;
  const b = document.getElementById('btnCfWipeStep');
  if (b) b.innerText = `Xoa trang Cloudflare (${CF_WIPE_CLICKS}/5)`;
  if (CF_WIPE_CLICKS >= 5) {
    const box = document.getElementById('cfWipeBox');
    if (box) box.style.display = 'flex';
    document.getElementById('cfStatusMsg').innerText = 'Da an du 5/5! Hay nhap chinh xac "yes" de xoa trang Cloudflare.';
  } else {
    document.getElementById('cfStatusMsg').innerText = `Canh bao: An Xoa trang them ${5 - CF_WIPE_CLICKS} lan nua...`;
  }
}
async function execWipeCf() {
  const confirm_text = (document.getElementById('cfWipeConfirmInp') || {}).value.trim().toLowerCase();
  if (CF_WIPE_CLICKS < 5) { alert('Phai an du 5 lan!'); return; }
  if (confirm_text !== 'yes') { alert('Phai nhap chinh xac chuoi: yes'); return; }
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'set_cloudflare', action:'wipe', click_count: CF_WIPE_CLICKS, confirm_text})});
  const d = await _hubJsonSafe(r);
  document.getElementById('cfStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  if (d.ok) { if (document.getElementById('cfDomainInp')) document.getElementById('cfDomainInp').value=''; if (document.getElementById('cfCmdInp')) document.getElementById('cfCmdInp').value=''; }
  resetWipeCf(); refresh(); refreshTokens();
}
let PWR_ACTION = '', PWR_CLICKS = 0;
function resetSystemPower() {
  PWR_ACTION = ''; PWR_CLICKS = 0;
  const r = document.getElementById('btnPwrReboot'), s = document.getElementById('btnPwrShutdown');
  const box = document.getElementById('pwrConfirmBox'), inp = document.getElementById('pwrConfirmInp');
  if (r) r.innerText = 'Khoi dong lai may (0/3)';
  if (s) s.innerText = 'Tat may chu (0/3)';
  if (box) box.style.display = 'none';
  if (inp) inp.value = '';
}
function stepSystemPower(kind) {
  if (PWR_ACTION !== kind) { resetSystemPower(); PWR_ACTION = kind; }
  if (PWR_CLICKS < 3) PWR_CLICKS++;
  const b = document.getElementById(kind === 'reboot' ? 'btnPwrReboot' : 'btnPwrShutdown');
  if (b) b.innerText = `${kind === 'reboot' ? 'Khoi dong lai may' : 'Tat may chu'} (${PWR_CLICKS}/3)`;
  const st = document.getElementById('pwrStatusMsg');
  if (PWR_CLICKS >= 3) {
    const box = document.getElementById('pwrConfirmBox');
    if (box) box.style.display = 'flex';
    if (st) st.innerText = `Da an du 3/3! Hay nhap chinh xac "yes" de ${kind === 'reboot' ? 'Khoi dong lai may' : 'Tat may chu'}.`;
  } else {
    if (st) st.innerText = `Canh bao: An them ${3 - PWR_CLICKS} lan nua de mo xac nhan...`;
  }
}
async function execSystemPower() {
  const confirm_text = (document.getElementById('pwrConfirmInp') || {}).value.trim().toLowerCase();
  if (!PWR_ACTION || PWR_CLICKS < 3) { alert('Phai bam nut du 3 lan truoc!'); return; }
  if (confirm_text !== 'yes') { alert('Phai nhap chinh xac chuoi: yes'); return; }
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'system_power', action: PWR_ACTION, click_count: PWR_CLICKS, confirm_text})});
  const d = await _hubJsonSafe(r);
  document.getElementById('pwrStatusMsg').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || d.error || '');
  resetSystemPower();
}
async function changePass() {
  const old_password = document.getElementById('oldPass').value;
  const new_password = document.getElementById('newPass').value;
  const confirm_password = document.getElementById('confirmPass').value;
  if (new_password.length < 6) { document.getElementById('passMsg').innerText = '[LOI] Mat khau moi phai >= 6 ky tu!'; return; }
  if (new_password !== confirm_password) { document.getElementById('passMsg').innerText = '[LOI] 2 lan nhap mat khau moi khong khop!'; return; }
  const r = await fetch('/api/hub/change_password', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({old_password, new_password, confirm_password})});
  const d = await r.json();
  document.getElementById('passMsg').innerText = d.message || d.error || '';
  if (d.ok) { document.getElementById('oldPass').value=''; document.getElementById('newPass').value=''; document.getElementById('confirmPass').value=''; }
}
initWhoAmI().then(() => { refresh(); refreshTokens(); }); setInterval(() => { if (!document.hidden) { refresh(); refreshTokens(); } }, 8000);
</script></body></html>
"""


class HubHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors()
        self.end_headers()

    def _send_html(self, html: str, code: int = 200):
        b = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self._send_cors()
        self.end_headers()
        self.wfile.write(b)

    def _send_json(self, obj, code: int = 200):
        b = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self._send_cors()
        self.end_headers()
        self.wfile.write(b)

    def _read_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            buf = bytearray()
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                sz = int(line.split(b";", 1)[0], 16)
                if sz <= 0:
                    self.rfile.readline()
                    break
                buf.extend(self.rfile.read(sz))
                self.rfile.readline()
            return bytes(buf)
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def do_GET(self):
        try:
            self._handle_get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as ex:
            print(f"[GET ERR] {self.path}: {ex}")
            try:
                self._send_json({"error": f"Relay error: {ex}"}, 500)
            except Exception:
                pass

    def _handle_get(self):
        global WEB_LAST_REQUEST, WEB_FORCE_SYNC
        req_path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if req_path == "/health":
            self._send_json({"ok": True, "status": "ok", "service": "mi50-relay-hub"})
            return
        if req_path == "/api/hub/check_auth":
            if not check_auth(self.headers):
                self._send_json({"ok": False, "error": "Unauthorized"}, 401)
                return
            self._send_json({"ok": True})
            return
        if req_path == "/api/whoami":
            role, owner_key = _auth_role_and_key(self.headers)
            if not role:
                self._send_json({"ok": False, "error": "Unauthorized"}, 401)
                return
            note = "Admin"
            if role == "user":
                e = TOKEN_LEDGER.get(owner_key)
                if e:
                    note = e["note"]
            self._send_json({"ok": True, "role": role, "note": note, "api_key": owner_key})
            return
        if req_path == "/api/tokens":
            role, owner_key = _auth_role_and_key(self.headers)
            if not role:
                self._send_json({"error": "Unauthorized"}, 401)
                return
            keys = TOKEN_LEDGER.list_entries(only_key=owner_key if role != "admin" else "")
            self._send_json({"ok": True, "role": role, "ledger_file": TOKEN_LEDGER.file_path, "keys": keys})
            return
        if req_path == "/api/tokens/export.txt":
            role, _ = _auth_role_and_key(self.headers)
            if role != "admin":
                self._send_json({"ok": False, "error": "Chi tai khoan Admin moi duoc tai file .txt"}, 403)
                return
            b = TOKEN_LEDGER.export_text().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="mi50_api_tokens.txt"')
            self.send_header("Content-Length", str(len(b)))
            self._send_cors()
            self.end_headers()
            self.wfile.write(b)
            return
        if req_path == "/setup":
            if AC_DB.is_initialized():
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
                return
            self._send_html(SETUP_HTML.replace("__ERR__", ""))
            return
        if req_path == "/login":
            if not AC_DB.is_initialized():
                self.send_response(302)
                self.send_header("Location", "/setup")
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            err_html = ""
            if qs.get("err") == ["key"]:
                err_html = '<div class="err">API Key khong hop le hoac da bi Admin tam khoa!</div>'
            elif qs.get("err") == ["rate"]:
                err_html = '<div class="err">Dang nhap sai qua nhieu lan hoac thao tac qua nhanh. Vui long cho!</div>'
            self._send_html(LOGIN_HTML.replace("__ERR__", err_html))
            return
        if req_path == "/logout":
            self.send_response(302)
            self.send_header("Set-Cookie", "hub_token=deleted; Max-Age=0; Path=/")
            self.send_header("Set-Cookie", "mi50_key_sess=deleted; Max-Age=0; Path=/")
            self.send_header("Location", "/login")
            self.end_headers()
            return
        if req_path == "/":
            if not AC_DB.is_initialized():
                self.send_response(302)
                self.send_header("Location", "/setup")
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            qk = (qs.get("key") or [""])[0].strip()
            if qk:
                e = TOKEN_LEDGER.get(qk)
                if e and e.get("enabled"):
                    ktok = _issue_child_cookie(e["key"])
                    self.send_response(302)
                    self.send_header("Set-Cookie", f"mi50_key_sess={ktok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={7*86400}")
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
            if not check_auth(self.headers):
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
                return
            with LOCK:
                WEB_LAST_REQUEST = time.time()
                WEB_FORCE_SYNC = True
            self._send_html(DASH_HTML)
            return
        if req_path == "/api/hub/state":
            if not check_auth(self.headers):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            with LOCK:
                WEB_LAST_REQUEST = time.time()
                online = (time.time() - UBUNTU_STATE["last_seen"]) < 15
                self._send_json({"ubuntu_online": online, "ubuntu": UBUNTU_STATE, "messages": MESSAGES[-50:]})
            return
        if req_path == "/api/agent/poll":
            if not check_auth(self.headers, "ubuntu"):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            inferring_now = qs.get("inferring", ["0"])[0] == "1"
            with LOCK:
                now = time.time()
                UBUNTU_STATE["last_seen"] = now
                UBUNTU_STATE["inferring"] = inferring_now
                web_active = (now - WEB_LAST_REQUEST) < 20.0
                want_telem = (not inferring_now) and WEB_FORCE_SYNC
                if not inferring_now:
                    WEB_FORCE_SYNC = False
                tasks = list(TASK_QUEUE)
                TASK_QUEUE.clear()
                cancels = list(CANCEL_QUEUE)
                CANCEL_QUEUE.clear()
            self._send_json({
                "tasks": tasks,
                "cancel_ids": cancels,
                "web_active": web_active,
                "want_telemetry": want_telem,
                "telemetry_interval": TELEMETRY_INTERVAL,
            })
            return
        if req_path.endswith("/models"):
            role, owner_key = _auth_role_and_key(self.headers)
            if not AC_DB.is_initialized() or role != "user" or not owner_key:
                self._send_json({"error": {"message": "Bat buoc dung API Key trong Danh sach API Key (.txt)!", "type": "invalid_api_key"}}, 401)
                return
            code_chk, msg_chk = TOKEN_LEDGER.check_allowed(owner_key)
            if code_chk != 0:
                self._send_json({"error": {"message": msg_chk, "type": "token_limit_or_disabled"}}, code_chk)
                return
            with LOCK:
                active_name = UBUNTU_STATE.get("active_model", "")
                active_info = UBUNTU_STATE.get("active_info") or {}
                active_ctx = int(active_info.get("ctx_size") or 0)
                active_train = int(active_info.get("max_model_ctx") or 0)
                models = list(UBUNTU_STATE.get("models", []))

            data = []
            seen_ids = set()
            if active_name:
                n_ctx = active_ctx or 65536
                data.append({
                    "id": active_name,
                    "object": "model",
                    "owned_by": "mi50-rocm",
                    "context_length": n_ctx,
                    "max_model_len": n_ctx,
                    "meta": {"n_ctx": n_ctx, "n_ctx_train": active_train or n_ctx},
                })
                seen_ids.add(active_name)
            for m in models:
                mid = m.get("name", "")
                if not mid or mid in seen_ids:
                    continue
                seen_ids.add(mid)
                m_ctx = int(m.get("auto_ctx") or active_ctx or 49152)
                m_train = int(m.get("max_model_ctx") or m_ctx)
                data.append({
                    "id": mid,
                    "object": "model",
                    "owned_by": "mi50-rocm",
                    "context_length": m_ctx,
                    "max_model_len": m_ctx,
                    "meta": {"n_ctx": m_ctx, "n_ctx_train": m_train},
                })
            self._send_json({"object": "list", "data": data})
            return
        print(f"[404 GET] {self.path}")
        self._send_json({"error": "Not found", "path": self.path}, 404)

    def do_POST(self):
        try:
            self._handle_post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as ex:
            print(f"[POST ERR] {self.path}: {ex}")
            try:
                self._send_json({"error": f"Relay error: {ex}"}, 500)
            except Exception:
                pass

    def _handle_post(self):
        global WEB_LAST_REQUEST, WEB_FORCE_SYNC
        raw = self._read_body()
        req_path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"

        if req_path == "/health":
            self._send_json({"ok": True, "status": "ok", "service": "mi50-relay-hub"})
            return
        if req_path == "/api/hub/check_auth":
            if not check_auth(self.headers):
                self._send_json({"ok": False, "error": "Unauthorized"}, 401)
                return
            self._send_json({"ok": True})
            return
        if req_path == "/setup":
            if AC_DB.is_initialized():
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
                return
            cip = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or self.client_address[0]
            ok_rl, _, msg_rl = LOGIN_LIMITER.check_allowed(cip)
            if not ok_rl:
                self._send_html(SETUP_HTML.replace("__ERR__", f'<div class="err">{msg_rl}</div>'), 429)
                return
            form = urllib.parse.parse_qs(raw.decode("utf-8", errors="ignore"))
            u = (form.get("username") or [""])[0].strip()
            p1 = (form.get("password") or [""])[0]
            p2 = (form.get("confirm_password") or [""])[0]
            try:
                AC_DB.setup_initial(u, p1, p2, ubuntu_pass=USERS["ubuntu"]["password"])
            except ValueError as ex:
                self._send_html(SETUP_HTML.replace("__ERR__", f'<div class="err">{ex}</div>'), 400)
                return
            LOGIN_LIMITER.record_success(cip)
            tok = _new_session(u, role_override="laptop")
            self.send_response(302)
            self.send_header("Set-Cookie", f"hub_token={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}")
            self.send_header("Location", "/")
            self.end_headers()
            return
        if req_path == "/login_key":
            if not AC_DB.is_initialized():
                self.send_response(302)
                self.send_header("Location", "/setup")
                self.end_headers()
                return
            cip = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or self.client_address[0]
            ok_rl, _, _ = LOGIN_LIMITER.check_allowed(cip)
            if not ok_rl:
                self.send_response(302)
                self.send_header("Location", "/login?err=rate")
                self.end_headers()
                return
            form = urllib.parse.parse_qs(raw.decode("utf-8", errors="ignore"))
            k = (form.get("api_key") or [""])[0].strip()
            e = TOKEN_LEDGER.get(k)
            if e and e.get("enabled"):
                LOGIN_LIMITER.record_success(cip)
                ktok = _issue_child_cookie(e["key"])
                self.send_response(302)
                self.send_header("Set-Cookie", f"mi50_key_sess={ktok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={7*86400}")
                self.send_header("Location", "/")
                self.end_headers()
            else:
                LOGIN_LIMITER.record_failure(cip)
                self.send_response(302)
                self.send_header("Location", "/login?err=key")
                self.end_headers()
            return
        if req_path == "/login":
            if not AC_DB.is_initialized():
                self.send_response(302)
                self.send_header("Location", "/setup")
                self.end_headers()
                return
            client_ip = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or self.client_address[0]
            ok_rl, _, msg_rl = LOGIN_LIMITER.check_allowed(client_ip)
            if not ok_rl:
                self._send_html(LOGIN_HTML.replace("__ERR__", f'<div class="err">{msg_rl}</div>'), 429)
                return

            form = urllib.parse.parse_qs(raw.decode("utf-8", errors="ignore"))
            u = form.get("username", [""])[0].strip()
            p = form.get("password", [""])[0]
            if _pw_ok(u, p):
                LOGIN_LIMITER.record_success(client_ip)
                tok = _new_session(u, role_override="laptop")
                self.send_response(302)
                self.send_header("Set-Cookie", f"hub_token={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}")
                self.send_header("Location", "/")
                self.end_headers()
            else:
                locked_now, info_val = LOGIN_LIMITER.record_failure(client_ip)
                msg_err = f"Nhap sai qua nhieu lan! Khoa {info_val}s." if locked_now else f"Sai tai khoan hoac mat khau! (Con {info_val} lan thu)"
                self._send_html(LOGIN_HTML.replace("__ERR__", f'<div class="err">{msg_err}</div>'), 401)
            return

        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            self._send_json({"error": "Invalid JSON body"}, 400)
            return

        if req_path == "/api/agent/login":
            u, p = data.get("username", ""), data.get("password", "")
            if _pw_ok(u, p):
                tok = _new_session(u)
                self._send_json({"ok": True, "token": tok})
            else:
                self._send_json({"ok": False, "error": "Sai tai khoan/mat khau"}, 401)
            return

        if req_path == "/api/agent/heartbeat":
            if not check_auth(self.headers, "ubuntu"):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            with LOCK:
                _apply_telemetry(data)
            self._send_json({"ok": True})
            return

        if req_path == "/api/agent/stream":
            if not check_auth(self.headers, "ubuntu"):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            tid = data.get("task_id")
            chunks = data.get("chunks") or []
            if tid and isinstance(chunks, list) and chunks:
                with LOCK:
                    rec = TASK_RESULTS.get(tid)
                    if rec is not None and not rec.get("done"):
                        rec.setdefault("chunks", []).extend(chunks)
                        rec["event"].set()
            self._send_json({"ok": True})
            return

        if req_path == "/api/agent/result":
            if not check_auth(self.headers, "ubuntu"):
                self._send_json({"error": "Unauthorized"}, 401)
                return
            tid = data.get("task_id")
            telem = data.get("telemetry")
            with LOCK:
                if isinstance(telem, dict):
                    _apply_telemetry(telem)
                    UBUNTU_STATE["inferring"] = False
                if tid in ACTIVE_CHAT_IDS:
                    ACTIVE_CHAT_IDS.remove(tid)
                if tid in TASK_RESULTS:
                    TASK_RESULTS[tid]["result"] = data.get("result")
                    TASK_RESULTS[tid]["done"] = True
                    TASK_RESULTS[tid]["event"].set()
            self._send_json({"ok": True})
            return

        sess = check_auth(self.headers)
        if not sess:
            self._send_json({"error": "Unauthorized"}, 401)
            return
        role = "user" if sess.get("role") == "user" else "admin"
        owner_key = sess.get("api_key", "") if role == "user" else ""

        if req_path == "/api/tokens/create":
            if role != "admin":
                self._send_json({"ok": False, "error": "Chi Admin moi co quyen tao API Key"}, 403)
                return
            try:
                e = TOKEN_LEDGER.create(data.get("key", ""), data.get("note", ""), int(data.get("token_limit", 0) or 0))
                self._send_json({"ok": True, "entry": e, "message": "Da tao API Key & luu vao file .txt"})
            except ValueError as ex:
                self._send_json({"ok": False, "error": str(ex)}, 400)
            return

        if req_path == "/api/tokens/update":
            if role != "admin":
                self._send_json({"ok": False, "error": "Chi Admin moi co quyen sua API Key"}, 403)
                return
            try:
                e = TOKEN_LEDGER.update(
                    data.get("key", ""),
                    note=data.get("note") if "note" in data else None,
                    token_limit=data.get("token_limit") if "token_limit" in data else None,
                    enabled=data.get("enabled") if "enabled" in data else None,
                    reset_usage=bool(data.get("reset_usage", False)),
                )
                self._send_json({"ok": True, "entry": e, "message": "Da cap nhat API Key & luu file .txt"})
            except KeyError:
                self._send_json({"ok": False, "error": "Khong tim thay API Key"}, 404)
            return

        if req_path == "/api/tokens/delete":
            if role != "admin":
                self._send_json({"ok": False, "error": "Chi Admin moi co quyen xoa API Key"}, 403)
                return
            if not TOKEN_LEDGER.delete(data.get("key", "")):
                self._send_json({"ok": False, "error": "Khong tim thay API Key"}, 404)
                return
            self._send_json({"ok": True, "message": "Da xoa API Key & cap nhat file .txt"})
            return

        if req_path == "/api/hub/message":
            with LOCK:
                MESSAGES.append({"sender": sess["user"], "time": time.strftime("%H:%M:%S"), "text": data.get("text", "")})
            self._send_json({"ok": True})
            return

        if req_path == "/api/hub/change_password":
            if role != "admin":
                self._send_json({"ok": False, "error": "Khong co quyen"}, 403)
                return
            old_p = data.get("old_password", "")
            new_p = data.get("new_password", "").strip()
            conf_p = data.get("confirm_password", "").strip()
            try:
                AC_DB.change_password(old_p, new_p, conf_p)
            except ValueError as ex:
                self._send_json({"ok": False, "error": str(ex)}, 400)
                return
            self._send_json({"ok": True, "message": "Da cap nhat mat khau moi vao file ma hoa ac.db!"})
            return

        if req_path == "/api/hub/cancel":
            if role != "admin":
                self._send_json({"ok": False, "error": "Tai khoan con khong co quyen dung model"}, 403)
                return
            with LOCK:
                ids = list(ACTIVE_CHAT_IDS)
            for cid in ids:
                _mark_task_cancelled(cid)
            if not ids:
                with LOCK:
                    CANCEL_QUEUE.append("__ALL__")
            self._send_json({"ok": True, "cancelled": len(ids), "message": "Da gui lenh dung sinh token xuong MI50."})
            return

        if req_path == "/api/hub/command":
            if role != "admin":
                self._send_json({"ok": False, "error": "Tai khoan con khong co quyen dieu khien mo hinh hoac he thong"}, 403)
                return
            with LOCK:
                WEB_LAST_REQUEST = time.time()
                WEB_FORCE_SYNC = True
            ok, res = enqueue_task("command", data, timeout=45.0, client_sock=self.connection)
            if ok and isinstance(res, dict) and res.get("ok") and data.get("type") == "set_gpu_mode" and res.get("gpu_mode"):
                with LOCK:
                    UBUNTU_STATE["gpu_mode"] = str(res["gpu_mode"])
            self._send_json(res, 200 if ok else 504)
            return

        if req_path.endswith("/chat/completions"):
            if not AC_DB.is_initialized() or role != "user" or not owner_key:
                self._send_json({"error": {"message": "Bat buoc dung API Key da khai bao trong Danh sach API Key (.txt)!", "type": "invalid_api_key"}}, 401)
                return
            code, msg = TOKEN_LEDGER.check_allowed(owner_key)
            if code != 0:
                self._send_json({"error": {"message": msg, "type": "token_limit_or_disabled"}}, code)
                return
            want_stream = bool(data.get("stream", False))
            if not want_stream:
                ok, res = enqueue_task("chat_completions", data, timeout=1800.0, client_sock=self.connection)
                if not ok:
                    self._send_json(res, 504)
                    return
                if isinstance(res, dict) and res.get("error") and not res.get("choices"):
                    err_val = res["error"]
                    default_code = 502 if isinstance(err_val, dict) and err_val.get("type") == "server_error" else 400
                    code = err_val.get("code", default_code) if isinstance(err_val, dict) else 502
                    if not isinstance(code, int) or code < 400 or code > 599:
                        code = default_code
                    err_body = res if isinstance(err_val, dict) else {"error": {"message": str(err_val), "type": "server_error"}}
                    self._send_json(err_body, code)
                    return
                self._send_json(res, 200)
                if role == "user":
                    _meter_usage_from_chunk(owner_key, res)
                return

            # Voi stream=true (DeepSeek Harness): stream chunk that tu MI50 theo thoi gian thuc,
            # kem SSE : keepalive moi 3s (Cloudflare 100s) va empty-delta data chunk moi 15s (pi-ai 300s idle)
            task_id = secrets.token_hex(8)
            ev = threading.Event()
            with LOCK:
                TASK_RESULTS[task_id] = {"done": False, "event": ev, "result": None, "chunks": []}
                TASK_QUEUE.append({"id": task_id, "type": "chat_completions", "payload": data})
                ACTIVE_CHAT_IDS.append(task_id)

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self._send_cors()
            self.end_headers()

            try:
                chunk0 = {
                    "id": f"chatcmpl-{task_id}",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": data.get("model", "local-model"),
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
                }
                self.wfile.write(f"data: {json.dumps(chunk0)}\n\n".encode("utf-8"))
                self.wfile.flush()
            except Exception:
                _mark_task_cancelled(task_id)
                return

            deadline = time.time() + 1800.0
            last_ka = time.time()
            last_data = time.time()
            cancelled_mid = False
            is_done = False
            res = None
            while time.time() < deadline:
                ev.wait(timeout=1.0)
                with LOCK:
                    rec = TASK_RESULTS.get(task_id)
                    if rec is None:
                        cancelled_mid = True
                        break
                    batch = rec.get("chunks", [])[:]
                    if batch:
                        rec["chunks"].clear()
                    is_done = bool(rec.get("done"))
                    if is_done:
                        res = TASK_RESULTS.pop(task_id, {}).get("result")
                        if task_id in ACTIVE_CHAT_IDS:
                            ACTIVE_CHAT_IDS.remove(task_id)
                    else:
                        ev.clear()

                if batch:
                    if role == "user":
                        for b_item in batch:
                            _meter_usage_from_chunk(owner_key, b_item)
                    try:
                        out_bytes = "".join(f"data: {json.dumps(c)}\n\n" for c in batch).encode("utf-8")
                        self.wfile.write(out_bytes)
                        self.wfile.flush()
                        now_w = time.time()
                        last_ka = now_w
                        last_data = now_w
                    except Exception:
                        _mark_task_cancelled(task_id)
                        return

                if is_done:
                    break

                if _client_disconnected(self.connection):
                    _mark_task_cancelled(task_id)
                    return

                now_w = time.time()
                if now_w - last_data >= 15.0:
                    try:
                        hb_chunk = {
                            "id": f"chatcmpl-{task_id}",
                            "object": "chat.completion.chunk",
                            "created": int(now_w),
                            "model": data.get("model", "local-model"),
                            "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
                        }
                        self.wfile.write(f"data: {json.dumps(hb_chunk)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        last_ka = now_w
                        last_data = now_w
                    except Exception:
                        _mark_task_cancelled(task_id)
                        return
                elif now_w - last_ka >= 3.0:
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_ka = now_w
                    except Exception:
                        _mark_task_cancelled(task_id)
                        return

            if cancelled_mid:
                return
            if not is_done:
                _mark_task_cancelled(task_id)
                res = None

            tail_chunks = res.get("tail_chunks") if isinstance(res, dict) else None
            if isinstance(tail_chunks, list) and tail_chunks:
                if role == "user":
                    for tc in tail_chunks:
                        _meter_usage_from_chunk(owner_key, tc)
                try:
                    self.wfile.write("".join(f"data: {json.dumps(c)}\n\n" for c in tail_chunks).encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    return

            if isinstance(res, dict) and res.get("_streamed") and not res.get("error"):
                sse = b"data: [DONE]\n\n"
            elif isinstance(res, dict) and isinstance(res.get("choices"), list) and res["choices"]:
                choice = res["choices"][0]
                msg = choice.get("message", {})
                delta = {"role": "assistant"}
                if msg.get("reasoning_content"):
                    delta["reasoning_content"] = msg["reasoning_content"]
                if msg.get("content") is not None:
                    delta["content"] = msg["content"]
                if msg.get("tool_calls"):
                    delta["tool_calls"] = [
                        {**tc, "index": tc.get("index", idx)}
                        for idx, tc in enumerate(msg["tool_calls"])
                    ]
                chunk1 = {
                    "id": res.get("id", f"chatcmpl-{task_id}"),
                    "object": "chat.completion.chunk",
                    "created": res.get("created", int(time.time())),
                    "model": res.get("model", "local-model"),
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                }
                chunk2 = {
                    "id": res.get("id", f"chatcmpl-{task_id}"),
                    "object": "chat.completion.chunk",
                    "created": res.get("created", int(time.time())),
                    "model": res.get("model", "local-model"),
                    "choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason", "stop")}],
                    "usage": res.get("usage"),
                    "timings": res.get("timings"),
                }
                sse = f"data: {json.dumps(chunk1)}\n\ndata: {json.dumps(chunk2)}\n\ndata: [DONE]\n\n".encode("utf-8")
                if role == "user":
                    _meter_usage_from_chunk(owner_key, res)
            else:
                err_obj = res if isinstance(res, dict) else {"error": "Timeout cho phan hoi tu MI50"}
                if isinstance(err_obj, dict) and "_streamed" in err_obj:
                    err_obj = {k: v for k, v in err_obj.items() if k not in ("_streamed", "tail_chunks")}
                sse = f"data: {json.dumps(err_obj)}\n\ndata: [DONE]\n\n".encode("utf-8")
            try:
                self.wfile.write(sse)
                self.wfile.flush()
            except Exception:
                pass
            return

        print(f"[404 POST] {self.path}")
        self._send_json({"error": "Not found", "path": self.path}, 404)


class RobustHubServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128


if __name__ == "__main__":
    print(f"MI50 Relay Hub dang chay tai http://0.0.0.0:{PORT}", flush=True)
    print("Relay Hub san sang (da bat chong 502 / backlog 128 / chunked-body).")
    RobustHubServer(("0.0.0.0", PORT), HubHandler).serve_forever()
