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

// bridgeDeliverTaken are the home names whose deliver.bridge.<home> is one of
// the bridge's own deliver subjects (bridge_presence's deliver.bridge.presence):
// such a home gets no consumer, since its deliveries would land there.
var bridgeDeliverTaken = []string{"presence"}

// BridgeConsumerName is a home's bridge consumer: bridge_<home>, the bridge's
// reader.ConsumerName for every channel token.
func BridgeConsumerName(home string) string { return "bridge_" + home }

func (m *Manager) bridgeHomeConfig(home string) *nats.ConsumerConfig {
	return &nats.ConsumerConfig{
		Durable: BridgeConsumerName(home), DeliverSubject: DeliverPrefix + ".bridge." + home,
		AckPolicy: nats.AckExplicitPolicy, AckWait: BridgeAckWait, DeliverPolicy: nats.DeliverNewPolicy,
		FilterSubjects: []string{m.cfg.Bus + ".ch." + home + ".*", m.cfg.Bus + ".hu." + home + ".*",
			m.cfg.Bus + ".ans." + home + ".*"},
		Metadata: map[string]string{metaService: bridgeMark},
	}
}

// EnsureBridgeHome makes the home's bridge consumer when there is none. One
// that is there is kept as it is when it delivers there, acks explicitly and
// starts with new messages, its filters completed when they lack one of the
// three (an operator's from before bus.ans); one that differs otherwise is the
// operator's to settle: an error, never deleted.
func (m *Manager) EnsureBridgeHome(ctx context.Context, home string) error {
	if !channelRE.MatchString(home) {
		return fmt.Errorf("consumers: channel %q is not valid", home)
	}
	if slices.Contains(bridgeDeliverTaken, home) {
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
	missing := false
	for _, f := range want.FilterSubjects {
		if !slices.Contains(filtersOf(have), f) {
			missing = true
		}
	}
	if !missing {
		return nil
	}
	upd := have
	upd.FilterSubject, upd.FilterSubjects = "", want.FilterSubjects
	if _, err := m.js.UpdateConsumer(BusStream, &upd, nats.Context(ctx)); err != nil {
		return fmt.Errorf("consumer %s: filters not completed: %w", want.Durable, err)
	}
	m.log.Info("consumers", "event", "bridge consumer's filters completed", "channel", home, "consumer", want.Durable)
	return nil
}

// DropBridgeHome removes the home's bridge consumer, if there is one whose
// filters name this home alone (any maker's: the home is no longer the
// bridge's to carry).
func (m *Manager) DropBridgeHome(ctx context.Context, home string) error {
	if !channelRE.MatchString(home) {
		return fmt.Errorf("consumers: channel %q is not valid", home)
	}
	name := BridgeConsumerName(home)
	ci, err := m.info(ctx, BusStream, name)
	if err != nil || ci == nil {
		return err
	}
	own := m.bridgeHomeConfig(home).FilterSubjects
	for _, f := range filtersOf(ci.Config) {
		if !slices.Contains(own, f) {
			return fmt.Errorf("consumer %s names other subjects (%s): left as it is", name, f)
		}
	}
	if err := m.delete(ctx, BusStream, name); err != nil {
		return err
	}
	m.log.Info("consumers", "event", "bridge consumer removed", "channel", home, "consumer", name, "reason", "home no longer bound to mattermost")
	return nil
}
