package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	ramMaxJobs        = 8
	ramMaxBytesPerJob = 8 * 1024 * 1024 // 8 MiB per job (<= 64 MiB total RAM)
	ramJobTTL         = 10 * time.Minute
	ramOrphanGrace    = 90 * time.Second
)

type ramStreamJob struct {
	id          string
	fingerprint string
	model       string
	createdAt   time.Time

	mu             sync.Mutex
	cond           *sync.Cond
	chunks         [][]byte
	totalBytes     int
	headersReady   bool
	httpStatus     int
	httpContentTyp string
	httpErrBody    []byte
	hasDoneMarker  bool
	delivered      bool
	done           bool
	errMsg         string
	readers        int
	lastDetachAt   time.Time
	lastActivity   time.Time
	cancelUpstream context.CancelFunc
}

func newRamStreamJob(id, fp, model string, cancel context.CancelFunc) *ramStreamJob {
	now := time.Now()
	j := &ramStreamJob{
		id:             id,
		fingerprint:    fp,
		model:          model,
		createdAt:      now,
		lastActivity:   now,
		cancelUpstream: cancel,
	}
	j.cond = sync.NewCond(&j.mu)
	return j
}

func (j *ramStreamJob) setUpstreamHeaders(status int, ct string, errBody []byte) {
	j.mu.Lock()
	j.headersReady = true
	j.httpStatus = status
	j.httpContentTyp = ct
	if len(errBody) > 0 {
		j.httpErrBody = append([]byte(nil), errBody...)
	}
	j.lastActivity = time.Now()
	j.cond.Broadcast()
	j.mu.Unlock()
}

func (j *ramStreamJob) appendChunk(ln []byte) {
	if len(ln) == 0 {
		return
	}
	cp := make([]byte, len(ln))
	copy(cp, ln)
	trimmed := bytes.TrimSpace(cp)
	isDoneLine := bytes.Equal(trimmed, []byte("data: [DONE]")) || bytes.Equal(trimmed, []byte("data:[DONE]"))
	j.mu.Lock()
	if j.totalBytes+len(cp) <= ramMaxBytesPerJob {
		j.chunks = append(j.chunks, cp)
		j.totalBytes += len(cp)
	}
	if isDoneLine {
		j.hasDoneMarker = true
	}
	j.lastActivity = time.Now()
	j.cond.Broadcast()
	j.mu.Unlock()
}

func (j *ramStreamJob) finish(errMsg string) {
	j.mu.Lock()
	j.done = true
	if errMsg != "" && j.errMsg == "" {
		j.errMsg = errMsg
	}
	j.headersReady = true
	j.lastActivity = time.Now()
	j.cond.Broadcast()
	j.mu.Unlock()
}

func (j *ramStreamJob) addReader() {
	j.mu.Lock()
	j.readers++
	j.lastDetachAt = time.Time{}
	j.mu.Unlock()
}

func (j *ramStreamJob) removeReader(grace time.Duration) {
	j.mu.Lock()
	if j.readers > 0 {
		j.readers--
	}
	shouldWatch := (j.readers == 0 && !j.done)
	if shouldWatch {
		j.lastDetachAt = time.Now()
	}
	j.mu.Unlock()
	if shouldWatch && grace > 0 {
		go func(detachedAt time.Time) {
			t := time.NewTimer(grace)
			defer t.Stop()
			<-t.C
			j.mu.Lock()
			stillOrphan := (j.readers == 0 && !j.done && j.lastDetachAt.Equal(detachedAt))
			cancel := j.cancelUpstream
			j.mu.Unlock()
			if stillOrphan && cancel != nil {
				log.Printf("[RAM-BUF] job=%s orphan >%s with no reconnect -> canceling upstream cleanly", j.id, grace)
				cancel()
			}
		}(time.Now())
	}
}

type ramStreamStore struct {
	mu       sync.Mutex
	byID     map[string]*ramStreamJob
	byFP     map[string]*ramStreamJob
	order    []string
	syncHits int64
	orphanGr time.Duration
}

func newRamStreamStore() *ramStreamStore {
	return &ramStreamStore{
		byID:     make(map[string]*ramStreamJob),
		byFP:     make(map[string]*ramStreamJob),
		orphanGr: ramOrphanGrace,
	}
}

func computeChatFingerprint(ownerKey, modelName string, payload map[string]any) string {
	// Hash ownerKey + model + messages + max_tokens so identical Harness retries match 100%
	h := sha256.New()
	h.Write([]byte(ownerKey))
	h.Write([]byte("|"))
	h.Write([]byte(modelName))
	h.Write([]byte("|"))
	if msgs, ok := payload["messages"]; ok {
		b, _ := json.Marshal(msgs)
		h.Write(b)
	}
	if mt, ok := payload["max_tokens"]; ok {
		b, _ := json.Marshal(mt)
		h.Write([]byte("|mt="))
		h.Write(b)
	}
	return hex.EncodeToString(h.Sum(nil))[:32]
}

