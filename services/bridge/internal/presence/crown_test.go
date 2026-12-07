package presence

import (
	"context"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

func TestClaimSubject(t *testing.T) {
	ch, name, ok := ClaimSubject("presence.crown.home.agent-a")
	if !ok || ch != "home" || name != "agent-a" {
		t.Fatalf("got %q %q %v", ch, name, ok)
	}
	for _, s := range []string{"presence.crown.home", "presence.crown.home.a.b", "presence.alice.agent-a",
		"presence.crown.Home.a", "presence.crown.home.-a", "presence.crown..a", "x.crown.home.a"} {
		if _, _, ok := ClaimSubject(s); ok {
			t.Errorf("%q accepted", s)
		}
	}
}

func TestDecodeClaim(t *testing.T) {
	if c, err := DecodeClaim([]byte(`{"v":1}`)); err != nil || c != (Claim{}) {
		t.Fatal(c, err)
	}
	for _, b := range []string{`not json`, `null`, `[1]`, `"x"`, `3`, ``} {
		if _, err := DecodeClaim([]byte(b)); err == nil {
			t.Errorf("%q accepted", b)
		}
	}
}

// RT-6.38 step 12 (#597), as natsbus.decode_claim: take and to are read; a
// take that is not true, or a to that is no agent's name, reads as absent and
// never refuses the claim.
func TestDecodeClaimTakeAndTo(t *testing.T) {
	for body, want := range map[string]Claim{
		`{"v":1,"take":true,"to":"agent-b"}`: {Take: true, To: "agent-b"},
		`{"v":1,"take":true}`:                {Take: true},
		`{"v":1,"to":"agent-b"}`:             {To: "agent-b"},
		`{"v":1,"take":"true","to":"-bad"}`:  {},
		`{"v":1,"take":1,"to":5}`:            {},
		`{"v":1,"take":false,"to":""}`:       {},
		`{"v":1,"to":"agent b"}`:             {},
		`{"v":1,"to":"agent-b\n"}`:           {},
		// natsbus.agent_ok: no reserved name, no person prefix, in any case
		`{"v":1,"take":true,"to":"member"}`: {Take: true},
		`{"v":1,"to":"Crown"}`:              {},
		`{"v":1,"to":"console-metrics"}`:    {},
		`{"v":1,"to":"person-alice"}`:       {},
		`{"v":1,"to":"PERSON-alice"}`:       {},
		`{"v":1,"to":"members"}`:            {To: "members"},
		`{"v":1,"to":"persons"}`:            {To: "persons"},
	} {
		if got, err := DecodeClaim([]byte(body)); err != nil || got != want {
			t.Errorf("%s: %+v %v, want %+v", body, got, err, want)
		}
	}
}

var t0 = time.Date(2026, 11, 27, 10, 0, 0, 0, time.UTC)

func fresh(snap *Snapshot, at time.Time, names ...string) {
	for _, n := range names {
		snap.Observed(n, "owner", "", Online, at)
	}
}

func TestClaimsHolderIsTheFirstFreshClaimant(t *testing.T) {
	c := &Claims{Clock: func() time.Time { return t0 }}
	if c.Read() || c.Holder("home", New(), time.Minute, nil) != "" || !c.Now().IsZero() {
		t.Fatal("claims known before they were read")
	}
	c.Begin()
	c.Observed("home", "b", 2, t0.Add(-2*time.Hour))
	c.Observed("home", "a", 1, t0.Add(-3*time.Hour))
	c.Observed("home", "old", 3, t0.Add(-25*time.Hour)) // older than ClaimKeep
	c.Observed("other", "c", 4, t0.Add(-time.Hour))
	c.Seed(t0)
	if c.Read() {
		t.Fatal("read before Commit")
	}
	c.Commit()
	if !c.Read() || !c.Now().Equal(t0) {
		t.Fatalf("read %v now %v", c.Read(), c.Now())
	}
	if got := c.Claimants("home"); !slices.Equal(got, []string{"a", "b"}) {
		t.Fatalf("claimants %v", got)
	}
	snap := New()
	fresh(snap, t0, "a", "b", "old")
	if got := c.Holder("home", snap, 90*time.Second, nil); got != "a" {
		t.Fatalf("holder %q", got)
	}
	// the first claimant not fresh: the next one
	snap.Observed("a", "owner", "", Online, t0.Add(-time.Hour))
	if got := c.Holder("home", snap, 90*time.Second, nil); got != "b" {
		t.Fatalf("holder %q", got)
	}
	snap.Observed("a", "owner", "", Bye, t0)
	if got := c.Holder("home", snap, 90*time.Second, nil); got != "b" {
		t.Fatalf("holder %q", got)
	}
	// membership
	fresh(snap, t0, "a")
	member := func(ch, name string) bool { return name != "a" }
	if got := c.Holder("home", snap, 90*time.Second, member); got != "b" {
		t.Fatalf("holder %q", got)
	}
	if got := c.Holder("none", snap, 90*time.Second, nil); got != "" {
		t.Fatalf("holder %q", got)
	}
}

func TestClaimsOrderByTimeThenSequenceAndNewestWins(t *testing.T) {
	c := &Claims{Clock: func() time.Time { return t0 }}
	c.Begin()
	c.Observed("home", "x", 5, t0.Add(-time.Hour))
	c.Observed("home", "y", 4, t0.Add(-time.Hour))   // same time, lower sequence first
	c.Observed("home", "x", 1, t0.Add(-2*time.Hour)) // older than the one kept: ignored
	c.Seed(t0)
	c.Commit()
	snap := New()
	fresh(snap, t0, "x", "y")
	if got := c.Holder("home", snap, time.Minute, nil); got != "y" {
		t.Fatalf("holder %q", got)
	}
	c.Observed("home", "x", 9, t0.Add(-90*time.Minute)) // older than the kept one: ignored
	if got := c.Holder("home", snap, time.Minute, nil); got != "y" {
		t.Fatalf("holder %q", got)
	}
	// a replay that no longer has a claim leaves nothing behind
	c.Begin()
	c.Observed("home", "y", 6, t0.Add(-time.Hour))
	c.Commit()
	if got := c.Claimants("home"); !slices.Equal(got, []string{"y"}) {
		t.Fatalf("claimants %v", got)
	}
}

func TestClaimsNowRunsOnByTheLocalClock(t *testing.T) {
	local := t0
	c := &Claims{Clock: func() time.Time { return local }}
	c.Seed(t0)
	local = t0.Add(5 * time.Minute)
	if got := c.Now(); !got.Equal(t0.Add(5 * time.Minute)) {
		t.Fatalf("now %v", got)
	}
	c.Seed(t0.Add(-time.Hour)) // older: no change
	if got := c.Now(); !got.Equal(t0.Add(5 * time.Minute)) {
		t.Fatalf("now %v", got)
	}
}

func TestTheClaimsReaderReplaysTheClaims(t *testing.T) {
	nc, js := natsJS(t, jetstream.StreamConfig{Name: "PRESENCE", Subjects: []string{"presence.>"},
		NoAck: true, MaxMsgsPerSubject: 1, Storage: jetstream.MemoryStorage})
	_ = js
	mustPublish(t, nc, "presence.crown.home.agent-a", `{"v":1}`)
	mustPublish(t, nc, "presence.crown.home.agent-b", `{"v":1}`)
	mustPublish(t, nc, "presence.crown.other.agent-c", `{"v":1}`)
	mustPublish(t, nc, "presence.crown.home.agent-d", `not a json object`)

	claims := &Claims{}
	r := &ClaimsReader{Log: slog.New(slog.NewTextHandler(io.Discard, nil)), Deliver: "deliver.bridge.crown",
		Stream: "PRESENCE", Into: claims, Ready: make(chan struct{}), CaughtUp: make(chan struct{}),
		Heartbeat: 100 * time.Millisecond, Inactive: 500 * time.Millisecond}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- r.Run(ctx, nc) }()
	select {
	case <-r.CaughtUp:
	case <-time.After(10 * time.Second):
		t.Fatal("the claims were not read")
	}
	if !claims.Read() {
		t.Fatal("not read after CaughtUp")
	}
	if got := claims.Claimants("home"); !slices.Equal(got, []string{"agent-a", "agent-b"}) {
		t.Fatalf("claimants %v", got)
	}
	if got := claims.Claimants("other"); !slices.Equal(got, []string{"agent-c"}) {
		t.Fatalf("other %v", got)
	}
	snap := New()
	fresh(snap, time.Now(), "agent-a", "agent-b", "agent-c", "agent-d")
	if got := claims.Holder("home", snap, 90*time.Second, nil); got != "agent-a" {
		t.Fatalf("holder %q", got)
	}
	cancel()
	<-done
}

