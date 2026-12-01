package dmrelay

import (
	"context"
	"encoding/json"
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
	for k, r := range h.relays {
		if now.Before(r.next) {
			continue
		}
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

// pollOne carries the recipient bot's new posts in one channel.
func (h *Handler) pollOne(ctx context.Context, k rkey, r *relay) error {
	h.mu.Lock()
	poster, other, name, desc, since := r.poster, r.other, r.otherName, r.description, r.since
	h.mu.Unlock()
	posts, err := poster.PostsSince(ctx, k.dm, since)
	if err != nil {
		return err
	}
	subject := h.BusPrefix + ".relay.dm." + k.agent + "." + other
	for _, post := range posts {
		if !h.carries(r, post, other, since) {
			continue
		}
		data, err := json.Marshal(Reply{V: 1, MM: post.ID, Root: post.RootID, Text: post.Message,
			Files: post.FileCount, At: post.CreateAt, From: name, Description: desc})
		if err != nil {
			return err
		}
		if err := h.Publisher.Publish(subject, data); err != nil {
			return err // not marked: the next poll carries it
		}
		h.mu.Lock()
		r.seen[post.ID] = true
		h.mu.Unlock()
		h.Log.Info("dmrelay: a reply was carried", "agent", k.agent, "post", post.ID, "subject", subject)
	}
	return nil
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
	return !r.seen[post.ID]
}
