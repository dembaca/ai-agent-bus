package directory

import (
	"context"
	"encoding/hex"
	"errors"
	"log/slog"
	"slices"
	"strings"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/auth/internal/kvlist"
)

const pendingPrefix = "pending."

// ErrNotFound: there is no such record.
var ErrNotFound = errors.New("directory: not found")

// ErrChannelFull: the channel has MaxMembers members already.
var ErrChannelFull = errors.New("directory: the channel is full")

// Pending is a Mattermost password account's claim on channels, found by the
// import: it names a username, not an identity. It is no member until an
// admin has confirmed it and an identity of that name logs in (the name is
// then bound to the identity's `sub`).
type Pending struct {
	Name        string   `json:"name"`
	Channels    []string `json:"channels"`
	Confirmed   bool     `json:"confirmed"`
	ConfirmedBy string   `json:"confirmed_by,omitempty"`
	// WaitingFull: the channels the last login kept in the claim because
	// they were full.
	WaitingFull []string `json:"waiting_full,omitempty"`
}

func pendingKey(name string) string {
	return pendingPrefix + hex.EncodeToString([]byte(name))
}

// ListChannels returns every channel; an empty bucket gives an empty list.
func (s *Store) ListChannels(ctx context.Context) ([]Channel, error) {
	names, err := s.keysWith(ctx, channelPrefix)
	if err != nil {
		return nil, err
	}
	out := make([]Channel, 0, len(names))
	for _, k := range names {
		var c Channel
		if _, ok, err := s.get(ctx, k, &c); err != nil {
			return nil, err
		} else if ok {
			out = append(out, c)
		}
	}
	slices.SortFunc(out, func(a, b Channel) int { return strings.Compare(a.Name, b.Name) })
	return out, nil
}

// keysWith lists the keys that start with prefix. A listing that ends short
// fails (kvlist.ErrShortListing, #579, RT-6.39): part of the channels, the
// approvals, the bindings or the trust index would be wrong where nobody sees
// it, an error the caller retries is not.
func (s *Store) keysWith(ctx context.Context, prefix string) ([]string, error) {
	keys, err := kvlist.Keys(ctx, s.kv)
	if errors.Is(err, jetstream.ErrNoKeysFound) {
		return nil, nil
	}
	if errors.Is(err, kvlist.ErrShortListing) && ctx.Err() == nil { // not a caller that went away
		slog.Default().Warn("directory", "event", "short key listing", "bucket", s.kv.Bucket(), "prefix", prefix,
			"error", err.Error())
	}
	if err != nil {
		return nil, err
	}
	var out []string
	for _, k := range keys {
		if strings.HasPrefix(k, prefix) {
			out = append(out, k)
		}
	}
	return out, nil
}

// AddPending records that the password account `name` was a member of
// channel: it creates the entry or appends the channel. Idempotent. A
// confirmation covers the claim as it was confirmed: an entry that grows is
// no longer confirmed.
func (s *Store) AddPending(ctx context.Context, name, channel string) error {
	if name == "" {
		return ErrBadKey
	}
	if err := checkChannel(channel); err != nil {
		return err
	}
	for range 5 {
		var p Pending
		rev, ok, err := s.get(ctx, pendingKey(name), &p)
		if err != nil {
			return err
		}
		if !ok {
			p = Pending{Name: name}
		}
		if slices.Contains(p.Channels, channel) {
			return nil
		}
		p.Channels = append(p.Channels, channel)
		slices.Sort(p.Channels)
		p.Confirmed, p.ConfirmedBy, p.WaitingFull = false, "", nil
		if _, err := s.put(ctx, pendingKey(name), p, rev); errors.Is(err, ErrConflict) {
			continue
		} else if err != nil {
			return err
		}
		return nil
	}
	return ErrConflict
}

// PendingEntry is a pending entry with the revision it was read at.
type PendingEntry struct {
	Pending
	Revision uint64 `json:"revision"`
}

// PendingEntries returns every pending entry with its revision, by name.
func (s *Store) PendingEntries(ctx context.Context) ([]PendingEntry, error) {
	keys, err := s.keysWith(ctx, pendingPrefix)
	if err != nil {
		return nil, err
	}
	out := make([]PendingEntry, 0, len(keys))
	for _, k := range keys {
		var p Pending
		if rev, ok, err := s.get(ctx, k, &p); err != nil {
			return nil, err
		} else if ok {
			out = append(out, PendingEntry{Pending: p, Revision: rev})
		}
	}
	slices.SortFunc(out, func(a, b PendingEntry) int { return strings.Compare(a.Name, b.Name) })
	return out, nil
}

