package consumers

import (
	"context"
	"fmt"
	"slices"
	"time"

	"github.com/nats-io/nats.go"
)

// The bridge's consumer of a home (#318, RT-6.50 step 8): the login service
// makes `bridge_<home>` for every home the directory binds to Mattermost that
// is neither halted nor retired, and removes it when the binding goes; a halt
// or a retirement removes it at once already (SweepChannel, by its filters).
// Its configuration is the one the operator made by hand before (the example
// NATS configuration): the home's posts, its people and the console's
// answers, delivered to deliver.bridge.<home>, new messages only, each acked
// by the bridge within five minutes, no heartbeat. The bridge's user holds no
// right to make or delete it.

// BridgeAckWait is how long the bridge has to ack a delivery of a home.
const BridgeAckWait = 5 * time.Minute

// bridgeMark is the metadata the service writes on a bridge consumer it made.
const bridgeMark = "bridge-home"

// BridgeReserved are the home names whose deliver.bridge.<home> is one of
// the bridge's own deliver subjects (bridge_presence's deliver.bridge.presence):
// such a home gets no consumer, since its deliveries would land there, and no
// right of the bridge's credential (callout.bridgePermissions).
var BridgeReserved = []string{"presence"}

// BridgeConsumerName is a home's bridge consumer: bridge_<home>, the bridge's
// reader.ConsumerName for every channel token.
func BridgeConsumerName(home string) string { return "bridge_" + home }

func (m *Manager) bridgeHomeConfig(home string) *nats.ConsumerConfig {
	return &nats.ConsumerConfig{
		Durable: BridgeConsumerName(home), DeliverSubject: DeliverPrefix + ".bridge." + home,
		AckPolicy: nats.AckExplicitPolicy, AckWait: BridgeAckWait, DeliverPolicy: nats.DeliverNewPolicy,
		FilterSubjects: []string{m.cfg.Bus + ".ch." + home + ".*", m.cfg.Bus + ".hu." + home + ".*",
			m.cfg.Bus + ".ans." + home + ".*", m.cfg.Bus + ".remark." + home + ".*"}, // the remark: #770
		Metadata: map[string]string{metaService: bridgeMark},
	}
}

// EnsureBridgeHome makes the home's bridge consumer when there is none. One
// that is there and delivers there, acks explicitly and starts with new
// messages is taken on: the filters it lacks of the four are added to its own
// (an operator's from before bus.ans), and it gets the service's mark, so an
// unbind later removes it. One that differs otherwise is the operator's to
// settle: an error, never changed or deleted.
func (m *Manager) EnsureBridgeHome(ctx context.Context, home string) error {
	if !channelRE.MatchString(home) {
		return fmt.Errorf("consumers: channel %q is not valid", home)
	}
	if slices.Contains(BridgeReserved, home) {
		return fmt.Errorf("consumers: home %q: deliver.bridge.%s is the bridge's own subject; no bridge consumer", home, home)
	}
	want := m.bridgeHomeConfig(home)
	ci, err := m.info(ctx, BusStream, want.Durable)
	if err != nil {
		return err
	}
	if ci == nil {
		if _, err := m.js.AddConsumer(BusStream, want, nats.Context(ctx)); err != nil {
			return fmt.Errorf("consumer %s: %w", want.Durable, err)
		}
		m.log.Info("consumers", "event", "bridge consumer made", "channel", home, "consumer", want.Durable)
		return nil
	}
	have := ci.Config
	if have.DeliverSubject != want.DeliverSubject || have.AckPolicy != want.AckPolicy ||
		have.DeliverPolicy != want.DeliverPolicy || have.DeliverGroup != "" {
		return fmt.Errorf("consumer %s is there with another delivery: left as it is", want.Durable)
	}
	return m.takeOn(ctx, home, want, have)
}

// takeOn completes an existing bridge consumer of the right delivery: the
// filters it lacks added to its own (an operator's extra ones kept), and the
// service's mark, so a later unbind removes it; a consumer never taken on is
// never removed (DropBridgeHome). One already complete and marked is left.
func (m *Manager) takeOn(ctx context.Context, home string, want *nats.ConsumerConfig, have nats.ConsumerConfig) error {
	filters := filtersOf(have)
	for _, f := range want.FilterSubjects {
		if !slices.Contains(filters, f) {
			filters = append(filters, f)
		}
	}
	if len(filters) == len(filtersOf(have)) && have.Metadata[metaService] == bridgeMark {
		return nil
	}
	upd := have
	upd.FilterSubject, upd.FilterSubjects = "", filters
	upd.Metadata = make(map[string]string, len(have.Metadata)+1)
	for k, v := range have.Metadata {
		upd.Metadata[k] = v
	}
	upd.Metadata[metaService] = bridgeMark
	if _, err := m.js.UpdateConsumer(BusStream, &upd, nats.Context(ctx)); err != nil {
		return fmt.Errorf("consumer %s: not taken on: %w", want.Durable, err)
	}
	m.log.Info("consumers", "event", "bridge consumer taken on", "channel", home, "consumer", want.Durable,
		"filters", filters)
	return nil
}

// DropBridgeHome removes the home's bridge consumer when the service made it or
// took it on (EnsureBridgeHome's mark): the home is no longer the bridge's to
// carry. One without the mark, an operator's made by hand for a home the
// directory never bound, is left as it is, with an error the caller logs, since
// a bridge that pins its homes (CB_BRIDGE_HOMES) may still read it.
func (m *Manager) DropBridgeHome(ctx context.Context, home string) error {
	if !channelRE.MatchString(home) {
		return fmt.Errorf("consumers: channel %q is not valid", home)
	}
	name := BridgeConsumerName(home)
	ci, err := m.info(ctx, BusStream, name)
	if err != nil || ci == nil {
		return err
	}
	if ci.Config.Metadata[metaService] != bridgeMark {
		return fmt.Errorf("consumer %s was not made by the login service: left as it is", name)
	}
	if err := m.delete(ctx, BusStream, name); err != nil {
		return err
	}
	m.log.Info("consumers", "event", "bridge consumer removed", "channel", home, "consumer", name, "reason", "home no longer bound to mattermost")
	return nil
}
