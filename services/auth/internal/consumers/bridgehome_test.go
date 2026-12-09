package consumers

import (
	"context"
	"log/slog"
	"slices"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// #318, RT-6.50 step 8: the login service makes a home's bridge consumer with
// the operator's configuration, keeps one that is there (completing an older
// one's filters), leaves one with another delivery alone, gives the home named
// like the bridge's own presence subject none, and removes it again.
func TestTheBridgeConsumerOfAHome(t *testing.T) {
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
	if err := m.EnsureBridgeHome(ctx, "dev"); err != nil {
		t.Fatal(err)
	}
	ci, err := m.js.ConsumerInfo(BusStream, "bridge_dev")
	if err != nil {
		t.Fatal(err)
	}
	c := ci.Config
	if c.DeliverSubject != "deliver.bridge.dev" || c.AckPolicy != nats.AckExplicitPolicy || c.AckWait != BridgeAckWait ||
		c.DeliverPolicy != nats.DeliverNewPolicy || c.Heartbeat != 0 ||
		!slices.Equal(filtersOf(c), []string{"bus.ans.dev.*", "bus.ch.dev.*", "bus.hu.dev.*"}) {
		t.Fatalf("config %+v", c)
	}
	if err := m.EnsureBridgeHome(ctx, "dev"); err != nil { // kept as it is
		t.Fatal(err)
	}

	// An operator's consumer from before the console's answers: completed in place.
	if _, err := m.js.AddConsumer(BusStream, &nats.ConsumerConfig{Durable: "bridge_ops", DeliverSubject: "deliver.bridge.ops",
		AckPolicy: nats.AckExplicitPolicy, AckWait: BridgeAckWait, DeliverPolicy: nats.DeliverNewPolicy,
		FilterSubjects: []string{"bus.ch.ops.*", "bus.hu.ops.*"}}); err != nil {
		t.Fatal(err)
	}
	if err := m.EnsureBridgeHome(ctx, "ops"); err != nil {
		t.Fatal(err)
	}
	if ci, err := m.js.ConsumerInfo(BusStream, "bridge_ops"); err != nil || !slices.Contains(filtersOf(ci.Config), "bus.ans.ops.*") {
		t.Fatalf("not completed: %v %v", ci, err)
	}

	// One with another delivery: an error, left as it is.
	if _, err := m.js.AddConsumer(BusStream, &nats.ConsumerConfig{Durable: "bridge_odd", DeliverSubject: "deliver.elsewhere",
		AckPolicy: nats.AckExplicitPolicy, DeliverPolicy: nats.DeliverAllPolicy, FilterSubject: "bus.ch.odd.*"}); err != nil {
		t.Fatal(err)
	}
	if err := m.EnsureBridgeHome(ctx, "odd"); err == nil {
		t.Fatal("another delivery was taken over")
	}
	if ci, err := m.js.ConsumerInfo(BusStream, "bridge_odd"); err != nil || ci.Config.DeliverSubject != "deliver.elsewhere" {
		t.Fatalf("changed: %v %v", ci, err)
	}

	if err := m.EnsureBridgeHome(ctx, "presence"); err == nil {
		t.Fatal("a home named presence got a bridge consumer")
	}
	if err := m.EnsureBridgeHome(ctx, "Bad.Name"); err == nil {
		t.Fatal("an invalid name got a bridge consumer")
	}

	if err := m.DropBridgeHome(ctx, "dev"); err != nil {
		t.Fatal(err)
	}
	if _, err := m.js.ConsumerInfo(BusStream, "bridge_dev"); err == nil {
		t.Fatal("not removed")
	}
	if err := m.DropBridgeHome(ctx, "dev"); err != nil { // none there: nothing to do
		t.Fatal(err)
	}
	if err := m.DropBridgeHome(ctx, "odd"); err != nil {
		t.Fatal(err) // its filter names that home alone: removed
	}
	// A consumer of that name whose filters name more is not removed.
	if _, err := m.js.AddConsumer(BusStream, &nats.ConsumerConfig{Durable: "bridge_wide", DeliverSubject: "deliver.bridge.wide",
		AckPolicy: nats.AckExplicitPolicy, FilterSubjects: []string{"bus.ch.wide.*", "bus.ch.dev.*"}}); err != nil {
		t.Fatal(err)
	}
	if err := m.DropBridgeHome(ctx, "wide"); err == nil {
		t.Fatal("a consumer naming another home was removed")
	}
}
