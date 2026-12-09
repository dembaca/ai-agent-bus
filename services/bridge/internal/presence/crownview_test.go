package presence

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
)

const (
	idHome  = "c1111111111111111111111111"
	idOther = "c2222222222222222222222222"
)

func crownView(c *Claims, snap *Snapshot) *CrownView {
	ids := map[string]string{"home": idHome, "empty": idOther}
	return &CrownView{Homes: homes.Fixed("home", "empty"), Claims: c, Presence: snap, Connected: up, Attest: noRecords(), Switches: caughtSwitches(),
		ChannelID: func(_ context.Context, home string) (string, error) { return ids[home], nil }}
}

// up is a NATS connection that is connected.
func up() bool { return true }

// readClaims is a replay of claims (channel "home") read to its end at t0.
func readClaims(claims map[string]time.Duration) *Claims {
	c := &Claims{Clock: func() time.Time { return t0 }}
	c.Begin()
	seq := uint64(1)
	for name, ago := range claims {
		c.Observed("home", name, seq, t0.Add(-ago))
		seq++
	}
	c.Seed(t0)
	c.Commit()
	return c
}

// The crown record's holder (RT-6.38 step 2, for RT-6.26): the lowest claim of
// a claimant with a fresh presence (younger than 90 s, not offline or bye)
// that is a member of the home, as the MCP server's crown_candidates orders
// them; a claim or a membership older than 24 h counts for nothing.
func TestTheCrownViewNamesTheLowestFreshMemberClaim(t *testing.T) {
	c := readClaims(map[string]time.Duration{
		"stale":    25 * time.Hour, // a claim older than ClaimKeep
		"outsider": 5 * time.Hour,  // its membership is gone with the stream
		"stranger": 4*time.Hour + time.Minute,
		"late":     4 * time.Hour, // its presence exactly the window old
		"gone":     3 * time.Hour, // offline
		"agent-a":  2 * time.Hour,
		"agent-b":  time.Hour,
	})
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	for _, n := range []string{"stale", "outsider", "stranger", "agent-a", "agent-b"} {
		snap.Observed(n, "anchor-"+n, "", Online, t0.Add(-10*time.Second))
	}
	snap.Observed("gone", "anchor-gone", "", Offline, t0.Add(-5*time.Second))
	snap.Observed("late", "anchor-late", "", Online, t0.Add(-90*time.Second)) // exactly the window: not fresh
	for _, n := range []string{"stale", "late", "gone", "agent-a", "agent-b"} {
		snap.ObservedMember("home", n, t0.Add(-8*time.Hour), 1) // older than MemberKeep, within 24 h
	}
	snap.ObservedMember("home", "outsider", t0.Add(-25*time.Hour), 1)
	snap.ObservedMember("other", "stranger", t0.Add(-time.Hour), 1) // a member of another channel only
	snap.MarkMembersRead()
	v := crownView(c, snap)
	got, ok, err := v.Of(context.Background(), idHome)
	want := Crown{Home: "home", Candidates: []Candidate{
		{Name: "agent-a", Owner: "anchor-agent-a", Since: t0.Add(-2 * time.Hour)},
		{Name: "agent-b", Owner: "anchor-agent-b", Since: t0.Add(-time.Hour)},
	}}
	if err != nil || !ok || !reflect.DeepEqual(got, want) || got.Holder() != "agent-a" {
		t.Fatalf("crown %+v %v %v, want %+v", got, ok, err, want)
	}
	// The first says bye: the next claim alone.
	snap.Observed("agent-a", "anchor-agent-a", "", Bye, t0)
	if got, _, _ := v.Of(context.Background(), idHome); !reflect.DeepEqual(got.Candidates, want.Candidates[1:]) {
		t.Fatalf("after bye: %+v", got)
	}
	// And goes offline: nobody left, an empty list.
	snap.Observed("agent-b", "anchor-agent-b", "", Offline, t0)
	if got, ok, err := v.Of(context.Background(), idHome); err != nil || !ok || got.Home != "home" ||
		len(got.Candidates) != 0 || got.Truncated || got.Holder() != "" {
		t.Fatalf("all gone: %+v %v %v", got, ok, err)
	}
	// A home with no claim: nobody.
	if got, ok, err := v.Of(context.Background(), idOther); err != nil || !ok || got.Home != "empty" || len(got.Candidates) != 0 {
		t.Fatalf("empty home: %+v %v %v", got, ok, err)
	}
	// A channel the bridge does not bridge.
	if _, ok, err := v.Of(context.Background(), "c3333333333333333333333333"); ok || err != nil {
		t.Fatalf("other channel: %v %v", ok, err)
	}
}

