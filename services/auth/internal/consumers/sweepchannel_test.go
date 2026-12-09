package consumers

import (
	"context"
	"log/slog"
	"strings"
	"testing"
	"time"
)

// RT-6.50 step 8: a halted or retired home's consumers go at once, those of
// the channel alone, and a name that merely starts alike stays.
func TestSweepChannelRemovesOnlyThatChannelsConsumers(t *testing.T) {
	nc := embedded(t)
	m, err := New(nc, Config{Bus: "bus", Presence: "presence", Log: slog.New(slog.DiscardHandler)})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	if err := m.EnsureStreams(ctx); err != nil {
		t.Fatal(err)
	}
	if err := m.EnsureGoals(ctx); err != nil {
		t.Fatal(err)
	}
	if err := m.Reconcile(ctx, "agent-a", "alice", "alice", []string{"dev"}, "dev", nil); err != nil {
		t.Fatal(err)
	}
	if err := m.Reconcile(ctx, "agent-b", "bob", "bob", []string{"devops"}, "devops", nil); err != nil {
		t.Fatal(err)
	}
	// A home whose name ends like dev's consumers: its consumers end in _ch_dev.
	if err := m.Reconcile(ctx, "agent-c", "carol", "carol", []string{"a_ch_dev"}, "a_ch_dev", nil); err != nil {
		t.Fatal(err)
	}
	login := "u" + strings.Repeat("a", 55)
	id := Identity{Anchor: "ann.k", Sub: "sub-ann"}
	if _, err := m.EnsurePersonGoals(ctx, "person-ann", id, login, []string{"dev", "devops"}); err != nil {
		t.Fatal(err)
	}
	if _, err := m.EnsurePersonGoals(ctx, "person-bob", Identity{Anchor: "bob.k", Sub: "sub-bob"}, login, []string{"devops"}); err != nil {
		t.Fatal(err)
	}
	exists := func(stream, name string) bool {
		_, err := m.js.ConsumerInfo(stream, name)
		return err == nil
	}
	for _, n := range []string{"agent-a_ch_dev", "agent-a_hu_dev", "agent-b_ch_devops", "agent-b_hu_devops"} {
		if !exists(BusStream, n) {
			t.Fatalf("%s not made", n)
		}
	}
	if !exists(GoalsStream, "agent-a_goals") || !exists(GoalsStream, "person-ann_"+login+"_goals") {
		t.Fatal("goal consumers not made")
	}
	if err := m.SweepChannel(ctx, "dev"); err != nil {
		t.Fatalf("SweepChannel: %v", err)
	}
	for _, c := range []struct {
		stream, name string
		want         bool
	}{
		{BusStream, "agent-a_ch_dev", false}, {BusStream, "agent-a_hu_dev", false},
		{GoalsStream, "agent-a_goals", false},
		{GoalsStream, "person-ann_" + login + "_goals", false}, // names dev among others
		{BusStream, "agent-b_ch_devops", true}, {BusStream, "agent-b_hu_devops", true},
		{GoalsStream, "agent-b_goals", true},
		{BusStream, "agent-c_ch_a_ch_dev", true}, {BusStream, "agent-c_hu_a_ch_dev", true}, // another home
		{GoalsStream, "agent-c_goals", true},
		{GoalsStream, "person-bob_" + login + "_goals", true},
	} {
		if got := exists(c.stream, c.name); got != c.want {
			t.Errorf("%s/%s exists %v, want %v", c.stream, c.name, got, c.want)
		}
	}
	if err := m.SweepChannel(ctx, "Bad.Name"); err == nil {
		t.Error("an invalid channel name was swept")
	}
}