func (s *ramStreamStore) pruneLocked(now time.Time) {
	kept := s.order[:0]
	for _, id := range s.order {
		j := s.byID[id]
		if j == nil {
			continue
		}
		j.mu.Lock()
		expired := j.done && j.readers == 0 && now.Sub(j.lastActivity) > ramJobTTL
		fp := j.fingerprint
		j.mu.Unlock()
		if expired {
			delete(s.byID, id)
			if s.byFP[fp] == j {
				delete(s.byFP, fp)
			}
			continue
		}
		kept = append(kept, id)
	}
	s.order = kept
	for len(s.order) > ramMaxJobs {
		evictIdx := -1
		for i, id := range s.order {
			j := s.byID[id]
			if j == nil {
				evictIdx = i
				break
			}
			j.mu.Lock()
			canEvict := (j.readers == 0 && j.done)
			j.mu.Unlock()
			if canEvict {
				evictIdx = i
				break
			}
		}
		if evictIdx < 0 {
			break
		}
		evID := s.order[evictIdx]
		s.order = append(s.order[:evictIdx], s.order[evictIdx+1:]...)
		if j := s.byID[evID]; j != nil {
			delete(s.byID, evID)
			if s.byFP[j.fingerprint] == j {
				delete(s.byFP, j.fingerprint)
			}
		}
	}
}

func (s *ramStreamStore) evictFingerprint(j *ramStreamJob) {
	if s == nil || j == nil || j.fingerprint == "" {
		return
	}
	s.mu.Lock()
	if s.byFP[j.fingerprint] == j {
		delete(s.byFP, j.fingerprint)
	}
	s.mu.Unlock()
}

func (s *ramStreamStore) markDelivered(j *ramStreamJob) {
	if j == nil {
		return
	}
	j.mu.Lock()
	j.delivered = true
	j.mu.Unlock()
	s.evictFingerprint(j)
}

func (s *ramStreamStore) FindOrCreate(reqJobID, fp, model string, startFn func(ctx context.Context, j *ramStreamJob)) (*ramStreamJob, bool) {
	now := time.Now()
	s.mu.Lock()
	s.pruneLocked(now)

	// 1) Explicit X-MI50-Job-Id match (only healthy active or complete [DONE] jobs)
	if reqJobID != "" {
		if j := s.byID[reqJobID]; j != nil {
			j.mu.Lock()
			usable := (j.errMsg == "" && (j.httpStatus == 0 || j.httpStatus < 400) && (!j.done || j.hasDoneMarker))
			j.mu.Unlock()
			if usable {
				s.mu.Unlock()
				atomic.AddInt64(&s.syncHits, 1)
				return j, true
			}
		}
	}

	// 2) Automatic fingerprint match ONLY for Harness/Client retry after mid-stream disconnect:
	//    - Never reuse errored/truncated/empty jobs (must have !done OR hasDoneMarker).
	//    - Never replay an already-delivered normal chat so repeat messages/tests always generate fresh!
	if fp != "" {
		if j := s.byFP[fp]; j != nil {
			j.mu.Lock()
			usable := (j.errMsg == "" &&
				(j.httpStatus == 0 || j.httpStatus < 400) &&
				!j.delivered &&
				(!j.done || j.hasDoneMarker) &&
				now.Sub(j.lastActivity) <= ramJobTTL)
			j.mu.Unlock()
			if usable {
				s.mu.Unlock()
				atomic.AddInt64(&s.syncHits, 1)
				return j, true
			}
			// Stale / broken / delivered entry -> drop from fingerprint index immediately
			delete(s.byFP, fp)
		}
	}

	id := randHex8()
	upCtx, cancel := context.WithCancel(context.Background())
	j := newRamStreamJob(id, fp, model, cancel)
	s.byID[id] = j
	if fp != "" {
		s.byFP[fp] = j
	}
	s.order = append(s.order, id)
	s.mu.Unlock()

	go startFn(upCtx, j)
	return j, false
}

func (s *ramStreamStore) Stats() map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	totalBytes := 0
	activeJobs := 0
	for _, j := range s.byID {
		j.mu.Lock()
		totalBytes += j.totalBytes
		if !j.done {
			activeJobs++
		}
		j.mu.Unlock()
	}
	return map[string]any{
		"ram_jobs":      len(s.byID),
		"ram_active":    activeJobs,
		"ram_bytes":     totalBytes,
		"ram_sync_hits": atomic.LoadInt64(&s.syncHits),
	}
}

