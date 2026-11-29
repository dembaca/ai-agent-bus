package files

// The copy op (plan B piece 8, RT-6.33, #411): after an agent posted a
// message with files over NATS, it asks what became of that post's copy in
// Mattermost — its id, the files attached and those refused with why — so
// its post answers truthfully. The mirror records each copy (mirror.Copies);
// the op waits for the entry up to 20 s and then answers pending. Only the
// agent's own message on a home this bridge mirrors is answered: another
// agent's, a sequence the home's reader passed without one, or a channel the
// bridge does not mirror all answer the same words.

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mirror"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/requests"
)

// copyWait is how long the copy op waits for the mirror's copy; the MCP side
// waits longer for its answer.
const copyWait = 20 * time.Second

// positionPoll is how often a waiting copy op reads the home's position, to
// tell a sequence the reader passed from one it has not reached.
const positionPoll = 500 * time.Millisecond

// errNotAgentMessage is the copy op's answer for anything but the agent's
// own message, an unknown sequence included.
var errNotAgentMessage = errors.New("not a message of that agent")

// CopyTable is the mirror's record of the copies (mirror.Copies).
type CopyTable interface {
	Lookup(home string, seq uint64) (mirror.Copy, bool, <-chan struct{})
}

// Positions are the homes' reader positions (mirror.Store's Position).
type Positions interface {
	Position(ctx context.Context, home string) (uint64, bool, error)
}

// copyAnswer is the copy op's answer.
type copyAnswer struct {
	PostID   string               `json:"post_id"`
	Attached []string             `json:"attached"`
	Refused  []mirror.RefusedFile `json:"refused"`
	Pending  bool                 `json:"pending"`
}

func (h *Handler) copyDeadline() time.Duration {
	if h.CopyWait > 0 {
		return h.CopyWait
	}
	return copyWait
}

func (h *Handler) mirrored(channel string) bool {
	for _, home := range h.Homes {
		if home == channel {
			return true
		}
	}
	return false
}

// copyOf answers the copy op: the checks of the other ops first, then the
// entry, waited for.
func (h *Handler) copyOf(ctx context.Context, agent string, p payload) ([]requests.Reply, error) {
	h.dropStale()
	if h.Presence == nil || !h.Presence.MemberFresh(p.Channel, agent) {
		return nil, errNotChannel
	}
	if h.Switches == nil || !h.Switches.On(Piece, p.Channel) {
		return nil, fmt.Errorf("piece 8 is off in %s", p.Channel)
	}
	if h.Copies == nil || h.Positions == nil || !h.mirrored(p.Channel) {
		return nil, errNotAgentMessage
	}
	seq := uint64(p.Seq)
	ctx, cancel := context.WithTimeout(ctx, h.copyDeadline())
	defer cancel()
	tick := time.NewTicker(positionPoll)
	defer tick.Stop()
	for {
		cp, ok, changed := h.Copies.Lookup(p.Channel, seq)
		if ok {
			return answerCopy(agent, cp)
		}
		pos, known, err := h.Positions.Position(ctx, p.Channel)
		if err != nil && ctx.Err() == nil {
			h.log().Info("files: the home's position not read", "channel", p.Channel, "error", err)
		}
		if err == nil && known && pos >= seq {
			// The mirror records a copy before the position moves past it.
			if cp, ok, _ := h.Copies.Lookup(p.Channel, seq); ok {
				return answerCopy(agent, cp)
			}
			return nil, errNotAgentMessage
		}
		select {
		case <-ctx.Done():
			return reply(copyAnswer{Attached: []string{}, Refused: []mirror.RefusedFile{}, Pending: true})
		case <-changed:
		case <-tick.C:
		}
	}
}

func answerCopy(agent string, cp mirror.Copy) ([]requests.Reply, error) {
	if cp.Sender != agent {
		return nil, errNotAgentMessage
	}
	a := copyAnswer{PostID: cp.PostID, Attached: cp.Attached, Refused: cp.Refused}
	if a.Attached == nil {
		a.Attached = []string{}
	}
	if a.Refused == nil {
		a.Refused = []mirror.RefusedFile{}
	}
	return reply(a)
}

func reply(a copyAnswer) ([]requests.Reply, error) {
	body, err := json.Marshal(a)
	if err != nil {
		return nil, err
	}
	return []requests.Reply{{Result: body}}, nil
}
