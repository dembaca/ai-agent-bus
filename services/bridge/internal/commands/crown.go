package commands

import (
	"context"
	"errors"
	"fmt"
	"net/http"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/presence"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/registrar/core"
)

// errNotYet is a record the bridge cannot say yet (503): the crown claims, the
// memberships, the attestations or the plan B records are not read to their end
// since the start, a claimant's login record is missing or expired while the
// home has records on (#400), the bridge's NATS connection is down, or a home's
// channel id is not resolved.
var errNotYet = errors.New("not known yet")

// CrownSource is the bridge's view of the crowns of the homes it bridges over
// NATS (presence.CrownView).
type CrownSource interface {
	Of(ctx context.Context, channelID string) (presence.Crown, bool, error)
}

// SetCrowns serves the crown records from c (RT-6.26, RT-6.38); before it, and
// with nil, every channel is 404.
func (s *Server) SetCrowns(c CrownSource) { s.crowns = c }

// handleCrown publishes the candidates for a bridged home's crown by the
// claims as a signed record, signed fresh for each request from the current view: 404
// for a channel the bridge does not bridge over NATS, 503 before the claims
// were read and while NATS is down.
func (s *Server) handleCrown(w http.ResponseWriter, r *http.Request) {
	s.record(w, r, s.crownRate, func(id string) (string, error) { return s.CrownRecord(r.Context(), id) },
		core.ErrNoCrown, "no crown record", "sign crown record")
}

// CrownRecord is the signed crown record of the home whose channel id is id.
func (s *Server) CrownRecord(ctx context.Context, id string) (string, error) {
	if !core.ValidChannelID(id) {
		return "", fmt.Errorf("%w: invalid channel id", core.ErrBadRequest)
	}
	if s.crowns == nil || s.svc.Attestor == nil {
		return "", core.ErrNoCrown
	}
	c, ok, err := s.crowns.Of(ctx, id)
	switch {
	case errors.Is(err, presence.ErrClaimsUnread), errors.Is(err, presence.ErrNATSDown),
		errors.Is(err, presence.ErrHomeUnresolved), errors.Is(err, presence.ErrRecordsMissing):
		return "", errNotYet
	case err != nil:
		return "", err
	case !ok:
		return "", core.ErrNoCrown
	}
	claims := core.CrownClaims{ChannelID: id, Home: c.Home, Truncated: c.Truncated,
		Candidates: make([]core.CrownCandidate, 0, len(c.Candidates))}
	for _, k := range c.Candidates {
		claims.Candidates = append(claims.Candidates,
			core.CrownCandidate{Name: k.Name, Owner: k.Owner, SinceMs: k.Since.UnixMilli()})
	}
	now := s.svc.Now
	return s.svc.Attestor.SignCrown(claims, now())
}