// The owner is the person's anchor, decoded from the presence subject's token
// as the login service writes it: "~" for ".", "-" for none (RT-6.37 step 1).
func TestTheCrownViewDecodesTheOwnerAnchor(t *testing.T) {
	for token, want := range map[string]string{"first~last": "first.last", "-": "", "alice": "alice"} {
		c := readClaims(map[string]time.Duration{"agent-a": time.Hour})
		snap := New()
		snap.Clock = func() time.Time { return t0 }
		snap.Observed("agent-a", token, "", Online, t0)
		snap.ObservedMember("home", "agent-a", t0, 1)
		snap.MarkMembersRead()
		got, _, err := crownView(c, snap).Of(context.Background(), idHome)
		if err != nil || got.Holder() != "agent-a" || got.Candidates[0].Owner != want {
			t.Errorf("token %q: %+v %v, want owner %q", token, got, err, want)
		}
	}
	// An owner token that is no anchor by the login service's rule is none.
	c := readClaims(map[string]time.Duration{"agent-a": time.Hour})
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	snap.Observed("agent-a", "Upper~Case", "", Online, t0)
	snap.ObservedMember("home", "agent-a", t0, 1)
	snap.MarkMembersRead()
	if got, _, _ := crownView(c, snap).Of(context.Background(), idHome); got.Holder() != "agent-a" || got.Candidates[0].Owner != "" {
		t.Errorf("no anchor: %+v", got)
	}
	if OwnerAnchor("a~b") != "a.b" || OwnerAnchor("-") != "" || OwnerAnchor("") != "" {
		t.Fatal("OwnerAnchor")
	}
}

// The bus's name rule (the login service's and natsbus.AGENT_RE): upper case
// and up to 128 characters; a narrower one would hide the real holder.
func TestTheCrownViewTakesTheBusNameRule(t *testing.T) {
	long := "A" + strings.Repeat("b", 127)
	for _, name := range []string{"Agent-A", long, "x_1"} {
		if ch, n, ok := ClaimSubject("presence.crown.home." + name); !ok || ch != "home" || n != name {
			t.Errorf("claim %q: %q %q %v", name, ch, n, ok)
		}
		if ch, n, ok := Membership("presence.member.home." + name); !ok || ch != "home" || n != name {
			t.Errorf("membership %q: %q %q %v", name, ch, n, ok)
		}
	}
	for _, name := range []string{long + "c", "-a", "_a", "a*b"} {
		if _, _, ok := ClaimSubject("presence.crown.home." + name); ok {
			t.Errorf("claim %q accepted", name)
		}
		if _, _, ok := Membership("presence.member.home." + name); ok {
			t.Errorf("membership %q accepted", name)
		}
	}
	c := readClaims(map[string]time.Duration{long: 2 * time.Hour, "agent-b": time.Hour})
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	for _, n := range []string{long, "agent-b"} {
		snap.Observed(n, "o", "", Online, t0)
		snap.ObservedMember("home", n, t0, 1)
	}
	snap.MarkMembersRead()
	if got, _, err := crownView(c, snap).Of(context.Background(), idHome); err != nil || got.Holder() != long {
		t.Fatalf("holder %+v %v", got, err)
	}
}