// ListPending returns every pending entry, by name.
func (s *Store) ListPending(ctx context.Context) ([]Pending, error) {
	es, err := s.PendingEntries(ctx)
	if err != nil {
		return nil, err
	}
	out := make([]Pending, 0, len(es))
	for _, e := range es {
		out = append(out, e.Pending)
	}
	return out, nil
}

// ConfirmPending marks the entry confirmed by the identity bySub, over
// exactly the revision rev the admin read; ErrNotFound when there is no such
// entry, ErrConflict when it changed since (a claim that grew needs a new
// confirmation).
func (s *Store) ConfirmPending(ctx context.Context, name, bySub string, rev uint64) error {
	var p Pending
	cur, ok, err := s.get(ctx, pendingKey(name), &p)
	if err != nil {
		return err
	}
	if !ok {
		return ErrNotFound
	}
	if cur != rev {
		return ErrConflict
	}
	p.Confirmed, p.ConfirmedBy = true, bySub
	_, err = s.put(ctx, pendingKey(name), p, rev)
	return err
}

// DeletePending removes the entry over exactly the revision rev the admin
// read; ErrNotFound when there is no such entry, ErrConflict when it changed
// since.
func (s *Store) DeletePending(ctx context.Context, name string, rev uint64) error {
	var p Pending
	cur, ok, err := s.get(ctx, pendingKey(name), &p)
	if err != nil {
		return err
	}
	if !ok {
		return ErrNotFound
	}
	if cur != rev {
		return ErrConflict
	}
	err = s.kv.Delete(ctx, pendingKey(name), jetstream.LastRevision(rev))
	switch {
	case err == nil:
		return nil
	case errors.Is(err, jetstream.ErrKeyNotFound):
		return ErrNotFound
	case isWrongSequence(err):
		return ErrConflict
	}
	return err
}

// redeem gives `sub` the channels of a confirmed pending entry for `name`
// and deletes the entry. An unconfirmed entry is left alone; a channel that
// no longer exists is skipped. An error refuses the login.
func (s *Store) redeem(ctx context.Context, sub, name string) error {
	for range 5 {
		var p Pending
		rev, ok, err := s.get(ctx, pendingKey(name), &p)
		if err != nil {
			return err
		}
		if !ok || !p.Confirmed {
			return nil
		}
		var full []string
		for _, ch := range p.Channels {
			if err := s.addMember(ctx, ch, sub); errors.Is(err, ErrChannelFull) {
				full = append(full, ch) // stays in the claim, for an admin to see; the login goes on
			} else if err != nil {
				return err
			}
		}
		if len(full) > 0 {
			if slices.Equal(p.Channels, full) && slices.Equal(p.WaitingFull, full) {
				return nil // nothing changed: no rewrite on every login
			}
			p.Channels, p.WaitingFull = full, slices.Clone(full)
			if _, err := s.put(ctx, pendingKey(name), p, rev); errors.Is(err, ErrConflict) {
				continue
			} else if err != nil {
				return err
			}
			return nil
		}
		err = s.kv.Delete(ctx, pendingKey(name), jetstream.LastRevision(rev))
		switch {
		case err == nil || errors.Is(err, jetstream.ErrKeyNotFound):
			return nil
		case isWrongSequence(err):
			continue
		}
		return err
	}
	return ErrConflict
}

func (s *Store) addMember(ctx context.Context, channel, sub string) error {
	for range 5 {
		c, rev, ok, err := s.Channel(ctx, channel)
		if err != nil {
			return err
		}
		if !ok || c.Retired != nil || slices.Contains(c.Members, sub) { // a retired home takes no writes
			return nil
		}
		if len(c.Members) >= MaxMembers {
			return ErrChannelFull
		}
		c.Members = append(c.Members, sub)
		if _, err := s.PutChannel(ctx, c, rev); errors.Is(err, ErrConflict) {
			continue
		} else if err != nil {
			return err
		}
		return nil
	}
	return ErrConflict
}
