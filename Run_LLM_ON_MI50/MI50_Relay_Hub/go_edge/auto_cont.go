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
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type AutoContConfig struct {
	Enabled             bool `json:"enabled"`
	AutoContinue        bool `json:"auto_continue"`
	MaxContinues        int  `json:"max_continues"`
	AutoCompact         bool `json:"auto_compact"`
	CompactThresholdPct int  `json:"compact_threshold_pct"`
	KeepLastMsgs        int  `json:"keep_last_msgs"`
}

var (
	autoContCache struct {
		mu      sync.Mutex
		modTime time.Time
		cfg     AutoContConfig
		loaded  bool
	}
	nCtxCache struct {
		mu        sync.Mutex
		val       int
		fetchedAt time.Time
		baseURL   string
	}
	compactCache struct {
		mu      sync.Mutex
		entries []compactCacheEntry
	}
)

type compactCacheEntry struct {
	hash      string
	firstKey  string
	count     int
	summary   string
	updatedAt time.Time
}

func defaultAutoContConfig() AutoContConfig {
	return AutoContConfig{
		Enabled:             true,
		AutoContinue:        true,
		MaxContinues:        3,
		AutoCompact:         true,
		CompactThresholdPct: 85,
		KeepLastMsgs:        6,
	}
}

func autoContConfigPath() string {
	if p := strings.TrimSpace(os.Getenv("MI50_AUTOCONT_CONFIG_FILE")); p != "" {
		return p
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".mi50_autocont_config.json")
}

func normalizeAutoContConfig(c AutoContConfig) AutoContConfig {
	if c.MaxContinues < 0 {
		c.MaxContinues = 0
	}
	if c.MaxContinues > 6 {
		c.MaxContinues = 6
	}
	if c.CompactThresholdPct < 50 {
		c.CompactThresholdPct = 50
	}
	if c.CompactThresholdPct > 95 {
		c.CompactThresholdPct = 95
	}
	if c.KeepLastMsgs < 2 {
		c.KeepLastMsgs = 2
	}
	if c.KeepLastMsgs > 24 {
		c.KeepLastMsgs = 24
	}
	return c
}

func loadAutoContConfig() AutoContConfig {
	p := autoContConfigPath()
	st, err := os.Stat(p)
	autoContCache.mu.Lock()
	defer autoContCache.mu.Unlock()
	if err != nil {
		return defaultAutoContConfig()
	}
	if autoContCache.loaded && st.ModTime().Equal(autoContCache.modTime) {
		return autoContCache.cfg
	}
	raw, err := os.ReadFile(p)
	if err != nil {
		return defaultAutoContConfig()
	}
	c := defaultAutoContConfig()
	if err := json.Unmarshal(raw, &c); err != nil {
		return defaultAutoContConfig()
	}
	c = normalizeAutoContConfig(c)
	autoContCache.cfg = c
	autoContCache.modTime = st.ModTime()
	autoContCache.loaded = true
	return c
}

func shouldBypassAutoCont(r *http.Request) bool {
	if r == nil {
		return false
	}
	v := strings.ToLower(strings.TrimSpace(r.Header.Get("X-MI50-AutoCont")))
	return v == "off" || v == "0" || v == "false"
}

