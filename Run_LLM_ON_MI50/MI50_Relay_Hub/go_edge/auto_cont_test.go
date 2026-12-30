package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestAutoContinueStreamMergesLengthToStop(t *testing.T) {
	var calls int32
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := atomic.AddInt32(&calls, 1)
		w.Header().Set("Content-Type", "text/event-stream")
		fl := w.(http.Flusher)
		switch n {
		case 1:
			fmt.Fprint(w, "data: {\"id\":\"c1\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"Part1 \"},\"finish_reason\":null}]}\n\n")
			fmt.Fprint(w, "data: {\"id\":\"c1\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"length\"}],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":5,\"total_tokens\":15}}\n\n")
			fmt.Fprint(w, "data: [DONE]\n\n")
		case 2:
			fmt.Fprint(w, "data: {\"id\":\"c2\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"Part2 \"},\"finish_reason\":null}]}\n\n")
			fmt.Fprint(w, "data: {\"id\":\"c2\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"length\"}],\"usage\":{\"prompt_tokens\":20,\"completion_tokens\":6,\"total_tokens\":26}}\n\n")
			fmt.Fprint(w, "data: [DONE]\n\n")
		default:
			fmt.Fprint(w, "data: {\"id\":\"c3\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"End!\"},\"finish_reason\":null}]}\n\n")
			fmt.Fprint(w, "data: {\"id\":\"c3\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":30,\"completion_tokens\":4,\"total_tokens\":34}}\n\n")
			fmt.Fprint(w, "data: [DONE]\n\n")
		}
		fl.Flush()
	}))
	defer mock.Close()

	store := newRamStreamStore()
	cfg := AutoContConfig{Enabled: true, AutoContinue: true, MaxContinues: 3}
	base := map[string]any{"model": "m", "stream": true, "messages": []any{map[string]any{"role": "user", "content": "hi"}}}
	job, _ := store.FindOrCreate("", "fp-ac-1", "m", func(ctx context.Context, j *ramStreamJob) {
		runLlamaAutoContStream(ctx, mock.URL, base, store, j, cfg)
	})

	rec := httptest.NewRecorder()
	streamRamJobToClient(context.Background(), rec, rec, store, job, false, 500*time.Millisecond, 5*time.Second)
	out := rec.Body.String()

	if atomic.LoadInt32(&calls) != 3 {
		t.Fatalf("expected 3 upstream calls (length->length->stop), got %d", calls)
	}
	if !strings.Contains(out, "Part1 ") || !strings.Contains(out, "Part2 ") || !strings.Contains(out, "End!") {
		t.Fatalf("missing merged parts in SSE: %s", out)
	}
	if strings.Count(out, "data: [DONE]") != 1 {
		t.Fatalf("expected exactly 1 [DONE], got %d", strings.Count(out, "data: [DONE]"))
	}
	if !strings.Contains(out, `"total_tokens":75`) {
		t.Fatalf("expected summed total_tokens=75, got: %s", out)
	}
	if !strings.Contains(out, `"finish_reason":"stop"`) {
		t.Fatalf("expected final finish_reason=stop, got: %s", out)
	}
}

func TestAutoContinueSkipsOnToolCalls(t *testing.T) {
	var calls int32
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(&calls, 1)
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "data: {\"id\":\"t1\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"function\":{\"name\":\"bash\",\"arguments\":\"{}\"}}]},\"finish_reason\":null}]}\n\n")
		fmt.Fprint(w, "data: {\"id\":\"t1\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"length\"}]}\n\n")
		fmt.Fprint(w, "data: [DONE]\n\n")
	}))
	defer mock.Close()

	store := newRamStreamStore()
	cfg := AutoContConfig{Enabled: true, AutoContinue: true, MaxContinues: 3}
	base := map[string]any{"model": "m", "stream": true, "messages": []any{map[string]any{"role": "user", "content": "run"}}}
	job, _ := store.FindOrCreate("", "fp-ac-tc", "m", func(ctx context.Context, j *ramStreamJob) {
		runLlamaAutoContStream(ctx, mock.URL, base, store, j, cfg)
	})
	rec := httptest.NewRecorder()
	streamRamJobToClient(context.Background(), rec, rec, store, job, false, 500*time.Millisecond, 5*time.Second)

	if atomic.LoadInt32(&calls) != 1 {
		t.Fatalf("must NOT auto-continue when tool_calls emitted, got %d calls", calls)
	}
}

