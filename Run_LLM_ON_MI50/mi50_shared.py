#!/usr/bin/env python3
"""
mi50_shared.py - Module dung chung (100% Python chuan) cho he thong MI50 AI Local:
  1. EncryptedAccountDB (ac.db): Ma hoa SHA-256 CTR + HMAC-SHA256 + PBKDF2-HMAC-SHA256.
     Xoa ac.db => khoi phuc trang thai mac dinh (bat buoc tao tai khoan & mat khau lan dau).
  2. LoginRateLimiter: Chong spam & brute-force dang nhap theo IP.
  3. PyTokenLedger: Quan ly danh sach API Key (.txt), bat buoc co Key moi dung duoc OpenAI API.
  4. validate_and_normalize_model_url / probe_model_download_url / download_model_worker:
     Kiem tra ky link, bat buoc duoi .gguf / .GGUF va xac nhan 'yes' truoc khi tai.
  5. safe_delete_model: Bat buoc an xoa >= 5 lan + nhap chinh xac 'Xac nhan xoa'.
  6. get_network_status / apply_network_config: Quan ly IP dong (DHCP mac dinh) & IP tinh (Static).
"""

import base64
import glob
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_ACDB_MAGIC = b"MI50ACDB1"
# Root entropy khong phai mat khau dang nhap; ket hop salt rieng tung file ac.db + HMAC xac thuc toan ven.
_ACDB_WRAP_SEED = b"mi50-rocm-local-account-vault-v1"


def default_acdb_path(base_dir: str = "") -> str:
    env_p = os.environ.get("MI50_AC_DB_FILE", "").strip()
    if env_p:
        return os.path.expanduser(env_p)
    if base_dir:
        return os.path.join(base_dir, "ac.db")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "ac.db")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    iters = 120000
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return f"pbkdf2_sha256${iters}${salt.hex()}${dk.hex()}"


