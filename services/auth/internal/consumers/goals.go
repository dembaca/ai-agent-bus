package consumers

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/ai-agent-bus/services/auth/internal/notices"
)

// The goal records (RT-6.46) start like the theft notices' store (RT-6.35
// step 6): a NATS server whose login-service JetStream user lacks the GOALS
// stream's rights (a server not updated yet, a rollout in the wrong order)
// answers nothing, and the logins go on without the goal records. The stream
// is tried again in the background and taken once a reload grants the rights,
// without a restart. An existing GOALS stream with unsafe settings found at the
// first try still refuses the start; one found only by a later try keeps the
// goal records off and is logged as an error.

// errOtherAgent: a consumer of the agent's name carries another agent's
// metadata. It fails the login, the goals consumer's too.
var errOtherAgent = errors.New("belongs to another agent")

// GoalsStarter makes the GOALS stream for a Manager (Start).
type GoalsStarter struct {
	M *Manager
	// Log takes the lines of the start; the Manager's log unless set.
	Log *slog.Logger
	// Try, Wait and LogEvery are notices.TryWithin, notices.RetryMax and
	// notices.OffLogEvery unless set: the cadence of the theft notices' store.
	Try, Wait, LogEvery time.Duration
}

// EnsureGoals creates the GOALS stream when it is missing; an existing one is
// read back and refused with ErrUnsafeStream when a safety setting differs.
func (m *Manager) EnsureGoals(ctx context.Context) error {
	return m.ensure(ctx, GoalsStream, GoalsStreamJSON(m.cfg.Goals, m.cfg.GoalsMaxBytes), m.cfg.Goals+".>")
}

// GoalsOn says whether the GOALS stream is there: until then no agent gets a
// goals consumer and none is looked for. On unless a GoalsStarter keeps it off.
func (m *Manager) GoalsOn() bool { return !m.noGoals.Load() }

// Start makes the GOALS stream and returns a channel closed once it tries no
// more (the stream is there, or ctx ended). Until then the goal records are
// off: no agent gets a goals consumer. A stream with unsafe settings found at
// the first try, any failure other than no answer from JetStream (the sign of
// a missing right; JetStream briefly away is the same) and the end of ctx are
// returned: the start refuses. No answer logs one line that the goal records
// are off and tries again, the wait doubling from a second up to Wait, until
// the stream is there or ctx ends; that line comes again at most every
// LogEvery, and once the stream is there one line says so. A later try that
// finds unsafe settings keeps the goal records off: its line, an error, comes
// at once, then at most every LogEvery.
func (s GoalsStarter) Start(ctx context.Context) (<-chan struct{}, error) {
	if s.Log == nil {
		s.Log = s.M.log
	}
	if s.Try <= 0 {
		s.Try = notices.TryWithin
	}
	if s.Wait <= 0 {
		s.Wait = notices.RetryMax
	}
	if s.LogEvery <= 0 {
		s.LogEvery = notices.OffLogEvery
	}
	done := make(chan struct{})
	s.M.noGoals.Store(true)
	err := s.try(ctx)
	if err == nil {
		close(done)
		return done, nil
	}
	if errors.Is(err, ErrUnsafeStream) || ctx.Err() != nil || !noAnswer(err) {
		return nil, err
	}
	s.off(err)
	go s.retry(ctx, done)
	return done, nil
}

// noAnswer says JetStream did not answer: a request without the right is
// dropped by the server, so it only times out.
func noAnswer(err error) bool {
	return errors.Is(err, context.DeadlineExceeded) || errors.Is(err, nats.ErrTimeout) || errors.Is(err, nats.ErrNoResponders)
}

func (s GoalsStarter) try(ctx context.Context) error {
	c, cancel := context.WithTimeout(ctx, s.Try)
	defer cancel()
	if err := s.M.EnsureGoals(c); err != nil {
		return err
	}
	s.M.noGoals.Store(false)
	return nil
}

func (s GoalsStarter) retry(ctx context.Context, done chan struct{}) {
	defer close(done)
	logged := time.Now()
	told := false // the last line logged was of an unsafe stream
	wait := min(time.Second, s.Wait)
	for {
		t := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			t.Stop()
			return
		case <-t.C:
		}
		err := s.try(ctx)
		if err == nil {
			s.Log.Info("the goal records are on", "stream", GoalsStream)
			return
		}
		if ctx.Err() != nil {
			return
		}
		s.Log.Debug("the goal records: tried again", "reason", err.Error())
		unsafe := errors.Is(err, ErrUnsafeStream)
		if now := time.Now(); now.Sub(logged) >= s.LogEvery || unsafe && !told {
			logged, told = now, unsafe
			s.off(err)
		}
		wait = min(2*wait, s.Wait)
	}
}

// off is the one line that the goal records are off. An unsafe stream found
// after the start has its own line, an error, since only an operator mends it:
// no retry does (the stream is looked at again all the same, so a mended one
// is taken).
func (s GoalsStarter) off(err error) {
	if errors.Is(err, ErrUnsafeStream) {
		s.Log.Error("the goal records are off: " + err.Error() +
			"; an operator must mend or remove the " + GoalsStream + " stream")
		return
	}
	s.Log.Warn("the goal records are off: " + err.Error() +
		"; the agents' goals consumers need $JS.API.CONSUMER.*." + GoalsStream + " and $JS.API.CONSUMER.*." + GoalsStream + ".>; trying again")
}

// goalsSoft runs one step on an agent's or a person's goals consumer within half
// the time left, so the login's other consumers keep theirs. Only a consumer of
// the name that is another's fails the login; any other failure (a
// missing right on $JS.API.CONSUMER.*.GOALS, no answer) is logged, at most
// every notices.OffLogEvery with the number unlogged since, and the agent's
// next login tries again (RT-6.46).
func (m *Manager) goalsSoft(ctx context.Context, agent string, step func(context.Context) error) error {
	if dl, ok := ctx.Deadline(); ok {
		var cancel context.CancelFunc
		ctx, cancel = context.WithDeadline(ctx, time.Now().Add(time.Until(dl)/2))
		defer cancel()
	}
	err := step(ctx)
	if err == nil || errors.Is(err, errOtherAgent) || errors.Is(err, errNotTheirs) {
		return err
	}
	m.goalsFailed(agent, err)
	return nil
}

func (m *Manager) goalsFailed(agent string, err error) {
	m.gmu.Lock()
	now := m.cfg.Now()
	if !m.glogged.IsZero() && now.Sub(m.glogged) < notices.OffLogEvery {
		m.gquiet++
		m.gmu.Unlock()
		return
	}
	quiet := m.gquiet
	m.glogged, m.gquiet = now, 0
	m.gmu.Unlock()
	m.log.Warn("consumers", "event", "a goals consumer not made or removed; the next login tries again",
		"who", agent, "unlogged", quiet, "err", fmt.Sprint(err))
}
