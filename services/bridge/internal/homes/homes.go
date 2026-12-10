// Package homes is the set of homes the bridge carries (#318, ADR-023 point
// 4): the login service writes a record per home bound to a chat product,
// <presence>.home.<channel>.v1, from the channel directory, and the bridge
// reads them through its own consumer bridge_homes. A home is carried while
// its record binds mattermost, it is neither halted nor retired, and its
// Mattermost channel's id is known; a new home, a halt, a lift and a
// retirement reach the bridge as records, with no restart.
//
// CB_BRIDGE_HOMES, while set, pins the homes instead (the changeover): those
// homes are carried, their channels found by name as before, and a record
// only takes one away (halted, retired, its binding dropped).
package homes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

// Product is the chat product this bridge binds.
const Product = "mattermost"

// The states a record names.
const (
	Active  = "active"
	Halted  = "halted"
	Retired = "retired"
)

// Consumer is the bridge's own consumer of the home records, made by the
// bridge at every start; Filter its filter, which the create right names
// ($JS.API.CONSUMER.CREATE.PRESENCE.bridge_homes.presence.home.*.v1).
const (
	Consumer = "bridge_homes"
	Filter   = "presence.home.*.v1"
)

// the directory's channel rule (directory.channelRE in the login service)
var channelRE = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,63}$`)

// a Mattermost id: 26 lower-case letters and digits
var chatIDRE = regexp.MustCompile(`^[a-z0-9]{26}$`)

// Record is a home's record as the login service writes it.
type Record struct {
	V        int               `json:"v"`
	Channel  string            `json:"channel"`
	State    string            `json:"state"`
	By       string            `json:"by,omitempty"`  // owner | admin: who halted or retired it
	Why      string            `json:"why,omitempty"` // the halt's reason
	At       int64             `json:"at,omitempty"`  // Unix seconds of the halt or retirement
	Public   bool              `json:"public"`
	Bindings map[string]string `json:"bindings"` // product -> the chat channel's name
	ChatIDs  map[string]string `json:"chat_ids"` // product -> the chat channel's id
	IAT      int64             `json:"iat"`
	// Agents are the home's agent settings (ADR-029), nil while none is set
	// or while they do not decode; AgentsErr says why they did not. Settings
	// that do not decode take only themselves away, never the home.
	Agents    *Agents `json:"-"`
	AgentsErr error   `json:"-"`
}

// Bound says the record binds this bridge's product.
func (r Record) Bound() bool { return r.Bindings[Product] != "" }

// ChatName is the Mattermost channel's name the record binds.
func (r Record) ChatName() string { return r.Bindings[Product] }

// ChatID is the Mattermost channel's id the directory holds; "" when none.
func (r Record) ChatID() string { return r.ChatIDs[Product] }

// Subject reads the channel from a record's subject.
func Subject(subject string) (channel string, ok bool) {
	parts := strings.Split(subject, ".")
	if len(parts) != 4 || parts[0] != "presence" || parts[1] != "home" || parts[3] != "v1" ||
		!channelRE.MatchString(parts[2]) {
		return "", false
	}
	return parts[2], true
}

// recordKeys are the record's keys, exactly as the login service writes them.
var recordKeys = []string{"v", "channel", "state", "by", "why", "at", "public", "bindings", "chat_ids", "iat", "agents"}

// maxWhy is the longest reason the login service writes, in characters.
const maxWhy = 200

// Decode reads a record of this channel strictly: only its keys, in their
// case, v 1, a known state, `by` owner or admin (or none), a reason of at
// most 200 characters, a time not before 1970, and a chat id of Mattermost's
// form where one is set. Its agents are read apart (decodeAgents): ones that
// do not decode leave Agents nil and say why in AgentsErr.
func Decode(data []byte, channel string) (Record, error) {
	var keys map[string]json.RawMessage
	if err := json.Unmarshal(data, &keys); err != nil {
		return Record{}, errors.New("home record: not a JSON object")
	}
	for k := range keys {
		if !slices.Contains(recordKeys, k) {
			return Record{}, fmt.Errorf("home record: an unknown key %q", k)
		}
	}
	var r Record
	if err := json.Unmarshal(data, &r); err != nil {
		return Record{}, errors.New("home record: a key of the wrong type")
	}
	if raw, ok := keys["agents"]; ok {
		r.Agents, r.AgentsErr = decodeAgents(raw)
	}
	return r, r.check(channel)
}

func (r Record) check(channel string) error {
	switch {
	case r.By != "" && r.By != "owner" && r.By != "admin":
		return fmt.Errorf("home record: by is %q, not owner or admin", r.By)
	case utf8.RuneCountInString(r.Why) > maxWhy:
		return errors.New("home record: the reason is longer than 200 characters")
	case r.At < 0:
		return errors.New("home record: at is negative")
	}
	switch {
	case r.V != 1:
		return errors.New("home record: v is not 1")
	case r.Channel != channel:
		return errors.New("home record: of another channel")
	case r.State != Active && r.State != Halted && r.State != Retired:
		return fmt.Errorf("home record: unknown state %q", r.State)
	case r.ChatID() != "" && !chatIDRE.MatchString(r.ChatID()):
		return errors.New("home record: the Mattermost id is not of Mattermost's form")
	}
	return nil
}

// Set is the homes the bridge carries; safe for concurrent use. A nil *Set
// carries none.
type Set struct {
	pinned []string
	// lookup is the id of the team's channel of that name: in pinned mode a
	// home's channel where the directory holds none, and in both modes the
	// check of an id the directory holds (verifyID)
	lookup func(ctx context.Context, name string) (string, error)

	mu       sync.RWMutex
	recs     map[string]Record
	staging  map[string]Record
	caught   bool
	found    map[string]string // pinned mode: the ids found by name
	verified map[string]string // home -> the directory's id, checked against its channel's name
	reserved map[string]bool   // reserved names already logged
	watch    []chan struct{}
}

// Directory is the set the login service's records decide; lookup (nil in
// tests) checks each id the directory holds against the team's channel of the
// binding's name before the home is carried.
func Directory(lookup func(ctx context.Context, name string) (string, error)) *Set {
	return &Set{lookup: lookup}
}

// Pinned is the set of CB_BRIDGE_HOMES: those homes, their channels found by
// lookup (by name), until a record takes one away.
func Pinned(homes []string, lookup func(ctx context.Context, name string) (string, error)) *Set {
	return &Set{pinned: slices.Clone(homes), lookup: lookup}
}

// Fixed is a pinned set without a lookup and with no records to wait for,
// for tests and readers that only ask which homes are carried.
func Fixed(homes ...string) *Set {
	s := Pinned(homes, nil)
	s.caught = true
	return s
}

// Wants says the home is the bridge's to look after at all: every home of the
// directory, or in pinned mode only a pinned one.
func (s *Set) Wants(name string) bool {
	return s != nil && !slices.Contains(Reserved, name) && (s.pinned == nil || slices.Contains(s.pinned, name))
}

// IsPinned says CB_BRIDGE_HOMES decides.
func (s *Set) IsPinned() bool { return s != nil && s.pinned != nil }

// Reserved are the names no home of the bridge may have: a home's delivery
// subject is deliver.bridge.<home>, and deliver.bridge.presence is the
// operator's bridge_presence's (the login service makes no bridge_<home> for it).
var Reserved = []string{"presence"}

// unreadable is the state the set keeps for a record that does not decode: a
// home is carried on no record it cannot read, in either mode.
const unreadable = "unreadable"

// carried: nothing before the records were read once (a halted home must not
// be carried by a start's catch-up), never a reserved name, never on an
// unreadable record.
func (s *Set) carried(name string) bool {
	if !s.caught || slices.Contains(Reserved, name) {
		return false
	}
	rec, ok := s.recs[name]
	if s.pinned != nil {
		return slices.Contains(s.pinned, name) && (!ok || rec.State == Active && rec.Bound())
	}
	return ok && rec.State == Active && rec.Bound() && rec.ChatID() != ""
}

// List is the carried homes, sorted.
func (s *Set) List() []string {
	if s == nil {
		return nil
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	var out []string
	if s.pinned != nil {
		for _, h := range s.pinned {
			if s.carried(h) {
				out = append(out, h)
			}
		}
	} else {
		for h := range s.recs {
			if s.carried(h) {
				out = append(out, h)
			}
		}
	}
	slices.Sort(out)
	return slices.Compact(out)
}

// Has says the home is carried.
func (s *Set) Has(name string) bool {
	if s == nil {
		return false
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.carried(name)
}

// Record is the home's newest record; ok false when it has none.
func (s *Set) Record(name string) (Record, bool) {
	if s == nil {
		return Record{}, false
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	rec, ok := s.recs[name]
	if rec.State == unreadable {
		return Record{}, false
	}
	return rec, ok
}

// Records are every home's newest record that decoded, by channel.
func (s *Set) Records() map[string]Record {
	if s == nil {
		return nil
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make(map[string]Record, len(s.recs))
	for k, v := range s.recs {
		if v.State != unreadable {
			out[k] = v
		}
	}
	return out
}

// ChatName is the name of the home's Mattermost channel: its binding's, or
// the home's own where the set holds no binding for it.
func (s *Set) ChatName(home string) string {
	if s == nil {
		return home
	}
	if rec, ok := s.Record(home); ok && rec.ChatName() != "" {
		return rec.ChatName()
	}
	return home
}

// ChannelID is the carried home's Mattermost channel id: the directory's, or
// in pinned mode, where the directory holds none, the channel of that name.
func (s *Set) ChannelID(ctx context.Context, name string) (string, error) {
	if s == nil {
		return "", fmt.Errorf("the bridge carries no home %q", name)
	}
	s.mu.RLock()
	rec, carried, found := s.recs[name], s.carried(name), s.found[name]
	s.mu.RUnlock()
	switch {
	case !carried:
		return "", fmt.Errorf("the bridge carries no home %q", name)
	case rec.ChatID() != "":
		return s.verifyID(ctx, name, rec)
	case found != "":
		return found, nil
	case s.lookup == nil:
		return "", fmt.Errorf("no Mattermost channel is known for the home %q", name)
	}
	id, err := s.lookup(ctx, name)
	if err != nil {
		return "", err
	}
	s.mu.Lock()
	if s.found == nil {
		s.found = map[string]string{}
	}
	s.found[name] = id
	s.mu.Unlock()
	return id, nil
}

// verifyID checks once that the directory's id is the team's channel of the
// binding's name: a mistyped id (authd dir chat-id) must not send a home's
// posts to another team's or another home's channel. A check that fails is
// not kept, so the next use asks again.
func (s *Set) verifyID(ctx context.Context, name string, rec Record) (string, error) {
	id := rec.ChatID()
	if s.lookup == nil {
		return id, nil
	}
	s.mu.RLock()
	ok := s.verified[name] == id
	s.mu.RUnlock()
	if ok {
		return id, nil
	}
	got, err := s.lookup(ctx, rec.ChatName())
	if err != nil {
		return "", fmt.Errorf("the channel %q of the home %q is not found to check the directory's id: %w",
			rec.ChatName(), name, err)
	}
	if got != id {
		return "", fmt.Errorf("the directory's Mattermost id for the home %q (%s) is not the team's channel %q (%s)",
			name, id, rec.ChatName(), got)
	}
	s.mu.Lock()
	if s.verified == nil {
		s.verified = map[string]string{}
	}
	s.verified[name] = id
	s.mu.Unlock()
	return id, nil
}

// AgentsOf is the agent settings of the carried home whose Mattermost channel
// is chatID (ADR-029), and that home's name. A home that is halted, retired or
// not carried has none (its mandate ends, ADR-023 point 6), and so does a
// channel no carried home has: nil, nil. The channel is the one ChannelID
// gives, checked as it checks it, so a mistyped id in the directory signs
// nothing for another channel. Only a home that could be the one asked for is
// checked: the directory names that id, or in pinned mode it holds none and
// the channel of that name is not found yet; a check of such a home that
// fails, with no home found, is the error, so the caller answers "not yet". A
// home elsewhere whose check fails never turns another's answer into one.
func (s *Set) AgentsOf(ctx context.Context, chatID string) (string, *Agents, error) {
	if s == nil {
		return "", nil, nil
	}
	var firstErr error
	for name, rec := range s.Records() {
		if rec.Agents == nil || !s.Has(name) || !s.mayBe(name, rec, chatID) {
			continue
		}
		id, err := s.ChannelID(ctx, name)
		if err != nil {
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		if id == chatID {
			return name, rec.Agents, nil
		}
	}
	return "", nil, firstErr
}

// mayBe says the home's channel may be chatID: the directory's id is it, or in
// pinned mode the directory holds none and the channel found by name is it or
// not found yet.
func (s *Set) mayBe(name string, rec Record, chatID string) bool {
	if rec.ChatID() != "" {
		return rec.ChatID() == chatID
	}
	if !s.IsPinned() {
		return false
	}
	s.mu.RLock()
	found := s.found[name]
	s.mu.RUnlock()
	return found == "" || found == chatID
}

// KnownChannel is the home's Mattermost channel id whether it is carried or
// not (a halted or retired home's, for its line and its archiving): the
// directory's, checked as ChannelID checks it (verifyID: a mistyped id must
// not take a home's people, lines or mandate elsewhere), or in pinned mode the
// one found by name, kept; "" when none is known. A lookup or a check that
// fails is the error, so the caller tries again.
func (s *Set) KnownChannel(ctx context.Context, name string) (string, error) {
	if s == nil {
		return "", nil
	}
	s.mu.RLock()
	rec, found := s.recs[name], s.found[name]
	s.mu.RUnlock()
	switch {
	case rec.ChatID() != "":
		return s.verifyID(ctx, name, rec)
	case found != "" || s.lookup == nil || s.pinned == nil:
		return found, nil
	}
	id, err := s.lookup(ctx, name)
	if err != nil {
		return "", err
	}
	s.mu.Lock()
	if s.found == nil {
		s.found = map[string]string{}
	}
	s.found[name] = id
	s.mu.Unlock()
	return id, nil
}

// Watch is signalled after every change of the records (capacity one: a
// change while one is pending is folded into it).
func (s *Set) Watch() <-chan struct{} {
	c := make(chan struct{}, 1)
	s.mu.Lock()
	s.watch = append(s.watch, c)
	s.mu.Unlock()
	return c
}

func (s *Set) changed() {
	for _, c := range s.watch {
		select {
		case c <- struct{}{}:
		default:
		}
	}
}

// CaughtUp says the records were read to their end once since the start;
// before it, the directory's set is empty.
func (s *Set) CaughtUp() bool {
	if s == nil {
		return false
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.caught
}

// Begin starts a replay by a new consumer: its records go to a map of their
// own, merged over the old ones at Commit. A record is never dropped, only
// replaced: a replay after the PRESENCE stream's 24 h has aged a record out
// (a login service down that long) keeps the homes as they were, and the
// login service writes every record again at its start and hourly.
func (s *Set) Begin() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.staging = map[string]Record{}
}

// Commit ends the replay.
func (s *Set) Commit() {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.recs == nil {
		s.recs = map[string]Record{}
	}
	for k, v := range s.staging {
		s.recs[k] = v
	}
	s.staging = nil
	s.caught = true
	s.changed()
}

// Seed is the server's time at the consumer's creation; the home records go
// stale never (a login service that is down must not end the homes, Begin).
func (s *Set) Seed(time.Time) {}

// Observe takes a channel's newest record.
func (s *Set) Observe(rec Record) {
	s.mu.Lock()
	defer s.mu.Unlock()
	m := s.recs
	if s.staging != nil {
		m = s.staging
	}
	if m == nil {
		m = map[string]Record{}
		s.recs = m
	}
	m[rec.Channel] = rec
	if s.staging == nil {
		s.changed()
	}
}

// forget marks a channel's record unreadable (one that does not decode): its
// home is carried in neither mode until a record that decodes comes.
func (s *Set) forget(channel string) {
	s.Observe(Record{V: 1, Channel: channel, State: unreadable})
}

// firstReserved says a reserved name is met for the first time.
func (s *Set) firstReserved(name string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.reserved[name] {
		return false
	}
	if s.reserved == nil {
		s.reserved = map[string]bool{}
	}
	s.reserved[name] = true
	return true
}

// Sink takes the records a presence.RecordReader replays into the set.
type Sink struct {
	*Set
	Log *slog.Logger
}

// Take decodes one record; one that does not decode drops the channel's
// record, so a home is never carried on a record the bridge cannot read.
func (k Sink) Take(subject string, data []byte, _ time.Time) {
	channel, ok := Subject(subject)
	if !ok {
		return
	}
	rec, err := Decode(data, channel)
	if err != nil {
		k.Log.Warn("homes: a record that does not decode; the home is not carried on it",
			"subject", subject, "error", err)
		k.forget(channel)
		return
	}
	if rec.AgentsErr != nil {
		k.Log.Warn("homes: the home's agent settings do not decode; it is carried without them",
			"home", channel, "error", rec.AgentsErr)
	}
	if slices.Contains(Reserved, channel) && rec.Bound() && k.firstReserved(channel) {
		k.Log.Warn("homes: a home of a reserved name is not carried; its delivery subject is the bridge's own",
			"home", channel)
	}
	k.Observe(rec)
}
