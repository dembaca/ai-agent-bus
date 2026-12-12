package commands

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/registrar/core"
)

// The crown record over HTTP (RT-6.26, RT-6.38): GET
// /register/v1/crowns/<channel id>, no Authorization, the mandate record's
// body and headers; signed with the records key, typ mm-agent-crown2+jwt (the ordered candidates),
// exp = iat + 120 s; 404 for a channel the bridge does not bridge over NATS,
// 503 before the claims were read.
func TestTheCrownRecordOverHTTP(t *testing.T) {
	now := testNow
	s := newTestServer(t, nil, &now, nil)
	read := reads(s)
	if rr := get(t, read, "/register/v1/crowns/"+homeChan); rr.Code != http.StatusNotFound ||
		!strings.Contains(rr.Body.String(), `"no crown record"`) {
		t.Fatalf("no view: %d %s", rr.Code, rr.Body.String())
	}
	srv := now // the NATS server's time
	claims := &presence.Claims{Clock: func() time.Time { return srv }}
	snap := presence.New()
	snap.Clock = func() time.Time { return srv }
	records := noRecords()
	s.SetCrowns(&presence.CrownView{Homes: homes.Fixed("home"), Claims: claims, Presence: snap, Attest: records,
		Connected: func() bool { return true },
		ChannelID: func(context.Context, string) (string, error) { return homeChan, nil }})
	if rr := get(t, read, "/register/v1/crowns/"+homeChan); rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("claims unread: %d %s", rr.Code, rr.Body.String())
	}
	claims.Begin()
	claims.Observed("home", "agent-b", 7, srv.Add(-time.Minute))
	claims.Observed("home", "agent-a", 3, srv.Add(-time.Hour))
	claims.Seed(srv)
	claims.Commit()
	if rr := get(t, read, "/register/v1/crowns/"+homeChan); rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("memberships unread: %d %s", rr.Code, rr.Body.String())
	}
	for _, n := range []string{"agent-a", "agent-b"} {
		// "~" in the subject's owner token is "." in the anchor.
		snap.Observed(n, "anchor~"+n, "", presence.Online, srv.Add(-5*time.Second))
		snap.ObservedMember("home", n, srv.Add(-time.Hour), 1)
		loginRecord(records, n, "anchor."+n, 1)
	}
	snap.MarkMembersRead()
	rr := get(t, read, "/register/v1/crowns/"+homeChan)
	rec := recordOf(t, rr)
	hdr, _ := base64.RawURLEncoding.DecodeString(strings.Split(rec, ".")[0])
	var h map[string]string
	if err := json.Unmarshal(hdr, &h); err != nil || h["typ"] != "mm-agent-crown2+jwt" || h["alg"] != "EdDSA" || h["kid"] == "" {
		t.Fatalf("header %s", hdr)
	}
	c, err := core.VerifyCrown(rec, testPub(), now)
	want := core.CrownClaims{ChannelID: homeChan, Home: "home", Candidates: []core.CrownCandidate{
		{Name: "agent-a", Owner: "anchor.agent-a", SinceMs: srv.Add(-time.Hour).UnixMilli()},
		{Name: "agent-b", Owner: "anchor.agent-b", SinceMs: srv.Add(-time.Minute).UnixMilli()},
	}, Iat: now.Unix(), Exp: now.Unix() + 120}
	if err != nil || !reflect.DeepEqual(c, want) {
		t.Fatalf("claims %+v %v, want %+v", c, err, want)
	}
	// Nobody fresh: the record says nobody holds it.
	srv = srv.Add(2 * time.Minute)
	c, err = core.VerifyCrown(recordOf(t, get(t, read, "/register/v1/crowns/"+homeChan)), testPub(), now)
	if err != nil || c.Candidates == nil || len(c.Candidates) != 0 || c.Truncated || c.Home != "home" {
		t.Fatalf("free crown: %+v %v", c, err)
	}
	if rr := get(t, read, "/register/v1/crowns/"+modeChan); rr.Code != http.StatusNotFound ||
		!strings.Contains(rr.Body.String(), `"no crown record"`) {
		t.Fatalf("not bridged: %d %s", rr.Code, rr.Body.String())
	}
	if rr := get(t, read, "/register/v1/crowns/C1111111111111111111111111"); rr.Code != http.StatusBadRequest {
		t.Fatalf("invalid id: %d", rr.Code)
	}
	// The bridge's NATS connection down (RT-6.38 step 11): 503, not the last
	// holder nor nobody.
	s.SetCrowns(&presence.CrownView{Homes: homes.Fixed("home"), Claims: claims, Presence: snap, Attest: noRecords(),
		Connected: func() bool { return false },
		ChannelID: func(context.Context, string) (string, error) { return homeChan, nil }})
	if rr := get(t, read, "/register/v1/crowns/"+homeChan); rr.Code != http.StatusServiceUnavailable ||
		!strings.Contains(rr.Body.String(), `"not known yet"`) {
		t.Fatalf("NATS down: %d %s", rr.Code, rr.Body.String())
	}
	// A home whose id cannot be resolved: 503, not 500.
	s.SetCrowns(&presence.CrownView{Homes: homes.Fixed("home"), Claims: claims, Presence: snap, Attest: noRecords(),
		Connected: func() bool { return true },
		Log:       slog.New(slog.NewTextHandler(io.Discard, nil)),
		ChannelID: func(context.Context, string) (string, error) { return "", errors.New("boom") }})
	if rr := get(t, read, "/register/v1/crowns/"+homeChan); rr.Code != http.StatusServiceUnavailable ||
		!strings.Contains(rr.Body.String(), `"not known yet"`) {
		t.Fatalf("unresolved: %d %s", rr.Code, rr.Body.String())
	}
	// #400: the login service writes records and a claimant has none fresh
	// (an outage): 503, as the sessions see no holder then either.
	snap.Observed("agent-a", "anchor~agent-a", "", presence.Online, srv)
	att := &presence.Attestations{Now: time.Now}
	att.Observed("someone", presence.Attestation{Owner: "anchor-x", Exp: time.Now().Add(time.Hour)}, 1)
	att.CaughtUp()
	s.SetCrowns(&presence.CrownView{Homes: homes.Fixed("home"), Claims: claims, Presence: snap, Attest: att,
		Connected: func() bool { return true },
		Log:       slog.New(slog.NewTextHandler(io.Discard, nil)),
		ChannelID: func(context.Context, string) (string, error) { return homeChan, nil }})
	if rr := get(t, read, "/register/v1/crowns/"+homeChan); rr.Code != http.StatusServiceUnavailable ||
		!strings.Contains(rr.Body.String(), `"not known yet"`) {
		t.Fatalf("a claimant without a login record: %d %s", rr.Code, rr.Body.String())
	}
}

// loginRecord writes a login record that stays fresh for the agent, naming owner
// (the anchor its presence subject names).
func loginRecord(a *presence.Attestations, agent, owner string, seq uint64) {
	a.Observed(agent, presence.Attestation{Owner: owner, Trusted: []string{}, Exp: time.Now().Add(100 * 365 * 24 * time.Hour)}, seq)
}

// noRecords is an attestation replay read to its end that held none (#400).
func noRecords() *presence.Attestations {
	a := &presence.Attestations{Now: time.Now}
	a.CaughtUp()
	return a
}
