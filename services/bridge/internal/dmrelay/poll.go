package dmrelay

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mm"
)

// Reply is one carried post on <bus>.relay.dm.<agent>.<recipient's user id>.
type Reply struct {
	V           int    `json:"v"`
	MM          string `json:"mm"`
	Root        string `json:"root"`
	Text        string `json:"text"`
	Files       int    `json:"files"`
	At          int64  `json:"at"`
	From        string `json:"from"`
	Description string `json:"description"`
	Owner       string `json:"owner"`        // checked (CheckedOwner), "" for none
	OwnerAnchor string `json:"owner_anchor"` // the checked owner's anchor (Anchors.Bound), "" for none
	Cut         bool   `json:"cut,omitempty"`
}

// Run polls the relayed channels until ctx ends. One channel's failure is
// logged (throttled) and retried at its next poll; it never stops the loop.
func (h *Handler) Run(ctx context.Context) {
	tick := h.Tick
	if tick == 0 {
		tick = time.Second
	}
	t := time.NewTicker(tick)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			h.Poll(ctx)
		}
	}
}

// interval is how long after a poll the next one is due: FastEvery in the
// FastFor after the last relay, then SlowEvery.
func interval(last, now time.Time) time.Duration {
	if now.Sub(last) < FastFor {
		return FastEvery
	}
	return SlowEvery
}

type due struct {
	k rkey
	r *relay
}

// Poll polls each channel that is due, once.
func (h *Handler) Poll(ctx context.Context) {
	now := h.now()
	h.mu.Lock()
	h.expireLocked()
	var list []due
	perAgent := map[string]int{}
	for k, r := range h.relays {
		if r.pending || now.Before(r.next) || perAgent[k.agent] >= PerTick {
			continue // over the agent's share of this tick: due at the next
		}
		perAgent[k.agent]++
		r.next = now.Add(interval(r.last, now))
		list = append(list, due{k, r})
	}
	h.mu.Unlock()
	for _, d := range list {
		if ctx.Err() != nil {
			return
		}
		if err := h.pollOne(ctx, d.k, d.r); err != nil && ctx.Err() == nil {
			h.warn("poll "+d.k.agent+"/"+d.k.dm, "dmrelay: a DM channel's replies were not carried; retrying",
				"agent", d.k.agent, "error", err)
		}
	}
}

// pollOne carries the recipient bot's new posts in one channel. The
// recipient is read again before anything is carried, so its description is
// today's; then the read's lower bound moves to the newest post carried, and
// the seen ids below it are dropped.
func (h *Handler) pollOne(ctx context.Context, k rkey, r *relay) error {
	h.mu.Lock()
	poster, bot, other, name, since := r.poster, r.bot, r.other, r.otherName, r.since
	h.mu.Unlock()
	// The agent's own bot as it is now: agentbots drops it when the owner's
	// account record changes, and so does the relay, never polling on with the
	// bot it was opened with.
	if h.Bots != nil {
		cur := h.Bots.Own(ctx, k.agent)
		if cur == nil {
			return errors.New("the agent's own bot is not available now")
		}
		id, err := cur.Me(ctx)
		if err != nil {
			return fmt.Errorf("the agent's own bot was not read: %w", err) // the next poll tries again
		}
		if bot == "" {
			// the relay could not read its bot's id when it posted: learn it now
			h.mu.Lock()
			r.bot = id
			h.mu.Unlock()
		} else if id != bot {
			h.mu.Lock()
			// only this very relay, unless a relay renewed it meanwhile with the new bot
			if h.relays[k] == r && r.bot == bot {
				delete(h.relays, k)
			}
			h.mu.Unlock()
			h.Log.Info("dmrelay: the agent's own bot changed; its relays end", "agent", k.agent)
			return nil
		}
		poster = cur
	}
	posts, err := poster.PostsSince(ctx, k.dm, since)
	if err != nil {
		return err
	}
	var todo []mm.Post
	for _, post := range posts {
		if h.carries(r, post, other, since) {
			todo = append(todo, post)
		}
	}
	if len(todo) == 0 {
		return nil
	}
	u, err := poster.UserByName(ctx, name)
	if err != nil {
		return fmt.Errorf("the recipient was not read again: %w", err)
	}
	if u.ID != other {
		// the name now names another account: nothing of the old one is carried
		// under the new one's description
		return fmt.Errorf("@%s is another account now", name)
	}
	subject := h.BusPrefix + ".relay.dm." + k.agent + "." + other
	desc := bounded(u.Description, MaxDescription)
	owner, anchor := h.checkedOwner(ctx, u)
	newest := since
	for _, post := range todo {
		data, err := encode(post, name, desc, owner, anchor)
		if err != nil {
			return err
		}
		if err := h.Publisher.Publish(subject, data); err != nil {
			return err // not marked: the next poll carries it
		}
		h.mu.Lock()
		r.seen[post.ID] = post.CreateAt
		h.mu.Unlock()
		newest = max(newest, post.CreateAt)
		h.Log.Info("dmrelay: a reply was carried", "agent", k.agent, "post", post.ID, "subject", subject)
	}
	h.mu.Lock()
	if newest > r.since {
		// Mattermost's since answers posts updated after the bound; seen keeps the
		// carried ones of the newest millisecond, so none is carried twice
		r.since = newest
		for id, at := range r.seen {
			if at < newest {
				delete(r.seen, id)
			}
		}
	}
	h.mu.Unlock()
	return nil
}

