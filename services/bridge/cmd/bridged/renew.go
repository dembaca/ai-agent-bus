package main

import (
	"context"
	"log/slog"
	"slices"
	"sync"
	"time"

	"github.com/nats-io/nats.go"
)

// renewDebounce folds the changes of a few seconds into one reconnect: a home
// made, its record, its chat id and its consumer come in a burst.
const renewDebounce = 5 * time.Second

// renewer connects the bridge again when the homes it carries differ from
// those at its last connect (#318, RT-6.36): through the login service's
// callout its credential names each carried home's rights, so a new home gets
// them and a closed one loses them. With the static user of the fallback the
// reconnect changes nothing but costs a pause. Homes waiting for a chat id
// are not carried (homes.Set.List), so the keeper's work on them never
// reconnects.
//
// The first list once the records are read is taken as the one the first
// credential holds: that credential was issued from the directory a moment
// earlier. A home bound in between gets its rights at the next change, at the
// latest when the credential runs out (an hour).
type renewer struct {
	reconnect func() error
	list      func() []string
	caughtUp  func() bool
	log       *slog.Logger
	debounce  time.Duration

	mu    sync.Mutex
	known bool     // a list is taken as the credential's
	at    []string // the carried homes at the last connect
}

// connected takes the carried homes as the new credential's (a reconnect's
// handler); before the records are read, nothing is taken.
func (r *renewer) connected() {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.caughtUp() {
		r.at, r.known = r.list(), true
	} else {
		r.known = false
	}
}

// run checks after each change of the records, debounced, until ctx ends.
func (r *renewer) run(ctx context.Context, changed <-chan struct{}) {
	var timer *time.Timer
	var fire <-chan time.Time
	defer func() {
		if timer != nil {
			timer.Stop()
		}
	}()
	for {
		select {
		case <-ctx.Done():
			return
		case <-changed:
			if fire == nil {
				timer = time.NewTimer(r.debounce)
				fire = timer.C
			}
		case <-fire:
			fire = nil
			r.check()
		}
	}
}

// check reconnects when the carried homes are not the credential's.
func (r *renewer) check() {
	if !r.caughtUp() {
		return
	}
	now := r.list()
	r.mu.Lock()
	if !r.known {
		r.at, r.known = now, true
		r.mu.Unlock()
		return
	}
	same := slices.Equal(now, r.at)
	before := r.at
	r.mu.Unlock()
	if same {
		return
	}
	r.log.Info("bridge: the carried homes changed; connecting again for their rights", "homes", now, "before", before)
	if err := r.reconnect(); err != nil {
		r.log.Warn("bridge: the reconnect for the homes' rights failed", "error", err)
	}
}

// renewOnHomes wires a renewer to the connection and the home set: it runs
// until ctx ends. Each reconnect also wakes the homes waiting to try again.
func renewOnHomes(ctx context.Context, nc *nats.Conn, list func() []string, caughtUp func() bool,
	changed <-chan struct{}, woke *reconnects, log *slog.Logger) {
	r := &renewer{reconnect: nc.ForceReconnect, list: list, caughtUp: caughtUp, log: log, debounce: renewDebounce}
	nc.SetReconnectHandler(func(*nats.Conn) {
		r.connected()
		woke.fire()
	})
	r.run(ctx, changed)
}

// reconnects tells the homes' readers that the bridge connected again (#318,
// RT-6.36 step 9). A new home starts as soon as its record lists it, a few
// seconds before the reconnect brings its rights, so its reader may stop on a
// missing right; it then tries again at the reconnect, not only after
// carrierRetry. A nil reconnects never fires.
type reconnects struct {
	mu sync.Mutex
	ch chan struct{}
}

// next is closed at the next reconnect.
func (w *reconnects) next() <-chan struct{} {
	if w == nil {
		return nil
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.ch == nil {
		w.ch = make(chan struct{})
	}
	return w.ch
}

// fire wakes whoever waits on next.
func (w *reconnects) fire() {
	if w == nil {
		return
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.ch != nil {
		close(w.ch)
		w.ch = nil
	}
}