// Before the claims and the memberships were read, and while the snapshot has
// no server time, no holder is known, neither one nor none (503).
func TestTheCrownViewBeforeItIsCaughtUp(t *testing.T) {
	if _, _, err := crownView(&Claims{}, New()).Of(context.Background(), idHome); !errors.Is(err, ErrClaimsUnread) {
		t.Fatalf("claims unread: %v", err)
	}
	c := readClaims(map[string]time.Duration{"agent-a": time.Hour})
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	v := crownView(c, snap)
	snap.MarkMembersRead()
	if _, _, err := v.Of(context.Background(), idHome); !errors.Is(err, ErrClaimsUnread) {
		t.Fatalf("no server time: %v", err)
	}
	snap = New()
	snap.Clock = func() time.Time { return t0 }
	snap.Observed("agent-a", "o", "", Online, t0)
	v = crownView(c, snap)
	if _, _, err := v.Of(context.Background(), idHome); !errors.Is(err, ErrClaimsUnread) {
		t.Fatalf("memberships unread: %v", err)
	}
	snap.ObservedMember("home", "agent-a", t0, 1)
	snap.MarkMembersRead()
	if got, _, err := v.Of(context.Background(), idHome); err != nil || got.Holder() != "agent-a" {
		t.Fatalf("caught up: %+v %v", got, err)
	}
	// A channel of no home stays 404 meanwhile.
	if _, ok, err := crownView(&Claims{}, New()).Of(context.Background(), "c3333333333333333333333333"); ok || err != nil {
		t.Fatalf("other channel before the claims: %v %v", ok, err)
	}
}

// A home whose id lookup fails: not known yet (503) unless another home
// matches; asked again only after ResolveRetry, logged once until it works.
func TestTheCrownViewOnAFailedLookup(t *testing.T) {
	var buf bytes.Buffer
	now := t0
	calls := 0
	fail := true
	v := &CrownView{Homes: homes.Fixed("home", "empty"), Claims: readClaims(nil), Presence: New(), Connected: up, Attest: noRecords(), Switches: caughtSwitches(),
		Log: slog.New(slog.NewTextHandler(&buf, nil)), Clock: func() time.Time { return now },
		ChannelID: func(_ context.Context, home string) (string, error) {
			if home == "home" {
				calls++
				if fail {
					return "", errors.New("boom")
				}
				return idHome, nil
			}
			return idOther, nil
		}}
	v.Presence.Clock = func() time.Time { return t0 }
	v.Presence.Seed(t0)
	v.Presence.MarkMembersRead()
	for i := 0; i < 3; i++ {
		if _, ok, err := v.Of(context.Background(), idHome); ok || !errors.Is(err, ErrHomeUnresolved) {
			t.Fatalf("failed lookup: %v %v", ok, err)
		}
	}
	if calls != 1 || strings.Count(buf.String(), "cannot be resolved") != 1 {
		t.Fatalf("calls %d, log %q", calls, buf.String())
	}
	// The other home still answers.
	if got, ok, err := v.Of(context.Background(), idOther); err != nil || !ok || got.Home != "empty" {
		t.Fatalf("other home: %+v %v %v", got, ok, err)
	}
	now = now.Add(ResolveRetry)
	v.Of(context.Background(), idHome)
	if calls != 2 || strings.Count(buf.String(), "cannot be resolved") != 1 {
		t.Fatalf("retry: calls %d, log %q", calls, buf.String())
	}
	now = now.Add(ResolveRetry)
	fail = false
	if got, ok, err := v.Of(context.Background(), idHome); err != nil || !ok || got.Home != "home" {
		t.Fatalf("resolved: %+v %v %v", got, ok, err)
	}
}

