package callout

// The agent's home state record (RT-6.50 step 8): a halted or retired home is
// granted to no one, so nothing in its subjects reaches the agent, and its
// session would only see the home missing from its channel record. Beside that
// record the login service therefore writes, for an agent whose hello asked
// for a channel the person would read but which is halted or retired, which
// ones and why: `<presence>.homestate.<agent>.v1`. The agent's presence
// consumer filters on that subject; only the login service may publish it (an
// agent publishes its own 3-token presence subject and the 4-token
// presence.member|crown|ask.<channel>.<agent>, never this one). An older host's
// presence consumer is made by this service too, so it gets the record and
// drops it as a subject it does not know.

import (
	"context"
	"encoding/json"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

// HomeStates is a Channels that names the closed homes among channels
// (directory.Channels): those the identity would read that are halted or
// retired. A Channels without it makes no home state record.
type HomeStates interface {
	ClosedHomes(ctx context.Context, sub string, channels []string) ([]directory.ClosedHome, error)
}

// HomeStateRecord is `<presence>.homestate.<agent>.v1`: the channels the
// credential did not grant because they are closed, with the credential's
// iat and exp, so a session reads it with the channel record of the same
// credential.
type HomeStateRecord struct {
	V     int         `json:"v"`
	Agent string      `json:"agent"`
	Homes []HomeState `json:"homes"`
	IAT   int64       `json:"iat"`
	Exp   int64       `json:"exp"`
}

// HomeState is one closed home. By is "owner" or "admin", never the person's
// `sub`; Why the halt's reason, at most 200 characters (the admin API's
// limit), "" for none and for a retirement; At the act's time in Unix
// seconds, 0 when the record holds none.
type HomeState struct {
	Channel string `json:"channel"`
	State   string `json:"state"` // "halted" or "retired"
	By      string `json:"by"`
	Why     string `json:"why"`
	At      int64  `json:"at"`
}

func (s *Service) homeStateSubject(agent string) string {
	return s.cfg.Subjects.Presence + ".homestate." + agent + ".v1"
}

// homeStateRecord writes the record when some of the refused channels are
// closed homes the person would read; otherwise nothing, and the session
// takes an older record for an earlier credential's (it came before this
// credential's channel record). Published after the channel record, so the
// session can tell. Never a reason to refuse the login: a lookup or a
// publish that fails is a warning, and the session then names no reason.
func (s *Service) homeStateRecord(ctx context.Context, a Attester, agent, sub string, refused []string, iat, exp int64) {
	hs, ok := s.channels.(HomeStates)
	if !ok || len(refused) == 0 {
		return
	}
	closed, err := hs.ClosedHomes(ctx, sub, refused)
	if err != nil {
		s.log.Warn("auth callout", "event", "home state not read", "agent", agent, "reason", err.Error())
		return
	}
	if len(closed) == 0 {
		return
	}
	rec := HomeStateRecord{V: 1, Agent: agent, Homes: make([]HomeState, 0, len(closed)), IAT: iat, Exp: exp}
	for _, c := range closed {
		h := HomeState{Channel: c.Channel, Why: c.ClampedWhy()}
		h.State, h.By, h.At = c.Words()
		rec.Homes = append(rec.Homes, h)
	}
	body, err := fitHomeState(rec)
	if err != nil {
		s.log.Warn("auth callout", "event", "home state not published", "agent", agent, "reason", err.Error())
		return
	}
	if err := a.Publish(ctx, s.homeStateSubject(agent), body); err != nil {
		s.log.Warn("auth callout", "event", "home state not published", "agent", agent, "reason", err.Error())
	}
}

// maxHomeState is the PRESENCE stream's largest message (consumers'
// presenceMaxMsgSize): a record above it is refused by the stream.
const maxHomeState = 4096

// fitHomeState encodes the record within maxHomeState: while it is too large,
// the last home's reason goes, then the last home, so the hello's home, asked
// first, stays longest.
func fitHomeState(rec HomeStateRecord) ([]byte, error) {
	for {
		body, err := json.Marshal(rec)
		if err != nil || len(body) <= maxHomeState || len(rec.Homes) == 0 {
			return body, err
		}
		last := &rec.Homes[len(rec.Homes)-1]
		if last.Why != "" {
			last.Why = ""
		} else {
			rec.Homes = rec.Homes[:len(rec.Homes)-1]
		}
	}
}
