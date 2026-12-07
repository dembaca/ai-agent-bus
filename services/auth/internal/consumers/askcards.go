package consumers

import (
	"context"
	"log/slog"
	"time"
)

// The ask cards (#667, RT-6.43 step 3): one full card per open ask on
// <askcards>.<home>.<agent>.<ask seq> (the ask seq the BUS stream's sequence of
// the ask's post), written by the agent's MCP server and read by the operator
// console under the person's own credential. They start like the goal records
// (RT-6.46): a NATS server whose login-service JetStream user lacks the ASKCARDS
// stream's rights answers nothing, the logins go on without the cards, and the
// stream is tried again in the background and taken once a reload grants the
// rights, without a restart. An existing ASKCARDS with unsafe settings found at
// the first try refuses the start; one found only by a later try keeps the
// cards off and is logged as an error. No agent has a consumer on ASKCARDS:
// only the console logins read it (EnsurePersonAskCards).

// AskCardsStarter makes the ASKCARDS stream for a Manager (Start).
type AskCardsStarter struct {
	M *Manager
	// Log takes the lines of the start; the Manager's log unless set.
	Log *slog.Logger
	// Try, Wait and LogEvery are notices.TryWithin, notices.RetryMax and
	// notices.OffLogEvery unless set: the cadence of the theft notices' store.
	Try, Wait, LogEvery time.Duration
}

// EnsureAskCards creates the ASKCARDS stream when it is missing; an existing
// one is read back and refused with ErrUnsafeStream when a safety setting
// differs.
func (m *Manager) EnsureAskCards(ctx context.Context) error {
	return m.ensure(ctx, AskCardsStream, AskCardsStreamJSON(m.cfg.AskCards, m.cfg.AskCardsMaxBytes), m.cfg.AskCards+".>")
}

// AskCardsOn says whether the ASKCARDS stream is there: until then no console
// login gets an askcards consumer. On unless an AskCardsStarter keeps it off.
func (m *Manager) AskCardsOn() bool { return !m.noAskCards.Load() }

// Start makes the ASKCARDS stream and returns a channel closed once it tries
// no more (the stream is there, or ctx ended), as GoalsStarter.Start does for
// GOALS: until then the ask cards are off and no console login gets an
// askcards consumer; an unsafe stream at the first try, any failure other than
// no answer from JetStream and the end of ctx refuse the start; no answer logs
// one line that the ask cards are off, naming the rights, and tries again.
func (s AskCardsStarter) Start(ctx context.Context) (<-chan struct{}, error) {
	return streamStarter{
		what: "the ask cards", stream: AskCardsStream, off: &s.M.noAskCards, ensure: s.M.EnsureAskCards,
		need: "the console logins' askcards consumers need $JS.API.CONSUMER.*." + AskCardsStream + " and $JS.API.CONSUMER.*." + AskCardsStream + ".>",
	}.start(ctx, s.M, s.Log, s.Try, s.Wait, s.LogEvery)
}

// askCardsSoft runs one step on a person's askcards consumer as goalsSoft does
// on a goals consumer: within half the time left; only a consumer of the name
// that is someone else's fails the login, any other failure (a missing right on
// $JS.API.CONSUMER.*.ASKCARDS, no answer) is logged, throttled, and the next
// login tries again.
func (m *Manager) askCardsSoft(ctx context.Context, person string, step func(context.Context) error) error {
	return m.soft(ctx, &m.askCardsLog, "an askcards consumer not made or removed; the next login tries again", person, step)
}