// readyView is a view of the homes "home" and "empty" whose claims and
// memberships are read, with lookup as its channel id lookup.
func readyView(buf *bytes.Buffer, now *time.Time,
	lookup func(ctx context.Context, home string) (string, error)) *CrownView {
	v := &CrownView{Homes: homes.Fixed("home", "empty"), Claims: readClaims(nil), Presence: New(), Connected: up, Attest: noRecords(), Switches: caughtSwitches(),
		Log: slog.New(slog.NewTextHandler(buf, nil)), Clock: func() time.Time { return *now },
		ChannelID: lookup}
	v.Presence.Clock = func() time.Time { return t0 }
	v.Presence.Seed(t0)
	v.Presence.MarkMembersRead()
	return v
}

// RT-6.38 step 11: the channel id lookup runs off the request's context. A
// client that aborts its request before the home's first lookup leaves no
// failure behind: the lookup still answers, nothing is logged, and the home
// is resolved for the next request too. Any error of the lookup itself, a
// context error among them, is a failure with its retry window.
func TestACancelledRequestLeavesNoLookupFailure(t *testing.T) {
	var buf bytes.Buffer
	now := t0
	calls := 0
	v := readyView(&buf, &now, func(ctx context.Context, home string) (string, error) {
		if home != "home" {
			return idOther, nil
		}
		calls++
		if err := ctx.Err(); err != nil {
			return "", err
		}
		if _, ok := ctx.Deadline(); !ok {
			t.Error("the lookup has no deadline of its own")
		}
		return idHome, nil
	})
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if got, ok, err := v.Of(ctx, idHome); err != nil || !ok || got.Home != "home" {
		t.Fatalf("aborted request: %+v %v %v", got, ok, err)
	}
	if got, ok, err := v.Of(context.Background(), idHome); err != nil || !ok || got.Home != "home" {
		t.Fatalf("next request: %+v %v %v", got, ok, err)
	}
	if calls != 1 || buf.Len() != 0 {
		t.Fatalf("calls %d, log %q", calls, buf.String())
	}

	calls = 0
	v = readyView(&buf, &now, func(_ context.Context, home string) (string, error) {
		if home != "home" {
			return idOther, nil
		}
		calls++
		if calls == 1 {
			return "", context.Canceled
		}
		return idHome, nil
	})
	for i := 0; i < 2; i++ {
		if _, ok, err := v.Of(context.Background(), idHome); ok || !errors.Is(err, ErrHomeUnresolved) {
			t.Fatalf("cancelled lookup: %v %v", ok, err)
		}
	}
	if calls != 1 || strings.Count(buf.String(), "cannot be resolved") != 1 {
		t.Fatalf("within the window: calls %d, log %q", calls, buf.String())
	}
	now = now.Add(ResolveRetry)
	if got, ok, err := v.Of(context.Background(), idHome); err != nil || !ok || got.Home != "home" {
		t.Fatalf("after the window: %+v %v %v", got, ok, err)
	}
	if calls != 2 {
		t.Fatalf("calls %d", calls)
	}
}

