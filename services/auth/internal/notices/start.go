package notices

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// The login service starts without the store when it cannot open it yet
// (RT-6.35 step 6, the ADR-015 addition of 2026-11-29): a NATS server that does
// not grant its JetStream user the bucket's rights (a rollout in the wrong
// order) answers nothing, and JetStream may be briefly away. The logins go on,
// the store is tried again in the background and taken once it opens, without
// a restart. A bucket with unsafe settings found at the first try still refuses
// the start: that is a misconfiguration, not a wait. One found only by a later
// try (the first got no answer) keeps the store off and is logged as an error.

// ErrOff says the store is not open yet: nothing was written (it wraps
// ErrNotKept, so the callout tries again at the next occasion).
var ErrOff = fmt.Errorf("%w: the store is off", ErrNotKept)

const (
	// TryWithin bounds one try to open the store: a missing right gets no
	// answer from the server, only this wait.
	TryWithin = 5 * time.Second
	// RetryMax is the longest wait between two tries; the first is a second.
	RetryMax = time.Minute
	// OffLogEvery is how often at most the line that the store is off is
	// logged while it stays off.
	OffLogEvery = 5 * time.Minute
)

// Keeper is the store as the login service holds it: empty until a Starter
// opened it, then that store. The callout writes through it (its
// NoticeStore); the handover is one atomic pointer, so a login racing the
// open sees either no store or the whole one. The zero Keeper stays off.
type Keeper struct {
	st      atomic.Pointer[Store]
	skipped atomic.Int64
	done    chan struct{}
}

// Add keeps a notice in the open store. While none is open it writes nothing,
// counts the skip and returns ErrOff; the owner's PRESENCE notice does not
// depend on it.
func (k *Keeper) Add(ctx context.Context, anchor, kind, verdict, agent string, at time.Time) (string, error) {
	if st := k.st.Load(); st != nil {
		return st.Add(ctx, anchor, kind, verdict, agent, at)
	}
	k.skipped.Add(1)
	return "", ErrOff
}

// Store is the open store, nil while it is off.
func (k *Keeper) Store() *Store { return k.st.Load() }

// Skipped counts the writes skipped while the store was off.
func (k *Keeper) Skipped() int64 { return k.skipped.Load() }

// Done is closed once its Starter tries no more: the store opened, or the
// context ended.
func (k *Keeper) Done() <-chan struct{} { return k.done }

// Starter opens the store and serves its confirmations (Open, Serve).
type Starter struct {
	JS jetstream.JetStream // the login service's own JetStream connection
	NC *nats.Conn          // the confirmations' connection of their own (Serve)
	// Log takes the lines of the start; slog.Default() unless set.
	Log *slog.Logger
	// Up, if set, is called once the store is open and takes confirmations
	// (the switch of the persons' notices consumers, consumers.SetNoticesOpen).
	Up func()
	// Try, Wait and LogEvery are TryWithin, RetryMax and OffLogEvery unless set.
	Try, Wait, LogEvery time.Duration
}

// Start opens the store and serves its confirmations until ctx ends. A bucket
// with unsafe settings found at the first try (ErrUnsafeBucket) and the end of
// ctx are returned: the start refuses. Any other failure — no rights, the
// confirmations' subscription refused, no answer within Try, JetStream
// unavailable — returns an empty Keeper at once, logs that the console's
// notices are off, and tries again in the background, the wait doubling from a
// second up to Wait, until the store opens or ctx ends; that line comes again
// at most every LogEvery, and once the store is up one line says so. A bucket
// with unsafe settings found only by a later try is never opened: its line, an
// error, comes at once, then at most every LogEvery.
func (s Starter) Start(ctx context.Context) (*Keeper, error) {
	if s.Log == nil {
		s.Log = slog.Default()
	}
	if s.Try <= 0 {
		s.Try = TryWithin
	}
	if s.Wait <= 0 {
		s.Wait = RetryMax
	}
	if s.LogEvery <= 0 {
		s.LogEvery = OffLogEvery
	}
	k := &Keeper{done: make(chan struct{})}
	err := s.try(ctx, k)
	if err == nil {
		close(k.done)
		return k, nil
	}
	if errors.Is(err, ErrUnsafeBucket) || ctx.Err() != nil {
		return nil, err
	}
	s.off(k, err)
	go s.retry(ctx, k)
	return k, nil
}

// try opens the store once, within Try, and serves it; only then is it
// handed over.
func (s Starter) try(ctx context.Context, k *Keeper) error {
	c, cancel := context.WithTimeout(ctx, s.Try)
	defer cancel()
	st, err := Open(c, s.JS, s.Log)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) && ctx.Err() == nil {
			return fmt.Errorf("%w: no answer within %s, as when the JetStream user lacks its rights on %s", err, s.Try, Stream)
		}
		return err
	}
	if err := st.Serve(ctx, s.NC); err != nil {
		return err
	}
	k.st.Store(st)
	if s.Up != nil {
		s.Up()
	}
	return nil
}

func (s Starter) retry(ctx context.Context, k *Keeper) {
	defer close(k.done)
	logged := time.Now()
	told := false // the last line logged was of an unsafe bucket
	wait := min(time.Second, s.Wait)
	for {
		t := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			t.Stop()
			return
		case <-t.C:
		}
		err := s.try(ctx, k)
		if err == nil {
			s.Log.Info("theft notices for the console are on", "skipped_while_off", k.Skipped())
			return
		}
		if ctx.Err() != nil {
			return
		}
		s.Log.Debug("theft notices for the console: tried again", "reason", err.Error())
		// An unsafe bucket is told at once, not only after LogEvery: only an
		// operator mends it.
		unsafe := errors.Is(err, ErrUnsafeBucket)
		if now := time.Now(); now.Sub(logged) >= s.LogEvery || unsafe && !told {
			logged, told = now, unsafe
			s.off(k, err)
		}
		wait = min(2*wait, s.Wait)
	}
}

// off is the one line that the console's notices are off; an unsafe bucket
// found after the start is an error, since only an operator mends it.
func (s Starter) off(k *Keeper, err error) {
	level := slog.LevelWarn
	if errors.Is(err, ErrUnsafeBucket) {
		level = slog.LevelError
	}
	s.Log.Log(context.Background(), level, "theft notices for the console are off: "+err.Error()+"; trying again",
		"skipped", k.Skipped())
}
