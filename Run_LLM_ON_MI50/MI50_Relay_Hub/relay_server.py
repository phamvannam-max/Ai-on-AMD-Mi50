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
    "download_msg": "",
    "download_pct": 0.0,
    "download_running": False,
    "download_filename": "",
    "download_schedules": [],
    "hf_sources": [],
    "rules_skills": None,
    "system_compute": {},
    "p2p_topo": {},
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
        "download_msg": data.get("download_msg", UBUNTU_STATE.get("download_msg", "")),
        "download_pct": data.get("download_pct", UBUNTU_STATE.get("download_pct", 0.0)),
        "download_running": data.get("download_running", UBUNTU_STATE.get("download_running", False)),
        "download_filename": data.get("download_filename", UBUNTU_STATE.get("download_filename", "")),
        "download_schedules": data.get("download_schedules", UBUNTU_STATE.get("download_schedules", [])),
        "hf_sources": data.get("hf_sources", UBUNTU_STATE.get("hf_sources", [])),
        "rules_skills": data.get("rules_skills", UBUNTU_STATE.get("rules_skills", None)),
        "system_compute": data.get("system_compute", UBUNTU_STATE.get("system_compute", {})),
        "p2p_topo": data.get("p2p_topo", UBUNTU_STATE.get("p2p_topo", {})),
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
    <label>Ten tai khoan quan tri (>= 3 ky tu):</label><input name="username" placeholder="vd: adminpro" required minlength="3">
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
<title>MI50 Relay Hub — Dieu khien tu xa</title>
<style>
  :root{--bg:#0f172a;--card:#1e293b;--bd:#334155;--tx:#f1f5f9;--mu:#94a3b8;--ac:#38bdf8;--ok:#22c55e;--er:#ef4444;}
  *{box-sizing:border-box;font-family:system-ui,sans-serif;}
  body{margin:0;background:var(--bg);color:var(--tx);padding:18px;}
  .wrap{max-width:1080px;margin:0 auto;display:grid;gap:14px;}
  .card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:16px;}
  h1{margin:0;font-size:20px;color:var(--ac);}
  h2{margin:0 0 10px;font-size:15px;border-bottom:1px solid var(--bd);padding-bottom:6px;}
  .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;}
  .grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:12px;}
  .gpu{background:#0b1220;border:1px solid var(--bd);border-radius:10px;padding:12px;}
  .bar{background:#1e293b;height:10px;border-radius:99px;overflow:hidden;margin:6px 0;}
  .fill{height:100%;background:linear-gradient(90deg,#0ea5e9,#22c55e);}
  input,select,textarea{width:100%;padding:8px 10px;border-radius:8px;border:1px solid var(--bd);background:#0b1220;color:#fff;font-size:13px;}
  button{padding:8px 14px;border:0;border-radius:8px;font-weight:600;cursor:pointer;font-size:13px;}
  .bp{background:#0284c7;color:#fff;} .bd{background:#dc2626;color:#fff;} .bo{background:#16a34a;color:#fff;} .bs{background:#334155;color:#fff;}
  .badge{padding:3px 10px;border-radius:99px;font-size:12px;font-weight:700;}
  .on{background:rgba(34,197,94,0.2);color:var(--ok);} .off{background:rgba(239,68,68,0.2);color:var(--er);}
  .msgbox{background:#0b1220;border:1px solid var(--bd);border-radius:8px;padding:10px;max-height:220px;overflow-y:auto;font-size:13px;}
  .mitem{margin-bottom:6px;padding-bottom:6px;border-bottom:1px solid #1e293b;}
  code{background:#0b1220;padding:2px 6px;border-radius:4px;color:#7dd3fc;}
  .warn{background:rgba(251,191,36,0.2);color:#fbbf24;}
  .chlog{background:#0b1220;border:1px solid var(--bd);border-radius:8px;padding:10px;height:320px;overflow-y:auto;font-size:14px;display:flex;flex-direction:column;}
  .cm{margin:5px 0;padding:8px 11px;border-radius:10px;white-space:pre-wrap;word-break:break-word;max-width:92%;line-height:1.45;}
  .cm.u{background:#075985;align-self:flex-end;}
  .cm.a{background:#1e293b;border:1px solid var(--bd);align-self:flex-start;}
  .cm.r{color:#94a3b8;font-size:12px;font-style:italic;align-self:flex-start;}
  .cm.e{background:rgba(239,68,68,0.2);color:#fca5a5;align-self:flex-start;}
  table.toktbl{width:100%;border-collapse:collapse;font-size:12px;margin-top:10px;}
  table.toktbl th,table.toktbl td{border-bottom:1px solid var(--bd);padding:7px 6px;text-align:left;vertical-align:middle;}
  table.toktbl th{color:#94a3b8;font-weight:700;}
  .ios-wrap{display:inline-flex;align-items:center;gap:8px;cursor:pointer;user-select:none;font-size:12px;font-weight:700;color:#e2e8f0;}
  .ios-sw{position:relative;display:inline-block;width:48px;height:28px;flex-shrink:0;}
  .ios-sw input{opacity:0;width:0;height:0;position:absolute;}
  .ios-slider{position:absolute;inset:0;background:#475569;border-radius:999px;transition:background .22s ease;box-shadow:inset 0 0 0 1px rgba(255,255,255,.12);}
  .ios-slider::before{content:"";position:absolute;width:24px;height:24px;left:2px;top:2px;background:#fff;border-radius:50%;box-shadow:0 2px 5px rgba(0,0,0,.35);transition:transform .22s cubic-bezier(.4,0,.2,1);}
  .ios-sw input:checked + .ios-slider{background:#34c759;}
  .ios-sw input:checked + .ios-slider::before{transform:translateX(20px);}
  .ios-st{font-size:11px;min-width:34px;color:#94a3b8;}
  .ios-st.on{color:#4ade80;}
  .mode-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px;margin-top:8px;}
  .mode-card{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:9px 11px;border-radius:10px;border:1px solid var(--bd);background:#0f172a;transition:border-color .2s,background .2s;}
  .mode-card.active{border-color:#34c759;background:rgba(52,199,89,.09);}
  .iso-tabs{display:none;flex-wrap:wrap;gap:6px;align-items:center;}
  .iso-tab{background:#1e293b;color:#cbd5e1;border:1px solid #334155;border-radius:8px;padding:6px 10px;font-size:12px;font-weight:700;cursor:pointer;}
  .iso-tab.active{background:#0284c7;color:#fff;border-color:#38bdf8;box-shadow:0 0 0 1px rgba(56,189,248,.4);}
  .card{transition:opacity .25s ease,filter .25s ease,border-color .25s ease,box-shadow .25s ease;}
  .wrap.focus-active > .card:not(.focus-lit){opacity:.26;filter:brightness(.58);}
  .wrap.focus-active > .card:not(.focus-lit):hover{opacity:.72;filter:brightness(.88);}
  .card.focus-lit{opacity:1;border-color:#38bdf8;box-shadow:0 0 0 1px rgba(56,189,248,.45),0 14px 34px rgba(2,132,199,.24);position:relative;z-index:2;}
  .focus-sub-lit{border-color:#38bdf8 !important;box-shadow:0 0 0 1px rgba(56,189,248,.4),0 8px 22px rgba(2,132,199,.18);background:#0f1b2e !important;}
  .mi50-modal{position:fixed;inset:0;background:rgba(2,6,23,.8);backdrop-filter:blur(4px);display:none;align-items:center;justify-content:center;z-index:9999;padding:16px;}
  .mi50-modal-box{max-width:520px;width:100%;background:#0f172a;border:2px solid #34c759;border-radius:16px;padding:26px 24px;text-align:center;box-shadow:0 24px 60px rgba(0,0,0,.65);}
  .mi50-modal-box.err{border-color:#ef4444;}
  .mi50-modal-title{font-size:22px;font-weight:800;color:#4ade80;margin-bottom:10px;}
  .mi50-modal-box.err .mi50-modal-title{color:#f87171;}
  .mi50-modal-body{font-size:14px;color:#e2e8f0;line-height:1.65;margin-bottom:20px;word-break:break-word;}
  .mi50-modal-ok{background:#16a34a;color:#fff;font-size:16px;font-weight:800;padding:12px 44px;border-radius:10px;border:0;cursor:pointer;box-shadow:0 6px 18px rgba(22,163,74,.35);}
  .mi50-modal-ok:hover{background:#22c55e;}
  .mi50-load-ov{position:fixed;inset:0;background:rgba(2,6,23,.86);backdrop-filter:blur(6px);display:none;align-items:center;justify-content:center;z-index:10000;padding:16px;}
  .mi50-load-box{max-width:500px;width:100%;background:#0f172a;border:2px solid #38bdf8;border-radius:18px;padding:28px 24px;text-align:center;box-shadow:0 24px 70px rgba(2,132,199,.38);}
  .mi50-spin-wrap{position:relative;width:96px;height:96px;margin:0 auto 14px;display:flex;align-items:center;justify-content:center;}
  .mi50-spin{position:absolute;inset:0;border-radius:50%;border:6px solid #1e293b;border-top-color:#38bdf8;border-right-color:#34c759;animation:mi50spin 1s linear infinite;}
  @keyframes mi50spin{to{transform:rotate(360deg);}}
  .mi50-load-pct{font-size:24px;font-weight:800;color:#f8fafc;}
  .mi50-load-bar{height:12px;background:#1e293b;border-radius:999px;overflow:hidden;margin:12px 0 10px;border:1px solid #334155;}
  .mi50-load-fill{height:100%;width:0%;background:linear-gradient(90deg,#0284c7,#38bdf8,#34c759);transition:width .35s ease;}
</style></head><body>
<div id="mi50LoadOverlay" class="mi50-load-ov">
  <div class="mi50-load-box">
    <div class="mi50-spin-wrap"><div class="mi50-spin"></div><div id="mi50LoadPct" class="mi50-load-pct">0%</div></div>
    <div style="font-size:19px;font-weight:800;color:#7dd3fc;margin-bottom:6px;">DANG NAP MO HINH VAO GPU MI50...</div>
    <div id="mi50LoadName" style="font-size:14px;font-weight:700;color:#f8fafc;word-break:break-word;"></div>
    <div class="mi50-load-bar"><div id="mi50LoadFill" class="mi50-load-fill"></div></div>
    <div id="mi50LoadStage" style="font-size:13px;color:#cbd5e1;margin-bottom:6px;">Dang khoi tao tien trinh...</div>
    <div id="mi50LoadMeta" style="font-size:12px;color:#94a3b8;margin-bottom:10px;"></div>
    <div style="font-size:12px;color:#fbbf24;background:rgba(245,158,11,.12);border:1px solid rgba(245,158,11,.35);border-radius:8px;padding:8px 10px;">
      Vui long cho nap xong (100%). He thong tam khoa thao tac dung/chuyen model de tranh treo GPU/ROCm.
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
<div class="wrap">
  <div class="card row" style="justify-content:space-between;">
    <div>
      <h1>MI50 Relay Hub (Truy cap khac mang)</h1>
      <div style="font-size:13px;color:var(--mu);" id="ubInfo">Dang cho may Ubuntu ket noi...</div>
      <div style="font-size:12px;color:#7dd3fc;margin-top:3px;" id="userReadonlyModel"></div>
    </div>
    <div class="row">
      <span id="roleBadge" class="badge on">ADMIN</span>
      <span id="ubBadge" class="badge off">UBUNTU OFFLINE</span>
      <a href="/logout"><button class="bs">Dang xuat</button></a>
    </div>
  </div>

  <div id="liveActivityBanner" style="display:none;margin-bottom:14px;padding:12px 14px;border-radius:12px;border:2px solid #f59e0b;background:rgba(245,158,11,.14);font-size:13px;line-height:1.6;"></div>

  <div class="card">
    <h2>1. Trang thai GPU MI50 tren may Ubuntu</h2>
    <div id="gpuList" class="grid2">Chua co du lieu tu Ubuntu...</div>
  </div>

  <div class="card" id="tokenCard">
    <h2>Danh sach API Key, Ghi chu, Gioi han &amp; So Token da dung (.txt)</h2>
    <div class="admin-only" style="background:#0b1220;border:1px solid var(--bd);border-radius:8px;padding:10px;margin-bottom:10px;">
      <div class="grid2">
        <div>
          <label style="font-size:12px;color:var(--mu);display:block;margin-bottom:4px;">Ten ghi chú (vd: Ban A - DeepSeek Harness):</label>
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
      <div class="row" style="margin-top:10px;justify-content:space-between;">
        <div class="row">
          <button class="bo" type="button" onclick="createTokenKey()">+ Tao API Key moi</button>
          <button class="bp" type="button" onclick="window.open('/api/tokens/export.txt','_blank')">Tai file .txt</button>
          <button class="bs" type="button" onclick="refreshTokens()">Lam moi</button>
        </div>
        <span style="font-size:12px;color:var(--mu);">File luu: <code id="tokFilePath">~/.mi50_api_tokens.txt</code></span>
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

  <div class="card">
    <h2>Chat thu AI local (Bat buoc chon API Key da tao o muc tren)</h2>
    <div class="row" style="margin-bottom:8px;font-size:13px;justify-content:space-between;">
      <div>
        <span id="chVerdict" class="badge off">CHUA THU</span>
        <span id="chStat" style="color:var(--mu);"></span>
      </div>
      <div class="row" style="min-width:260px;">
        <span style="font-size:12px;color:#fde68a;">API Key su dung:</span>
        <select id="chApiKeySel" style="flex:1;min-width:190px;"></select>
      </div>
    </div>
    <div id="chLog" class="chlog"></div>
    <div class="row" style="margin-top:8px;align-items:stretch;">
      <textarea id="chInput" rows="2" style="flex:1;min-width:200px;" placeholder="Nhap cau hoi cho AI... (Enter = gui, Shift+Enter = xuong dong)"></textarea>
      <button class="bo" id="chSend" onclick="chatSend()">Gui</button>
      <button class="bd" id="chStop" onclick="chatStop()" style="display:none;">Dung</button>
      <button class="bp" onclick="chatQuick()">Test nhanh</button>
      <button class="bs" onclick="chatClear()">Xoa</button>
    </div>
  </div>

  <div class="card admin-only">
    <h2>2. Truyen du lieu / Chat AI 2 chieu (Laptop &lt;-&gt; Ubuntu)</h2>
    <div class="msgbox" id="msgBox"></div>
    <div class="row" style="margin-top:10px;">
      <input id="txtMsg" type="text" style="flex:1;" placeholder="Nhap tin nhan truyen cho Ubuntu hoac hoi AI...">
      <button class="bs" onclick="sendData()">Gui du lieu sang Ubuntu</button>
      <button class="bo" onclick="askAI()">Hoi AI (qua MI50)</button>
    </div>
  </div>

  <div class="card admin-only">
    <div class="row" style="justify-content:space-between;margin-bottom:8px;">
      <h2 style="margin:0;border:0;padding:0;">3. Mo hinh (Chon, Mac dinh, Thu muc, Xoa &amp; Tai Model)</h2>
      <label class="ios-wrap"><span>Khu vuc Mo hinh</span><span class="ios-sw"><input id="btnToggleModels" type="checkbox" onchange="toggleSectionIos('modelAreaBody',this,'lblToggleModels')"><span class="ios-slider"></span></span><span id="lblToggleModels" class="ios-st">AN</span></label>
    </div>
    <div style="font-size:13px;margin-bottom:10px;line-height:1.7;background:#0b1220;padding:10px;border-radius:8px;border:1px solid var(--bd);">
      <b>Model dang chay:</b> <code id="activeModel">--</code><br>
      <b>VRAM dang su dung (Thuc te):</b> <code id="vramActiveInfo">--</code><br>
      <b>Mac dinh khi mo may:</b> <code id="defModelInfo">Chua dat (khong tu chay khi boot)</code>
    </div>
    <div id="modelAreaBody" style="display:none;">
    <div id="sysComputeBar" style="margin-bottom:10px;padding:8px 10px;border-radius:8px;border:1px solid #38bdf8;background:rgba(56,189,248,.10);font-size:12px;color:#e0f2fe;">
      He thong phan cung: Dang kiem tra CPU / RAM / GPU...
    </div>
    <div style="margin-bottom:10px;padding:8px 10px;border-radius:8px;border:1px solid var(--bd);background:#0b1220;">
      <div class="row" style="justify-content:space-between;">
        <span style="font-size:12px;color:#94a3b8;">Thu muc quet Model .gguf (An de tranh an nham xoa thu muc):</span>
        <label class="ios-wrap"><span>Thu muc</span><span class="ios-sw"><input id="btnToggleDirs" type="checkbox" onchange="toggleSectionIos('dirAreaBody',this,'lblToggleDirs')"><span class="ios-slider"></span></span><span id="lblToggleDirs" class="ios-st">AN</span></label>
      </div>
      <div id="dirAreaBody" style="display:none;margin-top:8px;">
        <div id="dirChips" class="row" style="margin-bottom:8px;"></div>
        <div class="row">
          <input id="newDirInp" style="flex:1;" placeholder="Them thu muc quet model (vd: ~/models)">
          <button class="bs" type="button" onclick="addDirRemote()">+ Them thu muc</button>
        </div>
      </div>
    </div>
    <div style="margin-bottom:10px;padding:8px 10px;border-radius:8px;border:1px solid var(--bd);background:#0b1220;">
      <div class="row" style="justify-content:space-between;">
        <span style="font-size:12px;color:#fde68a;font-weight:700;">Che do GPU MI50: <code id="gpuModeSummary" style="color:#7dd3fc;">1. Tu dong (Mac dinh)</code></span>
        <label class="ios-wrap"><span>Che do GPU</span><span class="ios-sw"><input id="btnToggleGpuMode" type="checkbox" onchange="toggleSectionIos('gpuModeBody',this,'lblToggleGpuMode')"><span class="ios-slider"></span></span><span id="lblToggleGpuMode" class="ios-st">AN</span></label>
      </div>
      <div id="gpuModeBody" style="display:none;margin-top:8px;">
        <div class="row" style="align-items:center;gap:8px;flex-wrap:wrap;">
          <select id="gpuModeSel" style="flex:1;min-width:260px;" onchange="onGpuModeSelectChange('gpuModeSel','gpuIsoTabs',true)">
            <option value="smart" selected>1. Tu dong (Vua 16GB -&gt; GPU 1 | Nang -&gt; nhieu GPU) (Mac dinh)</option>
            <option value="all">2. Chia theo ti le VRAM trong cua card roi (Tu tran RAM CPU neu thieu)</option>
            <option value="isolate">3. Co lap GPU (Chi chon 1 trong cac GPU dang cam)</option>
          </select>
          <div id="gpuIsoTabs" class="iso-tabs"></div>
        </div>
      </div>
    </div>
    <div class="grid2">
      <div>
        <label style="display:block;font-size:12px;color:#94a3b8;margin-bottom:4px;">Chon Model chay ngay:</label>
        <select id="modelSel" onchange="updateHubVramInfo()"></select>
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
          <select id="kvSel" style="width:120px;" onchange="updateHubVramInfo()">
            <option value="">KV: Auto</option>
            <option value="q4_0">q4_0</option>
            <option value="q8_0">q8_0</option>
            <option value="f16">f16</option>
          </select>
        </div>
        <div class="row" style="margin-top:6px;">
          <select id="splitModeSel" style="flex:1;">
            <option value="layer" selected>Split: Layer (Mac dinh an toan)</option>
            <option value="row">Split: Row (Khong ho tro ROCm MI50)</option>
          </select>
          <select id="cacheReuseSel" style="width:170px;">
            <option value="512" selected>Cache Reuse: 512 (Toi uu Harness)</option>
            <option value="256">Cache Reuse: 256</option>
            <option value="0">Cache Reuse: Tat (0)</option>
          </select>
          <label class="ios-wrap" style="padding:4px 8px;border:1px solid var(--bd);border-radius:8px;background:#0b1220;">
            <span>FlashAttn (-fa)</span>
            <span class="ios-sw"><input id="faSel" type="checkbox" checked onchange="document.getElementById('lblFa').innerText=this.checked?'BAT':'TAT';document.getElementById('lblFa').className='ios-st'+(this.checked?' on':'');updateHubVramInfo();"><span class="ios-slider"></span></span>
            <span id="lblFa" class="ios-st on">BAT</span>
          </label>
        </div>
        <div style="margin-top:10px;padding:10px;border-radius:10px;border:1px solid var(--bd);background:#0b1220;">
          <div style="font-size:12px;font-weight:700;color:#7dd3fc;">Huong hoat dong tang toc (Chon 1 trong 4 - Ho tro ca GPU &amp; CPU+RAM Mac/Windows/Ubuntu):</div>
          <div class="mode-grid">
            <div id="mc_rocm_gfx906" class="mode-card active">
              <div><div style="font-size:12px;font-weight:700;color:#f8fafc;">1. ROCm gfx906 (mode-mi50)</div><div style="font-size:11px;color:#94a3b8;">Pipeline Layer + P2P (&lt;=190W)</div></div>
              <label class="ios-sw"><input id="engMode_rocm_gfx906" type="checkbox" checked onchange="selectEngineMode('rocm_gfx906',this)"><span class="ios-slider"></span></label>
            </div>
            <div id="mc_vllm_tp" class="mode-card">
              <div><div style="font-size:12px;font-weight:700;color:#f8fafc;">2. vLLM Tensor Parallel</div><div style="font-size:11px;color:#94a3b8;">Docker vLLM gfx906 (AWQ/GPTQ)</div></div>
              <label class="ios-sw"><input id="engMode_vllm_tp" type="checkbox" onchange="selectEngineMode('vllm_tp',this)"><span class="ios-slider"></span></label>
            </div>
            <div id="mc_vulkan" class="mode-card">
              <div><div style="font-size:12px;font-weight:700;color:#f8fafc;">3. Vulkan RADV Du phong</div><div style="font-size:11px;color:#94a3b8;">Mesa RADV chong PageFault</div></div>
              <label class="ios-sw"><input id="engMode_vulkan" type="checkbox" onchange="selectEngineMode('vulkan',this)"><span class="ios-slider"></span></label>
            </div>
            <div id="mc_cpu_only" class="mode-card">
              <div><div style="font-size:12px;font-weight:700;color:#fde68a;">4. Chay CPU + RAM (Khong VGA)</div><div style="font-size:11px;color:#94a3b8;">Ubuntu / Windows / Mac nhieu RAM (-ngl 0)</div></div>
              <label class="ios-sw"><input id="engMode_cpu_only" type="checkbox" onchange="selectEngineMode('cpu_only',this)"><span class="ios-slider"></span></label>
            </div>
          </div>
        </div>
        <div class="row" style="margin-top:8px;padding:8px 10px;border-radius:8px;border:1px solid var(--bd);background:#0b1220;gap:8px;flex-wrap:wrap;">
          <label style="font-size:12px;color:#7dd3fc;">Temp:<input id="tempInp" type="number" step="0.05" min="0" max="2" value="1.0" style="width:68px;margin-left:4px;"></label>
          <label style="font-size:12px;color:#7dd3fc;">Top-P:<input id="topPInp" type="number" step="0.01" min="0" max="1" value="0.95" style="width:72px;margin-left:4px;"></label>
          <label style="font-size:12px;color:#7dd3fc;">Top-K:<input id="topKInp" type="number" step="1" min="0" max="500" value="64" style="width:68px;margin-left:4px;"></label>
          <label style="font-size:12px;color:#fde68a;">Reasoning Effort:
            <select id="reasonSel" style="width:120px;margin-left:4px;" onchange="updateHubVramInfo()">
              <option value="low">low</option>
              <option value="medium">medium</option>
              <option value="high">high</option>
              <option value="xhigh" selected>xhigh (Mac dinh)</option>
            </select>
          </label>
        </div>
        <div class="row" style="margin-top:8px;padding:8px 10px;border-radius:8px;border:1px solid var(--bd);background:#0b1220;gap:8px;flex-wrap:wrap;">
          <label style="font-size:12px;color:#7dd3fc;font-weight:700;">Bang thong PCIe dong bo:</label>
          <select id="pcieBwSel" style="flex:1;min-width:220px;" onchange="updatePcieBwNotice('pcieBwSel','pcieBwNotice')">
            <option value="auto" selected>Tu dong lay khe thap nhat lam bang thong chung (Khuyen dung)</option>
            <option value="x16">PCIe x16 (Full toc do - Chi dung khi tat ca card deu x16)</option>
            <option value="x8">PCIe x8 (Dong bo chung an toan trung binh)</option>
            <option value="x4">PCIe x4 (Dong bo chung khi cam them card o khe x4 / riser)</option>
          </select>
        </div>
        <div id="pcieBwNotice" style="margin-top:6px;padding:8px 10px;border-radius:8px;border:1px solid #334155;background:#0b1220;font-size:12px;line-height:1.6;color:#cbd5e1;"></div>
        <div id="hubVramInfo" style="margin-top:6px;font-size:12px;color:#7dd3fc;"></div>
        <div id="hubPreRunAdvice" style="margin-top:6px;"></div>
      </div>
      <div style="padding-top:20px;">
        <div class="row" style="margin-bottom:10px;">
          <button class="bp" onclick="startRemote()">Chay Model nay</button>
          <button class="bd" onclick="stopRemote()">Dung Server (Xa VRAM)</button>
        </div>
        <div style="padding:10px;border-radius:10px;border:1px solid #38bdf8;background:#0b1220;">
          <div class="row" style="justify-content:space-between;margin-bottom:6px;">
            <b style="font-size:12.5px;color:#fde68a;">Rules &amp; Skills (.md) cho Model dang chon</b>
            <label class="ios-wrap"><span>Ap dung</span><span class="ios-sw"><input id="selRuleEnSw" type="checkbox" checked onchange="document.getElementById('lblSelRuleEn').innerText=this.checked?'BAT':'TAT';document.getElementById('lblSelRuleEn').className='ios-st'+(this.checked?' on':'');"><span class="ios-slider"></span></span><span id="lblSelRuleEn" class="ios-st on">BAT</span></label>
          </div>
          <div style="font-size:11.5px;color:#94a3b8;margin-bottom:6px;">Model: <code id="selRuleModelBadge">--</code></div>
          <label style="font-size:12px;color:#7dd3fc;display:block;margin-bottom:4px;">Chon Rule (.md) tu danh sach da luu:</label>
          <select id="selRulePickSel" style="width:100%;margin-bottom:8px;"><option value="">-- Khong dung Rule --</option></select>
          <div style="font-size:12px;color:#7dd3fc;margin-bottom:4px;"><b>Tick chon Skills (.md) dinh kem:</b></div>
          <div id="selSkillsPickBox" class="row" style="gap:6px;flex-wrap:wrap;font-size:12px;color:#cbd5e1;margin-bottom:8px;">Chua co file Skill .md nao (tao o muc 4B ben duoi).</div>
          <div class="row">
            <button class="bo" type="button" onclick="saveInlineModelRule('main')">Luu &amp; Ap dung cho Model nay (MODEL_RULES_MAP.md)</button>
          </div>
          <div id="selRulesStatusMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
          <div id="selRulesMapList" style="margin-top:8px;overflow-x:auto;"></div>
        </div>
      </div>
    </div>

    <div style="margin-top:12px;padding:12px;border-radius:10px;border:1px dashed #38bdf8;background:#0b1220;">
      <div class="row" style="justify-content:space-between;margin-bottom:8px;">
        <div style="font-size:13px;font-weight:700;color:#fde68a;">
          Chon Mo Hinh Mac Dinh Moi Khi Mo May (Dong bo Web &amp; Local)
        </div>
        <label class="ios-wrap">
          <span>Tu chay khi mo may</span>
          <span class="ios-sw"><input id="defAutoSw" type="checkbox" onchange="onDefAutoToggle(this)"><span class="ios-slider"></span></span>
          <span id="lblDefAuto" class="ios-st">TAT</span>
        </label>
      </div>
      <div style="margin-bottom:8px;padding:8px 10px;border-radius:8px;border:1px solid var(--bd);background:#0f172a;">
        <div class="row" style="justify-content:space-between;">
          <span style="font-size:12px;color:#fde68a;font-weight:700;">Che do GPU mac dinh: <code id="defGpuModeSummary" style="color:#7dd3fc;">1. Tu dong (Mac dinh)</code></span>
          <label class="ios-wrap"><span>Che do GPU</span><span class="ios-sw"><input id="btnToggleDefGpuMode" type="checkbox" onchange="toggleSectionIos('defGpuModeBody',this,'lblToggleDefGpuMode')"><span class="ios-slider"></span></span><span id="lblToggleDefGpuMode" class="ios-st">AN</span></label>
        </div>
        <div id="defGpuModeBody" style="display:none;margin-top:8px;">
          <div class="row" style="align-items:center;gap:8px;flex-wrap:wrap;">
            <select id="defGpuModeSel" style="flex:1;min-width:250px;" onchange="onGpuModeSelectChange('defGpuModeSel','defGpuIsoTabs',false)">
              <option value="smart" selected>1. Tu dong (Vua 16GB -&gt; GPU 1 | Nang -&gt; nhieu GPU) (Mac dinh)</option>
              <option value="all">2. Chia theo ti le VRAM trong cua card roi (Tu tran RAM CPU neu thieu)</option>
              <option value="isolate">3. Co lap GPU (Chi chon 1 trong cac GPU dang cam)</option>
            </select>
            <div id="defGpuIsoTabs" class="iso-tabs"></div>
          </div>
        </div>
      </div>
      <div class="grid2">
        <div>
          <label style="display:block;font-size:12px;color:#94a3b8;margin-bottom:4px;">Chon Model mac dinh khi khoi dong:</label>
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
            <select id="defKvSel" style="width:120px;" onchange="updateDefVramInfo()">
              <option value="">KV: Auto</option>
              <option value="q8_0">q8_0</option>
              <option value="q4_0">q4_0</option>
              <option value="f16">f16</option>
            </select>
          </div>
          <div class="row" style="margin-top:6px;">
            <select id="defSplitModeSel" style="flex:1;">
              <option value="layer" selected>Split: Layer (Mac dinh an toan)</option>
              <option value="row">Split: Row (Khong ho tro ROCm MI50)</option>
            </select>
            <select id="defCacheReuseSel" style="width:170px;">
              <option value="512" selected>Cache Reuse: 512 (Toi uu Harness)</option>
              <option value="256">Cache Reuse: 256</option>
              <option value="0">Cache Reuse: Tat (0)</option>
            </select>
            <label class="ios-wrap" style="padding:4px 8px;border:1px solid var(--bd);border-radius:8px;background:#0f172a;">
              <span>FlashAttn (-fa)</span>
              <span class="ios-sw"><input id="defFaSel" type="checkbox" checked onchange="document.getElementById('lblDefFa').innerText=this.checked?'BAT':'TAT';document.getElementById('lblDefFa').className='ios-st'+(this.checked?' on':'');updateDefVramInfo();"><span class="ios-slider"></span></span>
              <span id="lblDefFa" class="ios-st on">BAT</span>
            </label>
          </div>
          <div style="margin-top:8px;padding:9px;border-radius:10px;border:1px solid var(--bd);background:#0f172a;">
            <div style="font-size:12px;font-weight:700;color:#7dd3fc;">Huong hoat dong mac dinh (Chon 1 trong 4):</div>
            <div class="mode-grid">
              <div id="dmc_rocm_gfx906" class="mode-card active">
                <div><div style="font-size:12px;font-weight:700;color:#f8fafc;">1. ROCm gfx906 (mode-mi50)</div><div style="font-size:11px;color:#94a3b8;">Pipeline Layer + P2P</div></div>
                <label class="ios-sw"><input id="defEngMode_rocm_gfx906" type="checkbox" checked onchange="selectDefEngineMode('rocm_gfx906',this)"><span class="ios-slider"></span></label>
              </div>
              <div id="dmc_vllm_tp" class="mode-card">
                <div><div style="font-size:12px;font-weight:700;color:#f8fafc;">2. vLLM Tensor Parallel</div><div style="font-size:11px;color:#94a3b8;">Docker vLLM TP</div></div>
                <label class="ios-sw"><input id="defEngMode_vllm_tp" type="checkbox" onchange="selectDefEngineMode('vllm_tp',this)"><span class="ios-slider"></span></label>
              </div>
              <div id="dmc_vulkan" class="mode-card">
                <div><div style="font-size:12px;font-weight:700;color:#f8fafc;">3. Vulkan RADV Du phong</div><div style="font-size:11px;color:#94a3b8;">Mesa RADV</div></div>
                <label class="ios-sw"><input id="defEngMode_vulkan" type="checkbox" onchange="selectDefEngineMode('vulkan',this)"><span class="ios-slider"></span></label>
              </div>
              <div id="dmc_cpu_only" class="mode-card">
                <div><div style="font-size:12px;font-weight:700;color:#fde68a;">4. Chay CPU + RAM</div><div style="font-size:11px;color:#94a3b8;">Khong dung VGA roi (-ngl 0)</div></div>
                <label class="ios-sw"><input id="defEngMode_cpu_only" type="checkbox" onchange="selectDefEngineMode('cpu_only',this)"><span class="ios-slider"></span></label>
              </div>
            </div>
          </div>
          <div class="row" style="margin-top:8px;">
            <label for="defDelayInp" style="font-size:12px;color:#94a3b8;white-space:nowrap;">Cho sau khi nhan card (giay):</label>
            <input id="defDelayInp" type="number" min="0" max="600" value="30" style="width:95px;" title="So giay cho sau khi nhan card MI50 moi nap model mac dinh">
            <span style="font-size:11px;color:#94a3b8;">(Mac dinh: 30s)</span>
          </div>
          <div class="row" style="margin-top:8px;padding:8px 10px;border-radius:8px;border:1px solid var(--bd);background:#0f172a;gap:8px;flex-wrap:wrap;">
            <label style="font-size:12px;color:#7dd3fc;">Temp:<input id="defTempInp" type="number" step="0.05" min="0" max="2" value="1.0" style="width:68px;margin-left:4px;"></label>
            <label style="font-size:12px;color:#7dd3fc;">Top-P:<input id="defTopPInp" type="number" step="0.01" min="0" max="1" value="0.95" style="width:72px;margin-left:4px;"></label>
            <label style="font-size:12px;color:#7dd3fc;">Top-K:<input id="defTopKInp" type="number" step="1" min="0" max="500" value="64" style="width:68px;margin-left:4px;"></label>
            <label style="font-size:12px;color:#fde68a;">Reasoning Effort:
              <select id="defReasonSel" style="width:120px;margin-left:4px;" onchange="updateDefVramInfo()">
                <option value="low">low</option>
                <option value="medium">medium</option>
                <option value="high">high</option>
                <option value="xhigh" selected>xhigh (Mac dinh)</option>
              </select>
            </label>
          </div>
          <div class="row" style="margin-top:8px;">
            <label style="font-size:12px;color:#7dd3fc;font-weight:700;">Bang thong PCIe mac dinh:</label>
            <select id="defPcieBwSel" style="flex:1;min-width:210px;" onchange="updatePcieBwNotice('defPcieBwSel','defPcieBwNotice')">
              <option value="auto" selected>Tu dong dong bo khe thap nhat (Khuyen dung)</option>
              <option value="x16">PCIe x16 (Full toc do)</option>
              <option value="x8">PCIe x8 (Dong bo chung)</option>
              <option value="x4">PCIe x4 (Dong bo chung khi co card x4)</option>
            </select>
          </div>
          <div id="defPcieBwNotice" style="margin-top:6px;padding:7px 9px;border-radius:8px;border:1px solid #334155;background:#0f172a;font-size:11.5px;line-height:1.55;color:#cbd5e1;"></div>
          <div id="defVramInfo" style="margin-top:6px;font-size:12px;color:#7dd3fc;"></div>
          <div id="defPreRunAdvice" style="margin-top:6px;"></div>
        </div>
        <div style="padding-top:20px;">
          <div class="row" style="margin-bottom:10px;">
            <button class="bo" onclick="setDefaultRemote(true)">Luu cau hinh mac dinh</button>
          </div>
          <div style="padding:10px;border-radius:10px;border:1px solid #38bdf8;background:#0f172a;">
            <div class="row" style="justify-content:space-between;margin-bottom:6px;">
              <b style="font-size:12.5px;color:#fde68a;">Rules &amp; Skills (.md) cho Model mac dinh</b>
              <label class="ios-wrap"><span>Ap dung</span><span class="ios-sw"><input id="defRuleEnSw" type="checkbox" checked onchange="document.getElementById('lblDefRuleEn').innerText=this.checked?'BAT':'TAT';document.getElementById('lblDefRuleEn').className='ios-st'+(this.checked?' on':'');"><span class="ios-slider"></span></span><span id="lblDefRuleEn" class="ios-st on">BAT</span></label>
            </div>
            <div style="font-size:11.5px;color:#94a3b8;margin-bottom:6px;">Model mac dinh: <code id="defRuleModelBadge">--</code></div>
            <label style="font-size:12px;color:#7dd3fc;display:block;margin-bottom:4px;">Chon Rule (.md) tu danh sach da luu:</label>
            <select id="defRulePickSel" style="width:100%;margin-bottom:8px;"><option value="">-- Khong dung Rule --</option></select>
            <div style="font-size:12px;color:#7dd3fc;margin-bottom:4px;"><b>Tick chon Skills (.md) dinh kem:</b></div>
            <div id="defSkillsPickBox" class="row" style="gap:6px;flex-wrap:wrap;font-size:12px;color:#cbd5e1;margin-bottom:8px;">Chua co file Skill .md nao (tao o muc 4B ben duoi).</div>
            <div class="row">
              <button class="bo" type="button" onclick="saveInlineModelRule('def')">Luu &amp; Ap dung cho Model mac dinh (MODEL_RULES_MAP.md)</button>
            </div>
            <div id="defRulesStatusMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
          </div>
        </div>
      </div>
    </div>

    <div style="margin-top:12px;padding:10px;border-radius:8px;border:1px solid #ef4444;background:#0b1220;">
      <div style="font-size:13px;font-weight:700;color:#f87171;margin-bottom:6px;">
        Giao dien phu: Xoa Mo hinh trong may (An Xoa 5 lan + nhap "Xac nhan xoa")
      </div>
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

    <div style="margin-top:12px;padding:10px;border-radius:8px;border:1px solid var(--bd);background:#0b1220;">
      <div style="font-size:13px;font-weight:700;color:#7dd3fc;margin-bottom:6px;">
        Tai them Model .gguf/.GGUF tu HuggingFace.co / Link tai (Bat buoc xac nhan 'yes')
      </div>
      <div class="grid2">
        <div style="grid-column:span 2;">
          <input id="dlUrlInp" placeholder="Link bat buoc duoi .gguf/.GGUF (vd: https://huggingface.co/.../resolve/main/model.gguf)">
        </div>
        <div>
          <input id="dlNameInp" placeholder="Ten file tuy chon (phai ket thuc .gguf/.GGUF)">
        </div>
        <div>
          <input id="dlTokenInp" type="password" placeholder="HF Token (chi dien neu repo bi khoa)">
        </div>
        <div>
          <input id="dlDateInp" placeholder="Hen ngay tai (yyyy/mm/dd - de trong = tai ngay)">
        </div>
        <div>
          <input id="dlTimeInp" placeholder="Hen gio tai (hh/mm - vd: 23/30)">
        </div>
        <div>
          <input id="dlConfirmYesInp" placeholder="Nhap chuoi xac nhan: yes">
        </div>
        <div class="row">
          <button class="bo" type="button" onclick="downloadModelRemote()">Tai ngay / Dat lich tai (.gguf)</button>
        </div>
      </div>
      <div class="bar" id="dlBarWrap" style="display:none;margin-top:8px;"><div class="fill" id="dlBarFill" style="width:0%;"></div></div>
      <div id="dlStatusMsg" style="font-size:12px;color:#fbbf24;margin-top:6px;"></div>
      <div id="dlSchedBox" style="margin-top:8px;"></div>
    </div>

    <div style="margin-top:12px;padding:10px;border-radius:10px;border:1px solid #38bdf8;background:#0b1220;">
      <div class="row" style="justify-content:space-between;">
        <div style="font-size:13px;font-weight:700;color:#7dd3fc;">
          Kho Model theo Nha phat trien / HuggingFace Collections (ISTA-DASLab &amp; Khac — Tu chon file dinh kem)
        </div>
        <label class="ios-wrap"><span>Kho Collection</span><span class="ios-sw"><input id="btnToggleHfCol" type="checkbox" onchange="toggleSectionIos('hfColBody',this,'lblToggleHfCol')"><span class="ios-slider"></span></span><span id="lblToggleHfCol" class="ios-st">AN</span></label>
      </div>
      <div id="hfColBody" style="display:none;margin-top:10px;">
        <div style="padding:8px 10px;border-radius:8px;border:1px solid #334155;background:#0f172a;font-size:12px;line-height:1.65;color:#cbd5e1;margin-bottom:10px;">
          <b style="color:#fde68a;">Huong dan su dung nhanh (3 buoc):</b><br>
          <b>1.</b> Chon nguon nha phat trien co san (vd: <code>ISTA-DASLab</code>) hoac dan link bat ky (<code>https://huggingface.co/&lt;TenNhaPhatTrien&gt;/collections</code> hoac link 1 repo) roi bam <b>+ Them nguon</b>.<br>
          <b>2.</b> Bam <b>Quet danh sach Model</b> → chon Model &amp; ban Quant. He thong <b>tu dong nhan dien &amp; tick san file dinh kem bat buoc</b> (cac manh <code>00002..</code> hoac bang <code>n-gram</code> cho Qwen4 + tu tao symlink sau khi tai xong).<br>
          <b>3.</b> Nhap <code>yes</code> (tuy chon dien ngay <code>yyyy/mm/dd</code> va gio <code>hh/mm</code> neu muon hen gio) → bam <b>Tai tron bo vao ~/models/</b>. Tai xong model tu hien ngay trong muc <b>Chon Model chung</b> de chay theo cau hinh co san!
        </div>

        <div class="row" style="margin-bottom:8px;gap:6px;flex-wrap:wrap;">
          <select id="hfSrcSel" style="flex:1;min-width:220px;" onchange="hfScanSourceRepos()"></select>
          <button class="bp" type="button" onclick="hfScanSourceRepos()">Quet Model moi</button>
          <button class="bd" type="button" onclick="hfRemoveCurrentSource()">Xoa nguon nay</button>
        </div>
        <div class="row" style="margin-bottom:10px;gap:6px;flex-wrap:wrap;">
          <input id="hfNewUrlInp" style="flex:2;min-width:230px;" placeholder="Them link nha phat trien (vd: https://huggingface.co/ISTA-DASLab/collections hoac unsloth/collections)">
          <input id="hfNewNameInp" style="flex:1;min-width:140px;" placeholder="Ten hien thi tuy chon">
          <button class="bs" type="button" onclick="hfAddSource()">+ Them nguon</button>
        </div>

        <div class="grid2" style="margin-bottom:8px;">
          <div>
            <label style="font-size:12px;color:#94a3b8;display:block;margin-bottom:4px;">Chon Model (Repo GGUF cua nha phat trien):</label>
            <select id="hfRepoSel" onchange="hfInspectSelectedRepo()"><option value="">-- Bam Quet Model moi --</option></select>
          </div>
          <div>
            <label style="font-size:12px;color:#94a3b8;display:block;margin-bottom:4px;">Chon ban Quant chinh (.gguf):</label>
            <select id="hfVariantSel" onchange="hfRenderAttachments()"><option value="">-- Chon Model truoc --</option></select>
          </div>
        </div>

        <div id="hfAttachBox" style="padding:9px 10px;border-radius:8px;border:1px dashed #38bdf8;background:#0f172a;font-size:12px;line-height:1.65;color:#cbd5e1;margin-bottom:8px;display:none;"></div>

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
    </div>
    </div>

    <div id="cmdStatus" style="margin-top:8px;font-size:13px;color:#fbbf24;white-space:pre-wrap;"></div>
    <pre id="hubLogBox" style="background:#020617;border:1px solid var(--bd);border-radius:8px;padding:10px;font-size:12px;max-height:170px;overflow:auto;color:#cbd5e1;margin-top:10px;white-space:pre-wrap;">Dang tai log...</pre>
  </div>

  <div class="grid2" style="align-items:start;">
  <div class="card">
    <div class="row" style="justify-content:space-between;margin-bottom:8px;">
      <h2 style="margin:0;border:0;padding:0;">4. Link API &amp; Khai bao nhanh DeepSeek Harness / Hermes</h2>
      <select id="harnessSrcSel" style="width:auto;min-width:210px;font-size:12px;" onchange="updateHarnessGuide(LAST_UBUNTU_STATE, this.value)">
        <option value="auto" selected>Nguon tinh: Tu dong (Dang chay / Vua chon)</option>
        <option value="selected">Theo muc: Chon Model</option>
        <option value="default">Theo muc: Mo hinh Mac dinh</option>
        <option value="active">Theo Server dang chay</option>
      </select>
    </div>
    <div style="font-size:13px;line-height:1.9;">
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
      <div class="row" style="margin-bottom:4px;">
        <span>- <b>API Key:</b> <code id="guideApiKeyVal">(Bat buoc tao &amp; lay API Key trong Danh sach API Key .txt o tren)</code></span>
        <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('guideApiKeyVal')">Copy</button>
      </div>
      <div class="row" style="margin-bottom:4px;">
        <span>- <b>Model ID:</b> <code id="harnessModelId">local-model</code></span>
        <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('harnessModelId')">Copy</button>
      </div>
    </div>
    <div style="margin-top:10px;padding:10px;border-radius:8px;border:1px solid #38bdf8;background:#0b1220;font-size:13px;line-height:1.8;">
      <div class="row" style="justify-content:space-between;margin-bottom:4px;">
        <b style="color:#fde68a;">Thong so khai bao trong Harness (<span id="harnessSrcLabel">dong bo theo server MI50</span>):</b>
      </div>
      <div class="row" style="margin-bottom:4px;">
        <span>- <b>contextWindow:</b> <code id="harnessCtxVal">98304</code> <span style="color:#94a3b8;font-size:12px;">(tu tinh theo Context da chon / mac dinh)</span></span>
        <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('harnessCtxVal')">Copy</button>
      </div>
      <div class="row" style="margin-bottom:4px;">
        <span>- <b>maxTokens (Output toi da):</b> <code id="harnessMaxTokVal">8192</code> <span style="color:#94a3b8;font-size:12px;">(tu tinh an toan theo contextWindow)</span></span>
        <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('harnessMaxTokVal')">Copy</button>
      </div>
      <div class="row" style="margin-bottom:4px;">
        <span>- <b>Sampling &amp; Reasoning:</b> <code id="harnessSampVal">{"temperature":1.0,"top_p":0.95,"top_k":64,"reasoning_effort":"xhigh"}</code></span>
        <button class="bs" style="padding:3px 10px;font-size:12px;" onclick="copyHubText('harnessSampVal')">Copy</button>
      </div>
      - <b>Kiem tra compaction-basic:</b> <span id="harnessBudgetCheck" style="color:#4ade80;">98304 - 8192 - 65536 = 24576 (&gt; 0: Hop le)</span>
      <div class="row" style="justify-content:space-between;margin-top:8px;">
        <span style="font-size:12px;color:#94a3b8;">YAML mau cho <code>cordis.patch.yml</code> (<code>~/.dsh/profiles/desktop/cordis.patch.yml</code>):</span>
        <button class="bp" style="padding:4px 10px;font-size:12px;" onclick="copyHubText('harnessYamlBox')">Copy YAML mau</button>
      </div>
      <pre id="harnessYamlBox" style="background:#020617;border:1px solid var(--bd);border-radius:8px;padding:10px;font-size:12px;overflow:auto;color:#cbd5e1;margin:6px 0 0;white-space:pre;"></pre>
    </div>
  </div>

  <div class="card admin-only">
    <div class="row" style="justify-content:space-between;margin-bottom:6px;">
      <h2 style="margin:0;border:0;padding:0;">4B. Rules &amp; Skills (.md) theo tung Model</h2>
      <label class="ios-wrap"><span>Rules &amp; Skills</span><span class="ios-sw"><input id="btnToggleRules" type="checkbox" onchange="toggleSectionIos('rulesSecBody',this,'lblToggleRules')"><span class="ios-slider"></span></span><span id="lblToggleRules" class="ios-st">AN</span></label>
    </div>
    <div style="font-size:12px;color:var(--mu);">File anh xa: <code id="rulesMapPath">~/mi50_rules_skills/MODEL_RULES_MAP.md</code><br>Trang thai: <code id="rulesActiveInfo">Chua bat</code></div>
    <div id="rulesSecBody" style="display:none;margin-top:10px;">
      <div style="padding:10px;border-radius:10px;border:1px solid #38bdf8;background:#0b1220;margin-bottom:10px;">
        <div class="row" style="justify-content:space-between;margin-bottom:8px;">
          <b style="font-size:13px;color:#fde68a;">Gan Rule (.md) &amp; Skills (.md) cho Model (luu MODEL_RULES_MAP.md)</b>
          <label class="ios-wrap"><span>Ap dung</span><span class="ios-sw"><input id="ruleMapEnSw" type="checkbox" checked onchange="document.getElementById('lblRuleMapEn').innerText=this.checked?'BAT':'TAT';document.getElementById('lblRuleMapEn').className='ios-st'+(this.checked?' on':'');"><span class="ios-slider"></span></span><span id="lblRuleMapEn" class="ios-st on">BAT</span></label>
        </div>
        <div class="grid2">
          <div>
            <label style="font-size:12px;color:#94a3b8;display:block;margin-bottom:4px;">Chon Model ap dung:</label>
            <select id="ruleMapModelSel" onchange="onRuleMapModelPick()"><option value="*">* (Mac dinh chung cho moi Model)</option></select>
          </div>
          <div>
            <label style="font-size:12px;color:#94a3b8;display:block;margin-bottom:4px;">Chon Rule chinh (.md):</label>
            <select id="ruleMapRuleSel"><option value="">-- Khong dung Rule --</option></select>
          </div>
        </div>
        <div style="margin-top:8px;">
          <div style="font-size:12px;color:#7dd3fc;margin-bottom:4px;"><b>Tick chon Skills dinh kem (.md):</b></div>
          <div id="ruleMapSkillsBox" class="row" style="gap:8px;flex-wrap:wrap;font-size:12px;color:#cbd5e1;">Chua co file Skill .md nao (hay tao ben duoi).</div>
        </div>
        <div class="row" style="margin-top:10px;">
          <button class="bo" type="button" onclick="saveModelRuleMap()">Luu &amp; Ap dung cho Model nay (MODEL_RULES_MAP.md)</button>
          <span id="rulesStatusMsg" style="font-size:12px;color:#fbbf24;"></span>
        </div>
        <div id="rulesMapTableBox" style="margin-top:10px;overflow-x:auto;"></div>
      </div>

      <div style="padding:10px;border-radius:10px;border:1px solid var(--bd);background:#0b1220;">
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
        <textarea id="mdDocContentInp" rows="6" style="width:100%;font-family:monospace;font-size:12px;" placeholder="# Noi dung Rule hoac Skill dang Markdown (.md)...&#10;- Luon tra loi ngan gon bang tieng Viet..."></textarea>
      </div>
    </div>
  </div>
  </div>

  <div class="card admin-only">
    <h2>5. Cau hinh Mang IP Tinh / IP Dong (DHCP Mac dinh)</h2>
    <div style="font-size:13px;margin-bottom:8px;">Trang thai mang: <span id="netModeBadge" class="badge on">IP DONG (DHCP)</span> | IP hien tai: <code id="netCurIp">--</code></div>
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

  <div class="card admin-only">
    <div class="row" style="justify-content:space-between;margin-bottom:8px;">
      <h2 style="margin:0;border:0;padding:0;">6. Cloudflare Tunnel (Tuy chon - An/Hien &amp; Bo qua)</h2>
      <div class="row">
        <span id="cfBadge" class="badge off">CHUA KET NOI / BO QUA</span>
        <button class="bs" type="button" style="padding:4px 10px;font-size:12px;" onclick="applyCloudflare('skip')">Bo qua (Khong co TK Cloudflare)</button>
        <label class="ios-wrap"><span>Cloudflare</span><span class="ios-sw"><input id="btnToggleCf" type="checkbox" onchange="toggleSectionIos('cfSecBody',this,'lblToggleCf')"><span class="ios-slider"></span></span><span id="lblToggleCf" class="ios-st">AN</span></label>
      </div>
    </div>
    <div style="font-size:12px;color:var(--mu);">Public Link hien tai: <code id="cfPubLink">Chua cai (chi dung IP LAN)</code></div>
    <div id="cfSecBody" style="display:none;margin-top:10px;padding:10px;border-radius:8px;border:1px solid var(--bd);background:#0b1220;">
      <div style="font-size:12px;color:#bae6fd;line-height:1.6;margin-bottom:8px;">
        <b>Install and Run (Cloudflare 2026)</b> — <i>dash.cloudflare.com -&gt; Protect &amp; connect -&gt; Networking -&gt; Tunnels -&gt; Create Tunnel -&gt; Debian (64-bit):</i><br>
        <b>1. Install cloudflared</b> (he thong tu cai qua kho APT chinh thuc <code>pkg.cloudflare.com</code> + fallback <code>.deb</code>):<br>
        <pre style="margin:4px 0 6px;padding:6px 8px;background:#0f172a;border:1px solid #334155;border-radius:6px;overflow-x:auto;font-size:11px;color:#cbd5e1;">sudo mkdir -p --mode=0755 /usr/share/keyrings
curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg &gt;/dev/null
echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' | sudo tee /etc/apt/sources.list.d/cloudflared.list
sudo apt-get update &amp;&amp; sudo apt-get install cloudflared</pre>
        <b>2. Install as service:</b> copy dan nguyen lenh <code>sudo cloudflared service install &lt;TOKEN&gt;</code><br>
        <b>3. Or, run tunnel (manual):</b> hoac copy <code>cloudflared tunnel run --token &lt;TOKEN&gt;</code><br>
        <b>4. Add route -&gt; Published application:</b> dien <b>Subdomain</b> + <b>Domain</b>, <b>Path DE TRONG</b> (khong dien <code>/v1</code>), <b>Service URL:</b> <code>http://127.0.0.1:8000</code> (bat buoc <code>http://</code>, KHONG dung <code>https://</code>) -&gt; <b>Add route</b> -&gt; vao Web MI50 tao API Key (<code>.txt</code>).
      </div>
      <div class="grid2">
        <div><label style="font-size:12px;color:var(--mu);">Ten mien cong khai (viet lien):</label><input id="cfDomainInp" placeholder="vd: llm.tenmiencuaban.com"></div>
        <div><label style="font-size:12px;color:var(--mu);">Lenh Buoc 2 / Buoc 3 hoac Token:</label><input id="cfCmdInp" placeholder="sudo cloudflared service install ... hoac cloudflared tunnel run --token ..."></div>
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
  </div>

  <div class="card admin-only">
    <h2>7. Doi mat khau tai khoan quan tri (Luu ma hoa ac.db)</h2>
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

  <div class="card admin-only" style="border-color:#991b1b;">
    <h2 style="color:#fca5a5;">8. Dieu khien Nguon May Chu (Khoi dong lai / Tat may)</h2>
    <div style="font-size:12px;color:#cbd5e1;margin-bottom:8px;">Luu y an toan: Bam du <b>3 lan (3/3)</b> vao nut can dung, sau do nhap chinh xac <code>yes</code> de Xac nhan.</div>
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
  let srcLabel = 'dong bo theo Server dang chay';
  let tV = parseFloat((document.getElementById('tempInp') || {}).value ?? '1.0');
  let pV = parseFloat((document.getElementById('topPInp') || {}).value ?? '0.95');
  let kV = parseInt((document.getElementById('topKInp') || {}).value ?? '64', 10);
  let rV = ((document.getElementById('reasonSel') || {}).value || 'xhigh').trim();
  if (effSrc === 'selected') {
    const r = _resolveCtxFromControls('modelSel', 'ctxSel');
    if (r.name) modelName = r.name;
    if (r.cw) cw = r.cw;
    srcLabel = 'tu tinh theo muc Chon Model';
  } else if (effSrc === 'default') {
    const r = _resolveCtxFromControls('defModelSel', 'defCtxSel');
    modelName = r.name || dm.model_name || modelName;
    cw = r.cw || parseInt(dm.ctx_size || 0, 10) || cw;
    tV = parseFloat((document.getElementById('defTempInp') || {}).value ?? String(dm.temperature ?? 1.0));
    pV = parseFloat((document.getElementById('defTopPInp') || {}).value ?? String(dm.top_p ?? 0.95));
    kV = parseInt((document.getElementById('defTopKInp') || {}).value ?? String(dm.top_k ?? 64), 10);
    rV = ((document.getElementById('defReasonSel') || {}).value || dm.reasoning_effort || 'xhigh').trim();
    srcLabel = 'tu tinh theo Mo hinh Mac dinh';
  }
  if (!cw) cw = 98304;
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
  refreshTokens();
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
let HUB_MODELS = [], HUB_GPUS = [], HUB_ACTIVE_INFO = {}, HUB_GPU_MODE = 'all';
let DEF_SYNCED_SIG = '', GPU_MODE_SYNCED = '', DEL_CLICKS = 0, NET_SYNCED = false, ACTIVE_ENGINE_MODE = 'rocm_gfx906', DEF_ENGINE_MODE = 'rocm_gfx906', PENDING_LOAD_MODEL = '';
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
function selectDefEngineMode(mode, el) {
  const modes = ['rocm_gfx906', 'vllm_tp', 'vulkan', 'cpu_only'];
  if (el && !el.checked) { el.checked = true; return; }
  DEF_ENGINE_MODE = modes.includes(mode) ? mode : 'rocm_gfx906';
  modes.forEach(m => {
    const inp = document.getElementById('defEngMode_' + m);
    const card = document.getElementById('dmc_' + m);
    if (inp) inp.checked = (m === DEF_ENGINE_MODE);
    if (card) card.classList.toggle('active', m === DEF_ENGINE_MODE);
  });
}
function updateFocusSpotlight(activeBodyId) {
  const wrap = document.querySelector('.wrap');
  if (!wrap) return;
  document.querySelectorAll('.card.focus-lit').forEach(c => c.classList.remove('focus-lit'));
  document.querySelectorAll('.focus-sub-lit').forEach(c => c.classList.remove('focus-sub-lit'));
  const openBodies = ['modelAreaBody', 'dirAreaBody', 'cfSecBody', 'rulesSecBody']
    .map(id => document.getElementById(id))
    .filter(el => el && el.style.display !== 'none' && el.style.display !== '');
  if (!openBodies.length) {
    wrap.classList.remove('focus-active');
    return;
  }
  const target = (activeBodyId && openBodies.find(el => el.id === activeBodyId)) || openBodies[openBodies.length - 1];
  const card = target.closest('.card');
  if (card) {
    wrap.classList.add('focus-active');
    card.classList.add('focus-lit');
    if (target.id === 'dirAreaBody' && target.parentElement) {
      target.parentElement.classList.add('focus-sub-lit');
    }
  } else {
    wrap.classList.remove('focus-active');
  }
}
function toggleSectionIos(bodyId, chkEl, lblId) {
  const b = document.getElementById(bodyId), lbl = document.getElementById(lblId);
  if (!b) return;
  const vis = !!(chkEl && chkEl.checked);
  b.style.display = vis ? 'block' : 'none';
  if (lbl) { lbl.innerText = vis ? 'HIEN' : 'AN'; lbl.className = 'ios-st' + (vis ? ' on' : ''); }
  updateFocusSpotlight(vis ? bodyId : '');
}
function selectEngineMode(mode, el) {
  const modes = ['rocm_gfx906', 'vllm_tp', 'vulkan', 'cpu_only'];
  if (el && !el.checked) { el.checked = true; return; }
  ACTIVE_ENGINE_MODE = modes.includes(mode) ? mode : 'rocm_gfx906';
  modes.forEach(m => {
    const inp = document.getElementById('engMode_' + m);
    const card = document.getElementById('mc_' + m);
    if (inp) inp.checked = (m === ACTIVE_ENGINE_MODE);
    if (card) card.classList.toggle('active', m === ACTIVE_ENGINE_MODE);
  });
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
function _getEffectiveHubGpus() {
  if (!HUB_GPUS.length) return [];
  if (HUB_GPU_MODE === 'gpu1') return [HUB_GPUS[1] || HUB_GPUS[HUB_GPUS.length - 1]];
  if (HUB_GPU_MODE === 'gpu0') return [HUB_GPUS[0]];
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
  const overheadGb = (1.0 * numGpus) + extraBuf;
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
  if (capVram >= 2048) {
    [0.95, 0.80, 0.60, 0.40, 0.20].forEach(frac => {
      const c = Math.floor((capVram * frac) / 1024) * 1024;
      if (c >= 2048 && !vramTiers.includes(c)) vramTiers.push(c);
    });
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
    layers, kvHeads, headDim, modelGb, maxModelCtx, overheadGb, availVramGb, halfRamGb, availWithHalfRam,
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
  const useGpus = (HUB_GPU_MODE === 'smart' && m && m.auto_gpus === '1')
    ? [HUB_GPUS[1] || HUB_GPUS[HUB_GPUS.length - 1]].filter(Boolean)
    : _getEffectiveHubGpus();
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
      const vLabels = ['Cao nhat', 'Cao', 'Trung binh', 'Thap', 'Tiet kiem'];
      const vBtns = sp.vramTiers.length
        ? sp.vramTiers.map((c, i) => {
            const kvG = (c / 1024.0) * sp.cur.gbPer1k;
            return `<button type="button" class="bs" style="padding:3px 8px;font-size:11px;border:1px solid #22c55e;color:#4ade80;" onclick="_pickCtxPreset('${selCtxId}',${c})">${vLabels[i] || ('Muc '+(i+1))}: <b>${Math.round(c/1024)}K</b> (${c}) ~${(sp.modelGb+kvG+sp.overheadGb).toFixed(1)}G</button>`;
          }).join(' ')
        : '<span style="color:#f87171;">OOM VRAM (Model + Overhead vuot VRAM GPU — dung muc Tran RAM ben duoi)</span>';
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
        <div><b>Phan bo VRAM (${totalVram.toFixed(1)}G / ${numGpus} GPU):</b> Model <b>${sp.modelGb}G</b> (${mPct}%) | Overhead <b>${sp.overheadGb.toFixed(1)}G</b> (${oPct}%) | KV kha dung: <b style="color:${sp.availVramGb > 0 ? '#4ade80' : '#f87171'};">${sp.availVramGb.toFixed(2)}G</b> (${aPct}%) | <b>1/2 RAM trong:</b> <b style="color:#fde68a;">+${sp.halfRamGb.toFixed(1)}G</b></div>
        <div style="font-size:11.5px;color:#94a3b8;">Kien truc GGUF: ${sp.layers}L × ${sp.kvHeads} KV heads × ${sp.headDim} dim | Chi phi KV (${kvKey}): <b>${sp.cur.kbPerTok.toFixed(1)} KB/token</b> (${sp.cur.mbPer1k.toFixed(1)} MB/1K) | Max ly thuyet VRAM: <b>${sp.cur.maxVramTok.toLocaleString()} tok</b></div>
        <div style="margin-top:6px;"><b style="color:#4ade80;">5 muc Context cao nhat trong VRAM GPU (Bam de chon nhanh):</b><div class="row" style="gap:5px;margin-top:4px;flex-wrap:wrap;">${vBtns}</div></div>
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
function _effectiveGpuMode(selId) {
  const v = (document.getElementById(selId) || {}).value || 'smart';
  if (v === 'isolate') return selId === 'defGpuModeSel' ? ISO_GPU_DEF : ISO_GPU_MAIN;
  return (v === 'all' || v === 'smart') ? v : 'smart';
}
function _gpuModeLabelText(gm) {
  if (gm === 'all') return '2. Chia theo ti le VRAM card roi';
  if (/^gpu\d+$/.test(gm)) return `3. Co lap chi dung GPU ${gm.slice(3)}`;
  return '1. Tu dong (Mac dinh)';
}
function renderIsoGpuTabs(tabsId, isMain) {
  const box = document.getElementById(tabsId);
  if (!box) return;
  const gpus = (HUB_GPUS || []).filter(g => g.healthy !== false && (g.vram_total_mib || 0) > 0);
  const curIso = isMain ? ISO_GPU_MAIN : ISO_GPU_DEF;
  if (!gpus.length) { box.innerHTML = '<span style="font-size:11px;color:#94a3b8;">Chua co GPU</span>'; return; }
  if (!gpus.some((g, i) => ('gpu' + (g.index ?? i)) === curIso)) {
    const defIdx = gpus[gpus.length - 1].index ?? (gpus.length - 1);
    if (isMain) ISO_GPU_MAIN = 'gpu' + defIdx; else ISO_GPU_DEF = 'gpu' + defIdx;
  }
  const activeKey = isMain ? ISO_GPU_MAIN : ISO_GPU_DEF;
  box.innerHTML = gpus.map((g, i) => {
    const idx = g.index ?? i;
    const k = 'gpu' + idx;
    const act = k === activeKey ? ' active' : '';
    const shortBdf = String(g.bdf || '').replace(/^0000:/, '');
    return `<button type="button" class="iso-tab${act}" onclick="pickIsoGpu('${k}',${isMain})">GPU ${idx}${shortBdf ? ' (' + shortBdf + ')' : ''}</button>`;
  }).join('');
}
function pickIsoGpu(gpuKey, isMain) {
  if (isMain) {
    ISO_GPU_MAIN = gpuKey;
    renderIsoGpuTabs('gpuIsoTabs', true);
    const sm = document.getElementById('gpuModeSummary');
    if (sm) sm.innerText = _gpuModeLabelText(gpuKey);
    setGpuModeRemote(gpuKey);
  } else {
    ISO_GPU_DEF = gpuKey;
    renderIsoGpuTabs('defGpuIsoTabs', false);
    const sm = document.getElementById('defGpuModeSummary');
    if (sm) sm.innerText = _gpuModeLabelText(gpuKey);
    updateDefVramInfo();
  }
}
function onGpuModeSelectChange(selId, tabsId, isMain) {
  const sel = document.getElementById(selId);
  const tabs = document.getElementById(tabsId);
  const v = sel ? sel.value : 'smart';
  if (tabs) tabs.style.display = (v === 'isolate') ? 'flex' : 'none';
  if (v === 'isolate') renderIsoGpuTabs(tabsId, isMain);
  const eff = _effectiveGpuMode(selId);
  const sm = document.getElementById(isMain ? 'gpuModeSummary' : 'defGpuModeSummary');
  if (sm) sm.innerText = _gpuModeLabelText(eff);
  if (isMain) setGpuModeRemote(eff);
  else updateDefVramInfo();
}
function _syncGpuModeControl(selId, tabsId, gm, isMain) {
  const sel = document.getElementById(selId);
  const tabs = document.getElementById(tabsId);
  const norm = (!gm || gm === 'equal') ? 'smart' : gm;
  if (/^gpu\d+$/.test(norm)) {
    if (isMain) ISO_GPU_MAIN = norm; else ISO_GPU_DEF = norm;
    if (sel) sel.value = 'isolate';
    if (tabs) { tabs.style.display = 'flex'; renderIsoGpuTabs(tabsId, isMain); }
  } else {
    if (sel) sel.value = (norm === 'all') ? 'all' : 'smart';
    if (tabs) tabs.style.display = 'none';
  }
  const sm = document.getElementById(isMain ? 'gpuModeSummary' : 'defGpuModeSummary');
  if (sm) sm.innerText = _gpuModeLabelText(norm);
}
function updateHubVramInfo() { _renderVramPreview('modelSel', 'ctxSel', 'kvSel', 'hubVramInfo'); updatePcieBwNotice('pcieBwSel', 'pcieBwNotice'); syncInlineRulePicker('main'); HARNESS_LAST_INTERACT = 'selected'; updateHarnessGuide(LAST_UBUNTU_STATE); }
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
  b.innerText = online ? `UBUNTU ONLINE (${d.ubuntu.llama_status})` : 'UBUNTU OFFLINE';
  document.getElementById('ubInfo').innerText = online ? `IP Ubuntu: ${d.ubuntu.ip} | So card MI50: ${d.ubuntu.gpus.length}` : 'May Ubuntu chua ket noi len Web Hub.';
  const ai = d.ubuntu.active_info || {};
  HUB_ACTIVE_INFO = ai;
  const actCtxTag = ai.ctx_size ? ` | Context: ${ai.ctx_size} (${Math.round(ai.ctx_size/1024)}K)` : '';
  const actKvTag = ai.kv_type ? ` | KV: ${ai.kv_type}` : '';
  const actGpuTag = ai.hip_gpus ? ` | GPU: ${ai.hip_gpus}` : '';
  const actOptTag = `${ai.split_mode && ai.split_mode !== 'layer' ? ' | Split: ' + ai.split_mode : ''}${ai.cache_reuse ? ' | CacheReuse: ' + ai.cache_reuse : ''}`;
  document.getElementById('activeModel').innerText = d.ubuntu.active_model
    ? `${d.ubuntu.active_model} (${d.ubuntu.llama_status})${actCtxTag}${actKvTag}${actGpuTag}${actOptTag}`
    : 'Chua co model nao';
  if (d.ubuntu.llama_status === 'loading' && !IS_MODEL_LOADING) {
    const mObjL = (HUB_MODELS || []).find(x => d.ubuntu.active_model && x.name === d.ubuntu.active_model);
    PENDING_LOAD_MODEL = d.ubuntu.active_model || 'model';
    startLoadLock(d.ubuntu.active_model || 'Model', mObjL ? mObjL.size_gb : 12, mObjL ? mObjL.auto_est_vram_gb : 0);
  } else if ((PENDING_LOAD_MODEL || IS_MODEL_LOADING) && (d.ubuntu.llama_status === 'running' || d.ubuntu.llama_status === 'ready') && d.ubuntu.active_model) {
    const doneName = d.ubuntu.active_model;
    PENDING_LOAD_MODEL = '';
    finishLoadLock(true, 'DA LOAD XONG MO HINH!', `Model: ${doneName}${actCtxTag}${actKvTag}${actGpuTag}\nTrang thai: SAN SANG (${d.ubuntu.llama_status}) — ban co the bat dau chat hoac ket noi Harness ngay!`, false);
  } else if (IS_MODEL_LOADING && d.ubuntu.llama_status === 'stopped' && (Date.now() - LOAD_LOCK.t0) > 15000) {
    PENDING_LOAD_MODEL = '';
    finishLoadLock(true, 'KHONG NAP DUOC MO HINH', 'Server model da dung dot ngot trong luc nap. Hay xem muc Log ben duoi de biet chi tiet!', true);
  }
  const roM = document.getElementById('userReadonlyModel');
  if (roM) roM.innerText = d.ubuntu.active_model ? `Mo hinh dang chay: ${d.ubuntu.active_model} (${d.ubuntu.llama_status})${actCtxTag}` : 'Chua co mo hinh nao dang chay';
  HUB_GPUS = d.ubuntu.gpus || [];
  HUB_GPU_MODE = (d.ubuntu.gpu_mode && d.ubuntu.gpu_mode !== 'equal') ? d.ubuntu.gpu_mode : 'smart';
  if (GPU_MODE_SYNCED !== HUB_GPU_MODE) {
    _syncGpuModeControl('gpuModeSel', 'gpuIsoTabs', HUB_GPU_MODE, true);
    GPU_MODE_SYNCED = HUB_GPU_MODE;
  } else if ((document.getElementById('gpuModeSel') || {}).value === 'isolate') {
    renderIsoGpuTabs('gpuIsoTabs', true);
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
  try { syncHfSourcesUI(d.ubuntu.hf_sources || []); } catch (e) { console.error(e); }
  try { syncRulesSkillsUI(d.ubuntu.rules_skills || null, ms); } catch (e) { console.error(e); }
  try { renderLiveActivityBanner(d.ubuntu, usedVramGb); } catch (e) { console.error(e); }
  try { updateHarnessGuide(d.ubuntu); } catch (e) { console.error(e); }
  const sig = ms.map(m => `${m.path}:${m.auto_ctx||''}:${m.auto_ngl||''}:${m.auto_est_vram_gb||''}`).join('|');
  ['modelSel', 'defModelSel', 'delModelSel'].forEach(selId => {
    const sel = document.getElementById(selId);
    if (!sel) return;
    if (sel.dataset.sig !== sig && ms.length > 0) {
      const prev = sel.value;
      sel.dataset.sig = sig;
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
  const dmSig = `${dm.enabled ? 1 : 0}|${dm.model_path || ''}|${dm.ctx_size || 0}|${dm.kv_type || ''}|${dm.temperature ?? 1.0}|${dm.top_p ?? 0.95}|${dm.top_k ?? 64}|${dm.reasoning_effort || 'xhigh'}`;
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
    if (dcr && dm.cache_reuse !== undefined) dcr.value = String(dm.cache_reuse);
    if (dfa && dm.flash_attn !== undefined) {
      dfa.checked = !!dm.flash_attn;
      if (ldfa) { ldfa.innerText = dfa.checked ? 'BAT' : 'TAT'; ldfa.className = 'ios-st' + (dfa.checked ? ' on' : ''); }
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
  updateHubVramInfo();
  updateDefVramInfo();
  document.getElementById('cmdStatus').innerText = 'Dang luu che do GPU: ' + mode + '...';
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'set_gpu_mode', gpu_mode: mode})});
  const d = await r.json();
  document.getElementById('cmdStatus').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || JSON.stringify(d));
  refresh();
}
let IS_MODEL_LOADING = false;
let LOAD_LOCK = { t0: 0, estSec: 30, sizeGb: 0, estVramGb: 0, timer: null, pollTimer: null, pct: 0, name: '' };
function startLoadLock(modelName, sizeGb, estVramGb) {
  IS_MODEL_LOADING = true;
  const est = Math.max(12, Math.round((sizeGb || 12) * 2.1 + 8));
  LOAD_LOCK.t0 = Date.now();
  LOAD_LOCK.estSec = est;
  LOAD_LOCK.sizeGb = sizeGb || 0;
  LOAD_LOCK.estVramGb = estVramGb || ((sizeGb || 12) * 1.15);
  LOAD_LOCK.pct = 3;
  LOAD_LOCK.name = modelName || 'Model .gguf';
  const ov = document.getElementById('mi50LoadOverlay');
  const nm = document.getElementById('mi50LoadName');
  const fb = document.getElementById('mi50LoadForceBtn');
  if (nm) nm.innerText = LOAD_LOCK.name + (sizeGb ? ` (${sizeGb} GB)` : '');
  if (fb) fb.style.display = 'none';
  if (ov) ov.style.display = 'flex';
  if (LOAD_LOCK.timer) clearInterval(LOAD_LOCK.timer);
  if (LOAD_LOCK.pollTimer) clearInterval(LOAD_LOCK.pollTimer);
  LOAD_LOCK.timer = setInterval(tickLoadLock, 350);
  LOAD_LOCK.pollTimer = setInterval(() => { if (IS_MODEL_LOADING && !document.hidden) refresh(); }, 2500);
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
  const crVal = parseInt((document.getElementById('cacheReuseSel') || {}).value ?? '512', 10);
  const faEl = document.getElementById('faSel');
  const faVal = faEl ? (faEl.type === 'checkbox' ? faEl.checked : faEl.value !== '0') : true;
  document.getElementById('cmdStatus').innerText = 'Dang ngat model cu & nap model moi len MI50...';
  const tVal = parseFloat((document.getElementById('tempInp') || {}).value ?? '1.0');
  const pVal = parseFloat((document.getElementById('topPInp') || {}).value ?? '0.95');
  const kVal = parseInt((document.getElementById('topKInp') || {}).value ?? '64', 10);
  const rVal = ((document.getElementById('reasonSel') || {}).value || 'xhigh').trim();
  const pbwVal = ((document.getElementById('pcieBwSel') || {}).value || 'auto').trim();
  const payload = { type: 'start_model', model_path: mp, ctx_size: resolvedCtx, gpu_mode: gmVal, split_mode: smVal, cache_reuse: isNaN(crVal) ? 512 : crVal, flash_attn: faVal, engine_mode: ACTIVE_ENGINE_MODE, pcie_bw_mode: pbwVal, temperature: isNaN(tVal) ? 1.0 : tVal, top_p: isNaN(pVal) ? 0.95 : pVal, top_k: isNaN(kVal) ? 64 : kVal, reasoning_effort: rVal };
  if (kvVal) payload.kv_type = kvVal;
  const bn = (mp || '').split('/').pop();
  const mObj = (HUB_MODELS || []).find(x => x.path === mp);
  PENDING_LOAD_MODEL = bn;
  startLoadLock(bn, mObj ? mObj.size_gb : 12, mObj ? mObj.auto_est_vram_gb : 0);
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
  const r = await fetch('/api/hub/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({type:'stop_model'})});
  const d = await r.json();
  document.getElementById('cmdStatus').innerText = (d.ok ? '[OK] ' : '[LOI] ') + (d.message || JSON.stringify(d));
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
  const crVal = parseInt(((document.getElementById('defCacheReuseSel') || document.getElementById('cacheReuseSel') || {}).value ?? '512'), 10);
  const faEl = document.getElementById('defFaSel') || document.getElementById('faSel');
  const faVal = faEl ? (faEl.type === 'checkbox' ? faEl.checked : faEl.value !== '0') : true;
  const swDef = document.getElementById('defAutoSw');
  const wantEn = (typeof forceEnabled === 'boolean') ? forceEnabled : (swDef ? swDef.checked : true);
  const delayRaw = parseInt(((document.getElementById('defDelayInp') || {}).value ?? '30'), 10);
  const delaySec = isNaN(delayRaw) ? 30 : Math.max(0, Math.min(600, delayRaw));
  const dtVal = parseFloat((document.getElementById('defTempInp') || {}).value ?? '1.0');
  const dpVal = parseFloat((document.getElementById('defTopPInp') || {}).value ?? '0.95');
  const dkVal = parseInt((document.getElementById('defTopKInp') || {}).value ?? '64', 10);
  const drVal = ((document.getElementById('defReasonSel') || {}).value || 'xhigh').trim();
  const dpbwVal = ((document.getElementById('defPcieBwSel') || {}).value || 'auto').trim();
  const payload = { type: 'set_default_model', enabled: wantEn, boot_delay_sec: delaySec, model_path: mp, ctx_size: defResolvedCtx, kv_type: kvVal, gpu_mode: gmVal, split_mode: smVal, cache_reuse: isNaN(crVal) ? 512 : crVal, flash_attn: faVal, engine_mode: DEF_ENGINE_MODE, pcie_bw_mode: dpbwVal, temperature: isNaN(dtVal) ? 1.0 : dtVal, top_p: isNaN(dpVal) ? 0.95 : dpVal, top_k: isNaN(dkVal) ? 64 : dkVal, reasoning_effort: drVal };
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
