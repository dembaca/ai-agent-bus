package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// part is one of the bridge's parts for the probe's test: it is failing while
// down says so.
type part struct {
	err  string
	down bool
}

func (p part) Failure() (string, bool) { return p.err, p.down }

// The probe counts homes, not flags: one home's recovery never hides another
// home's retries. A part that cannot answer without stopping the bridge is
// named in the body, and never fails the probe.
func TestTheProbeCountsEveryHomeApart(t *testing.T) {
	h := &health{requests: part{err: "subscribe req.>: refused", down: true}}
	probe := func() (int, string) {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/healthz", nil))
		return w.Code, w.Body.String()
	}
	// requests failing alone: 200, the part named beside the ok
	code, body := probe()
	if code != http.StatusOK {
		t.Fatalf("requests cannot answer: %d", code)
	}
	if want := "ok\nrequests: subscribe req.>: refused\n"; body != want {
		t.Fatalf("the probe's body %q, want %q", body, want)
	}
	h.requests = part{down: false} // the rights were granted
	if code, body = probe(); code != http.StatusOK || body != "ok\n" {
		t.Fatalf("requests answer again: %d %q", code, body)
	}
	h.stuckOn(true) // the first home starts retrying
	if code, _ = probe(); code != http.StatusServiceUnavailable {
		t.Fatalf("a home retries: %d", code)
	}
	h.stuckOn(true)  // and a second one
	h.stuckOn(false) // the first goes through again
	if code, _ = probe(); code != http.StatusServiceUnavailable {
		t.Fatalf("the second home still retries: %d", code)
	}
	h.stuckOn(false)
	if code, _ = probe(); code != http.StatusOK {
		t.Fatalf("both went through: %d", code)
	}
	h.failed.Store(true)
	if code, body = probe(); code != http.StatusServiceUnavailable {
		t.Fatalf("a home stopped: %d", code)
	}
	if want := "a home fails or retries; see the log\n"; body != want {
		t.Fatalf("a home stopped: %q, want %q", body, want)
	}
}

// #505: the team's near-limit note is on /healthz, named like the requests' failure and never a 503.
func TestHealthzNamesTheTeamNearItsLimitButStaysOk(t *testing.T) {
	h := &health{}
	h.teamNote("team 42 of 50 active members (84 %)")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "ok") ||
		!strings.Contains(rec.Body.String(), "team 42 of 50 active members (84 %)") {
		t.Fatalf("%d %q", rec.Code, rec.Body.String())
	}
	h.teamNote("")
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if strings.Contains(rec.Body.String(), "team") {
		t.Fatalf("the note stays after the team is below 80 %%: %q", rec.Body.String())
	}
}

// RT-6.42 step 14: a home whose consumer misses the console answers' filter is
// named in the body, one line each, after the lines before it; never a 503,
// and gone once a check finds the filter.
func TestHealthzNamesTheHomesWhoseAnswersAreNotNoted(t *testing.T) {
	h := &health{}
	probe := func() (int, string) {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/healthz", nil))
		return w.Code, w.Body.String()
	}
	h.answersMissing("payments-dev", false)
	if code, body := probe(); code != http.StatusOK || body != "ok\n" {
		t.Fatalf("all filters there: %d %q", code, body)
	}
	h.answersMissing("payments-dev", true)
	h.answersMissing("lobby", true)
	h.teamNote("team 42 of 50 active members (84 %)")
	want := "ok\nteam 42 of 50 active members (84 %)\nanswers not noted: ~lobby\nanswers not noted: ~payments-dev\n"
	if code, body := probe(); code != http.StatusOK || body != want {
		t.Fatalf("two homes without the filter: %d %q, want %q", code, body, want)
	}
	h.stuckOn(true)
	if code, body := probe(); code != http.StatusServiceUnavailable ||
		!strings.HasPrefix(body, "a home fails or retries; see the log\n") {
		t.Fatalf("a home retries beside them: %d %q", code, body)
	}
	h.stuckOn(false)
	h.teamNote("")
	h.answersMissing("lobby", false)
	if code, body := probe(); code != http.StatusOK || body != "ok\nanswers not noted: ~payments-dev\n" {
		t.Fatalf("one home fixed: %d %q", code, body)
	}
}
