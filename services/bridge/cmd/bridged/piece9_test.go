package main

import (
	"context"
	"io"
	"log/slog"
	"sync"
	"testing"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/agentbots"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/config"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mm"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/presence"
)

func TestPiece9NeedsTheAgentsOwnBots(t *testing.T) {
	p := newPiece9(config.Config{Homes: []string{"home"}}, slog.New(slog.NewTextHandler(io.Discard, nil)),
		mm.New("http://127.0.0.1:1", "x"), nil, presence.New(), &presence.Switches{}, &presence.Claims{})
	if p != nil || len(p.handlers()) != 0 || p.shownStore() != nil {
		t.Fatal("piece 9 runs without the agents' own bots")
	}
	p.run(context.Background(), &sync.WaitGroup{}) // nothing to run
}

// Without the agents' own bots (how the lab runs the bridge) the request
// wiring in run adds the permission, history and file pieces to what piece 9
// returns; that map must accept them (plan B request scaffold, ADR-014 phase 5;
// seen as "assignment to entry in nil map" on 0.105.0).
func TestPiece9HandlersAcceptOtherPiecesWithoutBots(t *testing.T) {
	h := (*piece9)(nil).handlers()
	if h == nil {
		t.Fatal("handlers is nil without the agents' own bots")
	}
	h["permission"] = nil
	h["history"] = nil
	h["file"] = nil
	h["goal"] = nil
	if len(h) != 4 {
		t.Fatalf("handlers = %v", h)
	}
}

// Piece 9 judges by the claims main read at its start, not by a reader of its
// own: the goal record (RT-6.46) needs them with every piece 9 switch off.
func TestPiece9UsesTheClaimsOfTheStart(t *testing.T) {
	claims := &presence.Claims{}
	p := newPiece9(config.Config{Homes: []string{"home"}}, slog.New(slog.NewTextHandler(io.Discard, nil)),
		mm.New("http://127.0.0.1:1", "x"), &agentbots.Bots{}, presence.New(), &presence.Switches{}, claims)
	if p == nil || p.claims != claims {
		t.Fatal("piece 9 reads its own claims")
	}
}
