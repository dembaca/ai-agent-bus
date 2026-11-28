package main

// A bridge start the way the lab runs it: no agents' own bots (no CB_BRIDGE_MM_ADMIN_TOKEN_FILE),
// a request prefix (CB_BRIDGE_REQ_PREFIX), and the admin token absent and present (issue #346).
// No test started the bridge that way, so the permission, history and file pieces each added a
// handler to a map that was nil without bots, and the 0.105.0 bridge panicked at start in the lab
// (assignment to entry in nil map, #345).

import (
	"context"
	"io"
	"log/slog"
	"testing"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/config"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/inbound"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mm"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/presence"
)

func labConfig(adminToken string) config.Config {
	return config.Config{
		ReqPrefix:  "req",
		BusPrefix:  "bus",
		Deliver:    "deliver.bridge",
		MMURL:      "http://127.0.0.1:1",
		MMToken:    "bot-token",
		MMTeam:     "team",
		Homes:      []string{"home"},
		AdminToken: adminToken,
	}
}

func TestTheRequestWiringStartsWithTheLabsShape(t *testing.T) {
	for _, tc := range []struct{ name, adminToken string }{
		{"without the admin token and without agent bots", ""},
		{"with the admin token and without agent bots", "admin-token"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			log := slog.New(slog.NewTextHandler(io.Discard, nil))
			cfg := labConfig(tc.adminToken)
			var started int
			// nil nc, nil bots and nil p9: the scaffold's map must be made here, never
			// assigned into (the panic of #345); the readers are not started.
			rq := wireRequests(context.Background(), log, cfg, nil,
				&presence.Switches{}, &inbound.Accounts{Log: log}, mm.New(cfg.MMURL, cfg.MMToken),
				presence.New(), nil, nil, func(func()) { started++ })
			if rq == nil {
				t.Fatal("no request scaffold with a request prefix")
			}
			if started != 3 { // the attestations, the permission prompt, the scaffold
				t.Errorf("%d readers started, want 3", started)
			}
			for _, kind := range []string{"permission", "history", "file"} {
				if _, ok := rq.Handlers[kind]; !ok {
					t.Errorf("the scaffold has no %s handler", kind)
				}
			}
		})
	}
}