func fetchLlamaNCtx(ctx context.Context, llamaBase string) int {
	nCtxCache.mu.Lock()
	if nCtxCache.baseURL == llamaBase && nCtxCache.val > 0 && time.Since(nCtxCache.fetchedAt) < 15*time.Second {
		v := nCtxCache.val
		nCtxCache.mu.Unlock()
		return v
	}
	nCtxCache.mu.Unlock()

	hc := &http.Client{Timeout: 1500 * time.Millisecond}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.TrimRight(llamaBase, "/")+"/props", nil)
	if err != nil {
		return 0
	}
	resp, err := hc.Do(req)
	if err != nil {
		return 0
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return 0
	}
	var doc struct {
		DefaultGenerationSettings struct {
			NCtx int `json:"n_ctx"`
		} `json:"default_generation_settings"`
		NCtx int `json:"n_ctx"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 512*1024)).Decode(&doc); err != nil {
		return 0
	}
	v := doc.DefaultGenerationSettings.NCtx
	if v <= 0 {
		v = doc.NCtx
	}
	if v > 0 {
		nCtxCache.mu.Lock()
		nCtxCache.baseURL = llamaBase
		nCtxCache.val = v
		nCtxCache.fetchedAt = time.Now()
		nCtxCache.mu.Unlock()
	}
	return v
}

func estimatePayloadTokens(payload map[string]any) int {
	chars := 0
	if msgs, ok := payload["messages"].([]any); ok {
		b, err := json.Marshal(msgs)
		if err == nil {
			chars += len(b)
		}
	}
	if tools, ok := payload["tools"].([]any); ok && len(tools) > 0 {
		b, err := json.Marshal(tools)
		if err == nil {
			chars += len(b)
		}
	}
	// Realistic estimate (~4 bytes/token) to avoid premature compaction on large JSON/code histories
	return (chars + 3) / 4
}

// safeCompactSplitIndex returns (prefixEnd, tailStart) where:
// - msgs[0:prefixEnd] are leading system messages (kept verbatim)
// - msgs[prefixEnd:tailStart] are old middle turns to summarize
// - msgs[tailStart:] are recent turns (kept verbatim, never splitting a tool message from its assistant.tool_calls!)
func safeCompactSplitIndex(msgs []any, keepLast int) (int, int) {
	n := len(msgs)
	prefixEnd := 0
	for prefixEnd < n {
		m, ok := msgs[prefixEnd].(map[string]any)
		if !ok {
			break
		}
		if role, _ := m["role"].(string); role == "system" {
			prefixEnd++
			continue
		}
		break
	}
	if n-prefixEnd <= keepLast+1 {
		return prefixEnd, prefixEnd
	}
	tailStart := n - keepLast
	if tailStart <= prefixEnd {
		return prefixEnd, prefixEnd
	}
	// Walk backward so we never orphan a tool message or leave tool_calls without its responses
	for tailStart > prefixEnd {
		m, ok := msgs[tailStart].(map[string]any)
		if !ok {
			break
		}
		role, _ := m["role"].(string)
		if role == "tool" {
			tailStart--
			continue
		}
		break
	}
	if tailStart <= prefixEnd+1 {
		return prefixEnd, prefixEnd
	}
	return prefixEnd, tailStart
}

func msgTextSnippet(m map[string]any, maxChars int) string {
	role, _ := m["role"].(string)
	var sb strings.Builder
	switch c := m["content"].(type) {
	case string:
		sb.WriteString(c)
	case []any:
		for _, p := range c {
			if pm, ok := p.(map[string]any); ok {
				if t, ok := pm["text"].(string); ok {
					sb.WriteString(t)
					sb.WriteString(" ")
				}
			}
		}
	}
	if tcs, ok := m["tool_calls"].([]any); ok && len(tcs) > 0 {
		sb.WriteString(" [tool_calls: ")
		for i, tc := range tcs {
			if i > 0 {
				sb.WriteString(", ")
			}
			if tm, ok := tc.(map[string]any); ok {
				if fn, ok := tm["function"].(map[string]any); ok {
					nm, _ := fn["name"].(string)
					sb.WriteString(nm)
				}
			}
		}
		sb.WriteString("]")
	}
	txt := strings.TrimSpace(sb.String())
	if len(txt) > maxChars {
		txt = txt[:maxChars] + "..."
	}
	return fmt.Sprintf("[%s] %s", role, txt)
}

func hashMsgsSlice(msgs []any) string {
	b, _ := json.Marshal(msgs)
	s := sha256.Sum256(b)
	return hex.EncodeToString(s[:])[:24]
}

func msgKey(m any) string {
	if m == nil {
		return ""
	}
	b, _ := json.Marshal(m)
	s := sha256.Sum256(b)
	return hex.EncodeToString(s[:])[:16]
}

func lookupCompactCache(middle []any) (exact string, baseSummary string, baseCount int) {
	if len(middle) == 0 {
		return "", "", 0
	}
	h := hashMsgsSlice(middle)
	fk := msgKey(middle[0])
	now := time.Now()
	compactCache.mu.Lock()
	defer compactCache.mu.Unlock()
	kept := compactCache.entries[:0]
	for _, e := range compactCache.entries {
		if now.Sub(e.updatedAt) > 60*time.Minute {
			continue
		}
		kept = append(kept, e)
		if e.hash == h {
			return e.summary, "", 0
		}
		if e.firstKey == fk && e.count > 0 && e.count < len(middle) && len(middle)-e.count <= 12 && e.count > baseCount {
			baseSummary = e.summary
			baseCount = e.count
		}
	}
	compactCache.entries = kept
	return "", baseSummary, baseCount
}

func storeCompactCache(middle []any, summary string) {
	if len(middle) == 0 || summary == "" {
		return
	}
	h := hashMsgsSlice(middle)
	fk := msgKey(middle[0])
	now := time.Now()
	compactCache.mu.Lock()
	defer compactCache.mu.Unlock()
	for i := range compactCache.entries {
		if compactCache.entries[i].hash == h {
			compactCache.entries[i].summary = summary
			compactCache.entries[i].updatedAt = now
			return
		}
	}
	compactCache.entries = append(compactCache.entries, compactCacheEntry{
		hash:      h,
		firstKey:  fk,
		count:     len(middle),
		summary:   summary,
		updatedAt: now,
	})
	if len(compactCache.entries) > 16 {
		compactCache.entries = compactCache.entries[len(compactCache.entries)-16:]
	}
}

func summarizeMessagesWithLlama(ctx context.Context, llamaBase string, middle []any) (string, error) {
	exact, baseSummary, baseCount := lookupCompactCache(middle)
	if exact != "" {
		log.Printf("[AUTO-COMPACT] cache HIT (%d msgs, 0ms)", len(middle))
		return exact, nil
	}
	var transcript strings.Builder
	const maxTranscriptChars = 24000
	sliceToRead := middle
	if baseSummary != "" && baseCount > 0 && baseCount < len(middle) {
		transcript.WriteString("[TOM TAT CU]\n")
		transcript.WriteString(baseSummary)
		transcript.WriteString("\n\n[LUOT MOI CAN GOP THEM]\n")
		sliceToRead = middle[baseCount:]
	}
	for _, raw := range sliceToRead {
		m, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		sn := msgTextSnippet(m, 1200)
		if transcript.Len()+len(sn) > maxTranscriptChars {
			transcript.WriteString("\n... [luoc bo phan trung gian qua dai] ...\n")
			break
		}
		transcript.WriteString(sn)
		transcript.WriteString("\n")
	}
	reqBody := map[string]any{
		"model": "local",
		"messages": []any{
			map[string]any{
				"role":    "system",
				"content": "Tom tat ngan gon, chinh xac cac thong tin quan trong, quyet dinh, ten file, ma loi, thong so va ket qua tu lich su hoi thoai sau de AI co the lam viec tiep khong mat ngu canh. Khong bia dat.",
			},
			map[string]any{
				"role":    "user",
				"content": transcript.String(),
			},
		},
		"temperature":      0.1,
		"max_tokens":       2048,
		"reasoning_effort": "low",
		"stream":           false,
	}
	for attempt := 0; attempt < 2; attempt++ {
		b, _ := json.Marshal(reqBody)
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(llamaBase, "/")+"/v1/chat/completions", bytes.NewReader(b))
		if err != nil {
			return "", err
		}
		req.Header.Set("Content-Type", "application/json")
		resp, err := llamaCli.Do(req)
		if err != nil {
			return "", err
		}
		bodyBytes, _ := io.ReadAll(io.LimitReader(resp.Body, 256*1024))
		resp.Body.Close()
		if resp.StatusCode >= 400 {
			low := strings.ToLower(string(bodyBytes))
			if attempt == 0 && (strings.Contains(low, "reasoning_effort") || strings.Contains(low, "template")) {
				delete(reqBody, "reasoning_effort")
				continue
			}
			return "", fmt.Errorf("compact HTTP %d", resp.StatusCode)
		}
		var out struct {
			Choices []struct {
				Message struct {
					Content          string `json:"content"`
					ReasoningContent string `json:"reasoning_content"`
				} `json:"message"`
			} `json:"choices"`
		}
		if err := json.Unmarshal(bodyBytes, &out); err != nil {
			return "", err
		}
		if len(out.Choices) == 0 {
			return "", fmt.Errorf("compact empty choices")
		}
		txt := strings.TrimSpace(out.Choices[0].Message.Content)
		if txt == "" {
			return "", fmt.Errorf("compact empty summary")
		}
		storeCompactCache(middle, txt)
		return txt, nil
	}
	return "", fmt.Errorf("compact failed")
}

// maybeCompactPayload checks estimated prompt tokens against n_ctx threshold and compresses old middle turns if needed.
// Always fails open on error so user requests are never broken.
func maybeCompactPayload(ctx context.Context, llamaBase string, payload map[string]any, cfg AutoContConfig, nCtx int) (bool, int) {
	if !cfg.Enabled || !cfg.AutoCompact || payload == nil {
		return false, 0
	}
	msgs, ok := payload["messages"].([]any)
	if !ok || len(msgs) <= cfg.KeepLastMsgs+2 {
		return false, 0
	}
	if nCtx <= 0 {
		nCtx = fetchLlamaNCtx(ctx, llamaBase)
	}
	if nCtx <= 0 {
		return false, 0
	}
	est := estimatePayloadTokens(payload)
	limit := nCtx * cfg.CompactThresholdPct / 100
	if est < limit {
		return false, est
	}
	prefixEnd, tailStart := safeCompactSplitIndex(msgs, cfg.KeepLastMsgs)
	if tailStart <= prefixEnd+1 {
		return false, est
	}
	summary, err := summarizeMessagesWithLlama(ctx, llamaBase, msgs[prefixEnd:tailStart])
	if err != nil {
		log.Printf("[AUTO-COMPACT] skipped (fail-open): %v", err)
		return false, est
	}
	newMsgs := make([]any, 0, prefixEnd+1+(len(msgs)-tailStart))
	newMsgs = append(newMsgs, msgs[:prefixEnd]...)
	newMsgs = append(newMsgs, map[string]any{
		"role":    "system",
		"content": "[MI50 AUTO-COMPACT SUMMARY - Cac luot hoi thoai cu da duoc nen tu dong de tranh tran context]\n" + summary,
	})
	newMsgs = append(newMsgs, msgs[tailStart:]...)
	payload["messages"] = newMsgs
	newEst := estimatePayloadTokens(payload)
	log.Printf("[AUTO-COMPACT] compacted %d->%d msgs (%d->%d est tok, n_ctx=%d, thr=%d%%)", len(msgs), len(newMsgs), est, newEst, nCtx, cfg.CompactThresholdPct)
	return true, newEst
}

func buildContinuePayload(basePayload map[string]any, totalContent string) map[string]any {
	cp := make(map[string]any, len(basePayload)+1)
	for k, v := range basePayload {
		cp[k] = v
	}
	origMsgs, _ := basePayload["messages"].([]any)
	newMsgs := make([]any, 0, len(origMsgs)+2)
	newMsgs = append(newMsgs, origMsgs...)
	newMsgs = append(newMsgs, map[string]any{"role": "assistant", "content": totalContent})
	newMsgs = append(newMsgs, map[string]any{"role": "user", "content": "Tiep tuc chinh xac tu cho vua bi cat. Khong lap lai phan da viet."})
	cp["messages"] = newMsgs
	return cp
}

type sseRoundStats struct {
	content       strings.Builder
	finishReason  string
	sawToolCalls  bool
	hasDone       bool
	promptTok     int64
	compTok       int64
	totalTok      int64
	cachedTok     int64
	lastID        string
	lastModel     string
	deferredFinal []byte
}

func parseSSELine(line []byte, st *sseRoundStats) (isDone bool, isFinishChunk bool) {
	tr := bytes.TrimSpace(line)
	if len(tr) == 0 || bytes.HasPrefix(tr, []byte(":")) {
		return false, false
	}
	if !bytes.HasPrefix(tr, []byte("data:")) {
		return false, false
	}
	raw := bytes.TrimSpace(bytes.TrimPrefix(tr, []byte("data:")))
	if bytes.Equal(raw, []byte("[DONE]")) {
		st.hasDone = true
		return true, false
	}
	var obj map[string]any
	if err := json.Unmarshal(raw, &obj); err != nil {
		return false, false
	}
	if id, ok := obj["id"].(string); ok && id != "" {
		st.lastID = id
	}
	if md, ok := obj["model"].(string); ok && md != "" {
		st.lastModel = md
	}
	if u, ok := obj["usage"].(map[string]any); ok {
		if v, ok := u["prompt_tokens"].(float64); ok {
			st.promptTok = int64(v)
		}
		if v, ok := u["completion_tokens"].(float64); ok {
			st.compTok = int64(v)
		}
		if v, ok := u["total_tokens"].(float64); ok {
			st.totalTok = int64(v)
		}
		if ptd, ok := u["prompt_tokens_details"].(map[string]any); ok {
			if v, ok := ptd["cached_tokens"].(float64); ok {
				st.cachedTok = int64(v)
			}
		}
	}
	if chs, ok := obj["choices"].([]any); ok && len(chs) > 0 {
		if c0, ok := chs[0].(map[string]any); ok {
			if d, ok := c0["delta"].(map[string]any); ok {
				if tcs, ok := d["tool_calls"].([]any); ok && len(tcs) > 0 {
					st.sawToolCalls = true
				}
				if txt, ok := d["content"].(string); ok && txt != "" {
					st.content.WriteString(txt)
				}
			}
			if fr, ok := c0["finish_reason"].(string); ok && fr != "" {
				st.finishReason = fr
				return false, true
			}
		}
	}
	return false, false
}

// runLlamaAutoContStream executes 1 + up to maxContinues seamless SSE rounds inside the same RAM buffer job.
func runLlamaAutoContStream(ctx context.Context, llamaBase string, basePayload map[string]any, store *ramStreamStore, j *ramStreamJob, cfg AutoContConfig) {
	defer func() {
		if j.cancelUpstream != nil {
			j.cancelUpstream()
		}
	}()

	var (
		totalContent strings.Builder
		sumPrompt    int64
		sumComp      int64
		sumTotal     int64
		sumCached    int64
		lastID       = "chatcmpl-" + j.id
		lastModel    = j.model
		finalReason  = "stop"
		curPayload   = basePayload
		maxRounds    = 1
	)
	if cfg.Enabled && cfg.AutoContinue && cfg.MaxContinues > 0 {
		maxRounds = 1 + cfg.MaxContinues
	}

	// Run Auto-Compact INSIDE the async producer goroutine so SSE stream opens immediately
	// with : keepalive every 3s (prevents Cloudflare 502 while compressing large histories!).
	if cfg.Enabled && cfg.AutoCompact {
		j.appendChunk([]byte(": mi50-auto-compact-check\n\n"))
		maybeCompactPayload(ctx, llamaBase, curPayload, cfg, 0)
	}

	for round := 0; round < maxRounds; round++ {
		outBody, _ := json.Marshal(curPayload)
		resp, err := doLlamaChatPostCtx(ctx, llamaBase, outBody)
		if err != nil {
			log.Printf("[RAM-BUF] job=%s llama dial/post error (round=%d, body=%dB): %v", j.id, round, len(outBody), err)
			if round == 0 {
				j.setUpstreamHeaders(http.StatusServiceUnavailable, "application/json; charset=utf-8", nil)
				j.finish("Model AI (llama-server :1234) chua khoi dong hoac dang nap model. Hay vao Web chon Model -> Khoi dong!")
				store.evictFingerprint(j)
				return
			}
			break
		}

		ct := resp.Header.Get("Content-Type")
		if resp.StatusCode >= 400 {
			errRaw, _ := io.ReadAll(io.LimitReader(resp.Body, 16384))
			resp.Body.Close()
			if round == 0 {
				j.setUpstreamHeaders(resp.StatusCode, ct, errRaw)
				msg := strings.TrimSpace(string(errRaw))
				if msg == "" {
					msg = fmt.Sprintf("llama-server HTTP %d", resp.StatusCode)
				}
				j.finish(msg)
				store.evictFingerprint(j)
				return
			}
			break
		}

		if round == 0 {
			j.setUpstreamHeaders(resp.StatusCode, ct, nil)
		}

		var st sseRoundStats
		rd := bufio.NewReaderSize(resp.Body, 64*1024)
		readErr := error(nil)
		var heldFinishLine []byte
		for {
			ln, rErr := rd.ReadBytes('\n')
			if len(ln) > 0 {
				isDone, isFinish := parseSSELine(ln, &st)
				if isDone {
					// Hold [DONE] until we decide whether to auto-continue
				} else if isFinish && st.finishReason == "length" && round < maxRounds-1 {
					// Hold intermediate finish_reason=length chunk in case we seamlessly continue
					heldFinishLine = append([]byte(nil), ln...)
				} else {
					j.appendChunk(ln)
				}
			}
			if rErr != nil {
				readErr = rErr
				break
			}
		}
		resp.Body.Close()

		if st.lastID != "" {
			lastID = st.lastID
		}
		if st.lastModel != "" {
			lastModel = st.lastModel
		}
		sumPrompt += st.promptTok
		sumComp += st.compTok
		sumTotal += st.totalTok
		sumCached += st.cachedTok
		if st.finishReason != "" {
			finalReason = st.finishReason
		}

		if readErr != nil && readErr != io.EOF {
			if round == 0 {
				if ctx.Err() == nil {
					log.Printf("[RAM-BUF] job=%s upstream read error (evicting): %v", j.id, readErr)
				}
				j.finish("Ket noi llama-server bi ngat giua chung: " + readErr.Error())
				store.evictFingerprint(j)
				return
			}
			break
		}
		if !st.hasDone && round == 0 {
			log.Printf("[RAM-BUF] job=%s upstream EOF without [DONE] (evicting)", j.id)
			j.finish("llama-server dong ket noi truoc khi hoan tat [DONE]")
			store.evictFingerprint(j)
			return
		}

		roundTxt := st.content.String()
		totalContent.WriteString(roundTxt)

		canContinue := (cfg.Enabled && cfg.AutoContinue &&
			st.finishReason == "length" &&
			!st.sawToolCalls &&
			strings.TrimSpace(roundTxt) != "" &&
			round < maxRounds-1 &&
			ctx.Err() == nil)

		if !canContinue {
			if len(heldFinishLine) > 0 {
				j.appendChunk(heldFinishLine)
			}
			if round > 0 && (sumTotal > 0 || sumComp > 0 || sumPrompt > 0) {
				finalChunk, _ := json.Marshal(map[string]any{
					"id":      lastID,
					"object":  "chat.completion.chunk",
					"created": time.Now().Unix(),
					"model":   lastModel,
					"choices": []any{map[string]any{"index": 0, "delta": map[string]any{}, "finish_reason": finalReason}},
					"usage": map[string]any{
						"prompt_tokens":         sumPrompt,
						"completion_tokens":     sumComp,
						"total_tokens":          sumTotal,
						"prompt_tokens_details": map[string]any{"cached_tokens": sumCached},
					},
				})
				j.appendChunk(append(append([]byte("data: "), finalChunk...), []byte("\n\n")...))
			}
			j.appendChunk([]byte("data: [DONE]\n\n"))
			j.finish("")
			return
		}

		log.Printf("[AUTO-CONT] job=%s hit finish_reason=length -> continuing seamlessly (round %d/%d, total_chars=%d)", j.id, round+1, cfg.MaxContinues, totalContent.Len())
		j.appendChunk([]byte(fmt.Sprintf(": mi50-auto-continue round=%d\n\n", round+1)))
		curPayload = buildContinuePayload(basePayload, totalContent.String())
		// Compact if the growing continuation approaches n_ctx!
		maybeCompactPayload(ctx, llamaBase, curPayload, cfg, 0)
	}

	// Safety net if loop broke after round >= 1
	j.appendChunk([]byte("data: [DONE]\n\n"))
	j.finish("")
}

// runAutoContinueNonStream handles non-streaming auto-continue (max_tokens -> seamless resume).
func runAutoContinueNonStream(ctx context.Context, llamaBase string, basePayload map[string]any, cfg AutoContConfig) (int, string, []byte, error) {
	maxRounds := 1
	if cfg.Enabled && cfg.AutoContinue && cfg.MaxContinues > 0 {
		maxRounds = 1 + cfg.MaxContinues
	}
	var (
		curPayload   = basePayload
		totalContent strings.Builder
		lastRaw      []byte
		lastCT       = "application/json; charset=utf-8"
		lastStatus   = http.StatusOK
		sumPrompt    int64
		sumComp      int64
		sumTotal     int64
		sumCached    int64
	)

	for round := 0; round < maxRounds; round++ {
		outBody, _ := json.Marshal(curPayload)
		resp, err := doLlamaChatPostCtx(ctx, strings.TrimRight(llamaBase, "/"), outBody)
		if err != nil {
			if round == 0 {
				return 0, "", nil, err
			}
			break
		}
		raw, _ := io.ReadAll(resp.Body)
		ct := resp.Header.Get("Content-Type")
		st := resp.StatusCode
		resp.Body.Close()

		if round == 0 && st >= 400 {
			return st, ct, raw, nil
		}
		if st >= 400 {
			break
		}
		lastRaw, lastCT, lastStatus = raw, ct, st

		var doc map[string]any
		if err := json.Unmarshal(raw, &doc); err != nil {
			return st, ct, raw, nil
		}
		if u, ok := doc["usage"].(map[string]any); ok {
			if v, ok := u["prompt_tokens"].(float64); ok {
				sumPrompt += int64(v)
			}
			if v, ok := u["completion_tokens"].(float64); ok {
				sumComp += int64(v)
			}
			if v, ok := u["total_tokens"].(float64); ok {
				sumTotal += int64(v)
			}
			if ptd, ok := u["prompt_tokens_details"].(map[string]any); ok {
				if v, ok := ptd["cached_tokens"].(float64); ok {
					sumCached += int64(v)
				}
			}
		}
		chs, _ := doc["choices"].([]any)
		if len(chs) == 0 {
			break
		}
		c0, _ := chs[0].(map[string]any)
		fr, _ := c0["finish_reason"].(string)
		msg, _ := c0["message"].(map[string]any)
		tcs, _ := msg["tool_calls"].([]any)
		txt, _ := msg["content"].(string)
		totalContent.WriteString(txt)

		canContinue := (cfg.Enabled && cfg.AutoContinue &&
			fr == "length" &&
			len(tcs) == 0 &&
			strings.TrimSpace(txt) != "" &&
			round < maxRounds-1 &&
			ctx.Err() == nil)

		if !canContinue {
			if round > 0 {
				msg["content"] = totalContent.String()
				doc["usage"] = map[string]any{
					"prompt_tokens":         sumPrompt,
					"completion_tokens":     sumComp,
					"total_tokens":          sumTotal,
					"prompt_tokens_details": map[string]any{"cached_tokens": sumCached},
				}
				doc["mi50_auto_continues"] = round
				if merged, mErr := json.Marshal(doc); mErr == nil {
					lastRaw = merged
				}
			}
			return lastStatus, lastCT, lastRaw, nil
		}
		curPayload = buildContinuePayload(basePayload, totalContent.String())
		maybeCompactPayload(ctx, llamaBase, curPayload, cfg, 0)
	}
	return lastStatus, lastCT, lastRaw, nil
}