func doLlamaChatPostCtx(ctx context.Context, llamaBase string, outBody []byte) (*http.Response, error) {
	var lastErr error
	backoffs := []time.Duration{50 * time.Millisecond, 200 * time.Millisecond, 500 * time.Millisecond}
	for attempt := 0; attempt < 3; attempt++ {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		upReq, err := http.NewRequestWithContext(ctx, http.MethodPost, llamaBase+"/v1/chat/completions", bytes.NewReader(outBody))
		if err != nil {
			return nil, err
		}
		upReq.Header.Set("Content-Type", "application/json")
		resp, err := llamaCli.Do(upReq)
		if err == nil {
			if (resp.StatusCode == http.StatusBadGateway || resp.StatusCode == http.StatusServiceUnavailable || resp.StatusCode == http.StatusGatewayTimeout) && attempt < 2 && ctx.Err() == nil {
				_ = resp.Body.Close()
				time.Sleep(backoffs[attempt])
				continue
			}
			return resp, nil
		}
		lastErr = err
		if attempt < 2 && ctx.Err() == nil {
			time.Sleep(backoffs[attempt])
		}
	}
	return nil, lastErr
}

// runLlamaToRamProducer drains llama-server at 100% GPU speed into RAM with zero network backpressure.
func runLlamaToRamProducer(ctx context.Context, llamaBase string, outBody []byte, store *ramStreamStore, j *ramStreamJob) {
	defer func() {
		if j.cancelUpstream != nil {
			j.cancelUpstream()
		}
	}()
	resp, err := doLlamaChatPostCtx(ctx, llamaBase, outBody)
	if err != nil {
		log.Printf("[RAM-BUF] job=%s llama dial/post error (body=%dB): %v", j.id, len(outBody), err)
		j.setUpstreamHeaders(http.StatusServiceUnavailable, "application/json; charset=utf-8", nil)
		j.finish("Model AI (llama-server :1234) chua khoi dong hoac dang nap model. Hay vao Web chon Model -> Khoi dong!")
		store.evictFingerprint(j)
		return
	}
	defer resp.Body.Close()

	ct := resp.Header.Get("Content-Type")
	if resp.StatusCode >= 400 {
		errRaw, _ := io.ReadAll(io.LimitReader(resp.Body, 16384))
		j.setUpstreamHeaders(resp.StatusCode, ct, errRaw)
		msg := strings.TrimSpace(string(errRaw))
		if msg == "" {
			msg = fmt.Sprintf("llama-server HTTP %d", resp.StatusCode)
		}
		j.finish(msg)
		store.evictFingerprint(j)
		return
	}

	j.setUpstreamHeaders(resp.StatusCode, ct, nil)
	rd := bufio.NewReaderSize(resp.Body, 64*1024)
	for {
		ln, rErr := rd.ReadBytes('\n')
		if len(ln) > 0 {
			j.appendChunk(ln)
		}
		if rErr != nil {
			j.mu.Lock()
			gotDone := j.hasDoneMarker
			j.mu.Unlock()
			if rErr != io.EOF {
				if ctx.Err() == nil {
					log.Printf("[RAM-BUF] job=%s upstream read error (evicting): %v", j.id, rErr)
				}
				j.finish("Ket noi llama-server bi ngat giua chung: " + rErr.Error())
				store.evictFingerprint(j)
				return
			}
			if !gotDone {
				log.Printf("[RAM-BUF] job=%s upstream EOF without [DONE] (evicting)", j.id)
				j.finish("llama-server dong ket noi truoc khi hoan tat [DONE]")
				store.evictFingerprint(j)
				return
			}
			j.finish("")
			return
		}
	}
}