// handover is a home with three fresh members claiming in the order a, b, c,
// read to the end, with the claim order's rule wired (RT-6.38 step 12, #597).
// Its clock moves with at.
type handoverEnv struct {
	t    *testing.T
	c    *Claims
	snap *Snapshot
	clk  time.Time
	seq  uint64
}

func newHandover(t *testing.T) *handoverEnv {
	t.Helper()
	e := &handoverEnv{t: t, snap: New(), clk: t0, seq: 3}
	e.c = &Claims{Clock: func() time.Time { return e.clk }, Presence: e.snap, Member: e.snap.CrownMember}
	e.c.Begin()
	e.c.Observed("home", "a", 1, t0.Add(-3*time.Hour))
	e.c.Observed("home", "b", 2, t0.Add(-2*time.Hour))
	e.c.Observed("home", "c", 3, t0.Add(-time.Hour))
	e.c.Seed(t0)
	e.c.Commit()
	for i, n := range []string{"a", "b", "c"} {
		e.snap.ObservedMember("home", n, t0.Add(-time.Hour), uint64(i+1))
	}
	e.at(0)
	return e
}

// at moves the server's time to t0+d, every presence fresh then.
func (e *handoverEnv) at(d time.Duration) {
	e.clk = t0.Add(d)
	fresh(e.snap, e.clk, "a", "b", "c")
}

