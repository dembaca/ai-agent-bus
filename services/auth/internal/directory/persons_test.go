package directory

import (
	"slices"
	"testing"
	"time"
)

// An operator's anchor and channels (RT-6.43): the anchor only when the
// directory holds one, never made; the public channels and the member's.
func TestPersonsReadTheAnchorAndTheVisibleChannels(t *testing.T) {
	s, _ := open(t)
	p := Persons{Store: s}
	if a, ok, err := p.Anchor(ctx(t), "sub-ann"); err != nil || ok || a != "" {
		t.Fatalf("unbound: %q %v %v", a, ok, err)
	}
	if _, ok, _ := p.Anchor(ctx(t), "sub-ann"); ok {
		t.Fatal("the read made an anchor")
	}
	if _, err := s.Login(ctx(t), "sub-ann", "ann.k", "ann.k"); err != nil {
		t.Fatal(err)
	}
	if a, ok, err := p.Anchor(ctx(t), "sub-ann"); err != nil || !ok || a != "ann.k" {
		t.Fatalf("bound: %q %v %v", a, ok, err)
	}
	for _, c := range []Channel{
		{Name: "open", Owner: "sub-x", Public: true},
		{Name: "mine", Owner: "sub-x", Members: []string{"sub-ann"}},
		{Name: "theirs", Owner: "sub-x", Members: []string{"sub-x"}},
	} {
		if _, err := s.PutChannel(ctx(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	got, err := p.Visible(ctx(t), "sub-ann")
	if err != nil || !slices.Equal(got, []string{"mine", "open"}) {
		t.Fatalf("visible %v, %v", got, err)
	}
}

// RT-6.46 step 4, decision 9: the goal records a person may read are those of the channels it
// is a member of and the public ones, never those of agents that only trust the person (a
// private channel it is no member of, which an agent there lists the person as trusted for).
func TestAPersonReadsGoalsOfMembershipsAndPublicChannelsNotOfTrustingAgents(t *testing.T) {
	s, _ := open(t)
	now := time.Unix(1_800_000_000, 0)
	if _, err := s.Login(ctx(t), "sub-ann", "ann.k", "ann.k"); err != nil {
		t.Fatal(err)
	}
	for _, c := range []Channel{
		{Name: "open", Owner: "sub-x", Public: true},
		{Name: "mine", Owner: "sub-x", Members: []string{"sub-ann"}},
		{Name: "theirs", Owner: "sub-x", Members: []string{"sub-x"}},
	} {
		if _, err := s.PutChannel(ctx(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	// an agent in the private channel `theirs` trusts ann directly
	if err := s.PutAgentTrust(ctx(t), AgentTrust{Agent: "agent-x", Owner: "bob.k", Trusted: []string{"ann.k"},
		Channels: []string{"theirs"}, Exp: now.Unix() + 900}); err != nil {
		t.Fatal(err)
	}
	p := Persons{Store: s, Now: func() time.Time { return now }}
	if got, err := p.Visible(ctx(t), "sub-ann"); err != nil || !slices.Equal(got, []string{"mine", "open", "theirs"}) {
		t.Fatalf("visible %v, %v", got, err)
	}
	if got, err := p.Readable(ctx(t), "sub-ann"); err != nil || !slices.Equal(got, []string{"mine", "open"}) {
		t.Fatalf("readable %v, %v", got, err)
	}
	// a non-member reads a public channel's goals and nothing of a private one
	if got, err := p.Readable(ctx(t), "sub-nobody"); err != nil || !slices.Equal(got, []string{"open"}) {
		t.Fatalf("a non-member reads %v, %v", got, err)
	}
}

// ADR-023 point 5, RT-6.50 step 8: the console's lists leave out halted and
// retired channels, also those an agent's trust opens; a lift lists them again.
func TestThePersonListsLeaveOutHaltedAndRetiredChannels(t *testing.T) {
	s, _ := open(t)
	now := time.Unix(1_800_000_000, 0)
	if _, err := s.Login(ctx(t), "sub-ann", "ann.k", "ann.k"); err != nil {
		t.Fatal(err)
	}
	for _, c := range []Channel{
		{Name: "fine", Owner: "sub-x", Members: []string{"sub-ann"}},
		{Name: "halted", Owner: "sub-x", Members: []string{"sub-ann"}, Halt: &Halt{By: "sub-x"}},
		{Name: "retired", Owner: "sub-x", Members: []string{"sub-ann"}, Retired: &Retired{By: "sub-x"}},
		{Name: "pubhalt", Owner: "sub-x", Public: true, Halt: &Halt{By: "sub-x"}},
		{Name: "trusted", Owner: "sub-x", Members: []string{"sub-x"}, Halt: &Halt{By: "sub-x"}},
	} {
		if _, err := s.PutChannel(ctx(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.PutAgentTrust(ctx(t), AgentTrust{Agent: "agent-x", Owner: "ann.k", Channels: []string{"trusted", "fine"},
		Home: "trusted", Exp: now.Unix() + 900}); err != nil {
		t.Fatal(err)
	}
	if err := s.PutAgentTrust(ctx(t), AgentTrust{Agent: "agent-y", Owner: "ann.k", Channels: []string{"fine"},
		Home: "fine", Exp: now.Unix() + 900}); err != nil {
		t.Fatal(err)
	}
	p := Persons{Store: s, Now: func() time.Time { return now }}
	if got, err := p.Visible(ctx(t), "sub-ann"); err != nil || !slices.Equal(got, []string{"fine"}) {
		t.Fatalf("visible %v, %v", got, err)
	}
	if got, err := p.Readable(ctx(t), "sub-ann"); err != nil || !slices.Equal(got, []string{"fine"}) {
		t.Fatalf("readable %v, %v", got, err)
	}
	if got, err := p.Answerable(ctx(t), "sub-ann"); err != nil || !slices.Equal(got, []string{"fine"}) {
		t.Fatalf("answerable %v, %v", got, err)
	}
	c, rev, _, err := s.Channel(ctx(t), "trusted")
	if err != nil {
		t.Fatal(err)
	}
	c.Halt = nil
	if _, err := s.PutChannel(ctx(t), c, rev); err != nil {
		t.Fatal(err)
	}
	if got, err := p.Visible(ctx(t), "sub-ann"); err != nil || !slices.Equal(got, []string{"fine", "trusted"}) {
		t.Fatalf("visible after the lift %v, %v", got, err)
	}
}
