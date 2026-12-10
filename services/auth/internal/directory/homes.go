package directory

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"

	"github.com/nats-io/nats.go/jetstream"
)

// WatchChannels sends each channel record as it is written from now on (not
// the ones already there: the caller lists those after the watch is up, so
// none falls between), until ctx ends or the watch breaks; the channel is
// then closed and the caller watches again. A value that is no channel of its
// key is skipped. The bus's home records and the bridge's consumers follow it
// (RT-6.50 step 8).
func (s *Store) WatchChannels(ctx context.Context) (<-chan Channel, error) {
	w, err := s.kv.Watch(ctx, channelPrefix+"*", jetstream.IgnoreDeletes(), jetstream.UpdatesOnly())
	if err != nil {
		return nil, err
	}
	out := make(chan Channel)
	go func() {
		defer close(out)
		defer func() { _ = w.Stop() }()
		for {
			select {
			case <-ctx.Done():
				return
			case e, ok := <-w.Updates():
				if !ok {
					return
				}
				if e == nil { // the end of the values already there: none with UpdatesOnly
					continue
				}
				var c Channel
				if json.Unmarshal(e.Value(), &c) != nil || channelPrefix+c.Name != e.Key() {
					continue
				}
				select {
				case out <- c:
				case <-ctx.Done():
					return
				}
			}
		}
	}()
	return out, nil
}

// Errors of SetChatID.
var (
	ErrNoChannel = errors.New("directory: no such channel")
	ErrNotBound  = errors.New("directory: the channel is not bound to that chat")
	ErrRetired   = errors.New("directory: the channel is retired")
	ErrChatIDSet = errors.New("directory: the channel holds another id already")
	ErrBadChatID = errors.New("directory: not a chat id of that product")
)

const setChatIDTries = 3

// SetChatID records the chat's own id of a channel the bridge made there
// (#318, ADR-023 point 4), once: only for a channel that exists, is bound to
// the product and not retired, and holds no id of the product yet; the same id
// again is no change and no error. A compare-and-set, tried again on a lost
// race, so it never overwrites an id written meanwhile.
func (s *Store) SetChatID(ctx context.Context, name, product, id string) error {
	if product != "mattermost" || !ValidChatID(id) {
		return ErrBadChatID
	}
	if err := checkChannel(name); err != nil {
		return err
	}
	for range setChatIDTries {
		c, rev, ok, err := s.Channel(ctx, name)
		switch {
		case err != nil:
			return err
		case !ok:
			return ErrNoChannel
		case c.Bindings[product] == "":
			return ErrNotBound
		case c.Retired != nil:
			return ErrRetired
		case c.ChatIDs[product] == id:
			return nil
		case c.ChatIDs[product] != "":
			return ErrChatIDSet
		}
		if c.ChatIDs == nil {
			c.ChatIDs = map[string]string{}
		}
		c.ChatIDs[product] = id
		if _, err := s.PutChannel(ctx, c, rev); errors.Is(err, ErrConflict) {
			continue
		} else if err != nil {
			return err
		}
		return nil
	}
	return ErrConflict
}

// HomeMembers is a bound channel's people as anchors (#318): its owner's and
// each member's, in the member list's order. A `sub` the directory holds no
// identity for is left out, and so is an owner it holds none for ("").
type HomeMembers struct {
	Owner   string
	Members []string
}

// MembersOf answers the bridge's members request for a channel bound to the
// product: ErrNoChannel or ErrNotBound otherwise. A read that fails is an
// error, never a shorter list.
func (s *Store) MembersOf(ctx context.Context, name, product string) (HomeMembers, error) {
	if err := checkChannel(name); err != nil {
		return HomeMembers{}, err
	}
	c, _, ok, err := s.Channel(ctx, name)
	switch {
	case err != nil:
		return HomeMembers{}, err
	case !ok:
		return HomeMembers{}, ErrNoChannel
	case c.Bindings[product] == "":
		return HomeMembers{}, ErrNotBound
	}
	anchor := func(sub string) (string, error) {
		if checkKey(sub) != nil {
			return "", nil
		}
		id, _, ok, err := s.Identity(ctx, sub)
		if err != nil || !ok {
			return "", err
		}
		return id.Anchor, nil
	}
	var out HomeMembers
	if out.Owner, err = anchor(c.Owner); err != nil {
		return HomeMembers{}, fmt.Errorf("owner: %w", err)
	}
	out.Members = make([]string, 0, len(c.Members))
	for _, sub := range c.Members {
		a, err := anchor(sub)
		if err != nil {
			return HomeMembers{}, fmt.Errorf("member: %w", err)
		}
		if a != "" && !slices.Contains(out.Members, a) {
			out.Members = append(out.Members, a)
		}
	}
	return out, nil
}