// RT-6.38 step 11: concurrent first requests make one Mattermost call and one
// log line; the others answer not known yet meanwhile. A success clears the
// failure for good, whatever ran beside it.
func TestConcurrentFirstRequestsMakeOneLookup(t *testing.T) {
	var buf bytes.Buffer
	var mu sync.Mutex
	now := t0
	calls := 0
	entered := make(chan struct{}, 16)
	release := make(chan error)
	v := readyView(&buf, &now, func(_ context.Context, home string) (string, error) {
		if home != "home" {
			return idOther, nil
		}
		mu.Lock()
		calls++
		mu.Unlock()
		entered <- struct{}{}
		if err := <-release; err != nil {
			return "", err
		}
		return idHome, nil
	})
	v.Clock = func() time.Time { mu.Lock(); defer mu.Unlock(); return now }
	count := func() int { mu.Lock(); defer mu.Unlock(); return calls }

	first := make(chan error, 1)
	go func() { _, _, err := v.Of(context.Background(), idHome); first <- err }()
	<-entered
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, ok, err := v.Of(context.Background(), idHome); ok || !errors.Is(err, ErrHomeUnresolved) {
				t.Errorf("beside the lookup: %v %v", ok, err)
			}
		}()
	}
	wg.Wait()
	release <- errors.New("boom")
	if err := <-first; !errors.Is(err, ErrHomeUnresolved) {
		t.Fatalf("first: %v", err)
	}
	if count() != 1 || strings.Count(buf.String(), "cannot be resolved") != 1 {
		t.Fatalf("calls %d, log %q", count(), buf.String())
	}

	// The window passes; the next lookup succeeds while others ask beside it.
	mu.Lock()
	now = now.Add(ResolveRetry)
	mu.Unlock()
	go func() { _, _, err := v.Of(context.Background(), idHome); first <- err }()
	<-entered
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); v.Of(context.Background(), idHome) }()
	}
	wg.Wait()
	release <- nil
	if err := <-first; err != nil {
		t.Fatalf("success: %v", err)
	}
	for i := 0; i < 3; i++ {
		if got, ok, err := v.Of(context.Background(), idHome); err != nil || !ok || got.Home != "home" {
			t.Fatalf("after the success: %+v %v %v", got, ok, err)
		}
	}
	if count() != 2 {
		t.Fatalf("calls %d", count())
	}
}

// RT-6.38 step 11: while the bridge's NATS connection is down its view may be
// stale, so a home's record is not known (503), neither one nor none; back up,
// it answers again. A channel that is no home stays no home.
func TestTheCrownViewIsNotKnownWhileNATSIsDown(t *testing.T) {
	var buf bytes.Buffer
	now := t0
	v := readyView(&buf, &now, func(_ context.Context, home string) (string, error) {
		if home == "home" {
			return idHome, nil
		}
		return idOther, nil
	})
	v.Connected = nil // not wired: fails closed
	if _, ok, err := v.Of(context.Background(), idHome); ok || !errors.Is(err, ErrNATSDown) {
		t.Fatalf("no connection wired: %v %v", ok, err)
	}
	connected := false
	v.Connected = func() bool { return connected }
	if _, ok, err := v.Of(context.Background(), idHome); ok || !errors.Is(err, ErrNATSDown) {
		t.Fatalf("down: %v %v", ok, err)
	}
	if _, ok, err := v.Of(context.Background(), "c3333333333333333333333333"); ok || err != nil {
		t.Fatalf("no home while down: %v %v", ok, err)
	}
	connected = true
	if got, ok, err := v.Of(context.Background(), idHome); err != nil || !ok || got.Home != "home" || len(got.Candidates) != 0 {
		t.Fatalf("up: %+v %v %v", got, ok, err)
	}
}

// RT-6.38 step 11: the bridge applies no owner rule. A foreign owner's agent
// with the earliest claim is listed first and the peer after it, both with
// their owners, so each reader takes the first that stands for it.
func TestTheCrownViewListsAForeignEarliestClaimantAndThePeerAfterIt(t *testing.T) {
	c := readClaims(map[string]time.Duration{"foreign-x": 3 * time.Hour, "peer-a": time.Hour})
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	snap.Observed("foreign-x", "carol", "", Online, t0)
	snap.Observed("peer-a", "andreas~dembach", "", Online, t0)
	for _, n := range []string{"foreign-x", "peer-a"} {
		snap.ObservedMember("home", n, t0, 1)
	}
	snap.MarkMembersRead()
	got, _, err := crownView(c, snap).Of(context.Background(), idHome)
	want := []Candidate{{Name: "foreign-x", Owner: "carol", Since: t0.Add(-3 * time.Hour)},
		{Name: "peer-a", Owner: "andreas.dembach", Since: t0.Add(-time.Hour)}}
	if err != nil || !reflect.DeepEqual(got.Candidates, want) || got.Truncated {
		t.Fatalf("candidates %+v %v", got, err)
	}
}

