package directory

import (
	"context"
	"log/slog"
)

// accountMoving is a login that moves a name from its holder at once: what
// Anchors.Account did before ADR-032 point 3 for a proven login, and what an
// administrator's confirmed move still does by PutAccount. Only the tests of
// the move's machinery (a move that stops half way, finished by the next write
// of that name) drive it, through ClaimAccount; a login (Anchors.Account) never
// takes a held name.
func (a Anchors) accountMoving(ctx context.Context, sub, name string) error {
	m, err := a.Store.ClaimAccount(ctx, sub, "mattermost", name)
	log := a.Log
	if log == nil {
		log = slog.Default()
	}
	if m.Released != "" {
		log.Warn("directory: an unfinished move of a chat account name finished", "product", "mattermost",
			"name", name, "released", Short(m.Released))
	}
	if m.From != "" {
		log.Warn("directory: chat account name moved", "product", "mattermost", "name", name,
			"from", Short(m.From), "to", Short(sub), "complete", err == nil)
	}
	return err
}