// claim is a live claim of name at the current time.
func (e *handoverEnv) claim(name string, body Claim) {
	e.seq++
	e.c.ObservedClaim("home", name, e.seq, e.clk, body)
}

func (e *handoverEnv) holder(want string) {
	e.t.Helper()
	if got := e.c.Holder("home", e.snap, CrownWindow, e.snap.CrownMember); got != want {
		e.t.Fatalf("at %s: holder %q, want %q", e.clk.Sub(t0), got, want)
	}
}

func TestHandoverTakeBeforeReleaseTakerHoldsFromTheRelease(t *testing.T) {
	e := newHandover(t)
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true})
	e.holder("a")
	e.at(20 * time.Second)
	e.claim("a", Claim{To: "c"}) // a's release: the order is b, c, a now
	e.holder("c")
	if name, at := e.c.HolderClaim("home", e.snap, CrownWindow, e.snap.CrownMember); name != "c" ||
		!at.Equal(t0.Add(10*time.Second)) {
		t.Fatalf("holder claim %q %s", name, at)
	}
	// the crown record stays the raw claim order
	if q := e.c.Qualified("home", e.snap, CrownWindow, e.snap.CrownMember); q[0].Name != "b" {
		t.Fatalf("qualified %v", q)
	}
}

// #618: a release naming c before c's take: c holds from the release on (the
// taker it awaits), never a again and never b, the claim order's first; c's take
// keeps it. A taker that never takes holds two crown beats from the release, then
// the claim order decides (b), never a.
func TestHandoverReleaseBeforeTakeNeverBackToTheReleaser(t *testing.T) {
	e := newHandover(t)
	e.at(10 * time.Second)
	e.claim("a", Claim{To: "c"}) // recorded, c's take not yet marked
	e.holder("c")                // awaited: never a again, nor b
	e.at(30 * time.Second)
	e.claim("c", Claim{Take: true})
	e.holder("c")

	e = newHandover(t)
	e.at(10 * time.Second)
	e.claim("a", Claim{To: "c"})
	e.at(10*time.Second + 2*DefaultBeat - time.Second)
	e.holder("c")
	e.at(10*time.Second + 2*DefaultBeat)
	e.holder("b") // c never took: the claim order, never a
}