// streamRamJobToClient streams buffered RAM chunks first, then follows live tokens with 3s/15s anti-524 keepalive.
func streamRamJobToClient(ctx context.Context, w http.ResponseWriter, flusher http.Flusher, store *ramStreamStore, j *ramStreamJob, reused bool, earlyWait time.Duration, orphanGrace time.Duration) {
	j.addReader()
	defer j.removeReader(orphanGrace)

	// Wait briefly (<=1.5s) for fast upstream 4xx/5xx so callers still get real HTTP status codes.
	if !reused && earlyWait > 0 {
		deadline := time.Now().Add(earlyWait)
		for {
			j.mu.Lock()
			ready := j.headersReady || j.done
			j.mu.Unlock()
			if ready || time.Now().After(deadline) || ctx.Err() != nil {
				break
			}
			time.Sleep(25 * time.Millisecond)
		}
	}
	if ctx.Err() != nil {
		return
	}

	// If upstream already failed with 4xx/5xx BEFORE we opened SSE, return real HTTP status JSON.
	j.mu.Lock()
	fastFail := j.headersReady && (j.httpStatus >= 400 || (j.done && j.errMsg != "" && len(j.chunks) == 0))
	stCode := j.httpStatus
	ct := j.httpContentTyp
	errBody := j.httpErrBody
	errMsg := j.errMsg
	j.mu.Unlock()

	if fastFail {
		setCORS(w)
		if stCode >= 400 && len(errBody) > 0 {
			if ct == "" {
				ct = "application/json; charset=utf-8"
			}
			w.Header().Set("Content-Type", ct)
			w.WriteHeader(stCode)
			_, _ = w.Write(errBody)
			return
		}
		if stCode < 400 {
			stCode = http.StatusServiceUnavailable
		}
		writeJSON(w, stCode, map[string]any{
			"error": map[string]any{"message": errMsg, "type": "server_unavailable"},
		})
		return
	}

	// Open SSE stream immediately (anti-524 + Harness RAM sync headers).
	setCORS(w)
	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("X-Accel-Buffering", "no")
	w.Header().Set("X-MI50-Job-Id", j.id)
	if reused {
		w.Header().Set("X-MI50-RAM-Sync", "hit")
	} else {
		w.Header().Set("X-MI50-RAM-Sync", "live")
	}
	w.WriteHeader(http.StatusOK)

	chunk0, _ := json.Marshal(map[string]any{
		"id":      "chatcmpl-" + j.id,
		"object":  "chat.completion.chunk",
		"created": time.Now().Unix(),
		"model":   j.model,
		"choices": []any{map[string]any{"index": 0, "delta": map[string]any{"role": "assistant", "content": ""}, "finish_reason": nil}},
	})
	_, _ = w.Write(append(append([]byte("data: "), chunk0...), []byte("\n\n")...))
	flusher.Flush()

	// Wake cond when ctx cancels or periodic 1s ticker fires for keepalive.
	stopWake := make(chan struct{})
	defer close(stopWake)
	go func() {
		tk := time.NewTicker(1 * time.Second)
		defer tk.Stop()
		for {
			select {
			case <-stopWake:
				return
			case <-ctx.Done():
				j.cond.Broadcast()
				return
			case <-tk.C:
				j.cond.Broadcast()
			}
		}
	}()

	cursor := 0
	lastKa := time.Now()
	lastData := time.Now()

	for {
		if ctx.Err() != nil {
			return
		}
		j.mu.Lock()
		for cursor >= len(j.chunks) && !j.done && ctx.Err() == nil {
			now := time.Now()
			if now.Sub(lastData) >= 15*time.Second || now.Sub(lastKa) >= 3*time.Second {
				break
			}
			j.cond.Wait()
		}
		var batch [][]byte
		if cursor < len(j.chunks) {
			batch = make([][]byte, len(j.chunks)-cursor)
			copy(batch, j.chunks[cursor:])
			cursor = len(j.chunks)
		}
		isDone := j.done
		upErr := j.errMsg
		j.mu.Unlock()

		if ctx.Err() != nil {
			return
		}

		if len(batch) > 0 {
			for _, ln := range batch {
				if _, wErr := w.Write(ln); wErr != nil {
					return
				}
			}
			flusher.Flush()
			now := time.Now()
			lastKa = now
			lastData = now
			continue
		}

		if isDone {
			if upErr != "" {
				errChunk, _ := json.Marshal(map[string]any{"error": map[string]any{"message": upErr, "type": "upstream_error"}})
				_, _ = w.Write(append(append([]byte("data: "), errChunk...), []byte("\n\ndata: [DONE]\n\n")...))
				flusher.Flush()
			} else {
				store.markDelivered(j)
			}
			return
		}

		now := time.Now()
		if now.Sub(lastData) >= 15*time.Second {
			hb, _ := json.Marshal(map[string]any{
				"id":      "chatcmpl-" + j.id,
				"object":  "chat.completion.chunk",
				"created": now.Unix(),
				"model":   j.model,
				"choices": []any{map[string]any{"index": 0, "delta": map[string]any{}, "finish_reason": nil}},
			})
			if _, wErr := w.Write(append(append([]byte("data: "), hb...), []byte("\n\n")...)); wErr != nil {
				return
			}
			flusher.Flush()
			lastKa = now
			lastData = now
		} else if now.Sub(lastKa) >= 3*time.Second {
			if _, wErr := w.Write([]byte(": keepalive\n\n")); wErr != nil {
				return
			}
			flusher.Flush()
			lastKa = now
		}
	}
}
