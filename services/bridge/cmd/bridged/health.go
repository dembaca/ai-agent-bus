package main

import (
	"net/http"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
)

// failing is a part of the bridge that is not answering while it says why. Its
// failure is no reason to stop the bridge or to fail the probe: the parts that
// carry people's posts go on.
type failing interface {
	Failure() (string, bool)
}

// health is the probe's state: a home that has been retrying one message for
// too long is counted, and another home that recovers cannot clear it — the
// probe stays 503 while any home is stuck. A part that keeps running without
// answering (the request scaffold without its NATS rights) is named in the
// body, while the probe stays 200.
type health struct {
	failed   atomic.Bool
	stuck    atomic.Int32
	requests failing                // nil while the request scaffold is off
	team     atomic.Pointer[string] // the team's near-limit note (#505), "" or nil while there is none
	// the homes whose consumer is known to miss the console answers' filter
	// (RT-6.42 step 14): named in the body, never a reason for a 503
	mu      sync.Mutex
	unnoted map[string]bool
}

// answersMissing is a home's FilterCheck's callback: whether its consumer
// misses the console answers' filter, as its last check that read it found.
func (h *health) answersMissing(home string, missing bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.unnoted == nil {
		h.unnoted = map[string]bool{}
	}
	if missing {
		h.unnoted[home] = true
	} else {
		delete(h.unnoted, home)
	}
}

// unnotedLines is one line per home whose console answers are not noted,
// sorted by name.
func (h *health) unnotedLines() string {
	h.mu.Lock()
	homes := make([]string, 0, len(h.unnoted))
	for home := range h.unnoted {
		homes = append(homes, home)
	}
	h.mu.Unlock()
	sort.Strings(homes)
	var b strings.Builder
	for _, home := range homes {
		b.WriteString("answers not noted: ~" + home + "\n")
	}
	return b.String()
}

// teamNote is the agentbots' watch's callback: the team's usage when it is near its limit.
func (h *health) teamNote(s string) { h.team.Store(&s) }

// stuckOn is a reader's Stuck callback. A reader reports the transition, so
// the count follows and each home counts for itself.
func (h *health) stuckOn(on bool) {
	if on {
		h.stuck.Add(1)
	} else {
		h.stuck.Add(-1)
	}
}

func (h *health) ServeHTTP(w http.ResponseWriter, _ *http.Request) {
	var b strings.Builder
	if h.failed.Load() || h.stuck.Load() > 0 {
		b.WriteString("a home fails or retries; see the log\n")
	} else {
		b.WriteString("ok\n")
	}
	// The request scaffold keeps answering nothing until the rights are
	// granted: named here, but never a reason for a 503.
	if h.requests != nil {
		if err, bad := h.requests.Failure(); bad {
			b.WriteString("requests: " + err + "\n")
		}
	}
	// Named like the requests', never a reason for a 503: a full team stops new bots, not the bridge.
	if s := h.team.Load(); s != nil && *s != "" {
		b.WriteString(*s + "\n")
	}
	// A home's consumer without the answers' filter leaves its console answers
	// unnoted; the home's posts still go through, so never a 503.
	b.WriteString(h.unnotedLines())
	status := http.StatusOK
	if h.failed.Load() || h.stuck.Load() > 0 {
		status = http.StatusServiceUnavailable
	}
	w.WriteHeader(status)
	_, _ = w.Write([]byte(b.String()))
}
