package directory

import (
	"context"
	"log/slog"
	"slices"
	"time"
)

// Persons is what the callout reads for an operator's credential (RT-6.43,
// the addition of 2026-11-25 to ADR-015, points 4 and 5): the anchor the
// directory holds for a `sub`, written by an earlier login or the import,
// never made here, and the channels that person may see.
type Persons struct {
	Store *Store
	// Now is the clock the trust index is read with; nil is time.Now.
	Now func() time.Time
	// Log gets the keys of trust records that cannot be read; nil is
	// slog.Default().
	Log *slog.Logger
}

// Anchor is the anchor of the identity `sub`; false when the directory has
// none (no credential for that person). It writes nothing.
func (p Persons) Anchor(ctx context.Context, sub string) (string, bool, error) {
	id, _, ok, err := p.Store.Identity(ctx, sub)
	if err != nil || !ok || id.Anchor == "" {
		return "", false, err
	}
	return id.Anchor, true, nil
}

// Visible lists, sorted, the channels the identity `sub` may see (ADR-016
// point 4, RT-6.43 step 3): the public ones, those it is a member of, and the
// channels of the agents that are the person's or trust the person directly,
// by the trust index the login service writes at each agent's credential
// (TrustOpened): only unexpired records, never over several steps. A trust
// record that cannot be read opens nothing and is logged by its key; a read
// of the bucket that fails is an error, no partial list.
func (p Persons) Visible(ctx context.Context, sub string) ([]string, error) {
	if err := checkKey(sub); err != nil {
		return nil, err
	}
	out, err := p.Readable(ctx, sub)
	if err != nil {
		return nil, err
	}
	opened, err := p.trust(ctx, sub, p.Store.TrustOpened)
	if err != nil {
		return nil, err
	}
	opened, err = p.open(ctx, opened)
	if err != nil {
		return nil, err
	}
	out = append(out, opened...)
	slices.Sort(out)
	return slices.Compact(out), nil
}

// Readable lists, sorted, the channels whose goal records the identity `sub` may read
// (RT-6.46 step 4, the owner's rule on #326): the ones it is a member of, and the public
// ones by the directory's own `public` flag. Not the channels of agents that merely trust
// the person: a goal record carries a home's whole plan and work, and an agent's word on
// whom it obeys is no membership. Fails closed like Visible.
func (p Persons) Readable(ctx context.Context, sub string) ([]string, error) {
	if err := checkKey(sub); err != nil {
		return nil, err
	}
	all, err := p.Store.ListChannels(ctx)
	if err != nil {
		return nil, err
	}
	var out []string
	for _, c := range all {
		if checkChannel(c.Name) == nil && c.Halt == nil && c.Retired == nil && (c.Public || slices.Contains(c.Members, sub)) {
			out = append(out, c.Name)
		}
	}
	slices.Sort(out)
	return slices.Compact(out), nil
}

// Answerable lists, sorted, the homes where the identity `sub` may answer an
// ask from the console (RT-6.43, issue 285): the homes of the agents that are
// the person's or trust the person directly, by the trust index
// (Store.TrustHomes). No public channel, no membership, no guest channel:
// those the person may read, but no agent there asks them. Fails closed
// like Visible.
func (p Persons) Answerable(ctx context.Context, sub string) ([]string, error) {
	if err := checkKey(sub); err != nil {
		return nil, err
	}
	homes, err := p.trust(ctx, sub, p.Store.TrustHomes)
	if err != nil {
		return nil, err
	}
	return p.open(ctx, homes)
}

// open drops, from names the trust index gave, the channels that are halted
// or retired (ADR-023 point 5, RT-6.50 step 8); a channel the directory has no
// record of stays, as before the import. A read that fails is an error.
func (p Persons) open(ctx context.Context, names []string) ([]string, error) {
	var out []string
	for _, name := range names {
		if checkChannel(name) != nil {
			out = append(out, name)
			continue
		}
		c, _, ok, err := p.Store.Channel(ctx, name)
		if err != nil {
			return nil, err
		}
		if !ok || (c.Halt == nil && c.Retired == nil) {
			out = append(out, name)
		}
	}
	return out, nil
}

// trust reads one view of the trust index for the anchor of `sub`; none
// without an anchor. Unreadable records are logged by their keys only.
func (p Persons) trust(ctx context.Context, sub string, read func(context.Context, string, time.Time) ([]string, []string, error)) ([]string, error) {
	id, _, ok, err := p.Store.Identity(ctx, sub)
	if err != nil || !ok || id.Anchor == "" {
		return nil, err
	}
	now := time.Now()
	if p.Now != nil {
		now = p.Now()
	}
	got, unreadable, err := read(ctx, id.Anchor, now)
	if err != nil {
		return nil, err
	}
	if len(unreadable) > 0 {
		log := p.Log
		if log == nil {
			log = slog.Default()
		}
		// The keys only, never a value: they open nothing.
		log.Warn("trust records that cannot be read open nothing", "keys", unreadable)
	}
	return got, nil
}
