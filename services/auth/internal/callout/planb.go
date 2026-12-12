package callout

import (
	"context"
	"encoding/json"
	"sync"
	"time"

	"github.com/nats-io/nats.go"
)

// The plan B record for hosts before 0.118.0 (ADR-032 point 1, RT-6.39 step 5).
// Plan B is the only plan: no home has a switch any more and the directory
// keeps no list. Hosts before 0.118.0 still read, per granted home, the
// pieces switched on from <presence>.planb.<home>.v1, a subject only this
// service may publish, so at every credential the service writes the record
// for each granted home with every piece on (planBPieces), until 0.120.0.
// The record goes with it then.

// planBPieces are the pieces the record names: 1 to 13 and 15. Piece 14
// (registration ends) was never a switch.
var planBPieces = []int{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15}

// PlanBPublisher writes one home's record (NATSPlanB).
type PlanBPublisher interface {
	Publish(ctx context.Context, subject string, body []byte) error
}

// PlanBRepublish is how long an unchanged record goes unwritten: after it the
// next credential in the home writes it again, so the PRESENCE stream
// (consumers.PresenceMaxAge, 24 h) keeps it while agents log in there.
const PlanBRepublish = time.Hour

// PlanBRecord is the body on <presence>.planb.<home>.v1: the pieces
// switched on, sorted, each once.
type PlanBRecord struct {
	V       int    `json:"v"`
	Channel string `json:"channel"`
	Pieces  []int  `json:"pieces"`
}

type planBHook struct {
	mu   sync.Mutex
	pub  PlanBPublisher
	sent map[string]time.Time // home -> when it was written last
}

// SetPlanB sets how the records are written. Unset (the default), none is
// written.
func (s *Service) SetPlanB(pub PlanBPublisher) {
	s.planb.mu.Lock()
	defer s.planb.mu.Unlock()
	s.planb.pub, s.planb.sent = pub, map[string]time.Time{}
}

func (s *Service) planBSubject(channel string) string {
	return s.cfg.Subjects.Presence + ".planb." + channel + ".v1"
}

// publishPlanB writes the record of each granted home that this process has
// not written, or wrote more than PlanBRepublish ago. Never a reason to
// refuse the credential: a write that fails is logged and the next credential
// tries again. A home whose write fails does not stop the others.
func (s *Service) publishPlanB(ctx context.Context, agent string, channels []string, now time.Time) {
	s.planb.mu.Lock()
	pub := s.planb.pub
	s.planb.mu.Unlock()
	if pub == nil || len(channels) == 0 {
		return
	}
	for _, ch := range channels {
		if !s.planBDue(ch, now) {
			continue
		}
		body, err := json.Marshal(PlanBRecord{V: 1, Channel: ch, Pieces: planBPieces})
		if err != nil {
			continue
		}
		if err := pub.Publish(ctx, s.planBSubject(ch), body); err != nil {
			s.log.Warn("auth callout", "event", "plan B record not written", "agent", agent, "channel", ch, "reason", err.Error())
			continue // the next home's record may well be written
		}
		s.planb.mu.Lock()
		s.planb.sent[ch] = now
		s.planb.mu.Unlock()
	}
}

func (s *Service) planBDue(ch string, now time.Time) bool {
	s.planb.mu.Lock()
	defer s.planb.mu.Unlock()
	last, ok := s.planb.sent[ch]
	return !ok || now.Sub(last) >= PlanBRepublish
}

// NATSPlanB publishes on the service's JetStream connection in the tenant
// account. Unlike the attestation it is not read back: the record is no
// condition of the credential, and a server configuration without the right
// (`<presence>.planb.*.v1` for the service's JetStream user) must not hold
// every login up to its deadline. Such a refusal shows only in the
// connection's error log.
type NATSPlanB struct {
	NC *nats.Conn
}

// Publish implements PlanBPublisher: the record is flushed within ctx.
func (n NATSPlanB) Publish(ctx context.Context, subject string, body []byte) error {
	if err := n.NC.Publish(subject, body); err != nil {
		return err
	}
	return n.NC.FlushWithContext(ctx)
}