// #618 (the read of #604): once the taker took and then claimed plainly (its own
// release), the handover is spent: a take again within HandoverKeep is pending in
// the claim order, never the taker by the old handover.
func TestASpentHandoverCountsNoSecondTake(t *testing.T) {
	e := newHandover(t)
	e.at(10 * time.Second)
	e.claim("a", Claim{To: "c"})
	e.at(11 * time.Second)
	e.claim("c", Claim{Take: true})
	e.holder("c")
	e.at(20 * time.Second)
	e.claim("c", Claim{}) // c releases plainly: the order is b, a, c
	e.holder("b")
	e.at(30 * time.Second)
	e.claim("c", Claim{Take: true}) // within HandoverKeep of a's release
	e.holder("b")
}

func TestHandoverTakerStaleOrGoneIsTheClaimOrderAtOnce(t *testing.T) {
	e := newHandover(t)
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true})
	e.claim("a", Claim{To: "c"})
	e.holder("c")
	e.snap.Observed("c", "owner", "", Online, e.clk.Add(-CrownWindow))
	e.holder("b")
	e.snap.Observed("c", "owner", "", Bye, e.clk)
	e.holder("b")
}

func TestAPlainReleaseIsTheClaimOrder(t *testing.T) {
	e := newHandover(t)
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true})
	e.claim("a", Claim{})
	e.holder("b")
	// a to naming the claimer itself, or from one that is not first, records nothing
	e.claim("b", Claim{To: "b"})
	e.holder("c")
	e.claim("a", Claim{To: "b"}) // a is last: no handover
	e.holder("c")
}

func TestAHandoverSeenOnlyInAReplayIsNone(t *testing.T) {
	e := newHandover(t)
	e.c.Begin()
	e.c.Observed("home", "a", 1, t0.Add(-3*time.Hour))
	e.c.Observed("home", "b", 2, t0.Add(-2*time.Hour))
	e.c.ObservedClaim("home", "c", 4, t0.Add(-time.Minute), Claim{Take: true})
	e.c.ObservedClaim("home", "a", 5, t0, Claim{To: "c"})
	e.c.Commit()
	e.holder("b")
	// nor before the claims were read, nor without the claim order's rule
	c := &Claims{Clock: func() time.Time { return t0 }, Presence: e.snap}
	c.ObservedClaim("home", "a", 1, t0, Claim{To: "c"})
	if len(c.handovers) != 0 {
		t.Fatal("recorded before the claims were read")
	}
	e.c.Presence = nil
	e.at(10 * time.Second)
	e.claim("b", Claim{To: "c"})
	if len(e.c.handovers) != 0 {
		t.Fatal("recorded without the claim order's rule")
	}
}

func TestTheHandoverBoundIsTwoCrownBeats(t *testing.T) {
	for _, beat := range []time.Duration{0, 30 * time.Second} {
		e := newHandover(t)
		e.c.Beat = beat
		bound := 2 * DefaultBeat
		if beat > 0 {
			bound = 2 * beat
		}
		e.at(10 * time.Second)
		e.claim("c", Claim{Take: true})
		e.at(20 * time.Second)
		e.claim("a", Claim{To: "c"}) // the bound counts from the release, the later
		e.at(20*time.Second + bound - time.Second)
		e.holder("c")
		e.at(20*time.Second + bound)
		e.holder("b")
		// a later take restarts the bound, while the handover is younger than HandoverKeep
		e.claim("c", Claim{Take: true})
		e.holder("c")
		e.at(20*time.Second + 2*bound - time.Second)
		e.holder("c")
		e.at(20*time.Second + 2*bound)
		e.holder("b")
	}
}

