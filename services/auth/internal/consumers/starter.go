package consumers

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/notices"
)

// streamStarter is the start of a stream the logins go on without (GOALS,
// RT-6.46; ASKCARDS, #667), like the theft notices' store (RT-6.35 step 6):
// off until the stream is there, tried again in the background while
// JetStream gives no answer (the sign of a missing right), the stream taken
// once a reload grants the rights, without a restart.
type streamStarter struct {
	what   string       // the lines' subject: "the goal records"
	stream string       // the stream's name
	need   string       // the consumers' rights, named in the line that it is off
	off    *atomic.Bool // the Manager's switch: true while the stream is not there
	ensure func(context.Context) error

	log                 *slog.Logger
	try, wait, logEvery time.Duration
}

// start is GoalsStarter.Start and AskCardsStarter.Start: log, try, wait and
// logEvery as theirs, the Manager's log and the cadence of the theft notices'
// store unless set.
func (s streamStarter) start(ctx context.Context, m *Manager, log *slog.Logger, try, wait, logEvery time.Duration) (<-chan struct{}, error) {
	s.log, s.try, s.wait, s.logEvery = log, try, wait, logEvery
	if s.log == nil {
		s.log = m.log
	}
	if s.try <= 0 {
		s.try = notices.TryWithin
	}
	if s.wait <= 0 {
		s.wait = notices.RetryMax
	}
	if s.logEvery <= 0 {
		s.logEvery = notices.OffLogEvery
	}
	done := make(chan struct{})
	s.off.Store(true)
	err := s.once(ctx)
	if err == nil {
		close(done)
		return done, nil
	}
	if errors.Is(err, ErrUnsafeStream) || ctx.Err() != nil || !noAnswer(err) {
		return nil, err
	}
	s.offLine(err)
	go s.retry(ctx, done)
	return done, nil
}

// noAnswer says JetStream did not answer: a request without the right is
// dropped by the server, so it only times out.
func noAnswer(err error) bool {
	return errors.Is(err, context.DeadlineExceeded) || errors.Is(err, nats.ErrTimeout) || errors.Is(err, nats.ErrNoResponders)
}

func (s streamStarter) once(ctx context.Context) error {
	c, cancel := context.WithTimeout(ctx, s.try)
	defer cancel()
	if err := s.ensure(c); err != nil {
		return err
	}
	s.off.Store(false)
	return nil
}

func (s streamStarter) retry(ctx context.Context, done chan struct{}) {
	defer close(done)
	logged := time.Now()
	told := false // the last line logged was of an unsafe stream
	wait := min(time.Second, s.wait)
	for {
		t := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			t.Stop()
			return
		case <-t.C:
		}
		err := s.once(ctx)
		if err == nil {
			s.log.Info(s.what+" are on", "stream", s.stream)
			return
		}
		if ctx.Err() != nil {
			return
		}
		s.log.Debug(s.what+": tried again", "reason", err.Error())
		unsafe := errors.Is(err, ErrUnsafeStream)
		if now := time.Now(); now.Sub(logged) >= s.logEvery || unsafe && !told {
			logged, told = now, unsafe
			s.offLine(err)
		}
		wait = min(2*wait, s.wait)
	}
}

// offLine is the one line that the stream's records are off. An unsafe stream
// found after the start has its own line, an error, since only an operator
// mends it: no retry does (the stream is looked at again all the same, so a
// mended one is taken).
func (s streamStarter) offLine(err error) {
	if errors.Is(err, ErrUnsafeStream) {
		s.log.Error(s.what + " are off: " + err.Error() +
			"; an operator must mend or remove the " + s.stream + " stream")
		return
	}
	s.log.Warn(s.what + " are off: " + err.Error() + "; " + s.need + "; trying again")
}

// softLog throttles the lines of a soft step's failures (goalsSoft,
// askCardsSoft): at most one every notices.OffLogEvery, with the number
// unlogged since.
type softLog struct {
	mu     sync.Mutex
	logged time.Time
	quiet  int64
}

// soft runs step within half the time left, so the login's other consumers
// keep theirs. Only a consumer of the name that is another's (errOtherAgent,
// errNotTheirs) is returned; any other failure is logged through l with event
// and who, and nil returned.
func (m *Manager) soft(ctx context.Context, l *softLog, event, who string, step func(context.Context) error) error {
	if dl, ok := ctx.Deadline(); ok {
		var cancel context.CancelFunc
		ctx, cancel = context.WithDeadline(ctx, time.Now().Add(time.Until(dl)/2))
		defer cancel()
	}
	err := step(ctx)
	if err == nil || errors.Is(err, errOtherAgent) || errors.Is(err, errNotTheirs) {
		return err
	}
	l.mu.Lock()
	now := m.cfg.Now()
	if !l.logged.IsZero() && now.Sub(l.logged) < notices.OffLogEvery {
		l.quiet++
		l.mu.Unlock()
		return nil
	}
	quiet := l.quiet
	l.logged, l.quiet = now, 0
	l.mu.Unlock()
	m.log.Warn("consumers", "event", event, "who", who, "unlogged", quiet, "err", fmt.Sprint(err))
	return nil
}
