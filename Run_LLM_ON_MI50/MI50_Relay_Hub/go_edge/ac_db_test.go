package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestAccountDBLifecycleAndReset(t *testing.T) {
	p := filepath.Join(t.TempDir(), "ac.db")
	db := NewAccountDB(p)
	if db.IsInitialized() {
		t.Fatalf("Expected uninitialized before setup")
	}
	if err := db.SetupInitial("namadmin", "pass1234", "mismatch"); err == nil {
		t.Fatalf("Expected error on password mismatch")
	}
	if err := db.SetupInitial("namadmin", "pass1234", "pass1234"); err != nil {
		t.Fatalf("SetupInitial failed: %v", err)
	}
	if !db.IsInitialized() {
		t.Fatalf("Expected initialized after setup")
	}
	if !db.VerifyAdmin("namadmin", "pass1234") {
		t.Fatalf("VerifyAdmin should succeed")
	}
	if db.VerifyAdmin("namadmin", "wrong") {
		t.Fatalf("VerifyAdmin should fail on wrong password")
	}
	if err := db.ChangePassword("pass1234", "newpass99", "wrong2"); err == nil {
		t.Fatalf("Expected error when 2 new passwords do not match")
	}
	if err := db.ChangePassword("pass1234", "newpass99", "newpass99"); err != nil {
		t.Fatalf("ChangePassword failed: %v", err)
	}
	if !db.VerifyAdmin("namadmin", "newpass99") {
		t.Fatalf("VerifyAdmin with new password failed")
	}
	// Xoa file ac.db => khoi phuc trang thai mac dinh (chua khoi tao)
	if err := os.Remove(p); err != nil {
		t.Fatalf("Remove failed: %v", err)
	}
	if db.IsInitialized() {
		t.Fatalf("Expected uninitialized after deleting ac.db")
	}
}

func TestLoginLimiterAntiSpam(t *testing.T) {
	lim := NewLoginLimiter()
	ip := "10.0.0.9"
	for i := 0; i < 4; i++ {
		ok, _, _ := lim.CheckAllowed(ip)
		if !ok {
			t.Fatalf("Attempt %d should be allowed", i)
		}
		locked, _ := lim.RecordFailure(ip)
		if locked {
			t.Fatalf("Should not lock on attempt %d", i+1)
		}
	}
	locked, sec := lim.RecordFailure(ip)
	if !locked || sec < 60 {
		t.Fatalf("Expected lockout on 5th failure, got locked=%v sec=%d", locked, sec)
	}
	ok, wait, _ := lim.CheckAllowed(ip)
	if ok || wait <= 0 {
		t.Fatalf("Expected blocked IP during lockout")
	}
	lim.RecordSuccess(ip)
	ok2, _, _ := lim.CheckAllowed(ip)
	if !ok2 {
		t.Fatalf("Expected allowed after RecordSuccess")
	}
}