func TestTheHandoverCountsForHandoverKeep(t *testing.T) {
	e := newHandover(t)
	e.c.Beat = 5 * time.Minute
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true})
	e.claim("a", Claim{To: "c"})
	e.at(10*time.Second + HandoverKeep - time.Second)
	e.holder("c")
	e.at(10*time.Second + HandoverKeep)
	e.holder("b")
}

func TestTheReleasersByeInsideTheBoundKeepsTheTaker(t *testing.T) {
	e := newHandover(t)
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true})
	e.claim("a", Claim{To: "c"})
	e.at(20 * time.Second)
	e.snap.Observed("a", "owner", "", Bye, e.clk)
	e.holder("c")
}

// A claim whose take or to is bad still counts in the claim order (RT-6.38
// step 12, #597).
func TestABadTakeOrToStillCounts(t *testing.T) {
	e := newHandover(t)
	r := &ClaimsReader{Log: slog.New(slog.NewTextHandler(io.Discard, nil)), Into: e.c}
	e.at(10 * time.Second)
	r.one(&nats.Msg{Subject: "presence.crown.home.c", Data: []byte(`{"v":1,"take":"yes"}`)}, 10, e.clk)
	r.one(&nats.Msg{Subject: "presence.crown.home.a", Data: []byte(`{"v":1,"to":"-c"}`)}, 11, e.clk)
	if got := e.c.Claimants("home"); !slices.Equal(got, []string{"a", "b", "c"}) {
		t.Fatalf("claimants %v", got)
	}
	e.holder("b") // a moved behind, no handover recorded
	if q := e.c.Qualified("home", e.snap, CrownWindow, nil); q[0].Name != "b" || q[2].Name != "a" {
		t.Fatalf("qualified %v", q)
	}
	r.one(&nats.Msg{Subject: "presence.crown.home.b", Data: []byte(`{"v":1,"to":"c"}`)}, 12, e.clk)
	e.holder("c") // the claim order's first after b's release: c's take was not true
	r.one(&nats.Msg{Subject: "presence.crown.home.c", Data: []byte(`{"v":1,"take":true}`)}, 13, e.clk)
	e.holder("c")
}

// A claimant that is no member of the home is skipped, first in the claim
// order or not, and records no handover (#597).
func TestANonMemberFirstIsSkipped(t *testing.T) {
	e := newHandover(t)
	snap := e.snap
	member := func(ch, n string) bool { return n != "a" && snap.CrownMember(ch, n) }
	e.c.Member = member
	if got := e.c.Holder("home", e.snap, CrownWindow, member); got != "b" {
		t.Fatalf("holder %q", got)
	}
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true})
	e.claim("a", Claim{To: "c"}) // a is not first by the rule: nothing recorded
	if len(e.c.handovers) != 0 {
		t.Fatal("a non-member recorded a handover")
	}
}

// RT-6.38 step 12 (#597), as natsbus records it: a claim with to from a
// claimant that is not first of the claim order, or naming the claimer itself,
// records nothing.
func TestOnlyTheFirstRecordsAHandoverAndNeverToItself(t *testing.T) {
	e := newHandover(t)
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true}) // the order is a, b, c
	e.claim("b", Claim{To: "c"})    // b is not first
	if len(e.c.handovers) != 0 {
		t.Fatalf("a claimant not first recorded %v", e.c.handovers)
	}
	e.holder("a")
	e.claim("a", Claim{Take: true, To: "a"}) // first, naming itself
	if len(e.c.handovers) != 0 {
		t.Fatalf("a claim naming its claimer recorded %v", e.c.handovers)
	}
	e.holder("c") // the claim order: c, b, a
}

// #597: before the memberships were read every claimant reads as no member,
// so no handover is recorded; once they are, it is.
func TestNoHandoverBeforeTheMembershipsWereRead(t *testing.T) {
	e := newHandover(t)
	read := false
	e.c.MembersRead = func() bool { return read }
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true})
	e.claim("a", Claim{To: "c"})
	if len(e.c.handovers) != 0 {
		t.Fatalf("recorded before the memberships were read: %v", e.c.handovers)
	}
	read = true
	e.claim("b", Claim{To: "c"}) // b is first now (b, c, a)
	if h := e.c.handovers["home"]; h.from != "b" || h.to != "c" {
		t.Fatalf("handover %+v", h)
	}
}

