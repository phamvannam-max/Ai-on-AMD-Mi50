package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestRamStreamBufferDisconnectAndResumeSync(t *testing.T) {
	store := newRamStreamStore()
	store.orphanGr = 5 * time.Second

	fp := computeChatFingerprint("key-1", "Qwen4", map[string]any{
		"messages": []any{map[string]any{"role": "user", "content": "hello"}},
	})

	producerStarted := make(chan struct{})
	producerContinue := make(chan struct{})

	startFn := func(ctx context.Context, j *ramStreamJob) {
		close(producerStarted)
		j.setUpstreamHeaders(http.StatusOK, "text/event-stream", nil)
		j.appendChunk([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"Part1 \"}}]}\n\n"))
		<-producerContinue
		// Producer keeps writing into RAM even after client 1 disconnected!
		j.appendChunk([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"Part2\"}}]}\n\n"))
		j.appendChunk([]byte("data: [DONE]\n\n"))
		j.finish("")
	}

	// Client 1 connects, receives Part1, then disconnects (simulating network drop / 502)
	job1, reused1 := store.FindOrCreate("", fp, "Qwen4", startFn)
	if reused1 {
		t.Fatalf("expected fresh job for client 1")
	}
	<-producerStarted

	ctx1, cancel1 := context.WithCancel(context.Background())
	rec1 := httptest.NewRecorder()
	done1 := make(chan struct{})
	go func() {
		streamRamJobToClient(ctx1, rec1, rec1, store, job1, false, 200*time.Millisecond, store.orphanGr)
		close(done1)
	}()
	time.Sleep(80 * time.Millisecond)
	cancel1()
	<-done1

	// Producer finishes writing Part2 + [DONE] into RAM while no client is connected
	close(producerContinue)
	time.Sleep(80 * time.Millisecond)

	// Client 2 (Harness reconnect/retry with identical request) gets instant RAM replay!
	job2, reused2 := store.FindOrCreate("", fp, "Qwen4", func(ctx context.Context, j *ramStreamJob) {
		t.Errorf("producer should NOT be restarted on RAM sync hit!")
	})
	if !reused2 || job2.id != job1.id {
		t.Fatalf("expected RAM sync hit reusing job %s, got reused=%v id=%s", job1.id, reused2, job2.id)
	}

	rec2 := httptest.NewRecorder()
	streamRamJobToClient(context.Background(), rec2, rec2, store, job2, true, 200*time.Millisecond, store.orphanGr)
	if rec2.Code != http.StatusOK {
		t.Fatalf("expected 200 OK, got %d", rec2.Code)
	}
	if rec2.Header().Get("X-MI50-RAM-Sync") != "hit" {
		t.Fatalf("expected X-MI50-RAM-Sync=hit, got %q", rec2.Header().Get("X-MI50-RAM-Sync"))
	}
	body2 := rec2.Body.String()
	if !strings.Contains(body2, "Part1 ") || !strings.Contains(body2, "Part2") || !strings.Contains(body2, "[DONE]") {
		t.Fatalf("expected complete RAM replay of Part1 + Part2 + [DONE], got:\n%s", body2)
	}

	// Client 3 (normal repeat chat AFTER Client 2 already received full [DONE]) MUST generate fresh!
	_, reused3 := store.FindOrCreate("", fp, "Qwen4", func(ctx context.Context, j *ramStreamJob) {
		j.setUpstreamHeaders(http.StatusOK, "text/event-stream", nil)
		j.appendChunk([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"Fresh\"}}]}\n\n"))
		j.appendChunk([]byte("data: [DONE]\n\n"))
		j.finish("")
	})
	if reused3 {
		t.Fatalf("already-delivered job must NOT be replayed on subsequent normal chat!")
	}
}

func TestRamStreamFastErrorNotCached(t *testing.T) {
	store := newRamStreamStore()
	fp := computeChatFingerprint("key-1", "Muse", map[string]any{
		"messages": []any{map[string]any{"role": "user", "content": "bad"}},
	})
	job, _ := store.FindOrCreate("", fp, "Muse", func(ctx context.Context, j *ramStreamJob) {
		j.setUpstreamHeaders(http.StatusBadRequest, "application/json", []byte(`{"error":"unsupported reasoning_effort"}`))
		j.finish("unsupported reasoning_effort")
		store.evictFingerprint(j)
	})
	rec := httptest.NewRecorder()
	streamRamJobToClient(context.Background(), rec, rec, store, job, false, 300*time.Millisecond, 5*time.Second)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("expected real HTTP 400 passthrough, got %d", rec.Code)
	}
	_, reused := store.FindOrCreate("", fp, "Muse", func(ctx context.Context, j *ramStreamJob) {
		j.setUpstreamHeaders(http.StatusOK, "text/event-stream", nil)
		j.appendChunk([]byte("data: [DONE]\n\n"))
		j.finish("")
	})
	if reused {
		t.Fatalf("failed job must NOT be reused on retry")
	}
}

func TestRamStreamUnexpectedEOFNeverCached(t *testing.T) {
	// Simulate llama-server closing connection unexpectedly without [DONE] (e.g. model restart)
	badSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"role\":\"assistant\"}}]}\n\n"))
		if f, ok := w.(http.Flusher); ok {
			f.Flush()
		}
		// Close abruptly without data: [DONE]
	}))
	defer badSrv.Close()

	store := newRamStreamStore()
	fp := computeChatFingerprint("key-1", "local", map[string]any{
		"messages": []any{map[string]any{"role": "user", "content": "xin chao"}},
	})

	job1, _ := store.FindOrCreate("", fp, "local", func(upCtx context.Context, j *ramStreamJob) {
		runLlamaToRamProducer(upCtx, badSrv.URL, []byte(`{"stream":true}`), store, j)
	})
	rec1 := httptest.NewRecorder()
	streamRamJobToClient(context.Background(), rec1, rec1, store, job1, false, 200*time.Millisecond, 5*time.Second)

	// Retry with same prompt MUST NOT hit the dead truncated job!
	job2, reused2 := store.FindOrCreate("", fp, "local", func(upCtx context.Context, j *ramStreamJob) {
		j.setUpstreamHeaders(http.StatusOK, "text/event-stream", nil)
		j.appendChunk([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"OK\"}}]}\n\n"))
		j.appendChunk([]byte("data: [DONE]\n\n"))
		j.finish("")
	})
	if reused2 || job2.id == job1.id {
		t.Fatalf("truncated/unexpected-EOF job MUST NEVER be cached or reused! reused=%v", reused2)
	}
	rec2 := httptest.NewRecorder()
	streamRamJobToClient(context.Background(), rec2, rec2, store, job2, false, 200*time.Millisecond, 5*time.Second)
	if !strings.Contains(rec2.Body.String(), `"OK"`) {
		t.Fatalf("expected fresh response OK, got: %s", rec2.Body.String())
	}
}
