package main

// The request scaffold of a bridge start (ADR-014 phase 5), a function of its own so
// that a test can run it the way the lab runs the bridge: without the agents' own bots,
// with a request prefix, and with or without the admin token (issue #346). It sat in
// `run` until then, and no test started the bridge that way, so the permission, history
// and file pieces each added an assignment into a map that was nil without bots (#345).

import (
	"context"
	"log/slog"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/agentbots"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/config"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/files"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/history"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/inbound"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mm"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/permission"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/presence"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/requests"
)

// wireRequests builds the phase's request pieces on the scaffold's map and starts their
// readers. `start` runs one background function (in production a goroutine the caller
// waits for); a test passes one that runs nothing, so no NATS server is needed.
//
// It returns the scaffold, which the caller keeps for the health line.
func wireRequests(ctx context.Context, log *slog.Logger, cfg config.Config, nc *nats.Conn,
	planb *presence.Switches, accounts *inbound.Accounts, client *mm.Client,
	snapshot *presence.Snapshot, bots *agentbots.Bots, p9 *piece9,
	start func(func())) *requests.Handler {
	handlers := p9.handlers()
	// Plan B piece 10 (RT-6.13): a tool permission prompt is DMed to the agent's
	// responsible human, with the agent's own bot when it has one, else the
	// bridge bot; the human's reply or reaction there goes back over NATS on
	// <bus>.hu.dm.<agent>.<anchor token>. A proof of the binding in a home with
	// piece 4 on needs the admin token (without it, no prompt is sent there).
	// Whose request it is and whom it may reach come from the login service's
	// attestations of the agents, read through the bridge's own consumer.
	attests := &presence.Attestations{Now: snapshot.ServerNow}
	ar := &presence.AttestReader{Log: log, Deliver: cfg.Deliver + ".attest", Stream: "PRESENCE", Into: attests}
	start(func() {
		if err := ar.Run(ctx, nc); err != nil && ctx.Err() == nil {
			log.Error("bridge: the attestations stopped", "error", err)
		}
	})
	perm := &permission.Handler{Log: log, Homes: cfg.Homes, Switches: planb, Accounts: accounts,
		Bridge: client, Publisher: inbound.Confirmed{NC: nc}, BusPrefix: cfg.BusPrefix,
		Presence: snapshot, Attest: attests}
	if cfg.AdminToken != "" {
		perm.Users = mm.New(cfg.MMURL, cfg.AdminToken)
	}
	if bots != nil {
		perm.Bots = permissionBots{bots}
	}
	handlers["permission"] = perm.Piece
	start(func() { perm.Run(ctx) })
	hist := &history.Handler{Log: log, Team: cfg.MMTeam, Presence: snapshot,
		Switches: planb, People: accounts}
	if bots != nil {
		hist.Bots = bots
	}
	handlers["history"] = hist.Piece
	fh := &files.Handler{Log: log, Team: cfg.MMTeam, Presence: snapshot,
		Switches: planb, People: accounts}
	if bots != nil {
		fh.Bots = bots
	}
	handlers["file"] = fh.Piece
	rq := &requests.Handler{Log: log, Prefix: cfg.ReqPrefix, Handlers: handlers}
	start(func() {
		if err := rq.Run(ctx, nc); err != nil && ctx.Err() == nil {
			log.Error("bridge: the request scaffold stopped", "error", err)
		}
	})
	return rq
}