// RT-6.38 step 11: at most MaxCandidates, the first by the order (claim time,
// then stream sequence, then name), and Truncated when more qualified.
func TestTheCrownViewCapsTheCandidates(t *testing.T) {
	c := &Claims{Clock: func() time.Time { return t0 }}
	c.Begin()
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	// 18 claimants: the same claim time for all, the sequence descending with
	// the index, except agent-01, which ties with agent-17 on the sequence
	// too: the name puts it first.
	var order []string
	for i := 0; i < 18; i++ {
		order = append(order, fmt.Sprintf("agent-%02d", i))
	}
	at := t0.Add(-time.Hour)
	for i, n := range order {
		seq := uint64(100 - i)
		if i == 1 {
			seq = 83 // agent-17's
		}
		c.Observed("home", n, seq, at)
		snap.Observed(n, "o", "", Online, t0)
		snap.ObservedMember("home", n, t0, 1)
	}
	c.Seed(t0)
	c.Commit()
	snap.MarkMembersRead()
	v := crownView(c, snap)
	got, _, err := v.Of(context.Background(), idHome)
	if err != nil || len(got.Candidates) != MaxCandidates || !got.Truncated {
		t.Fatalf("capped: %d %v %v", len(got.Candidates), got.Truncated, err)
	}
	// The lowest sequences first: agent-01 and agent-17 (83, by name), then
	// agent-16 (84) up to agent-03; agent-02 and agent-00 are cut.
	names := make([]string, 0, len(got.Candidates))
	for _, k := range got.Candidates {
		names = append(names, k.Name)
	}
	wantNames := []string{order[1]}
	for i := 17; i >= 3; i-- {
		wantNames = append(wantNames, order[i])
	}
	if !reflect.DeepEqual(names, wantNames) {
		t.Fatalf("order %v, want %v", names, wantNames)
	}
	// Exactly the cap: not truncated.
	snap.Observed(order[0], "o", "", Offline, t0)
	snap.Observed(order[1], "o", "", Offline, t0)
	if got, _, _ := v.Of(context.Background(), idHome); len(got.Candidates) != MaxCandidates || got.Truncated {
		t.Fatalf("at the cap: %d %v", len(got.Candidates), got.Truncated)
	}
}

// A malformed owner token beside a valid foreign anchor: only the malformed
// one becomes "", the foreign agent keeps its owner (so a reader still sees
// the foreign owner circle).
func TestAMalformedOwnerLeavesTheOthersOwners(t *testing.T) {
	c := readClaims(map[string]time.Duration{"bad-owner": 2 * time.Hour, "foreign-x": time.Hour})
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	snap.Observed("bad-owner", "Not An Anchor", "", Online, t0)
	snap.Observed("foreign-x", "carol~x", "", Online, t0)
	for _, n := range []string{"bad-owner", "foreign-x"} {
		snap.ObservedMember("home", n, t0, 1)
	}
	snap.MarkMembersRead()
	got, _, err := crownView(c, snap).Of(context.Background(), idHome)
	want := []Candidate{{Name: "bad-owner", Owner: "", Since: t0.Add(-2 * time.Hour)},
		{Name: "foreign-x", Owner: "carol.x", Since: t0.Add(-time.Hour)}}
	if err != nil || !reflect.DeepEqual(got.Candidates, want) {
		t.Fatalf("candidates %+v %v", got, err)
	}
}

// noRecords is an attestation replay read to its end that held none: the login
// service writes no records (yet), so the owners come from the presences.
func noRecords() *Attestations {
	a := &Attestations{Now: func() time.Time { return t0 }}
	a.CaughtUp()
	return a
}

// caughtSwitches is a plan B replay read to its end, with the given pieces on
// in the channel "home".
func caughtSwitches(pieces ...int) *Switches {
	s := &Switches{Clock: func() time.Time { return t0 }}
	s.Begin()
	if len(pieces) > 0 {
		s.Observed("home", pieces, t0)
	}
	s.Seed(t0)
	s.Commit()
	return s
}

