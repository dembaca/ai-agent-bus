package presence

import (
	"context"
	"errors"
	"testing"
	"time"
)

const (
	idHome  = "c1111111111111111111111111"
	idOther = "c2222222222222222222222222"
)

func crownView(c *Claims, snap *Snapshot) *CrownView {
	ids := map[string]string{"home": idHome, "empty": idOther}
	return &CrownView{Homes: []string{"home", "empty"}, Claims: c, Presence: snap,
		ChannelID: func(_ context.Context, home string) (string, error) { return ids[home], nil }}
}

// The crown record's holder (RT-6.38 step 2, for RT-6.26): the lowest claim of
// a claimant with a fresh presence (younger than 90 s, not offline or bye)
// that is a member of the home, as the MCP server's crown_candidates orders
// them; a claim or a membership older than 24 h counts for nothing.
func TestTheCrownViewNamesTheLowestFreshMemberClaim(t *testing.T) {
	c := &Claims{Clock: func() time.Time { return t0 }}
	c.Begin()
	c.Observed("home", "stale", 1, t0.Add(-25*time.Hour)) // older than ClaimKeep
	c.Observed("home", "outsider", 2, t0.Add(-4*time.Hour))
	c.Observed("home", "late", 3, t0.Add(-3*time.Hour))
	c.Observed("home", "agent-a", 4, t0.Add(-2*time.Hour))
	c.Observed("home", "agent-b", 5, t0.Add(-time.Hour))
	c.Seed(t0)
	c.Commit()
	snap := New()
	snap.Clock = func() time.Time { return t0 }
	for _, n := range []string{"stale", "outsider", "agent-a", "agent-b"} {
		snap.Observed(n, "anchor-"+n, "", Online, t0.Add(-10*time.Second))
	}
	snap.Observed("late", "anchor-late", "", Online, t0.Add(-90*time.Second)) // exactly the window: not fresh
	for _, n := range []string{"stale", "late", "agent-a", "agent-b"} {
		snap.ObservedMember("home", n, t0.Add(-8*time.Hour), 1) // older than MemberKeep, within 24 h
	}
	snap.ObservedMember("home", "outsider", t0.Add(-25*time.Hour), 1) // a membership gone with the stream
	v := crownView(c, snap)
	got, ok, err := v.Of(context.Background(), idHome)
	want := Crown{Home: "home", Holder: "agent-a", Owner: "anchor-agent-a", Since: t0.Add(-2 * time.Hour)}
	if err != nil || !ok || got != want {
		t.Fatalf("crown %+v %v %v, want %+v", got, ok, err, want)
	}
	// The holder says bye: the next claim.
	snap.Observed("agent-a", "anchor-agent-a", "", Bye, t0)
	if got, _, _ := v.Of(context.Background(), idHome); got.Holder != "agent-b" || got.Owner != "anchor-agent-b" {
		t.Fatalf("after bye: %+v", got)
	}
	// A home with no claim: nobody, no owner, no time.
	if got, ok, err := v.Of(context.Background(), idOther); err != nil || !ok || got != (Crown{Home: "empty"}) {
		t.Fatalf("empty home: %+v %v %v", got, ok, err)
	}
	// A channel the bridge does not bridge.
	if _, ok, err := v.Of(context.Background(), "c3333333333333333333333333"); ok || err != nil {
		t.Fatalf("other channel: %v %v", ok, err)
	}
}

// Before the claims were read no holder is known, neither one nor none; an id
// that cannot be resolved is that error, unless another home matches.
func TestTheCrownViewBeforeTheClaimsAndOnAFailedLookup(t *testing.T) {
	v := crownView(&Claims{}, New())
	if _, _, err := v.Of(context.Background(), idHome); !errors.Is(err, ErrClaimsUnread) {
		t.Fatalf("unread: %v", err)
	}
	if _, ok, err := v.Of(context.Background(), "c3333333333333333333333333"); ok || err != nil {
		t.Fatalf("other channel before the claims: %v %v", ok, err)
	}
	boom := errors.New("boom")
	v.ChannelID = func(_ context.Context, home string) (string, error) {
		if home == "home" {
			return "", boom
		}
		return idOther, nil
	}
	if _, ok, err := v.Of(context.Background(), idHome); ok || !errors.Is(err, boom) {
		t.Fatalf("failed lookup: %v %v", ok, err)
	}
}