// encode is one reply's JSON, without HTML escaping, its text cut to keep the
// whole under MaxReply bytes (`cut` then).
func encode(post mm.Post, name, desc, owner, anchor string) ([]byte, error) {
	rep := Reply{V: 1, MM: post.ID, Root: post.RootID, Text: post.Message, Files: post.FileCount,
		At: post.CreateAt, From: name, Description: desc, Owner: owner, OwnerAnchor: anchor}
	for {
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		enc.SetEscapeHTML(false)
		if err := enc.Encode(rep); err != nil {
			return nil, err
		}
		if buf.Len() <= MaxReply || rep.Text == "" {
			return bytes.TrimRight(buf.Bytes(), "\n"), nil
		}
		runes := []rune(rep.Text)
		rep.Text, rep.Cut = string(runes[:len(runes)*3/4]), true
	}
}

// checkedOwner is the recipient bot's owner as checked against the one
// Mattermost keeps (CheckedOwner), and beside it the anchor of the login
// service's account record that binds that owner's account (#472, #486
// review): only from records the consumer has caught up with — the carried
// posts wait for it — so a record gone stale in a re-read after a NATS gap
// states no anchor. ” for either, in doubt, so the MCP server keeps the
// bot foreign.
func (h *Handler) checkedOwner(ctx context.Context, u mm.User) (owner, anchor string) {
	if h.Owners == nil {
		return "", ""
	}
	native, ok := h.Owners.NativeOwner(ctx, u.ID)
	owner = CheckedOwner(u.Description, native.Username, ok)
	if owner == "" || h.Anchors == nil || !h.Anchors.CaughtUp() {
		return owner, ""
	}
	return owner, h.Anchors.Bound(native.UserID, native.AuthService, native.AuthData)
}

// carries says whether a post of the channel is the recipient bot's own new,
// ordinary post: never the sender's bot's, a third author's, a deleted or
// system post, a webhook's, or one carried before.
func (h *Handler) carries(r *relay, post mm.Post, other string, since int64) bool {
	if post.UserID != other || post.CreateAt < since || post.DeleteAt != 0 || post.Type != "" {
		return false
	}
	if _, ok := post.Props["from_webhook"]; ok {
		return false
	}
	if _, ok := post.Props["override_username"]; ok {
		return false
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	_, seen := r.seen[post.ID]
	return !seen
}
