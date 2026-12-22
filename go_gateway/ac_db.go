package main

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

const acdbMagic = "MI50ACDB1"

var acdbWrapSeed = []byte("mi50-rocm-local-account-vault-v1")
var validUserRe = regexp.MustCompile(`^[a-zA-Z0-9._-]{3,}$`)

func pbkdf2SHA256(password, salt []byte, iter, keyLen int) []byte {
	prf := hmac.New(sha256.New, password)
	hashLen := sha256.Size
	numBlocks := (keyLen + hashLen - 1) / hashLen
	dk := make([]byte, 0, numBlocks*hashLen)
	u := make([]byte, hashLen)
	for block := 1; block <= numBlocks; block++ {
		prf.Reset()
		prf.Write(salt)
		var bIdx [4]byte
		binary.BigEndian.PutUint32(bIdx[:], uint32(block))
		prf.Write(bIdx[:])
		dkBlock := prf.Sum(nil)
		copy(u, dkBlock)
		for i := 2; i <= iter; i++ {
			prf.Reset()
			prf.Write(u)
			next := prf.Sum(nil)
			copy(u, next)
			for x := range dkBlock {
				dkBlock[x] ^= u[x]
			}
		}
		dk = append(dk, dkBlock...)
	}
	return dk[:keyLen]
}

func hashPasswordPBKDF2(pw string) string {
	salt := make([]byte, 16)
	_, _ = rand.Read(salt)
	iters := 120000
	dk := pbkdf2SHA256([]byte(pw), salt, iters, 32)
	return fmt.Sprintf("pbkdf2_sha256$%d$%s$%s", iters, hex.EncodeToString(salt), hex.EncodeToString(dk))
}

func verifyPasswordPBKDF2(pw, stored string) bool {
	parts := strings.Split(stored, "$")
	if len(parts) != 4 || parts[0] != "pbkdf2_sha256" {
		return false
	}
	iters, err := strconv.Atoi(parts[1])
	if err != nil || iters < 1000 {
		return false
	}
	salt, err := hex.DecodeString(parts[2])
	if err != nil {
		return false
	}
	expected, err := hex.DecodeString(parts[3])
	if err != nil {
		return false
	}
	actual := pbkdf2SHA256([]byte(pw), salt, iters, len(expected))
	return hmac.Equal(actual, expected)
}

func xorSHA256CTR(encKey, nonce, data []byte) []byte {
	out := make([]byte, len(data))
	offset := 0
	var counter uint32
	for offset < len(data) {
		m := hmac.New(sha256.New, encKey)
		m.Write(nonce)
		var cbuf [4]byte
		binary.BigEndian.PutUint32(cbuf[:], counter)
		m.Write(cbuf[:])
		blk := m.Sum(nil)
		take := len(blk)
		if len(data)-offset < take {
			take = len(data) - offset
		}
		for i := 0; i < take; i++ {
			out[offset+i] = data[offset+i] ^ blk[i]
		}
		offset += take
		counter++
	}
	return out
}

type accountRecord struct {
	Version       int    `json:"version"`
	AdminUser     string `json:"admin_user"`
	AdminPassHash string `json:"admin_pass_hash"`
	UbuntuUser    string `json:"ubuntu_user"`
	UbuntuPass    string `json:"ubuntu_pass"`
	CreatedAt     string `json:"created_at"`
	UpdatedAt     string `json:"updated_at"`
}

func encryptAccountBlob(rec *accountRecord) ([]byte, error) {
	raw, err := json.Marshal(rec)
	if err != nil {
		return nil, err
	}
	salt := make([]byte, 16)
	nonce := make([]byte, 16)
	_, _ = rand.Read(salt)
	_, _ = rand.Read(nonce)
	master := pbkdf2SHA256(acdbWrapSeed, salt, 60000, 64)
	encKey, macKey := master[:32], master[32:]
	ct := xorSHA256CTR(encKey, nonce, raw)
	m := hmac.New(sha256.New, macKey)
	m.Write([]byte(acdbMagic))
	m.Write(salt)
	m.Write(nonce)
	m.Write(ct)
	tag := m.Sum(nil)
	blob := make([]byte, 0, len(acdbMagic)+16+16+32+len(ct))
	blob = append(blob, []byte(acdbMagic)...)
	blob = append(blob, salt...)
	blob = append(blob, nonce...)
	blob = append(blob, tag...)
	blob = append(blob, ct...)
	encoded := base64.StdEncoding.EncodeToString(blob) + "\n"
	return []byte(encoded), nil
}

