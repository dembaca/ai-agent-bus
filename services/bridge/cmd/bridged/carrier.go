package main

import (
	"context"
	"log/slog"
	"sync"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/reader"
)

// carrierRetry is how long a home's reader waits after it stopped on an error
// before it starts again.
const carrierRetry = time.Minute

// carrier runs a reader and its filter check for each home the set carries
// (#318): a home that joins starts, one that leaves (halted, retired, its
// binding dropped) stops, with no restart of the bridge. A reader that stops
// on an error starts again after carrierRetry, or at once when the bridge
// connects again (a new home's rights come with the reconnect, RT-6.36 step 9);
// the other homes go on.
type carrier struct {
	set *homes.Set
	// pipeline builds a home's reader and filter check.
	pipeline func(home string) (*reader.Reader, *reader.FilterCheck)
	log      *slog.Logger
	stuck    func(bool) // health.stuckOn
	// unnoted clears a stopped home's "answers not noted" (health.answersMissing)
	unnoted func(home string, missing bool)
	retry   time.Duration
	// reconnected wakes a stopped home's reader at the bridge's next connect
	reconnected *reconnects

	mu      sync.Mutex
	running map[string]*carried
}

type carried struct {
	cancel context.CancelFunc
	done   chan struct{}
	mu     sync.Mutex
	stuck  bool // what this home last told the health counter
}

// stuckOn reports a transition only, and once the home stops it reports
// nothing more.
func (c *carried) stuckOn(report func(bool), on bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.stuck == on {
		return
	}
	c.stuck = on
	if report != nil {
		report(on)
	}
}

// run follows the set until ctx ends, then stops every home and waits for it.
func (c *carrier) run(ctx context.Context, nc *nats.Conn) {
	watch := c.set.Watch()
	c.sync(ctx, nc)
	for {
		select {
		case <-ctx.Done():
			c.mu.Lock()
			for home, h := range c.running {
				c.stop(home, h)
			}
			c.mu.Unlock()
			return
		case <-watch:
			c.sync(ctx, nc)
		}
	}
}

func (c *carrier) sync(ctx context.Context, nc *nats.Conn) {
	want := c.set.List()
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.running == nil {
		c.running = map[string]*carried{}
	}
	keep := map[string]bool{}
	for _, home := range want {
		keep[home] = true
		if c.running[home] == nil {
			c.running[home] = c.start(ctx, nc, home)
		}
	}
	for home, h := range c.running {
		if !keep[home] {
			c.stop(home, h)
		}
	}
}

func (c *carrier) stop(home string, h *carried) {
	h.cancel()
	<-h.done
	h.stuckOn(c.stuck, false)
	if c.unnoted != nil {
		c.unnoted(home, false)
	}
	delete(c.running, home)
	c.log.Info("bridge: a home is no longer read", "home", home)
}

func (c *carrier) start(ctx context.Context, nc *nats.Conn, home string) *carried {
	hctx, cancel := context.WithCancel(ctx)
	h := &carried{cancel: cancel, done: make(chan struct{})}
	r, fc := c.pipeline(home)
	r.Stuck = func(on bool) { h.stuckOn(c.stuck, on) }
	channelID := func(ctx context.Context) (string, error) { return c.set.ChannelID(ctx, home) }
	retry := c.retry
	if retry <= 0 {
		retry = carrierRetry
	}
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		fc.Run(hctx, nc)
	}()
	go func() {
		defer wg.Done()
		for hctx.Err() == nil {
			again := c.reconnected.next() // taken first: a reconnect during the run counts
			err := r.Run(hctx, nc, channelID)
			if err == nil || hctx.Err() != nil {
				continue
			}
			// a subscription refused (a right missing): the home waits, the
			// others go on, /healthz names it while it waits
			c.log.Error("bridge: a home stopped; trying again", "home", home, "error", err, "wait", retry.String())
			h.stuckOn(c.stuck, true)
			select {
			case <-hctx.Done():
			case <-time.After(retry):
			case <-again:
			}
			h.stuckOn(c.stuck, false)
		}
	}()
	go func() {
		wg.Wait()
		close(h.done)
	}()
	return h
}