func TestAutoContinueNonStream(t *testing.T) {
	var calls int32
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := atomic.AddInt32(&calls, 1)
		w.Header().Set("Content-Type", "application/json")
		if n == 1 {
			fmt.Fprint(w, `{"id":"n1","choices":[{"index":0,"finish_reason":"length","message":{"role":"assistant","content":"Hello "}}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}`)
		} else {
			fmt.Fprint(w, `{"id":"n2","choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":"World"}}],"usage":{"prompt_tokens":18,"completion_tokens":3,"total_tokens":21}}`)
		}
	}))
	defer mock.Close()

	cfg := AutoContConfig{Enabled: true, AutoContinue: true, MaxContinues: 3}
	base := map[string]any{"model": "m", "stream": false, "messages": []any{map[string]any{"role": "user", "content": "hi"}}}
	st, _, raw, err := runAutoContinueNonStream(context.Background(), mock.URL, base, cfg)
	if err != nil || st != 200 {
		t.Fatalf("unexpected err=%v st=%d", err, st)
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("bad json: %v", err)
	}
	msg := doc["choices"].([]any)[0].(map[string]any)["message"].(map[string]any)
	if msg["content"] != "Hello World" {
		t.Fatalf("expected merged 'Hello World', got %q", msg["content"])
	}
	if int(doc["usage"].(map[string]any)["total_tokens"].(float64)) != 36 {
		t.Fatalf("expected total_tokens=36, got %v", doc["usage"])
	}
}

func TestAutoCompactionPreservesSystemAndToolPairs(t *testing.T) {
	var sumCalls int32
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(&sumCalls, 1)
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"choices":[{"message":{"content":"Tom tat ngan gon: da sua loi A va B."}}]}`)
	}))
	defer mock.Close()

	// Reset cache cleanly
	compactCache.mu.Lock()
	compactCache.entries = nil
	compactCache.mu.Unlock()

	big := strings.Repeat("noi dung dai de test nen ngu canh ", 40)
	msgs := []any{
		map[string]any{"role": "system", "content": "SYS_KEEP"},
		map[string]any{"role": "user", "content": "u1 " + big},
		map[string]any{"role": "assistant", "content": "a1 " + big},
		map[string]any{"role": "user", "content": "u2 " + big},
		map[string]any{"role": "assistant", "content": "a2 " + big},
		map[string]any{"role": "assistant", "content": "", "tool_calls": []any{map[string]any{"id": "t1", "function": map[string]any{"name": "ls"}}}},
		map[string]any{"role": "tool", "tool_call_id": "t1", "content": "file.go"},
		map[string]any{"role": "user", "content": "u_last"},
	}
	payload := map[string]any{"model": "m", "messages": msgs}
	cfg := AutoContConfig{Enabled: true, AutoCompact: true, CompactThresholdPct: 50, KeepLastMsgs: 2}
	compacted, newEst := maybeCompactPayload(context.Background(), mock.URL, payload, cfg, 1000)
	if !compacted {
		t.Fatalf("expected compaction to trigger (newEst=%d)", newEst)
	}
	// Repeating identical middle messages MUST hit cache (0 extra LLM calls!)
	payload2 := map[string]any{"model": "m", "messages": msgs}
	compacted2, _ := maybeCompactPayload(context.Background(), mock.URL, payload2, cfg, 1000)
	if !compacted2 || atomic.LoadInt32(&sumCalls) != 1 {
		t.Fatalf("expected cached compaction (compacted2=%v sumCalls=%d)", compacted2, sumCalls)
	}
	after := payload["messages"].([]any)
	// Leading system preserved
	if after[0].(map[string]any)["content"] != "SYS_KEEP" {
		t.Fatalf("lost leading system message: %v", after[0])
	}
	// Summary injected
	if !strings.Contains(after[1].(map[string]any)["content"].(string), "MI50 AUTO-COMPACT SUMMARY") {
		t.Fatalf("missing summary message: %v", after[1])
	}
	// Tool pair preserved intact (not orphaned!)
	foundTC, foundTool := false, false
	for _, x := range after {
		m := x.(map[string]any)
		if _, ok := m["tool_calls"]; ok {
			foundTC = true
		}
		if m["role"] == "tool" {
			foundTool = true
		}
	}
	if !foundTC || !foundTool {
		t.Fatalf("tool_calls/tool pair broken: tc=%v tool=%v msgs=%v", foundTC, foundTool, after)
	}
}