func decryptAccountBlob(encoded []byte) (*accountRecord, error) {
	clean := strings.TrimSpace(string(encoded))
	blob, err := base64.StdEncoding.DecodeString(clean)
	if err != nil {
		return nil, err
	}
	hdrLen := len(acdbMagic) + 16 + 16 + 32
	if len(blob) <= hdrLen || string(blob[:len(acdbMagic)]) != acdbMagic {
		return nil, errors.New("invalid ac.db header")
	}
	p := len(acdbMagic)
	salt := blob[p : p+16]
	nonce := blob[p+16 : p+32]
	tag := blob[p+32 : p+64]
	ct := blob[p+64:]
	master := pbkdf2SHA256(acdbWrapSeed, salt, 60000, 64)
	encKey, macKey := master[:32], master[32:]
	m := hmac.New(sha256.New, macKey)
	m.Write([]byte(acdbMagic))
	m.Write(salt)
	m.Write(nonce)
	m.Write(ct)
	if !hmac.Equal(tag, m.Sum(nil)) {
		return nil, errors.New("invalid ac.db mac")
	}
	plain := xorSHA256CTR(encKey, nonce, ct)
	var rec accountRecord
	if err := json.Unmarshal(plain, &rec); err != nil {
		return nil, err
	}
	if strings.TrimSpace(rec.AdminUser) == "" || strings.TrimSpace(rec.AdminPassHash) == "" {
		return nil, errors.New("incomplete ac.db")
	}
	return &rec, nil
}

type AccountDB struct {
	mu       sync.Mutex
	filePath string
}

func defaultACDBPath() string {
	if p := strings.TrimSpace(os.Getenv("MI50_AC_DB_FILE")); p != "" {
		return p
	}
	exe, _ := os.Executable()
	if exe != "" {
		// Kiem tra thu muc goc repo (len 2 cap tu go_edge hoac 1 cap tu go_gateway)
		dir := filepath.Dir(exe)
		for _, cand := range []string{
			filepath.Join(dir, "ac.db"),
			filepath.Join(filepath.Dir(dir), "ac.db"),
			filepath.Join(filepath.Dir(filepath.Dir(dir)), "ac.db"),
		} {
			if _, err := os.Stat(cand); err == nil {
				return cand
			}
		}
	}
	home, _ := os.UserHomeDir()
	candHomeRepo := filepath.Join(home, "Run_LLM_ON_MI50", "ac.db")
	if info, err := os.Stat(filepath.Dir(candHomeRepo)); err == nil && info.IsDir() {
		return candHomeRepo
	}
	return filepath.Join(home, ".mi50_ac.db")
}

func NewAccountDB(path string) *AccountDB {
	if path == "" {
		path = defaultACDBPath()
	}
	return &AccountDB{filePath: path}
}

func (db *AccountDB) FilePath() string {
	return db.filePath
}

func (db *AccountDB) readLocked() *accountRecord {
	b, err := os.ReadFile(db.filePath)
	if err != nil {
		return nil
	}
	rec, err := decryptAccountBlob(b)
	if err != nil {
		return nil
	}
	return rec
}

func (db *AccountDB) writeLocked(rec *accountRecord) error {
	dir := filepath.Dir(db.filePath)
	if dir != "" && dir != "." {
		_ = os.MkdirAll(dir, 0755)
	}
	enc, err := encryptAccountBlob(rec)
	if err != nil {
		return err
	}
	tmp := db.filePath + ".tmp"
	if err := os.WriteFile(tmp, enc, 0600); err != nil {
		return err
	}
	return os.Rename(tmp, db.filePath)
}

func (db *AccountDB) IsInitialized() bool {
	db.mu.Lock()
	defer db.mu.Unlock()
	return db.readLocked() != nil
}

func (db *AccountDB) AdminUsername() string {
	db.mu.Lock()
	defer db.mu.Unlock()
	if rec := db.readLocked(); rec != nil {
		return rec.AdminUser
	}
	return ""
}