// #597: agentOK refuses what the MCP server's natsbus.agent_ok refuses. The
// lists are read from natsbus.py as text, so neither side drifts alone; the
// MCP side's test_natsbus.py reads this file's list back.
func TestTheReservedNamesAreTheMCPServers(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "mcp", "src", "choirbus", "natsbus.py"))
	if err != nil {
		t.Fatal(err)
	}
	block := regexp.MustCompile(`(?s)\nRESERVED_NAMES = frozenset\(\((.*?)\)\)`).FindSubmatch(src)
	prefix := regexp.MustCompile(`\nPERSON_NAME_PREFIX = "([^"]*)"`).FindSubmatch(src)
	if block == nil || prefix == nil {
		t.Fatal("natsbus.py: RESERVED_NAMES or PERSON_NAME_PREFIX not found")
	}
	var py []string
	for _, m := range regexp.MustCompile(`"([^"]+)"`).FindAllSubmatch(block[1], -1) {
		py = append(py, string(m[1]))
	}
	slices.Sort(py)
	if !slices.Equal(py, slices.Sorted(slices.Values(reservedNames))) {
		t.Fatalf("reservedNames %v, natsbus.RESERVED_NAMES %v", reservedNames, py)
	}
	if string(prefix[1]) != personNamePrefix {
		t.Fatalf("personNamePrefix %q, natsbus.PERSON_NAME_PREFIX %q", personNamePrefix, prefix[1])
	}
	for _, r := range reservedNames {
		if agentOK(r) || agentOK(strings.ToUpper(r)) || !agentOK(r+"0") {
			t.Errorf("%q: agentOK wrong", r)
		}
	}
}

// #597: a reserved name in to never records a handover, so it cannot replace
// one that still counts (the sessions keep it too).
func TestAReservedToKeepsTheHandover(t *testing.T) {
	e := newHandover(t)
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true})
	e.claim("a", Claim{To: "c"}) // a hands to c; order b, c, a
	c, err := DecodeClaim([]byte(`{"v":1,"to":"member"}`))
	if err != nil {
		t.Fatal(err)
	}
	e.claim("b", c)
	if h := e.c.handovers["home"]; h.from != "a" || h.to != "c" {
		t.Fatalf("handover %+v", h)
	}
}

// #597: after a start the presences arrive only with each agent's next one;
// until the reader listened for CrownWindow no handover is recorded, as the
// real first may not be in the snapshot yet.
func TestNoHandoverBeforeThePresencesWereRead(t *testing.T) {
	e := newHandover(t)
	read := false
	e.c.PresencesRead = func() bool { return read }
	e.at(10 * time.Second)
	e.claim("c", Claim{Take: true})
	e.claim("a", Claim{To: "c"})
	if len(e.c.handovers) != 0 {
		t.Fatalf("recorded before the presences were read: %v", e.c.handovers)
	}
	read = true
	e.claim("b", Claim{To: "c"}) // b is first now (b, c, a)
	if h := e.c.handovers["home"]; h.from != "b" || h.to != "c" {
		t.Fatalf("handover %+v", h)
	}
}

func TestThePresencesAreReadOneCrownWindowAfterTheSubscription(t *testing.T) {
	clk := t0
	s := New()
	s.Clock = func() time.Time { return clk }
	if s.PresencesRead() {
		t.Fatal("read before the subscription")
	}
	s.MarkPresencesSubscribed()
	clk = clk.Add(CrownWindow - time.Second)
	s.MarkPresencesSubscribed() // a later call keeps the first time
	if s.PresencesRead() {
		t.Fatal("read before CrownWindow passed")
	}
	clk = clk.Add(time.Second)
	if !s.PresencesRead() {
		t.Fatal("not read after CrownWindow")
	}
}