def verify_password_hash(password: str, stored_hash: str) -> bool:
    try:
        alg, it_str, salt_hex, dk_hex = str(stored_hash or "").split("$", 3)
        if alg != "pbkdf2_sha256":
            return False
        iters = int(it_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _derive_acdb_keys(salt: bytes) -> tuple:
    master = hashlib.pbkdf2_hmac("sha256", _ACDB_WRAP_SEED, salt, 60000, dklen=64)
    return master[:32], master[32:]


def _xor_sha256_ctr(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        blk = hmac.new(enc_key, nonce + struct.pack(">I", counter), hashlib.sha256).digest()
        take = min(len(blk), len(data) - offset)
        for i in range(take):
            out[offset + i] = data[offset + i] ^ blk[i]
        offset += take
        counter += 1
    return bytes(out)


def encrypt_acdb_payload(obj: dict) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _derive_acdb_keys(salt)
    ct = _xor_sha256_ctr(enc_key, nonce, raw)
    tag = hmac.new(mac_key, _ACDB_MAGIC + salt + nonce + ct, hashlib.sha256).digest()
    blob = _ACDB_MAGIC + salt + nonce + tag + ct
    return base64.b64encode(blob) + b"\n"


def decrypt_acdb_payload(raw_bytes: bytes) -> dict:
    blob = base64.b64decode(raw_bytes.strip(), validate=True)
    header_len = len(_ACDB_MAGIC) + 16 + 16 + 32
    if len(blob) <= header_len or blob[: len(_ACDB_MAGIC)] != _ACDB_MAGIC:
        raise ValueError("Dinh dang ac.db khong hop le.")
    p = len(_ACDB_MAGIC)
    salt = blob[p : p + 16]
    nonce = blob[p + 16 : p + 32]
    tag = blob[p + 32 : p + 64]
    ct = blob[p + 64 :]
    enc_key, mac_key = _derive_acdb_keys(salt)
    exp_tag = hmac.new(mac_key, _ACDB_MAGIC + salt + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, exp_tag):
        raise ValueError("ac.db bi sai lech hoac khong dung chu ky xac thuc.")
    plain = _xor_sha256_ctr(enc_key, nonce, ct)
    obj = json.loads(plain.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("Noi dung ac.db khong hop le.")
    return obj


class EncryptedAccountDB:
    """Quan ly tai khoan quan tri ma hoa trong ac.db. Xoa ac.db => khoi phuc mac dinh."""

    def __init__(self, file_path: str = ""):
        self.file_path = os.path.expanduser(file_path) if file_path else default_acdb_path()
        self._lock = threading.Lock()

    def _read_locked(self):
        if not os.path.isfile(self.file_path):
            return None
        try:
            data = decrypt_acdb_payload(open(self.file_path, "rb").read())
            if not str(data.get("admin_user") or "").strip() or not str(data.get("admin_pass_hash") or "").strip():
                return None
            return data
        except Exception:
            return None

    def _write_locked(self, obj: dict):
        parent = os.path.dirname(os.path.abspath(self.file_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        enc = encrypt_acdb_payload(obj)
        tmp = f"{self.file_path}.tmp.{os.getpid()}"
        with open(tmp, "wb") as f:
            f.write(enc)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.file_path)

    def is_initialized(self) -> bool:
        with self._lock:
            return self._read_locked() is not None

    def get_admin_username(self) -> str:
        with self._lock:
            d = self._read_locked()
            return str(d.get("admin_user", "")) if d else ""

    def get_ubuntu_secret(self) -> tuple:
        with self._lock:
            d = self._read_locked()
            if not d:
                return "", ""
            return str(d.get("ubuntu_user", "ubuntu")), str(d.get("ubuntu_pass", ""))

    def setup_initial(self, username: str, password: str, confirm_password: str, ubuntu_pass: str = "") -> dict:
        u = str(username or "").strip()
        p1 = str(password or "")
        p2 = str(confirm_password or "")
        if len(u) < 3 or not re.match(r"^[a-zA-Z0-9._-]+$", u):
            raise ValueError("Ten tai khoan phai >= 3 ky tu (chi gom chu, so, ., _, -).")
        if len(p1) < 6:
            raise ValueError("Mat khau phai co it nhat 6 ky tu.")
        if p1 != p2:
            raise ValueError("2 lan nhap mat khau khong khop nhau!")
        with self._lock:
            if self._read_locked() is not None:
                raise ValueError("Tai khoan da duoc khoi tao trong ac.db. Hay dang nhap hoac xoa ac.db de dat lai.")
            ub_p = ubuntu_pass.strip() or ("ub_" + secrets.token_hex(12))
            obj = {
                "version": 1,
                "admin_user": u,
                "admin_pass_hash": hash_password(p1),
                "ubuntu_user": "ubuntu",
                "ubuntu_pass": ub_p,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._write_locked(obj)
            return {"admin_user": u, "created_at": obj["created_at"]}

    def verify_admin(self, username: str, password: str) -> bool:
        u = str(username or "").strip()
        p = str(password or "")
        with self._lock:
            d = self._read_locked()
            if not d:
                return False
            if not hmac.compare_digest(u.encode("utf-8"), str(d.get("admin_user", "")).encode("utf-8")):
                return False
            return verify_password_hash(p, str(d.get("admin_pass_hash", "")))

    def change_password(self, old_password: str, new_password: str, confirm_password: str):
        p1 = str(new_password or "")
        p2 = str(confirm_password or "")
        if len(p1) < 6:
            raise ValueError("Mat khau moi phai co it nhat 6 ky tu.")
        if p1 != p2:
            raise ValueError("Mat khau moi nhap 2 lan khong khop nhau!")
        with self._lock:
            d = self._read_locked()
            if not d:
                raise ValueError("Chua khoi tao tai khoan (thieu ac.db).")
            if not verify_password_hash(str(old_password or ""), str(d.get("admin_pass_hash", ""))):
                raise ValueError("Mat khau hien tai khong dung!")
            d["admin_pass_hash"] = hash_password(p1)
            d["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._write_locked(d)

    def reset_to_default(self):
        with self._lock:
            if os.path.isfile(self.file_path):
                os.remove(self.file_path)

    def export_b64(self) -> str:
        with self._lock:
            if not os.path.isfile(self.file_path):
                return ""
            return base64.b64encode(open(self.file_path, "rb").read()).decode("ascii")

    def import_b64(self, b64_data: str) -> bool:
        raw = base64.b64decode(b64_data.strip())
        # Verify decryption truoc khi ghi de
        obj = decrypt_acdb_payload(raw)
        if not obj.get("admin_user") or not obj.get("admin_pass_hash"):
            raise ValueError("ac.db khong hop le.")
        with self._lock:
            parent = os.path.dirname(os.path.abspath(self.file_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = f"{self.file_path}.tmp.{os.getpid()}"
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, self.file_path)
        return True


class LoginRateLimiter:
    """Chong spam dang nhap va brute-force theo IP (gioi han tan suat + khoa cap so nhan)."""

    def __init__(self, max_fails: int = 5, burst_window: float = 60.0, burst_max: int = 18):
        self.max_fails = max_fails
        self.burst_window = burst_window
        self.burst_max = burst_max
        self._lock = threading.Lock()
        self._records = {}

    def check_allowed(self, ip: str) -> tuple:
        now = time.time()
        with self._lock:
            rec = self._records.setdefault(ip, {"fails": 0, "strikes": 0, "locked_until": 0.0, "reqs": []})
            if now < rec["locked_until"]:
                wait_s = max(1, int(rec["locked_until"] - now))
                return False, wait_s, f"IP bi tam khoa chong spam ({wait_s}s). Vui long cho!"
            rec["reqs"] = [t for t in rec["reqs"] if now - t < self.burst_window]
            if len(rec["reqs"]) >= self.burst_max:
                return False, 60, "Gui yeu cau dang nhap qua nhanh! Thu lai sau 60s."
            rec["reqs"].append(now)
            return True, 0, ""

    def record_failure(self, ip: str) -> tuple:
        now = time.time()
        with self._lock:
            rec = self._records.setdefault(ip, {"fails": 0, "strikes": 0, "locked_until": 0.0, "reqs": []})
            rec["fails"] += 1
            if rec["fails"] >= self.max_fails:
                rec["fails"] = 0
                rec["strikes"] += 1
                durations = (60, 300, 900)
                lock_sec = durations[min(len(durations) - 1, rec["strikes"] - 1)]
                rec["locked_until"] = now + lock_sec
                return True, lock_sec
            return False, max(0, self.max_fails - rec["fails"])

    def record_success(self, ip: str):
        with self._lock:
            self._records.pop(ip, None)


def default_ledger_path() -> str:
    env_p = os.environ.get("MI50_TOKEN_LEDGER_FILE", "").strip()
    if env_p:
        return os.path.expanduser(env_p)
    return os.path.join(os.path.expanduser("~"), ".mi50_api_tokens.txt")


def _sanitize_field(val: str) -> str:
    return str(val or "").replace("|", "-").replace("\r", " ").replace("\n", " ").strip()


class PyTokenLedger:
    """Quan ly danh sach API Key con va so token da dung luu tai ~/.mi50_api_tokens.txt."""

    def __init__(self, path: str = ""):
        self.file_path = os.path.expanduser(path) if path else default_ledger_path()
        self._lock = threading.Lock()
        self._entries = {}
        self._order = []
        self._mtime_ns = -1
        self._size = -1
        self.load()

    def _stat_sig(self):
        try:
            st = os.stat(self.file_path)
            return (getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), st.st_size)
        except OSError:
            return (-1, -1)

    def _load_locked(self):
        self._entries = {}
        self._order = []
        sig = self._stat_sig()
        if sig[0] == -1:
            self._mtime_ns, self._size = sig
            return
        try:
            with open(self.file_path, "r", encoding="utf-8", errors="replace") as f:
                for raw in f:
                    ln = raw.strip()
                    if not ln or ln.startswith("#"):
                        continue
                    parts = ln.split("|")
                    if len(parts) < 8:
                        continue
                    k = _sanitize_field(parts[0])
                    if not k:
                        continue
                    note = _sanitize_field(parts[1])
                    in_t = int(parts[2].strip() or 0) if parts[2].strip().lstrip("-").isdigit() else 0
                    ca_t = int(parts[3].strip() or 0) if parts[3].strip().lstrip("-").isdigit() else 0
                    out_t = int(parts[4].strip() or 0) if parts[4].strip().lstrip("-").isdigit() else 0
                    lim_t = int(parts[6].strip() or 0) if parts[6].strip().lstrip("-").isdigit() else 0
                    st = parts[7].strip().lower()
                    upd = parts[8].strip() if len(parts) >= 9 else ""
                    self._entries[k] = {
                        "key": k,
                        "note": note,
                        "input_tokens": in_t,
                        "cache_tokens": ca_t,
                        "output_tokens": out_t,
                        "total_tokens": in_t + ca_t + out_t,
                        "token_limit": lim_t,
                        "enabled": st not in ("paused", "disabled", "0"),
                        "updated_at": upd,
                    }
                    self._order.append(k)
        except OSError:
            pass
        self._mtime_ns, self._size = self._stat_sig()

    def _sync_if_changed_locked(self):
        if self._stat_sig() != (self._mtime_ns, self._size):
            self._load_locked()

    def load(self):
        with self._lock:
            self._load_locked()

    def _format_text_locked(self) -> str:
        now_str = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        lines = [
            f"# MI50 API TOKEN LEDGER | Updated: {now_str}",
            "# API_KEY | TEN_GHI_CHU | INPUT_TOKEN | CACHE_TOKEN | OUTPUT_TOKEN | TONG_DA_DUNG | GIOI_HAN_TOKEN | TRANG_THAI | CAP_NHAT",
        ]
        for k in self._order:
            e = self._entries.get(k)
            if not e:
                continue
            st = "active" if e["enabled"] else "paused"
            lines.append(
                f"{e['key']} | {e['note']} | {e['input_tokens']} | {e['cache_tokens']} | "
                f"{e['output_tokens']} | {e['total_tokens']} | {e['token_limit']} | {st} | {e['updated_at']}"
            )
        return "\n".join(lines) + "\n"

    def _save_locked(self):
        parent = os.path.dirname(self.file_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        txt = self._format_text_locked()
        tmp = f"{self.file_path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(txt)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.file_path)
        self._mtime_ns, self._size = self._stat_sig()

    def export_text(self) -> str:
        with self._lock:
            self._sync_if_changed_locked()
            return self._format_text_locked()

    def get(self, key: str):
        k = (key or "").strip()
        if not k:
            return None
        with self._lock:
            self._sync_if_changed_locked()
            e = self._entries.get(k)
            return dict(e) if e else None

    def list_entries(self, only_key: str = "") -> list:
        with self._lock:
            self._sync_if_changed_locked()
            if only_key:
                e = self._entries.get(only_key)
                return [dict(e)] if e else []
            return [dict(self._entries[k]) for k in self._order if k in self._entries]

    def create(self, custom_key: str = "", note: str = "", token_limit: int = 0):
        with self._lock:
            self._sync_if_changed_locked()
            k = _sanitize_field(custom_key)
            if not k:
                k = "sk-mi50-" + secrets.token_hex(12)
            if k in self._entries:
                raise ValueError(f"API Key '{k}' da ton tai")
            n = _sanitize_field(note) or "Tai khoan con"
            lim = max(0, int(token_limit or 0))
            entry = {
                "key": k,
                "note": n,
                "input_tokens": 0,
                "cache_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "token_limit": lim,
                "enabled": True,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._entries[k] = entry
            self._order.append(k)
            self._save_locked()
            return dict(entry)

    def update(self, key: str, note=None, token_limit=None, enabled=None, reset_usage: bool = False):
        with self._lock:
            self._sync_if_changed_locked()
            k = (key or "").strip()
            e = self._entries.get(k)
            if not e:
                raise KeyError("Khong tim thay API Key")
            if note is not None:
                sn = _sanitize_field(note)
                if sn:
                    e["note"] = sn
            if token_limit is not None:
                e["token_limit"] = max(0, int(token_limit))
            if enabled is not None:
                e["enabled"] = bool(enabled)
            if reset_usage:
                e["input_tokens"] = e["cache_tokens"] = e["output_tokens"] = e["total_tokens"] = 0
            e["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._save_locked()
            return dict(e)

    def delete(self, key: str) -> bool:
        with self._lock:
            self._sync_if_changed_locked()
            k = (key or "").strip()
            if k not in self._entries:
                return False
            self._entries.pop(k, None)
            self._order = [x for x in self._order if x != k]
            self._save_locked()
            return True

    def check_allowed(self, key: str):
        if not key:
            return 401, "Bat buoc su dung API Key da khai bao trong Danh sach API Key (.txt)!"
        with self._lock:
            self._sync_if_changed_locked()
            e = self._entries.get(key)
            if not e:
                return 401, "API Key khong ton tai trong Danh sach API Key (.txt)!"
            if not e["enabled"]:
                return 403, f"API Key ({e['note']}) da bi tam khoa boi Admin."
            if e["token_limit"] > 0 and e["total_tokens"] >= e["token_limit"]:
                return 429, f"API Key ({e['note']}) da vuot gioi han {e['total_tokens']} / {e['token_limit']} token."
            return 0, ""

    def record_usage(self, key: str, in_tok: int = 0, cache_tok: int = 0, out_tok: int = 0):
        if not key or (in_tok <= 0 and cache_tok <= 0 and out_tok <= 0):
            return
        with self._lock:
            self._sync_if_changed_locked()
            e = self._entries.get(key)
            if not e:
                return
            e["input_tokens"] += max(0, int(in_tok))
            e["cache_tokens"] += max(0, int(cache_tok))
            e["output_tokens"] += max(0, int(out_tok))
            e["total_tokens"] = e["input_tokens"] + e["cache_tokens"] + e["output_tokens"]
            e["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._save_locked()


_GGML_TYPE_BLOCK = {
    0: (1, 4),      # F32
    1: (1, 2),      # F16
    2: (32, 18),    # Q4_0
    3: (32, 20),    # Q4_1
    6: (32, 22),    # Q5_0
    7: (32, 24),    # Q5_1
    8: (32, 34),    # Q8_0
    9: (32, 36),    # Q8_1
    10: (256, 84),  # Q2_K
    11: (256, 110), # Q3_K
    12: (256, 144), # Q4_K
    13: (256, 176), # Q5_K
    14: (256, 210), # Q6_K
    15: (256, 292), # Q8_K
    16: (256, 66),  # IQ2_XXS
    17: (256, 74),  # IQ2_XS
    18: (256, 98),  # IQ3_XXS
    19: (256, 50),  # IQ1_S
    20: (32, 18),   # IQ4_NL
    21: (256, 110), # IQ3_S
    22: (256, 82),  # IQ2_S
    23: (256, 136), # IQ4_XS
    24: (1, 1),     # I8
    25: (1, 2),     # I16
    26: (1, 4),     # I32
    27: (1, 8),     # I64
    28: (1, 8),     # F64
    29: (256, 56),  # IQ1_M
    30: (1, 2),     # BF16
    34: (256, 54),  # TQ1_0
    35: (256, 66),  # TQ2_0
}
_GGUF_INTEGRITY_CACHE = {}
_GGUF_INTEGRITY_LOCK = threading.Lock()


def _gguf_read_str(f):
    raw = f.read(8)
    if len(raw) < 8:
        raise ValueError("EOF khi doc do dai chuoi GGUF")
    n = struct.unpack("<Q", raw)[0]
    if n > 16 * 1024 * 1024:
        raise ValueError("Do dai chuoi GGUF bat thuong")
    data = f.read(n)
    if len(data) < n:
        raise ValueError("EOF khi doc chuoi GGUF")
    return data.decode("utf-8", errors="replace")


def _gguf_skip_val(f, vtype: int):
    sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    if vtype == 8:
        raw = f.read(8)
        if len(raw) < 8:
            raise ValueError("EOF khi doc metadata string")
        n = struct.unpack("<Q", raw)[0]
        f.seek(n, 1)
    elif vtype == 9:
        raw = f.read(12)
        if len(raw) < 12:
            raise ValueError("EOF khi doc metadata array")
        et, cnt = struct.unpack("<IQ", raw)
        if et in sizes:
            f.seek(sizes[et] * cnt, 1)
        else:
            for _ in range(cnt):
                _gguf_skip_val(f, et)
    elif vtype in sizes:
        f.seek(sizes[vtype], 1)
    else:
        raise ValueError(f"Loai metadata GGUF khong ho tro: {vtype}")


def validate_gguf_integrity(path: str) -> dict:
    """Kiem tra nhanh header + ranh gioi tensor GGUF (cache theo realpath/size/mtime)."""
    if not path or not os.path.isfile(path):
        return {"ok": False, "reason": "File khong ton tai (hoac symlink bi dut)", "size_bytes": 0, "required_bytes": 0}
    try:
        realp = os.path.realpath(path)
        st = os.stat(realp)
    except OSError as e:
        return {"ok": False, "reason": f"Khong doc duoc thong tin file: {e}", "size_bytes": 0, "required_bytes": 0}

    key = (realp, st.st_size, st.st_mtime_ns)
    with _GGUF_INTEGRITY_LOCK:
        cached = _GGUF_INTEGRITY_CACHE.get(key)
        if cached is not None:
            return dict(cached)

    fsize = st.st_size
    if fsize < 24:
        res = {"ok": False, "reason": "File GGUF qua nho (< 24 byte)", "size_bytes": fsize, "required_bytes": 0}
    else:
        try:
            with open(realp, "rb") as f:
                magic = f.read(4)
                if magic != b"GGUF":
                    raise ValueError("Header khong phai GGUF")
                ver, tc, kvc = struct.unpack("<IQQ", f.read(20))
                if ver < 2 or ver > 4 or tc > 200000 or kvc > 50000:
                    raise ValueError(f"Header GGUF bat thuong (ver={ver}, tensors={tc}, kv={kvc})")
                align = 32
                for _ in range(kvc):
                    k = _gguf_read_str(f)
                    vt_raw = f.read(4)
                    if len(vt_raw) < 4:
                        raise ValueError("EOF khi doc loai metadata")
                    vt = struct.unpack("<I", vt_raw)[0]
                    if k == "general.alignment" and vt == 4:
                        align = max(1, struct.unpack("<I", f.read(4))[0])
                    else:
                        _gguf_skip_val(f, vt)
                tensors = []
                for _ in range(tc):
                    tname = _gguf_read_str(f)
                    nd_raw = f.read(4)
                    if len(nd_raw) < 4:
                        raise ValueError("EOF khi doc so chieu tensor")
                    nd = struct.unpack("<I", nd_raw)[0]
                    if nd > 16:
                        raise ValueError(f"Tensor '{tname}' co so chieu bat thuong ({nd})")
                    dims = struct.unpack(f"<{nd}Q", f.read(8 * nd))
                    tt_off = f.read(12)
                    if len(tt_off) < 12:
                        raise ValueError("EOF khi doc offset tensor")
                    ttype, offset = struct.unpack("<IQ", tt_off)
                    numel = 1
                    for d in dims:
                        numel *= d
                    blk = _GGML_TYPE_BLOCK.get(ttype)
                    nbytes = ((numel // blk[0]) * blk[1]) if blk else 0
                    tensors.append((tname, offset, nbytes))
                pos = f.tell()
                data_start = ((pos + align - 1) // align) * align
                max_end = data_start
                bad_name = ""
                for tname, offset, nbytes in tensors:
                    end = data_start + offset + nbytes
                    if end > max_end:
                        max_end = end
                    if end > fsize and not bad_name:
                        bad_name = tname
                if bad_name or max_end > fsize:
                    have_gb = fsize / (1024 ** 3)
                    need_gb = max_end / (1024 ** 3)
                    res = {
                        "ok": False,
                        "reason": f"File bi cut/thieu du lieu ({have_gb:.2f}/{need_gb:.2f} GiB, tensor '{bad_name}' vuot kich thuoc file)",
                        "size_bytes": fsize,
                        "required_bytes": max_end,
                    }
                else:
                    res = {"ok": True, "reason": "OK", "size_bytes": fsize, "required_bytes": max_end}
        except Exception as e:
            res = {"ok": False, "reason": f"Loi kiem tra GGUF: {e}", "size_bytes": fsize, "required_bytes": 0}

    with _GGUF_INTEGRITY_LOCK:
        if len(_GGUF_INTEGRITY_CACHE) > 256:
            _GGUF_INTEGRITY_CACHE.clear()
        _GGUF_INTEGRITY_CACHE[key] = res
    return dict(res)


def extract_hf_repo_from_url(raw_url: str) -> tuple:
    """Tach (repo_id, rfilename) tu link tai HuggingFace /resolve/.../*.gguf."""
    u = str(raw_url or "").strip().split("?")[0].split("#")[0]
    m = re.match(r"^https?://(?:www\.)?huggingface\.co/([^/]+/[^/]+)/(?:resolve|blob)/[^/]+/(.+)$", u, re.IGNORECASE)
    if not m:
        return "", ""
    return m.group(1), urllib.parse.unquote(m.group(2))


def normalize_model_download_url(raw_url: str, custom_filename: str = "") -> tuple:
    """
    Chuan hoa & KIEM TRA NGHIEM NGAT link tai model:
    - Bat buoc link phai ket thuc bang .gguf hoac .GGUF (sau khi bo ?query/#frag).
    - Tu dong chuyen huggingface.co/.../blob/... -> /resolve/..., hf://..., modelscope /file/view/.
    - Neu dat custom_filename cung bat buoc ket thuc bang .gguf hoac .GGUF.
    """
    u = str(raw_url or "").strip()
    if not u:
        raise ValueError("Link tai model dang trong.")

    if u.startswith("hf://"):
        parts = [p for p in u[5:].split("/") if p]
        if len(parts) < 3:
            raise ValueError("Link hf:// can co dang hf://org/repo/file.gguf")
        u = f"https://huggingface.co/{parts[0]}/{parts[1]}/resolve/main/{'/'.join(parts[2:])}"

    parsed = urllib.parse.urlsplit(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Link phai bat dau bang http:// hoac https:// (hoac hf://).")

    host = parsed.netloc.lower()
    path = parsed.path

    if "huggingface.co" in host or host == "hf.co" or host.endswith(".hf.co"):
        if host == "hf.co":
            host = "huggingface.co"
        path = re.sub(r"^/([^/]+/[^/]+)/blob/([^/]+)/(.*)$", r"/\1/resolve/\2/\3", path)
        path = re.sub(r"^/([^/]+/[^/]+)/raw/([^/]+)/(.*)$", r"/\1/resolve/\2/\3", path)

    if "modelscope.cn" in host:
        path = re.sub(r"^/models/([^/]+/[^/]+)/file/view/([^/]+)/(.*)$", r"/models/\1/resolve/\2/\3", path)

    url_base = urllib.parse.unquote(path).rstrip("/")
    if not (url_base.endswith(".gguf") or url_base.endswith(".GGUF")):
        raise ValueError("Link tai bat buoc phai tro truc tiep toi file duoi .gguf hoac .GGUF!")

    clean_url = urllib.parse.urlunsplit((parsed.scheme, host, path, parsed.query, ""))

    raw_fn = urllib.parse.unquote(custom_filename or "").strip()
    if raw_fn:
        fname = os.path.basename(raw_fn)
        if not (fname.endswith(".gguf") or fname.endswith(".GGUF")):
            raise ValueError("Ten file tuy chon bat buoc phai co duoi .gguf hoac .GGUF!")
    else:
        fname = os.path.basename(url_base)

    fname = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", fname).strip(" .")
    if not fname or not (fname.endswith(".gguf") or fname.endswith(".GGUF")):
        raise ValueError("Ten file tai ve khong hop le (phai la .gguf/.GGUF).")

    return clean_url, fname


def probe_model_download_url(dl_url: str, hf_token: str = "") -> tuple:
    """Kiem tra truoc link co ton tai, Content-Type hop le, va khong tra HTML loi hay khong."""
    headers = {"User-Agent": "MI50-ModelDownloader/1.0", "Range": "bytes=0-3"}
    tok = (hf_token or os.environ.get("HF_TOKEN", "")).strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(dl_url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=20) as resp:
        status = getattr(resp, "status", 200)
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype:
            raise ValueError("Link tra ve trang web HTML thay vi file .gguf/.GGUF (kiem tra lai link hoac HF Token).")
        first4 = resp.read(4)
        if len(first4) == 4 and first4 != b"GGUF":
            raise ValueError("4 byte dau tien cua file khong phai GGUF (file khong hop le).")
        cr = resp.headers.get("Content-Range") or ""
        tot_bytes = 0
        if "/" in cr:
            tail = cr.rsplit("/", 1)[-1]
            if tail.isdigit():
                tot_bytes = int(tail)
        if tot_bytes == 0:
            cl = resp.headers.get("Content-Length") or ""
            if cl.isdigit() and status == 200:
                tot_bytes = int(cl)
        return True, tot_bytes


DOWNLOAD_PAUSE_EVENT = threading.Event()


def download_model_worker(
    raw_url: str,
    target_dir: str,
    state: dict,
    state_lock=None,
    custom_filename: str = "",
    hf_token: str = "",
    on_complete=None,
    confirm_text: str = "",
):
    """Worker tai file .gguf/.GGUF voi kiem tra link + xac nhan 'yes' + GGUF magic header + tam dung an toan (fsync)."""
    def _upd(**kwargs):
        if state_lock:
            with state_lock:
                state.update(kwargs)
        else:
            state.update(kwargs)

    DOWNLOAD_PAUSE_EVENT.clear()
    part_path = ""
    paused_cleanly = False
    try:
        if str(confirm_text or "").strip().lower() != "yes":
            raise ValueError("Chua nhap xac nhan 'yes' truoc khi tai model.")
        dl_url, fname = normalize_model_download_url(raw_url, custom_filename=custom_filename)
        _upd(running=True, pct=0.0, filename=fname, message=f"Dang kiem tra link & dinh dang GGUF cho {fname}...")
        probe_model_download_url(dl_url, hf_token=hf_token)

        os.makedirs(target_dir, exist_ok=True)
        dest_path = os.path.join(target_dir, fname)
        part_path = dest_path + ".part"

        existing = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
        headers = {"User-Agent": "MI50-ModelDownloader/1.0"}
        tok = (hf_token or os.environ.get("HF_TOKEN", "")).strip()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"

        _upd(
            running=True,
            pct=0.0,
            downloaded_mb=round(existing / (1024 * 1024), 1),
            total_mb=0.0,
            filename=fname,
            dest=dest_path,
            message=f"Link hop le! Dang ket noi tai {fname}...",
        )

        req = urllib.request.Request(dl_url, headers=headers)
        with urllib.request.urlopen(req, timeout=45) as resp:
            status = getattr(resp, "status", 200)
            mode = "ab" if (status == 206 and existing > 0) else "wb"
            done_bytes = existing if mode == "ab" else 0
            clen = resp.headers.get("Content-Length")
            total_bytes = (done_bytes + int(clen)) if (clen and clen.isdigit()) else 0
            total_mb = round(total_bytes / (1024 * 1024), 1) if total_bytes > 0 else 0.0

            t_start = time.time()
            last_report = 0.0
            checked_magic = (mode == "ab" and existing >= 4)
            if checked_magic:
                with open(part_path, "rb") as chk:
                    if chk.read(4) != b"GGUF":
                        mode, done_bytes, checked_magic = "wb", 0, False

            last_fsync = done_bytes
            with open(part_path, mode) as out_f:
                while True:
                    if DOWNLOAD_PAUSE_EVENT.is_set():
                        out_f.flush()
                        try:
                            os.fsync(out_f.fileno())
                        except OSError:
                            pass
                        paused_cleanly = True
                        dl_mb = round(done_bytes / (1024 * 1024), 1)
                        pct = round((done_bytes * 100.0 / total_bytes), 1) if total_bytes > 0 else 0.0
                        _upd(
                            running=False,
                            pct=pct,
                            downloaded_mb=dl_mb,
                            total_mb=total_mb,
                            message=f"[TAM DUNG AN TOAN] Da luu nguyen ven {fname} ({pct:.1f}% - {dl_mb}/{total_mb} MB). Bam 'Tai tiep' de noi tiep!",
                        )
                        return "paused"
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    if not checked_magic:
                        if len(chunk) >= 4:
                            if chunk[:4] != b"GGUF":
                                raise ValueError("Noi dung tai ve khong dung dinh dang GGUF.")
                            checked_magic = True
                    out_f.write(chunk)
                    done_bytes += len(chunk)
                    if done_bytes - last_fsync >= 16 * 1024 * 1024:
                        out_f.flush()
                        try:
                            os.fsync(out_f.fileno())
                        except OSError:
                            pass
                        last_fsync = done_bytes
                    now = time.time()
                    if now - last_report >= 0.8:
                        elapsed = max(0.1, now - t_start)
                        dl_mb = round(done_bytes / (1024 * 1024), 1)
                        pct = round((done_bytes * 100.0 / total_bytes), 1) if total_bytes > 0 else 0.0
                        pct_txt = f"{pct:.1f}% ({dl_mb}/{total_mb} MB)" if total_bytes > 0 else f"{dl_mb} MB"
                        spd = round(((done_bytes - (existing if mode == "ab" else 0)) / (1024 * 1024)) / elapsed, 1)
                        _upd(
                            pct=pct,
                            downloaded_mb=dl_mb,
                            total_mb=total_mb,
                            message=f"Dang tai {fname}: {pct_txt} (~{max(0.0, spd):.1f} MB/s)...",
                        )
                        last_report = now
                out_f.flush()
                try:
                    os.fsync(out_f.fileno())
                except OSError:
                    pass

        if os.path.getsize(part_path) < 4:
            raise ValueError("File tai ve rong (0 byte).")
        if total_bytes > 0 and done_bytes < total_bytes:
            have_gb = round(done_bytes / (1024 ** 3), 2)
            need_gb = round(total_bytes / (1024 ** 3), 2)
            raise ValueError(f"Ket noi bi ngat giua chung ({have_gb}/{need_gb} GiB). Da giu nguyen file .part de bam 'Tai tiep'!")
        gguf_chk = validate_gguf_integrity(part_path)
        if not gguf_chk.get("ok"):
            raise ValueError(f"File tai ve chua day du/bi loi ({gguf_chk.get('reason', 'GGUF loi')}). Da giu nguyen file .part de tai tiep!")
        os.replace(part_path, dest_path)
        size_gb = round(os.path.getsize(dest_path) / (1024 ** 3), 2)
        _upd(
            running=False,
            pct=100.0,
            downloaded_mb=round(os.path.getsize(dest_path) / (1024 * 1024), 1),
            total_mb=round(os.path.getsize(dest_path) / (1024 * 1024), 1),
            message=f"[OK] Tai xong {fname} ({size_gb} GB) vao {target_dir}! Danh sach model da duoc cap nhat.",
        )
    except urllib.error.HTTPError as he:
        try:
            if part_path and os.path.isfile(part_path) and os.path.getsize(part_path) < 65536:
                os.remove(part_path)
        except OSError:
            pass
        hint = " (Can HF Token hoac repo bi gioi han)" if he.code in (401, 403) else (" (Khong tim thay file)" if he.code == 404 else "")
        _upd(running=False, pct=0.0, message=f"[LOI] HTTP {he.code}{hint}: {he.reason}")
    except Exception as ex:
        try:
            if part_path and os.path.isfile(part_path) and os.path.getsize(part_path) < 65536:
                os.remove(part_path)
        except OSError:
            pass
        _upd(running=False, pct=0.0, message=f"[LOI] Tai model that bai: {ex}")
    finally:
        if callable(on_complete):
            try:
                on_complete()
            except Exception:
                pass


def safe_delete_model(model_path: str, allowed_dirs: list, click_count: int, confirm_text: str) -> dict:
    """Xoa an toan file .gguf/.GGUF sau khi an nut xoa >= 5 lan va nhap chinh xac 'Xac nhan xoa'."""
    if int(click_count or 0) < 5:
        return {"ok": False, "message": f"Can an nut xoa du 5 lan (hien tai: {int(click_count or 0)}/5)!"}
    if str(confirm_text or "").strip() != "Xac nhan xoa":
        return {"ok": False, "message": "Phai nhap chinh xac chuoi 'Xac nhan xoa' moi duoc xoa!"}

    raw_mp = os.path.expanduser(str(model_path or "").strip())
    if not raw_mp:
        return {"ok": False, "message": "Chua chon file model can xoa."}
    real_mp = os.path.realpath(raw_mp)
    if not (real_mp.endswith(".gguf") or real_mp.endswith(".GGUF")):
        return {"ok": False, "message": "Chi cho phep xoa file co duoi .gguf / .GGUF."}

    allowed_real = [os.path.realpath(os.path.expanduser(d)) for d in (allowed_dirs or []) if str(d or "").strip()]
    in_allowed = any(
        real_mp == d or real_mp.startswith(d.rstrip(os.sep) + os.sep)
        for d in allowed_real
    )
    if not in_allowed:
        return {"ok": False, "message": "Tu choi xoa: file nam ngoai cac thu muc model cho phep."}
    if not os.path.isfile(real_mp):
        return {"ok": False, "message": f"Khong tim thay file model: {raw_mp}"}

    deleted = []
    fn = os.path.basename(real_mp)
    parent = os.path.dirname(real_mp)
    m_sh = re.match(r"^(.*)-(\d{5})-of-(\d{5})\.(gguf|GGUF)$", fn)
    if m_sh:
        prefix, _, total_s, _ = m_sh.groups()
        for item in sorted(os.listdir(parent)):
            if re.match(rf"^{re.escape(prefix)}-\d{{5}}-of-{re.escape(total_s)}\.(gguf|GGUF)$", item):
                cand = os.path.realpath(os.path.join(parent, item))
                if os.path.isfile(cand):
                    os.remove(cand)
                    deleted.append(item)
    else:
        os.remove(real_mp)
        deleted.append(fn)

    return {"ok": True, "deleted": deleted, "message": f"Da xoa vinh vien {len(deleted)} file: {', '.join(deleted)}"}


def _detect_primary_iface_and_ip() -> tuple:
    iface = ""
    ip = ""
    cidr = ""
    gw = ""
    try:
        out = subprocess.check_output(["ip", "-o", "-4", "route", "show", "default"], text=True, stderr=subprocess.DEVNULL).strip()
        for ln in out.splitlines():
            ps = ln.split()
            if "via" in ps and "dev" in ps:
                gw = ps[ps.index("via") + 1]
                iface = ps[ps.index("dev") + 1]
                break
    except Exception:
        pass
    if not iface:
        try:
            out = subprocess.check_output(["ip", "-o", "-4", "addr", "show", "scope", "global"], text=True, stderr=subprocess.DEVNULL).strip()
            for ln in out.splitlines():
                ps = ln.split()
                if len(ps) >= 4 and not ps[1].startswith("lo"):
                    iface = ps[1]
                    cidr = ps[3]
                    ip = cidr.split("/")[0]
                    break
        except Exception:
            pass
    if iface and not cidr:
        try:
            out = subprocess.check_output(["ip", "-o", "-4", "addr", "show", "dev", iface], text=True, stderr=subprocess.DEVNULL).strip()
            for ln in out.splitlines():
                ps = ln.split()
                if len(ps) >= 4 and "inet" in ps:
                    cidr = ps[ps.index("inet") + 1]
                    ip = cidr.split("/")[0]
                    break
        except Exception:
            pass
    return iface, ip, cidr, gw


def get_network_status() -> dict:
    """Doc trang thai IP hien tai (DHCP mac dinh hay IP tinh /etc/netplan/99-mi50-static.yaml)."""
    iface, ip, cidr, gw = _detect_primary_iface_and_ip()
    static_file = "/etc/netplan/99-mi50-static.yaml"
    mode = "dhcp"
    dns = "8.8.8.8,1.1.1.1"
    cfg_cidr = cidr or ""
    cfg_gw = gw or ""
    if os.path.isfile(static_file):
        mode = "static"
        try:
            raw = open(static_file, "r", encoding="utf-8").read()
            m_addr = re.search(r"-\s*([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+)", raw)
            m_gw = re.search(r"(?:via|gateway4):\s*([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)", raw)
            if m_addr:
                cfg_cidr = m_addr.group(1)
            if m_gw:
                cfg_gw = m_gw.group(1)
        except Exception:
            pass
    return {
        "mode": mode,
        "iface": iface or "eth0",
        "current_ip": ip,
        "cidr": cfg_cidr,
        "gateway": cfg_gw,
        "dns": dns,
    }


def apply_network_config(mode: str, ip_cidr: str = "", gateway: str = "", dns: str = "8.8.8.8,1.1.1.1", iface: str = "", sudo_pw: str = "") -> dict:
    """Dat IP tinh (static) hoac khoi phuc IP dong (dhcp) qua netplan tren Ubuntu."""
    m = str(mode or "dhcp").strip().lower()
    cur = get_network_status()
    target_iface = re.sub(r"[^a-zA-Z0-9._-]", "", (iface or cur["iface"] or "").strip())
    if not target_iface:
        return {"ok": False, "message": "Khong xac dinh duoc card mang (interface)."}

    def _sudo_bash(cmd: str):
        if sudo_pw:
            p = subprocess.run(["sudo", "-S", "bash", "-c", cmd], input=sudo_pw + "\n", text=True, capture_output=True, timeout=20)
        else:
            p = subprocess.run(["sudo", "-n", "bash", "-c", cmd], text=True, capture_output=True, timeout=20)
        return p.returncode, p.stdout, p.stderr

    backup_dir = os.path.expanduser("~/mi50_netplan_backup")
    os.makedirs(backup_dir, exist_ok=True)
    static_file = "/etc/netplan/99-mi50-static.yaml"

    if m == "dhcp":
        cmd = (
            f"cp -n /etc/netplan/*.yaml '{backup_dir}/' 2>/dev/null || true; "
            f"rm -f {static_file}; "
            "netplan apply"
        )
        rc, _, err = _sudo_bash(cmd)
        if rc != 0:
            return {"ok": False, "message": f"Loi chuyen ve IP dong (DHCP): {err.strip() or 'Can quyen sudo'}"}
        return {"ok": True, "message": f"Da khoi phuc {target_iface} ve IP Dong (DHCP Auto)!", "network": get_network_status()}

    if m != "static":
        return {"ok": False, "message": "Che do mang chi ho tro 'dhcp' hoac 'static'."}

    c_str = str(ip_cidr or "").strip()
    if "/" not in c_str:
        c_str = c_str + "/24" if c_str else ""
    try:
        iface_net = ipaddress.IPv4Interface(c_str)
        if iface_net.network.prefixlen < 8 or iface_net.network.prefixlen > 30:
            raise ValueError("Subnet mask phai tu /8 den /30 (vd: /24).")
    except Exception as ex:
        return {"ok": False, "message": f"IP tinh khong hop le (vi du dung 192.168.1.50/24): {ex}"}

    gw_str = str(gateway or "").strip()
    try:
        gw_addr = ipaddress.IPv4Address(gw_str)
    except Exception:
        return {"ok": False, "message": "Gateway khong hop le (vi du: 192.168.1.1)."}

    dns_list = []
    for d in str(dns or "8.8.8.8,1.1.1.1").split(","):
        ds = d.strip()
        if not ds:
            continue
        try:
            dns_list.append(str(ipaddress.IPv4Address(ds)))
        except Exception:
            return {"ok": False, "message": f"DNS '{ds}' khong hop le."}
    if not dns_list:
        dns_list = ["8.8.8.8", "1.1.1.1"]

    renderer = "NetworkManager" if glob.glob("/etc/netplan/*NetworkManager*") or subprocess.run(["pgrep", "-x", "NetworkManager"], stdout=subprocess.DEVNULL).returncode == 0 else "networkd"
    yaml_body = (
        "network:\n"
        "  version: 2\n"
        f"  renderer: {renderer}\n"
        "  ethernets:\n"
        f"    {target_iface}:\n"
        "      dhcp4: false\n"
        f"      addresses: [{iface_net}]\n"
        "      routes:\n"
        "        - to: default\n"
        f"          via: {gw_addr}\n"
        "      nameservers:\n"
        f"        addresses: [{', '.join(dns_list)}]\n"
    )
    b64_yaml = base64.b64encode(yaml_body.encode("utf-8")).decode("ascii")
    cmd = (
        f"cp -n /etc/netplan/*.yaml '{backup_dir}/' 2>/dev/null || true; "
        f"printf '%s' '{b64_yaml}' | base64 -d > {static_file} && chmod 600 {static_file} && netplan apply"
    )
    rc, _, err = _sudo_bash(cmd)
    if rc != 0:
        return {"ok": False, "message": f"Loi dat IP tinh: {err.strip() or 'Can quyen sudo'}"}
    return {
        "ok": True,
        "message": f"Da dat IP Tinh {iface_net} (GW {gw_addr}) cho {target_iface}! Hay truy cap lai bang IP moi.",
        "network": get_network_status(),
    }


PUBLIC_URL_FILE = os.path.join(os.path.expanduser("~"), ".mi50_public_url.txt")


def parse_cf_tunnel_input(cmd_or_token: str, public_domain: str = "") -> tuple:
    """Trich xuat Cloudflare Tunnel token (Step 2 service install, Step 3 --token, hoac raw token) va ten mien viet lien."""
    raw = str(cmd_or_token or "").strip()
    dom = str(public_domain or "").strip()
    if dom:
        dom = re.sub(r"^https?://", "", dom, flags=re.IGNORECASE).split("/")[0].strip().lower()
        if any(ch.isspace() for ch in dom) or not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", dom):
            raise ValueError("Ten mien cong khai phai viet lien khong dau cach (vd: llm.example.net).")
    if not raw:
        return "", dom
    tok = ""
    m_ey = re.search(r"\b(eyJ[a-zA-Z0-9_=-]{16,})\b", raw)
    if m_ey:
        tok = m_ey.group(1)
    else:
        m_flag = re.search(r"--token(?:=|\s+)[\"']?([a-zA-Z0-9_=-]{20,})[\"']?", raw)
        if m_flag:
            tok = m_flag.group(1)
        else:
            parts = [x.strip("\"'") for x in raw.split() if x.strip()]
            if len(parts) == 1 and re.match(r"^[a-zA-Z0-9_=-]{20,}$", parts[0]):
                tok = parts[0]
            else:
                for i, p in enumerate(parts):
                    if p == "install" and i + 1 < len(parts) and re.match(r"^[a-zA-Z0-9_=-]{20,}$", parts[i + 1]):
                        tok = parts[i + 1]
                        break
    if not tok:
        if "pkg.cloudflare.com" in raw or "apt-get install cloudflared" in raw:
            raise ValueError("Ban moi dan Buoc 1 (Install cloudflared). Hay dan them lenh Buoc 2 ('sudo cloudflared service install ...') hoac Buoc 3 ('cloudflared tunnel run --token ...')!")
        raise ValueError("Khong tim thay Cloudflare Tunnel Token hop le (dan lenh Buoc 2 'sudo cloudflared service install ...', Buoc 3 'cloudflared tunnel run --token ...' hoac token).")
    return tok, dom


def get_cloudflare_status() -> dict:
    """Lay trang thai dich vu/tien trinh cloudflared & ten mien cong khai da luu (~/.mi50_public_url.txt)."""
    pub = ""
    if os.path.isfile(PUBLIC_URL_FILE):
        try:
            pub = open(PUBLIC_URL_FILE, "r", encoding="utf-8").read().strip()
        except Exception:
            pass
    active = False
    installed = False
    try:
        installed = subprocess.run(["which", "cloudflared"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        r = subprocess.run(["systemctl", "is-active", "cloudflared.service"], capture_output=True, text=True, check=False)
        active = r.stdout.strip() == "active"
        if not active:
            rp = subprocess.run(["pgrep", "-x", "cloudflared"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            active = rp.returncode == 0
    except Exception:
        pass
    return {"installed": installed, "active": active, "public_url": pub}


def apply_cloudflare_config(action: str, cmd_or_token: str = "", public_domain: str = "", sudo_pw: str = "", click_count: int = 0, confirm_text: str = "", run_mode: str = "service") -> dict:
    """Cai dat (Buoc 1 APT + Buoc 2 Service / Buoc 3 Manual), bo qua hoac xoa trang (5 lan + 'yes') Cloudflare Tunnel."""
    act = str(action or "setup").strip().lower()
    rmode = str(run_mode or "service").strip().lower()
    if rmode not in ("service", "manual"):
        rmode = "service"

    def _run_su(bash_cmd: str):
        if os.geteuid() == 0 if hasattr(os, "geteuid") else False:
            return subprocess.run(["bash", "-c", bash_cmd], capture_output=True, text=True, check=False)
        if sudo_pw:
            p = subprocess.run(["sudo", "-S", "-p", "", "bash", "-c", bash_cmd], input=sudo_pw + "\n", capture_output=True, text=True, check=False)
            return p
        return subprocess.run(["sudo", "-n", "bash", "-c", bash_cmd], capture_output=True, text=True, check=False)

    if act == "wipe":
        if int(click_count or 0) < 5 or str(confirm_text or "").strip().lower() != "yes":
            return {"ok": False, "message": "Bat buoc bam Xoa trang du 5 lan (5/5) va nhap chinh xac 'yes' de xoa cai dat Cloudflare!"}
        wipe_sh = """
systemctl stop cloudflared.service mi50-cloudflared.service 2>/dev/null || true
systemctl disable cloudflared.service mi50-cloudflared.service 2>/dev/null || true
cloudflared service uninstall >/dev/null 2>&1 || true
pkill -9 -x cloudflared 2>/dev/null || true
rm -rf /etc/systemd/system/cloudflared.service.d /etc/systemd/system/cloudflared.service /etc/systemd/system/mi50-cloudflared.service /etc/cloudflared /etc/apt/sources.list.d/cloudflared.list /usr/share/keyrings/cloudflare-main.gpg 2>/dev/null || true
systemctl daemon-reload 2>/dev/null || true
"""
        _run_su(wipe_sh)
        for p in (
            PUBLIC_URL_FILE,
            os.path.join(os.path.expanduser("~"), "mi50_cloudflared_run.sh"),
            os.path.join(os.path.expanduser("~"), "mi50_cloudflared.log"),
        ):
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass
        import shutil
        cf_home_dir = os.path.join(os.path.expanduser("~"), ".cloudflared")
        if os.path.isdir(cf_home_dir):
            shutil.rmtree(cf_home_dir, ignore_errors=True)
        return {"ok": True, "message": "Da XOA TRANG toan bo cai dat Cloudflare Tunnel cu! Co the cai Tunnel moi bat ky luc nao.", "cloudflare": get_cloudflare_status()}

    if act == "skip":
        try:
            if os.path.isfile(PUBLIC_URL_FILE):
                os.remove(PUBLIC_URL_FILE)
        except OSError:
            pass
        _run_su("systemctl stop cloudflared.service 2>/dev/null || true; systemctl disable cloudflared.service 2>/dev/null || true; pkill -9 -x cloudflared 2>/dev/null || true")
        return {"ok": True, "message": "Da bo qua Cloudflare Tunnel (He thong chi dung IP LAN).", "cloudflare": get_cloudflare_status()}

    try:
        tok, dom = parse_cf_tunnel_input(cmd_or_token, public_domain)
    except ValueError as ex:
        return {"ok": False, "message": str(ex)}
    if not tok:
        return {"ok": False, "message": "Chua nhap Token hoac cau lenh Buoc 2 / Buoc 3 Cloudflare."}

    q_tok = "'" + tok.replace("'", "'\"'\"'") + "'"
    install_step1 = """
if ! command -v cloudflared >/dev/null 2>&1; then
  mkdir -p --mode=0755 /usr/share/keyrings
  if curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null && \\
     echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' | tee /etc/apt/sources.list.d/cloudflared.list >/dev/null && \\
     apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y cloudflared; then
    true
  else
    wget -q -O /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
    dpkg -i /tmp/cloudflared.deb
    rm -f /tmp/cloudflared.deb
  fi
fi
"""
    if rmode == "manual":
        run_sh = os.path.join(os.path.expanduser("~"), "mi50_cloudflared_run.sh")
        log_sh = os.path.join(os.path.expanduser("~"), "mi50_cloudflared.log")
        setup_sh = f"""set -e
{install_step1}
systemctl stop cloudflared.service 2>/dev/null || true
systemctl disable cloudflared.service 2>/dev/null || true
cloudflared service uninstall >/dev/null 2>&1 || true
pkill -9 -x cloudflared 2>/dev/null || true
"""
        res = _run_su(setup_sh)
        if res.returncode != 0:
            return {"ok": False, "message": f"Loi cai cloudflared: {(res.stderr or res.stdout or 'Can quyen sudo').strip()[:260]}"}
        with open(run_sh, "w", encoding="utf-8") as rf:
            rf.write(f"#!/bin/bash\nexec cloudflared tunnel --protocol http2 run --token {q_tok}\n")
        os.chmod(run_sh, 0o700)
        subprocess.Popen(["nohup", "bash", run_sh], stdout=open(log_sh, "ab"), stderr=subprocess.STDOUT, start_new_session=True)
    else:
        setup_sh = f"""set -e
{install_step1}
pkill -9 -x cloudflared 2>/dev/null || true
cloudflared service uninstall >/dev/null 2>&1 || true
cloudflared service install {q_tok}
mkdir -p /etc/systemd/system/cloudflared.service.d
cat <<'CFCONF' > /etc/systemd/system/cloudflared.service.d/http2.conf
[Service]
Environment="TUNNEL_TRANSPORT_PROTOCOL=http2"
Restart=always
RestartSec=3
CFCONF
systemctl daemon-reload
systemctl enable --now cloudflared.service
systemctl restart cloudflared.service
"""
        res = _run_su(setup_sh)
        if res.returncode != 0:
            return {"ok": False, "message": f"Loi cai cloudflared: {(res.stderr or res.stdout or 'Can quyen sudo').strip()[:260]}"}
    pub_url = f"https://{dom}" if dom else ""
    if pub_url:
        try:
            with open(PUBLIC_URL_FILE, "w", encoding="utf-8") as f:
                f.write(pub_url + "\n")
        except Exception:
            pass
    st = get_cloudflare_status()
    msg = f"Da ket noi Cloudflare Tunnel ({'Manual --token' if rmode == 'manual' else 'Service'}, {pub_url or 'HTTP2'}) thanh cong!" if st.get("active") else "Da cai Cloudflare Tunnel (kiem tra trang thai tren Cloudflare Dashboard)."
    return {"ok": True, "message": msg, "cloudflare": st}


def apply_system_power(action: str, click_count: int = 0, confirm_text: str = "", sudo_pw: str = "") -> dict:
    """Khoi dong lai (reboot) hoac tat may chu (shutdown) an toan: yeu cau bam 3 lan (3/3) + nhap 'yes'."""
    act = str(action or "").strip().lower()
    if act not in ("reboot", "shutdown"):
        return {"ok": False, "message": "Lenh nguon khong hop le (chi ho tro 'reboot' hoac 'shutdown')."}
    if int(click_count or 0) < 3 or str(confirm_text or "").strip().lower() != "yes":
        return {"ok": False, "message": "Bat buoc bam nut du 3 lan (3/3) va nhap chinh xac 'yes' de Xac nhan!"}

    target = "reboot" if act == "reboot" else "poweroff"
    is_root = os.geteuid() == 0 if hasattr(os, "geteuid") else False
    if not is_root and not sudo_pw:
        chk = subprocess.run(["sudo", "-n", "-l", "/usr/bin/systemctl", target], capture_output=True, text=True, check=False)
        if chk.returncode != 0:
            chk2 = subprocess.run(["sudo", "-n", "-l", "/bin/systemctl", target], capture_output=True, text=True, check=False)
            if chk2.returncode != 0:
                return {"ok": False, "message": "User hien tai chua duoc cap quyen sudo NOPASSWD cho systemctl reboot/poweroff (/etc/sudoers.d/mi50-ai)."}

    if is_root:
        delay_sh = f"sleep 1.2; pkill -TERM -x llama-server 2>/dev/null || true; sleep 0.4; /usr/bin/systemctl {target} || /bin/systemctl {target}"
        subprocess.Popen(["nohup", "bash", "-c", delay_sh], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    elif sudo_pw:
        py_delay = (
            "import subprocess, sys, time; "
            "pw = sys.stdin.read(); "
            "time.sleep(1.2); "
            "subprocess.run(['pkill', '-TERM', '-x', 'llama-server'], check=False); "
            "time.sleep(0.4); "
            f"r = subprocess.run(['sudo', '-S', '-p', '', '/usr/bin/systemctl', '{target}'], input=pw, text=True, check=False); "
            f"r.returncode != 0 and subprocess.run(['sudo', '-S', '-p', '', '/bin/systemctl', '{target}'], input=pw, text=True, check=False)"
        )
        p = subprocess.Popen(["nohup", sys.executable, "-c", py_delay], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            p.stdin.write((sudo_pw + "\n").encode("utf-8"))
            p.stdin.flush()
            p.stdin.close()
        except Exception:
            pass
    else:
        # sudo -n phai dat ngay truoc systemctl ben trong bash -c (khong dat truoc nohup/bash)
        delay_sh = f"sleep 1.2; pkill -TERM -x llama-server 2>/dev/null || true; sleep 0.4; sudo -n /usr/bin/systemctl {target} || sudo -n /bin/systemctl {target}"
        subprocess.Popen(["nohup", "bash", "-c", delay_sh], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    # Danh dau cac lich tai dang chay/cho la tat may chu dong de khi bat lai hoi nguoi dung
    try:
        mark_downloads_planned_shutdown()
    except Exception:
        pass

    label = "KHOI DONG LAI MAY CHU (Reboot)" if act == "reboot" else "TAT MAY CHU (Shutdown)"
    return {"ok": True, "message": f"Dang thuc hien {label} sau 2 giay... Vui long doi may xu ly!"}


DOWNLOAD_SCHEDULE_FILE = os.path.expanduser("~/.mi50_download_schedule.json")
_DL_SCHED_LOCK = threading.Lock()


def parse_schedule_datetime(date_str: str, time_str: str) -> tuple:
    """Phan tich dinh dang yyyy/mm/dd va hh/mm (ho tro ca yyyy-mm-dd va hh:mm). Tra ve (epoch, 'YYYY/MM/DD HH/MM')."""
    ds = str(date_str or "").strip().replace("-", "/")
    ts = str(time_str or "").strip().replace(":", "/")
    if not ds and not ts:
        return 0.0, ""
    if not ds:
        ds = time.strftime("%Y/%m/%d")
    if not ts:
        ts = "00/00"
    m_d = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})$", ds)
    m_t = re.match(r"^(\d{1,2})/(\d{1,2})$", ts)
    if not m_d or not m_t:
        raise ValueError("Sai dinh dang thoi gian! Hay nhap Ngay: yyyy/mm/dd va Gio: hh/mm (vd: 2026/12/24 va 23/30).")
    yr, mo, dy = int(m_d.group(1)), int(m_d.group(2)), int(m_d.group(3))
    hh, mm = int(m_t.group(1)), int(m_t.group(2))
    if not (1 <= mo <= 12 and 1 <= dy <= 31 and 0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError("Ngay hoac gio khong hop le (thang 1-12, ngay 1-31, gio 00-23, phut 00-59).")
    tm = time.strptime(f"{yr:04d}/{mo:02d}/{dy:02d} {hh:02d}:{mm:02d}", "%Y/%m/%d %H:%M")
    ep = time.mktime(tm)
    return ep, f"{yr:04d}/{mo:02d}/{dy:02d} {hh:02d}/{mm:02d}"


def load_download_schedules() -> list:
    with _DL_SCHED_LOCK:
        try:
            if os.path.isfile(DOWNLOAD_SCHEDULE_FILE):
                d = json.load(open(DOWNLOAD_SCHEDULE_FILE, "r", encoding="utf-8"))
                if isinstance(d, list):
                    return d
        except Exception:
            pass
        return []


def save_download_schedules(items: list):
    with _DL_SCHED_LOCK:
        tmp = f"{DOWNLOAD_SCHEDULE_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items, f, indent=2, ensure_ascii=False)
        os.replace(tmp, DOWNLOAD_SCHEDULE_FILE)


def mark_downloads_planned_shutdown():
    items = load_download_schedules()
    changed = False
    for it in items:
        if it.get("status") in ("scheduled", "downloading"):
            it["status"] = "paused_shutdown"
            it["planned_shutdown"] = True
            it["updated_at"] = time.strftime("%Y/%m/%d %H/%M")
            changed = True
    if changed:
        save_download_schedules(items)


def add_download_schedule(
    raw_url: str,
    target_dir: str,
    custom_filename: str = "",
    hf_token: str = "",
    sched_date: str = "",
    sched_time: str = "",
    confirm_text: str = "",
    post_symlinks: list = None,
) -> dict:
    if str(confirm_text or "").strip().lower() != "yes":
        raise ValueError("Bat buoc nhap xac nhan 'yes' truoc khi tai / dat lich tai model!")
    dl_url, fname = normalize_model_download_url(raw_url, custom_filename=custom_filename)
    ep, label = parse_schedule_datetime(sched_date, sched_time)
    item = {
        "id": secrets.token_hex(6),
        "url": dl_url,
        "filename": fname,
        "target_dir": target_dir,
        "hf_token": (hf_token or "").strip(),
        "scheduled_at": label,
        "epoch": ep,
        "status": "scheduled",
        "planned_shutdown": False,
        "message": f"Da dat lich tai luc {label}" if label else "Dang cho tai ngay (tu noi tiep neu mat dien)",
        "post_symlinks": list(post_symlinks or []),
        "created_at": time.strftime("%Y/%m/%d %H/%M"),
        "updated_at": time.strftime("%Y/%m/%d %H/%M"),
    }
    items = load_download_schedules()
    items.append(item)
    save_download_schedules(items)
    return item


def update_download_schedule_action(item_id: str, action: str, sched_date: str = "", sched_time: str = "") -> dict:
    iid = str(item_id or "").strip()
    act = str(action or "").strip().lower()
    items = load_download_schedules()
    if act == "delete":
        nxt = [x for x in items if x.get("id") != iid]
        save_download_schedules(nxt)
        return {"ok": True, "message": "Da xoa muc lich tai.", "schedules": nxt}
    target = next((x for x in items if x.get("id") == iid), None)
    if not target:
        return {"ok": False, "message": "Khong tim thay lich tai can cap nhat."}
    if act == "pause":
        if target.get("status") == "downloading":
            DOWNLOAD_PAUSE_EVENT.set()
        target["status"] = "paused_user"
        target["planned_shutdown"] = False
        target["message"] = "Da tam dung tai an toan (du lieu .part duoc luu nguyen ven, bam 'Tai tiep' bat cu luc nao)."
        target["updated_at"] = time.strftime("%Y/%m/%d %H/%M")
    elif act == "resume_now":
        DOWNLOAD_PAUSE_EVENT.clear()
        target["status"] = "scheduled"
        target["epoch"] = 0.0
        target["scheduled_at"] = ""
        target["planned_shutdown"] = False
        target["message"] = "Nguoi dung xac nhan tiep tuc tai ngay..."
        target["updated_at"] = time.strftime("%Y/%m/%d %H/%M")
    elif act == "reschedule":
        ep, label = parse_schedule_datetime(sched_date, sched_time)
        if not label:
            return {"ok": False, "message": "Hay nhap Ngay (yyyy/mm/dd) va Gio (hh/mm) de hen gio tai lai!"}
        target["status"] = "scheduled"
        target["epoch"] = ep
        target["scheduled_at"] = label
        target["planned_shutdown"] = False
        target["message"] = f"Da hen gio tai lai luc {label}"
        target["updated_at"] = time.strftime("%Y/%m/%d %H/%M")
    else:
        return {"ok": False, "message": "Hanh dong lich tai khong hop le."}
    save_download_schedules(items)
    return {"ok": True, "message": target["message"], "schedules": items}


def start_download_scheduler_loop(state: dict, state_lock=None, on_complete=None):
    """Vong lap nen kiem tra ~/.mi50_download_schedule.json: tu noi tiep khi mat dien, bo qua khi tat may chu dong."""
    def _loop():
        while True:
            try:
                is_busy = False
                if state_lock:
                    with state_lock:
                        is_busy = bool(state.get("running"))
                else:
                    is_busy = bool(state.get("running"))
                if not is_busy:
                    items = load_download_schedules()
                    now = time.time()
                    pick = None
                    for it in items:
                        st = it.get("status")
                        if it.get("planned_shutdown") or st in ("paused_shutdown", "paused_user"):
                            continue
                        if st == "downloading":
                            pick = it
                            break
                        if st == "scheduled" and float(it.get("epoch") or 0) <= now:
                            pick = it
                            break
                    if pick:
                        pick["status"] = "downloading"
                        pick["message"] = f"Dang tai {pick['filename']}..."
                        pick["updated_at"] = time.strftime("%Y/%m/%d %H/%M")
                        save_download_schedules(items)

                        def _after():
                            try:
                                dest_f = os.path.join(pick["target_dir"], pick["filename"])
                                if os.path.isfile(dest_f) and validate_gguf_integrity(dest_f).get("ok"):
                                    for sym_name in (pick.get("post_symlinks") or []):
                                        sym_path = os.path.join(pick["target_dir"], sym_name)
                                        try:
                                            if os.path.islink(sym_path) or os.path.exists(sym_path):
                                                os.remove(sym_path)
                                            os.symlink(dest_f, sym_path)
                                        except Exception:
                                            pass
                            except Exception:
                                pass
                            if on_complete:
                                on_complete()

                        res_dl = download_model_worker(
                            pick["url"],
                            pick["target_dir"],
                            state,
                            state_lock,
                            pick["filename"],
                            pick.get("hf_token", ""),
                            _after,
                            "yes",
                        )
                        items2 = load_download_schedules()
                        for x in items2:
                            if x.get("id") == pick["id"]:
                                cur_msg = state.get("message", "")
                                if res_dl == "paused" or x.get("status") == "paused_user":
                                    x["status"] = "paused_user"
                                    x["message"] = cur_msg or "Da tam dung tai an toan (du lieu .part nguyen ven)."
                                else:
                                    ok_done = os.path.isfile(os.path.join(pick["target_dir"], pick["filename"]))
                                    x["status"] = "done" if ok_done else "error"
                                    x["message"] = cur_msg or ("Tai thanh cong!" if ok_done else "Loi khi tai.")
                                x["updated_at"] = time.strftime("%Y/%m/%d %H/%M")
                                break
                        save_download_schedules(items2)
            except Exception:
                pass
            time.sleep(5)

    threading.Thread(target=_loop, daemon=True).start()


HF_SOURCES_FILE = os.path.expanduser("~/.mi50_hf_sources.json")
_HF_SRC_LOCK = threading.Lock()
DEFAULT_HF_SOURCES = [
    {
        "id": "ista-daslab",
        "name": "ISTA-DASLab (GSQ-RCO GGUF)",
        "url": "https://huggingface.co/ISTA-DASLab/collections",
    }
]


def load_hf_sources() -> list:
    with _HF_SRC_LOCK:
        try:
            if os.path.isfile(HF_SOURCES_FILE):
                d = json.load(open(HF_SOURCES_FILE, "r", encoding="utf-8"))
                if isinstance(d, list) and d:
                    return d
        except Exception:
            pass
        return list(DEFAULT_HF_SOURCES)


def save_hf_sources(items: list):
    with _HF_SRC_LOCK:
        clean = items if items else list(DEFAULT_HF_SOURCES)
        tmp = f"{HF_SOURCES_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(clean, f, indent=2, ensure_ascii=False)
        os.replace(tmp, HF_SOURCES_FILE)


def _parse_hf_source_url(raw_url: str) -> tuple:
    """Tra ve (kind: 'author'|'repo', target: 'Org' hoac 'Org/Repo', clean_url)."""
    u = str(raw_url or "").strip()
    if not u:
        raise ValueError("Link nha phat trien / repo HuggingFace dang trong.")
    if not u.startswith(("http://", "https://")):
        u = "https://huggingface.co/" + u.lstrip("/")
    p = urllib.parse.urlsplit(u)
    if "huggingface.co" not in p.netloc.lower() and "hf.co" not in p.netloc.lower():
        raise ValueError("Chi ho tro link tu huggingface.co (vd: https://huggingface.co/ISTA-DASLab/collections).")
    segs = [x for x in p.path.strip("/").split("/") if x]
    if not segs:
        raise ValueError("Link HuggingFace thieu ten nha phat trien hoac repo.")
    if len(segs) == 1 or segs[1].lower() in ("collections", "models"):
        author = segs[0]
        return "author", author, f"https://huggingface.co/{author}/collections"
    repo = f"{segs[0]}/{segs[1]}"
    return "repo", repo, f"https://huggingface.co/{repo}"


def add_hf_source(raw_url: str, custom_name: str = "") -> dict:
    kind, target, clean_url = _parse_hf_source_url(raw_url)
    items = load_hf_sources()
    for it in items:
        if it.get("url", "").lower() == clean_url.lower():
            return {"ok": True, "message": f"Nguon '{it['name']}' da ton tai.", "sources": items, "source": it}
    name = (custom_name or "").strip() or (f"{target} (Collections)" if kind == "author" else target)
    item = {"id": secrets.token_hex(4), "name": name, "url": clean_url}
    items.append(item)
    save_hf_sources(items)
    return {"ok": True, "message": f"Da them nguon nha phat trien: {name}", "sources": items, "source": item}


def remove_hf_source(src_id: str) -> dict:
    sid = str(src_id or "").strip()
    items = [x for x in load_hf_sources() if x.get("id") != sid]
    save_hf_sources(items)
    return {"ok": True, "message": "Da xoa nguon kho model.", "sources": load_hf_sources()}


def fetch_hf_source_repos(raw_url: str) -> dict:
    kind, target, _ = _parse_hf_source_url(raw_url)
    if kind == "repo":
        return {"ok": True, "repos": [{"id": target, "updated": ""}]}
    api_url = f"https://huggingface.co/api/models?author={urllib.parse.quote(target)}&sort=lastModified&direction=-1&limit=40"
    req = urllib.request.Request(api_url, headers={"User-Agent": "MI50-ModelHub/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    repos = []
    for m in data if isinstance(data, list) else []:
        mid = str(m.get("id", "") or "")
        tags = [str(t).lower() for t in (m.get("tags") or [])]
        if "gguf" in tags or "gguf" in mid.lower():
            repos.append({"id": mid, "updated": str(m.get("lastModified", ""))[:10]})
    return {"ok": True, "repos": repos, "author": target}


def inspect_hf_repo_bundle(repo_id: str) -> dict:
    rid = str(repo_id or "").strip().strip("/")
    if "/" not in rid:
        raise ValueError("Repo ID khong hop le (can dang Org/ModelName).")
    api_url = f"https://huggingface.co/api/models/{rid}?blobs=true"
    req = urllib.request.Request(api_url, headers={"User-Agent": "MI50-ModelHub/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.loads(r.read().decode("utf-8"))
    ggufs = []
    for s in d.get("siblings") or []:
        fn = str(s.get("rfilename") or "")
        if not fn.lower().endswith(".gguf"):
            continue
        sz = int(s.get("size") or (s.get("lfs") or {}).get("size") or 0)
        ggufs.append({
            "rfilename": fn,
            "basename": os.path.basename(fn),
            "size_gb": round(sz / (1024 ** 3), 2),
            "url": f"https://huggingface.co/{rid}/resolve/main/{fn}",
        })
    ngram_files = [x for x in ggufs if "ngram" in x["rfilename"].lower()]
    draft_files = [
        x for x in ggufs
        if os.path.basename(x["rfilename"]).lower().startswith(("dflash", "draft"))
        or "-draft-" in os.path.basename(x["rfilename"]).lower()
    ]
    optional_files = [x for x in ggufs if os.path.basename(x["rfilename"]).lower().startswith("mmproj")]
    main_pool = [x for x in ggufs if x not in ngram_files and x not in draft_files and x not in optional_files]
    by_rfn = {x["rfilename"]: x for x in main_pool}
    variants = []
    for f in main_pool:
        fn = f["rfilename"]
        if re.search(r"-000(?:0[2-9]|[1-9]\d)-of-\d{5}\.gguf$", fn, re.IGNORECASE):
            continue
        m_sp = re.search(r"-00001-of-(\d{5})\.gguf$", fn, re.IGNORECASE)
        split_shards = []
        needs_ngram = False
        ngram_sym = ""
        if m_sp:
            tot_n = int(m_sp.group(1))
            prefix = re.sub(r"-00001-of-\d{5}\.gguf$", "", fn, flags=re.IGNORECASE)
            for idx in range(2, tot_n + 1):
                cand = f"{prefix}-{idx:05d}-of-{tot_n:05d}.gguf"
                if cand in by_rfn:
                    split_shards.append(by_rfn[cand])
            if tot_n == 2 and not split_shards and ngram_files:
                needs_ngram = True
                ngram_sym = os.path.basename(f"{prefix}-00002-of-00002.gguf")
        variants.append({
            **f,
            "split_shards": split_shards,
            "needs_ngram": needs_ngram,
            "ngram_symlink_name": ngram_sym,
        })
    return {
        "ok": True,
        "repo_id": rid,
        "variants": variants,
        "ngram_files": ngram_files,
        "draft_files": draft_files,
        "optional_files": optional_files,
    }


RULES_ROOT_DIR = os.path.expanduser("~/mi50_rules_skills")
RULES_DIR = os.path.join(RULES_ROOT_DIR, "rules")
SKILLS_DIR = os.path.join(RULES_ROOT_DIR, "skills")
MODEL_RULES_MAP_FILE = os.path.join(RULES_ROOT_DIR, "MODEL_RULES_MAP.md")
HARNESS2_LESSONS_FILE = os.path.join(RULES_ROOT_DIR, "HARNESS2_LESSONS.md")
ACTIVE_RULES_FILE = os.path.expanduser("~/.mi50_active_rules.md")
_RULES_LOCK = threading.Lock()


def _ensure_rules_dirs():
    os.makedirs(RULES_DIR, exist_ok=True)
    os.makedirs(SKILLS_DIR, exist_ok=True)


def sanitize_md_name(raw_name: str) -> str:
    n = os.path.basename(str(raw_name or "").strip())
    n = re.sub(r"[^a-zA-Z0-9._-]+", "_", n).strip(" ._")
    if not n:
        raise ValueError("Ten file .md khong hop le (chi dung chu, so, _, -).")
    if not n.lower().endswith(".md"):
        n += ".md"
    return n


def load_model_rules_map() -> list:
    """Doc bang anh xa Model -> Rule (.md) + Skills (.md) tu MODEL_RULES_MAP.md."""
    with _RULES_LOCK:
        _ensure_rules_dirs()
        rows = []
        if not os.path.isfile(MODEL_RULES_MAP_FILE):
            return rows
        try:
            for line in open(MODEL_RULES_MAP_FILE, "r", encoding="utf-8"):
                s = line.strip()
                if not s.startswith("|") or s.startswith("|---") or s.lower().startswith("| model"):
                    continue
                parts = [p.strip() for p in s.strip("|").split("|")]
                if len(parts) < 4:
                    continue
                model_k, en_s, rule_f, skills_s = parts[0], parts[1], parts[2], parts[3]
                if not model_k:
                    continue
                sks = [x.strip() for x in skills_s.split(",") if x.strip() and x.strip() != "-"]
                rows.append({
                    "model": model_k,
                    "enabled": en_s.upper() in ("ON", "1", "TRUE", "BAT", "YES"),
                    "rule": "" if rule_f == "-" else rule_f,
                    "skills": sks,
                })
        except Exception:
            pass
        return rows


def save_model_rules_map(rows: list):
    with _RULES_LOCK:
        _ensure_rules_dirs()
        lines = [
            "# MI50 Model Rules & Skills Map",
            "",
            "Danh sach anh xa tu dong nap 1 lan khi Load Model (tranh doc lai nhieu lan):",
            "",
            "| Model | Enabled | Rule (.md) | Skills (.md) |",
            "|---|---|---|---|",
        ]
        for r in rows:
            mk = str(r.get("model", "") or "").replace("|", "").strip()
            if not mk:
                continue
            en = "ON" if r.get("enabled", True) else "OFF"
            rf = str(r.get("rule", "") or "").replace("|", "").strip() or "-"
            sks = ", ".join([str(x).replace("|", "").strip() for x in (r.get("skills") or []) if str(x).strip()]) or "-"
            lines.append(f"| {mk} | {en} | {rf} | {sks} |")
        tmp = f"{MODEL_RULES_MAP_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, MODEL_RULES_MAP_FILE)


def list_rules_and_skills(active_model: str = "") -> dict:
    _ensure_rules_dirs()
    def _scan(folder):
        out = []
        for fn in sorted(os.listdir(folder)):
            if not fn.lower().endswith(".md"):
                continue
            fp = os.path.join(folder, fn)
            if not os.path.isfile(fp):
                continue
            try:
                txt = open(fp, "r", encoding="utf-8", errors="replace").read()
            except Exception:
                txt = ""
            out.append({"name": fn, "content": txt, "bytes": len(txt.encode("utf-8"))})
        return out

    act_txt = ""
    try:
        if os.path.isfile(ACTIVE_RULES_FILE):
            act_txt = open(ACTIVE_RULES_FILE, "r", encoding="utf-8", errors="replace").read()
    except Exception:
        pass
    return {
        "root_dir": RULES_ROOT_DIR,
        "map_file": MODEL_RULES_MAP_FILE,
        "active_file": ACTIVE_RULES_FILE,
        "lessons_file": HARNESS2_LESSONS_FILE,
        "lessons": load_harness2_lessons(),
        "rules": _scan(RULES_DIR),
        "skills": _scan(SKILLS_DIR),
        "model_map": load_model_rules_map(),
        "active_compiled_bytes": len(act_txt.encode("utf-8")),
        "active_compiled_preview": act_txt[:600],
        "active_model": active_model,
    }


def save_md_doc(kind: str, raw_name: str, content: str) -> dict:
    _ensure_rules_dirs()
    k = str(kind or "rule").strip().lower()
    folder = SKILLS_DIR if k == "skill" else RULES_DIR
    fn = sanitize_md_name(raw_name)
    fp = os.path.join(folder, fn)
    tmp = f"{fp}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(str(content or ""))
    os.replace(tmp, fp)
    return {"ok": True, "name": fn, "path": fp, "message": f"Da luu {'Skill' if k == 'skill' else 'Rule'} '{fn}'."}


def delete_md_doc(kind: str, raw_name: str) -> dict:
    _ensure_rules_dirs()
    k = str(kind or "rule").strip().lower()
    folder = SKILLS_DIR if k == "skill" else RULES_DIR
    fn = sanitize_md_name(raw_name)
    fp = os.path.join(folder, fn)
    if os.path.isfile(fp):
        os.remove(fp)
    # Go tham chieu khoi MODEL_RULES_MAP.md
    rows = load_model_rules_map()
    changed = False
    for r in rows:
        if k == "rule" and r.get("rule") == fn:
            r["rule"] = ""
            changed = True
        elif k == "skill" and fn in (r.get("skills") or []):
            r["skills"] = [x for x in r["skills"] if x != fn]
            changed = True
    if changed:
        save_model_rules_map(rows)
    return {"ok": True, "message": f"Da xoa {'Skill' if k == 'skill' else 'Rule'} '{fn}'."}


def upsert_model_rule_mapping(model_key: str, enabled: bool, rule_name: str, skill_names: list) -> dict:
    mk = str(model_key or "*").strip() or "*"
    rn = sanitize_md_name(rule_name) if str(rule_name or "").strip() else ""
    sks = []
    for s in (skill_names or []):
        if str(s or "").strip():
            sn = sanitize_md_name(s)
            if sn not in sks:
                sks.append(sn)
    rows = [r for r in load_model_rules_map() if r.get("model") != mk]
    rows.append({"model": mk, "enabled": bool(enabled), "rule": rn, "skills": sks})
    rows.sort(key=lambda x: (0 if x["model"] == "*" else 1, x["model"].lower()))
    save_model_rules_map(rows)
    return {"ok": True, "message": f"Da luu cau hinh Rules & Skills cho '{mk}' vao MODEL_RULES_MAP.md."}


def delete_model_rule_mapping(model_key: str) -> dict:
    mk = str(model_key or "").strip()
    rows = [r for r in load_model_rules_map() if r.get("model") != mk]
    save_model_rules_map(rows)
    return {"ok": True, "message": f"Da bo anh xa Rules cho '{mk}'."}


def compile_active_rules_for_model(active_model_name: str) -> dict:
    """Bien dich 1 LAN duy nhat Rule (.md) + Skills (.md) cua model dang chay ra ~/.mi50_active_rules.md."""
    _ensure_rules_dirs()
    mname = os.path.basename(str(active_model_name or "").strip())
    rows = load_model_rules_map()
    matched = None
    if mname:
        matched = next((r for r in rows if r.get("model") == mname), None)
    if matched is None:
        matched = next((r for r in rows if r.get("model") == "*"), None)

    sections = []
    if matched and matched.get("enabled"):
        rf = matched.get("rule") or ""
        if rf:
            rp = os.path.join(RULES_DIR, rf)
            if os.path.isfile(rp):
                txt = open(rp, "r", encoding="utf-8", errors="replace").read().strip()
                if txt:
                    sections.append(f"# RULE ({rf})\n{txt}")
        for sf in (matched.get("skills") or []):
            sp = os.path.join(SKILLS_DIR, sf)
            if os.path.isfile(sp):
                txt = open(sp, "r", encoding="utf-8", errors="replace").read().strip()
                if txt:
                    sections.append(f"# SKILL ({sf})\n{txt}")
        # Tu dong nap them cac bai hoc da chung minh tu HARNESS2_LESSONS.md cho model dang chay
        lessons = load_harness2_lessons()
        rel_lessons = [ls for ls in lessons if ls.get("model") in ("*", mname)][-8:]
        if rel_lessons:
            l_lines = ["# HARNESS2 VERIFIED LESSONS (Tu dong hoc tu A/B Probe)"]
            for ls in rel_lessons:
                l_lines.append(f"- [{ls.get('winning_variant','')}, +{ls.get('score_delta',0)}d] {ls.get('lesson','')}")
            sections.append("\n".join(l_lines))

    compiled = "\n\n---\n\n".join(sections).strip()
    tmp = f"{ACTIVE_RULES_FILE}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(compiled)
    os.replace(tmp, ACTIVE_RULES_FILE)
    return {
        "ok": True,
        "matched_model": matched.get("model") if matched else "",
        "enabled": bool(matched and matched.get("enabled") and compiled),
        "bytes": len(compiled.encode("utf-8")),
    }


def load_harness2_lessons() -> list:
    """Doc thu vien bai hoc da chung minh (HARNESS2_LESSONS.md)."""
    _ensure_rules_dirs()
    out = []
    if not os.path.isfile(HARNESS2_LESSONS_FILE):
        return out
    try:
        for ln in open(HARNESS2_LESSONS_FILE, "r", encoding="utf-8", errors="replace").read().splitlines():
            s = ln.strip()
            if not s.startswith("|") or s.startswith("|---") or "| Model |" in s:
                continue
            parts = [p.strip() for p in s.strip("|").split("|")]
            if len(parts) >= 5:
                try:
                    delta = int(parts[3].replace("+", "").replace("d", "").strip() or 0)
                except Exception:
                    delta = 0
                out.append({
                    "time": parts[0],
                    "model": parts[1],
                    "winning_variant": parts[2],
                    "score_delta": delta,
                    "lesson": parts[4],
                })
    except Exception:
        pass
    return out


def _write_harness2_lessons(rows: list):
    _ensure_rules_dirs()
    lines = [
        "# MI50 Harness2 Verified Lessons Library",
        "",
        "| Thoi gian | Model | Bien the thang | Chenh lech | Bai hoc da chung minh |",
        "| :--- | :--- | :--- | :---: | :--- |",
    ]
    for r in rows[-40:]:
        d_s = f"{int(r.get('score_delta', 0)):+d}"
        les = str(r.get("lesson", "")).replace("|", "/").replace("\n", " ").strip()[:220]
        lines.append(f"| {r.get('time', '')} | {r.get('model', '*')} | {r.get('winning_variant', '')} | {d_s} | {les} |")
    tmp = f"{HARNESS2_LESSONS_FILE}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, HARNESS2_LESSONS_FILE)


def save_harness2_lesson(model_key: str, winning_variant: str, score_delta: int, lesson_text: str) -> dict:
    rows = load_harness2_lessons()
    mk = str(model_key or "*").strip() or "*"
    les = str(lesson_text or "").replace("|", "/").replace("\n", " ").strip()[:220]
    if not les:
        return {"ok": False, "message": "Noi dung bai hoc rong!"}
    # Deduplicate bai hoc trung nhau
    rows = [r for r in rows if not (r.get("model") == mk and r.get("lesson", "").lower() == les.lower())]
    rows.append({
        "time": time.strftime("%Y-%m-%d %H:%M"),
        "model": mk,
        "winning_variant": str(winning_variant or "Composed").strip(),
        "score_delta": int(score_delta or 0),
        "lesson": les,
    })
    _write_harness2_lessons(rows)
    return {"ok": True, "lessons": rows, "path": HARNESS2_LESSONS_FILE, "message": f"Da ghi bai hoc Harness2 cho '{mk}' vao HARNESS2_LESSONS.md."}


def clear_harness2_lessons() -> dict:
    _write_harness2_lessons([])
    return {"ok": True, "lessons": [], "message": "Da xoa trang thu vien bai hoc HARNESS2_LESSONS.md."}


def evaluate_probe_response(answer: str, expected_keywords: list = None, forbidden_keywords: list = None, require_code_block: bool = False, max_chars: int = 3500) -> dict:
    """Cham diem khach quan 0-100 cho tung bien the Rule/Skill trong vong lap Harness2 Probe."""
    txt = str(answer or "").strip()
    low = txt.lower()
    exp = [str(k).strip() for k in (expected_keywords or []) if str(k).strip()]
    forb = [str(k).strip() for k in (forbidden_keywords or []) if str(k).strip()]

    if not txt:
        return {"score": 0, "passed": False, "breakdown": "Tra loi rong (0/100)"}

    # 1) Tieu chi bat buoc (40 diem)
    if exp:
        hits = [k for k in exp if k.lower() in low]
        kw_score = int(round(40 * len(hits) / len(exp)))
        kw_note = f"KW {len(hits)}/{len(exp)} ({kw_score}/40)"
    else:
        kw_score = 40 if len(txt) >= 30 else 20
        kw_note = f"No-KW ({kw_score}/40)"

    # 2) Khong vi pham tu cam (20 diem)
    bad_hits = [k for k in forb if k.lower() in low]
    forb_score = 20 if not bad_hits else max(0, 20 - 10 * len(bad_hits))
    forb_note = f"Cam {len(bad_hits)} ({forb_score}/20)"

    # 3) Cau truc & Code block (20 diem)
    has_code = ("```" in txt)
    if require_code_block:
        struct_score = 20 if (has_code and txt.count("```") >= 2) else (8 if has_code else 0)
        struct_note = f"Code={'OK' if struct_score == 20 else 'THIEU'} ({struct_score}/20)"
    else:
        struct_score = 20 if len(txt) >= 40 else 12
        struct_note = f"Struct ({struct_score}/20)"

    # 4) Suc tich & khong cat cut (20 diem)
    lim = max(300, int(max_chars or 3500))
    if len(txt) <= lim:
        conc_score = 20
    elif len(txt) <= int(lim * 1.4):
        conc_score = 12
    else:
        conc_score = 5
    conc_note = f"Len={len(txt)}c ({conc_score}/20)"

    total = max(0, min(100, kw_score + forb_score + struct_score + conc_score))
    passed = (total >= 70) and (not bad_hits) and (not require_code_block or has_code)
    return {"score": total, "passed": passed, "breakdown": f"{kw_note} | {forb_note} | {struct_note} | {conc_note}"}


def propose_rule_variants(base_rule_text: str, task_prompt: str = "", lessons: list = None, require_code_block: bool = False) -> list:
    """De xuat 3 bien the Harness2 (A Baseline / B Guardrail+Lessons / C Compact Precision) de Probe tren 1-3 slot MI50."""
    base = str(base_rule_text or "").strip()
    les_lines = []
    for ls in (lessons or [])[-5:]:
        t = str(ls.get("lesson", "")).strip()
        if t:
            les_lines.append(f"- {t}")
    les_block = ("\n\n## Verified Lessons\n" + "\n".join(les_lines)) if les_lines else ""

    code_clause = "\n- Bat buoc trinh bay ma nguon trong khoi markdown ```...``` hoan chinh, co the chay ngay." if require_code_block else ""
    var_a = base or "# Baseline Rule\nTra loi chinh xac, trung thuc va ngan gon theo yeu cau nguoi dung."

    var_b = (
        (base + "\n\n" if base else "")
        + "## Harness2 Execution Guardrails\n"
        + "- Kiem tra ky tung rang buoc va tu khoa trong yeu cau truoc khi ket luan.\n"
        + "- Khong doan mo, khong bia dat API/thong so khong ton tai.\n"
        + "- Trinh bay co cau truc ro rang, di thang vao giai phap va xac minh edge-case."
        + code_clause
        + les_block
    ).strip()

    # Compact high-signal version: giu cac dong quan trong nhat + checklist tu kiem
    compact_core = "\n".join([ln.strip() for ln in base.splitlines() if ln.strip()][:14]) if base else "Tra loi chinh xac, ngan gon, dung trong tam."
    var_c = (
        "# Compact Precision Rule\n"
        + compact_core
        + "\n\n## Self-Check Truoc Khi Tra Loi\n"
        + "1. Da dap ung du 100% tieu chi yeu cau chua?\n"
        + "2. Da loai bo phan thua va tranh loi logic/cu phap chua?\n"
        + "3. Giu cau tra loi suc tich, de kiem chung."
        + code_clause
    ).strip()

    return [
        {"id": "A_Baseline", "label": "A. Rule Goc (Baseline)", "rule_text": var_a, "lesson_hint": "Rule goc dang hoat dong on dinh nhat cho tac vu nay."},
        {"id": "B_Guardrail_Lessons", "label": "B. Guardrail + Lessons (Harness2)", "rule_text": var_b, "lesson_hint": "Them Guardrail kiem tra rang buoc + Verified Lessons giup giam ao giac va tang do chinh xac."},
        {"id": "C_Compact_Precision", "label": "C. Compact Precision (Self-Check)", "rule_text": var_c, "lesson_hint": "Nen Rule ngan gon + Checklist 3 buoc tu kiem giup model 30B-35B tuan thu dung dinh dang va suc tich hon."},
    ]