func (db *AccountDB) SetupInitial(user, p1, p2 string) error {
	u := strings.TrimSpace(user)
	if !validUserRe.MatchString(u) {
		return errors.New("Ten tai khoan phai >= 3 ky tu (chi gom chu, so, ., _, -)")
	}
	if len(p1) < 6 {
		return errors.New("Mat khau phai co it nhat 6 ky tu")
	}
	if p1 != p2 {
		return errors.New("2 lan nhap mat khau khong khop nhau")
	}
	db.mu.Lock()
	defer db.mu.Unlock()
	if db.readLocked() != nil {
		return errors.New("Tai khoan da duoc tao trong ac.db")
	}
	ubBuf := make([]byte, 12)
	_, _ = rand.Read(ubBuf)
	now := time.Now().Format("2006-01-02 15:04:05")
	rec := &accountRecord{
		Version:       1,
		AdminUser:     u,
		AdminPassHash: hashPasswordPBKDF2(p1),
		UbuntuUser:    "ubuntu",
		UbuntuPass:    "ub_" + hex.EncodeToString(ubBuf),
		CreatedAt:     now,
		UpdatedAt:     now,
	}
	return db.writeLocked(rec)
}

func (db *AccountDB) VerifyAdmin(user, pw string) bool {
	db.mu.Lock()
	defer db.mu.Unlock()
	rec := db.readLocked()
	if rec == nil {
		return false
	}
	if !hmac.Equal([]byte(strings.TrimSpace(user)), []byte(rec.AdminUser)) {
		return false
	}
	return verifyPasswordPBKDF2(pw, rec.AdminPassHash)
}

func (db *AccountDB) ChangePassword(oldP, p1, p2 string) error {
	if len(p1) < 6 {
		return errors.New("Mat khau moi phai co it nhat 6 ky tu")
	}
	if p1 != p2 {
		return errors.New("Mat khau moi nhap 2 lan khong khop nhau")
	}
	db.mu.Lock()
	defer db.mu.Unlock()
	rec := db.readLocked()
	if rec == nil {
		return errors.New("Chua khoi tao ac.db")
	}
	if !verifyPasswordPBKDF2(oldP, rec.AdminPassHash) {
		return errors.New("Mat khau hien tai khong dung")
	}
	rec.AdminPassHash = hashPasswordPBKDF2(p1)
	rec.UpdatedAt = time.Now().Format("2006-01-02 15:04:05")
	return db.writeLocked(rec)
}

type loginRateRecord struct {
	Fails       int
	Strikes     int
	LockedUntil time.Time
	Reqs        []time.Time
}

type LoginLimiter struct {
	mu      sync.Mutex
	records map[string]*loginRateRecord
}

func NewLoginLimiter() *LoginLimiter {
	return &LoginLimiter{records: make(map[string]*loginRateRecord)}
}

func (l *LoginLimiter) CheckAllowed(ip string) (bool, int, string) {
	now := time.Now()
	l.mu.Lock()
	defer l.mu.Unlock()
	rec := l.records[ip]
	if rec == nil {
		rec = &loginRateRecord{}
		l.records[ip] = rec
	}
	if now.Before(rec.LockedUntil) {
		wait := int(rec.LockedUntil.Sub(now).Seconds())
		if wait < 1 {
			wait = 1
		}
		return false, wait, fmt.Sprintf("IP bi tam khoa chong spam (%ds). Vui long cho!", wait)
	}
	kept := rec.Reqs[:0]
	for _, t := range rec.Reqs {
		if now.Sub(t) < 60*time.Second {
			kept = append(kept, t)
		}
	}
	rec.Reqs = kept
	if len(rec.Reqs) >= 18 {
		return false, 60, "Gui yeu cau dang nhap qua nhanh! Thu lai sau 60s."
	}
	rec.Reqs = append(rec.Reqs, now)
	return true, 0, ""
}

func (l *LoginLimiter) RecordFailure(ip string) (bool, int) {
	now := time.Now()
	l.mu.Lock()
	defer l.mu.Unlock()
	rec := l.records[ip]
	if rec == nil {
		rec = &loginRateRecord{}
		l.records[ip] = rec
	}
	rec.Fails++
	if rec.Fails >= 5 {
		rec.Fails = 0
		rec.Strikes++
		durations := []time.Duration{60 * time.Second, 5 * time.Minute, 15 * time.Minute}
		idx := rec.Strikes - 1
		if idx >= len(durations) {
			idx = len(durations) - 1
		}
		rec.LockedUntil = now.Add(durations[idx])
		return true, int(durations[idx].Seconds())
	}
	return false, 5 - rec.Fails
}

func (l *LoginLimiter) RecordSuccess(ip string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	delete(l.records, ip)
}