// attested is an attestation of an agent whose owner is anchor, valid until exp.
func attested(anchor string, exp time.Time) Attestation {
	return Attestation{Owner: anchor, Trusted: []string{}, Exp: exp}
}

// recordsView is a crown view over claimants agent-a (first) and agent-b, both
// fresh members of home, owners anchor-a and anchor-b by their presence.
func recordsView(attest *Attestations, sw *Switches) *CrownView {
	c := readClaims(map[string]time.Duration{"agent-a": 2 * time.Hour, "agent-b": time.Hour})
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	for _, n := range []string{"agent-a", "agent-b"} {
		snap.Observed(n, "anchor-"+n[len(n)-1:], "", Online, t0.Add(-10*time.Second))
		snap.ObservedMember("home", n, t0.Add(-time.Hour), 1)
	}
	snap.MarkMembersRead()
	v := crownView(c, snap)
	v.Attest, v.Switches = attest, sw
	return v
}

// RT-6.38 step 11, #400: before the attestations' or the plan B records' first
// replay was read, the crown is not known (503): records may still turn on.
func TestTheCrownViewWaitsForTheRecordsReplay(t *testing.T) {
	for name, v := range map[string]*CrownView{
		"no attestations wired": recordsView(nil, caughtSwitches()),
		"attestations unread":   recordsView(&Attestations{Now: func() time.Time { return t0 }}, caughtSwitches()),
		"no switches wired":     recordsView(noRecords(), nil),
		"switches unread":       recordsView(noRecords(), &Switches{}),
	} {
		if _, _, err := v.Of(context.Background(), idHome); !errors.Is(err, ErrClaimsUnread) {
			t.Errorf("%s: %v, want ErrClaimsUnread", name, err)
		}
	}
	// Both read, no record ever seen and piece 4 off: the presences' owners.
	got, _, err := recordsView(noRecords(), caughtSwitches()).Of(context.Background(), idHome)
	if err != nil || got.Holder() != "agent-a" || got.Candidates[0].Owner != "anchor-a" {
		t.Fatalf("records off: %+v %v", got, err)
	}
}

// RT-6.38 step 11, #400 (as NatsPort.crown_view since #397): with records on,
// a qualified claimant whose record is missing or expired makes the crown not
// known (ErrRecordsMissing, 503), logged once per change; with every record
// fresh, the owners are the records'.
func TestTheCrownViewFailsClosedWithoutALoginRecord(t *testing.T) {
	var buf bytes.Buffer
	a := &Attestations{Now: func() time.Time { return t0 }}
	a.Observed("agent-a", attested("anchor-a", t0.Add(time.Hour)), 1)
	a.CaughtUp()
	v := recordsView(a, caughtSwitches())
	v.Log = slog.New(slog.NewTextHandler(&buf, nil))
	for range 2 {
		if _, ok, err := v.Of(context.Background(), idHome); ok || !errors.Is(err, ErrRecordsMissing) {
			t.Fatalf("agent-b without a record: %v %v", ok, err)
		}
	}
	if n := strings.Count(buf.String(), "no fresh login record"); n != 1 || !strings.Contains(buf.String(), "agent-b") {
		t.Fatalf("logged %d times: %s", n, buf.String())
	}
	a.Observed("agent-b", attested("anchor-b", t0), 2) // expired at the server's time: as none
	if _, _, err := v.Of(context.Background(), idHome); !errors.Is(err, ErrRecordsMissing) {
		t.Fatalf("agent-b expired: %v", err)
	}
	a.Observed("agent-b", attested("anchor-b", t0.Add(time.Minute)), 3)
	got, ok, err := v.Of(context.Background(), idHome)
	want := []Candidate{
		{Name: "agent-a", Owner: "anchor-a", Since: t0.Add(-2 * time.Hour)},
		{Name: "agent-b", Owner: "anchor-b", Since: t0.Add(-time.Hour)},
	}
	if err != nil || !ok || !reflect.DeepEqual(got.Candidates, want) {
		t.Fatalf("all fresh: %+v %v %v", got, ok, err)
	}
	// The first's record expires (an outage of the login service): not known
	// again, never the next claimant as the holder.
	a.Now = func() time.Time { return t0.Add(2 * time.Hour) }
	if _, _, err := v.Of(context.Background(), idHome); !errors.Is(err, ErrRecordsMissing) {
		t.Fatalf("after the records expired: %v", err)
	}
}

