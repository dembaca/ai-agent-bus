package main

import (
	"context"
	"log/slog"
	"sync"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/presence"
)

// switchWait is how often crownClaims looks whether the claims are wanted yet.
const switchWait = 5 * time.Second

// crownClaims reads the crown claims (RT-6.38 step 1) through the bridge's own
// consumer, bridge_crown, made at every start, into the one view that both
// piece 9 (the crown its bots show, the header line) and the crown records
// (RT-6.26, the read route /register/v1/crowns/<channel id>) read. The
// consumer is made only once want says the claims are needed: piece 9 on in a
// served home, or the crown records served (the commands' listener on), so a
// bridge whose NATS user lacks its right logs nothing while neither is.
type crownClaims struct {
	claims  *presence.Claims
	deliver string // deliver.bridge.crown
	log     *slog.Logger
	want    func() bool
}

// run reads the claims until ctx ends.
func (c *crownClaims) run(ctx context.Context, wg *sync.WaitGroup, nc *nats.Conn) {
	cr := &presence.ClaimsReader{Log: c.log, Deliver: c.deliver, Stream: "PRESENCE", Into: c.claims}
	wg.Add(1)
	go func() {
		defer wg.Done()
		t := time.NewTicker(switchWait)
		defer t.Stop()
		for !c.want() {
			select {
			case <-ctx.Done():
				return
			case <-t.C:
			}
		}
		c.log.Info("bridge: reading the crown claims (plan B piece 9 on in a served home, or the crown records served)")
		if err := cr.Run(ctx, nc); err != nil && ctx.Err() == nil {
			c.log.Error("bridge: the crown claims stopped", "error", err)
		}
	}()
}
