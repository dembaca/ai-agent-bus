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
		!slices.Equal(filtersOf(c), []string{"bus.ans.dev.*", "bus.ch.dev.*", "bus.hu.dev.*", "bus.remark.dev.*"}) {
		t.Fatalf("config %+v", c)
	}
	if err := m.EnsureBridgeHome(ctx, "dev"); err != nil { // kept as it is
		t.Fatal(err)
	}

	// An operator's consumer from before the console's answers, with a filter of its own:
	// taken on in place, the missing filters (the answers' and the remarks', #770) added beside its own, and marked.
	if _, err := m.js.AddConsumer(BusStream, &nats.ConsumerConfig{Durable: "bridge_ops", DeliverSubject: "deliver.bridge.ops",
		AckPolicy: nats.AckExplicitPolicy, AckWait: BridgeAckWait, DeliverPolicy: nats.DeliverNewPolicy,
		FilterSubjects: []string{"bus.ch.ops.*", "bus.hu.ops.*", "bus.ch.extra.*"}}); err != nil {
		t.Fatal(err)
	}
	if err := m.EnsureBridgeHome(ctx, "ops"); err != nil {
		t.Fatal(err)
	}
	ci, err = m.js.ConsumerInfo(BusStream, "bridge_ops")
	if err != nil || !slices.Equal(filtersOf(ci.Config), []string{"bus.ans.ops.*", "bus.ch.extra.*", "bus.ch.ops.*", "bus.hu.ops.*", "bus.remark.ops.*"}) ||
		ci.Config.Metadata[metaService] != bridgeMark {
		t.Fatalf("not taken on: %+v %v", ci, err)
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
	if err := m.DropBridgeHome(ctx, "ops"); err != nil { // taken on: removed on unbind
		t.Fatal(err)
	}
	if _, err := m.js.ConsumerInfo(BusStream, "bridge_ops"); err == nil {
		t.Fatal("a consumer taken on was not removed")
	}
	// One the service never made or took on (an operator's for a home the directory does
	// not bind, which a bridge pinning its homes may read) is never removed.
	if err := m.DropBridgeHome(ctx, "odd"); err == nil {
		t.Fatal("an operator's consumer was removed")
	}
	if _, err := m.js.AddConsumer(BusStream, &nats.ConsumerConfig{Durable: "bridge_pinned", DeliverSubject: "deliver.bridge.pinned",
		AckPolicy: nats.AckExplicitPolicy, AckWait: BridgeAckWait, DeliverPolicy: nats.DeliverNewPolicy,
		FilterSubjects: []string{"bus.ch.pinned.*", "bus.hu.pinned.*", "bus.ans.pinned.*"}}); err != nil {
		t.Fatal(err)
	}
	if err := m.DropBridgeHome(ctx, "pinned"); err == nil {
		t.Fatal("an operator's consumer was removed")
	}
	for _, n := range []string{"bridge_odd", "bridge_pinned"} {
		if _, err := m.js.ConsumerInfo(BusStream, n); err != nil {
			t.Fatalf("%s: %v", n, err)
		}
	}
}