// RT-6.38 step 11, #400: plan B piece 4 on in the home turns its records on
// before any record was seen (NatsPort._records_on): no record, not known.
func TestPieceFourTurnsTheCrownRecordsOn(t *testing.T) {
	if RecordsPiece != 4 {
		t.Fatalf("RecordsPiece %d, want plan B piece 4", RecordsPiece)
	}
	if _, _, err := recordsView(noRecords(), caughtSwitches(RecordsPiece)).Of(context.Background(), idHome); !errors.Is(err, ErrRecordsMissing) {
		t.Fatalf("piece 4 on, no record: %v", err)
	}
	if _, _, err := recordsView(noRecords(), caughtSwitches(5)).Of(context.Background(), idHome); err != nil {
		t.Fatalf("another piece on: %v", err)
	}
}

// RT-6.38 step 11, #400: a claimant whose fresh record names another owner than
// its presence subject does not stand at all, as in NatsPort.crown_view: it is
// left out of the list, also when it claimed first.
func TestAClaimantWithAnotherRecordOwnerIsLeftOut(t *testing.T) {
	a := &Attestations{Now: func() time.Time { return t0 }}
	a.Observed("agent-a", attested("someone-else", t0.Add(time.Hour)), 1)
	a.Observed("agent-b", attested("anchor-b", t0.Add(time.Hour)), 2)
	a.CaughtUp()
	got, ok, err := recordsView(a, caughtSwitches()).Of(context.Background(), idHome)
	want := []Candidate{{Name: "agent-b", Owner: "anchor-b", Since: t0.Add(-time.Hour)}}
	if err != nil || !ok || !reflect.DeepEqual(got.Candidates, want) {
		t.Fatalf("crown %+v %v %v, want %+v", got, ok, err, want)
	}
	// A presence that names no owner ("-") beside a fresh record: left out too.
	a.Observed("agent-a", attested("anchor-a", t0.Add(time.Hour)), 3)
	v := recordsView(a, caughtSwitches())
	v.Presence.Observed("agent-a", "-", "", Online, t0)
	if got, _, err := v.Of(context.Background(), idHome); err != nil || !reflect.DeepEqual(got.Candidates, want) {
		t.Fatalf("no owner in the presence: %+v %v, want %+v", got, err, want)
	}
}

// RT-6.38 step 11, #400: the record check runs over every qualified claimant,
// also one a cut list leaves out: its missing record makes the crown not known.
func TestAMissingRecordBeyondTheCutCounts(t *testing.T) {
	claims := map[string]time.Duration{}
	names := make([]string, MaxCandidates+1)
	for i := range names {
		names[i] = fmt.Sprintf("agent-%02d", i)
		claims[names[i]] = time.Duration(len(names)-i) * time.Minute
	}
	c := readClaims(claims)
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	a := &Attestations{Now: func() time.Time { return t0 }}
	for i, n := range names {
		snap.Observed(n, "anchor-x", "", Online, t0)
		snap.ObservedMember("home", n, t0.Add(-time.Hour), 1)
		if i < MaxCandidates { // the last, cut from the list, has none
			a.Observed(n, attested("anchor-x", t0.Add(time.Hour)), uint64(i+1))
		}
	}
	snap.MarkMembersRead()
	a.CaughtUp()
	v := crownView(c, snap)
	v.Attest = a
	if _, _, err := v.Of(context.Background(), idHome); !errors.Is(err, ErrRecordsMissing) {
		t.Fatalf("the cut claimant without a record: %v", err)
	}
}
