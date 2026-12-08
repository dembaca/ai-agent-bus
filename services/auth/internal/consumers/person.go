package consumers

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/notices"
)

// An operator's consumers (RT-6.43, the addition of 2026-11-25 to ADR-015,
// points 5 and 6). A person's credential has no JetStream right at all: the
// login service makes, per login, push consumers that deliver onto
// deliver.person.<login>.<what> (presence, stats, the theft notices of
// the person's own anchor, RT-6.34, the goal records, RT-6.46, and the ask
// cards, #667), the only
// subjects that credential may subscribe to, and none else. The deliver subject names no person: the
// console never derives a name; it reads it from the login's own record
// (PersonRecordSubject), which only this login's presence consumer delivers. They carry the person and the login in their
// metadata, never "agent", so neither a bye nor the brake sweep of the agents
// touches them; they end by their inactivity threshold.

// PersonInactiveThreshold: a login's consumers go 15 minutes after nobody
// listens on their deliver subject (shorter than an agent's hour).
const PersonInactiveThreshold = 15 * time.Minute

// errNotTheirs: a person's consumer of that name carries another's metadata.
var errNotTheirs = errors.New("belongs to someone else")

// ErrTooManyLogins: the person holds consumers for as many logins as allowed;
// a renewal of one of them still passes.
var ErrTooManyLogins = errors.New("consumers: too many logins of this person")

// PersonStatsHistory is how far back the stats consumer starts: the whole STATS
// history (StatsMaxAge), for the console's time range up to 12 months (#284).
const PersonStatsHistory = StatsMaxAge

// Metadata keys of a person's consumers.
const (
	metaPerson      = "person"
	metaPersonLogin = "person_login"
)

// PersonDeliverToken is the second token of every person's deliver subject.
// No agent's name can be it: the login service refuses a name equal to a
// reserved token (callout.reservedNames, "person" among them) and one with
// the person prefix; a hash alone never is one.
const PersonDeliverToken = "person"

var (
	// A person's name: the person prefix and the anchor with "." as "~".
	personRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_~-]{0,127}$`)
	// A login: its whole public key, lower-cased (a user key: "u" and 55
	// of base32), so no operator can grind a key whose token is another's.
	personLoginRE = regexp.MustCompile(`^u[a-z2-7]{55}$`)
)

// PersonConsumerNames are the two consumers of a person's login, on
// PRESENCE and on STATS. Service-side only: the console needs no name.
func PersonConsumerNames(person, login string) (presence, stats string) {
	return person + "_" + login + "_presence", person + "_" + login + "_stats"
}

// PersonNoticesName is the login's third consumer, on the notices bucket
// (RT-6.34). Service-side only, like the other two.
func PersonNoticesName(person, login string) string {
	return person + "_" + login + "_notices"
}

// PersonGoalsName is the login's goals consumer, on GOALS (RT-6.46 step 4).
// Service-side only, like the others.
func PersonGoalsName(person, login string) string {
	return person + "_" + login + "_goals"
}

// PersonDeliver is the deliver subject of one of a login's consumers
// ("presence", "stats", "notices", "goals" or "askcards"): deliver.person.<login>.<what>.
func PersonDeliver(login, what string) string {
	return DeliverPrefix + "." + PersonDeliverToken + "." + login + "." + what
}

// PersonRecordSubject is the login's own record on PRESENCE:
// <presence>.person.<login>.v1, the person's name and anchor, written by the
// login service at each issue. Only this login's presence consumer filters
// on it: no agent's or other login's filter matches it (person_test.go).
func PersonRecordSubject(presence, login string) string {
	return presence + "." + PersonDeliverToken + "." + login + ".v1"
}

// personFilters: the login's own record, every agent's presence and
// attestation, and for each visible channel its crown claims, memberships and
// ask records. The theft notices come on a consumer of their own, from the
// notices bucket (RT-6.34), not from PRESENCE.
func (m *Manager) personFilters(login string, channels []string) []string {
	p := m.cfg.Presence
	f := []string{PersonRecordSubject(p, login), p + ".*.*", p + ".attest.*.v1"}
	for _, ch := range channels {
		f = append(f, p+".crown."+ch+".*", p+".member."+ch+".*", p+".ask."+ch+".*")
	}
	return f
}

// EnsurePerson makes or keeps the consumers of one login of a person. At a
// renewal with the same visible channels both are kept with their position;
// when the channels changed, the presence consumer is made anew and
// delivers the last message per subject again. A consumer of that name that
// belongs to someone else is an error, the notices consumer's too; so is a
// failure of the presence or the stats consumer, never another failure of the
// notices consumer (ensureNotices). A new login of a person who already
// holds maxLogins others is refused with ErrTooManyLogins: without the cap one
// operator could fill the streams with consumers, each staying 15 minutes.
// The consumers are kept in memory: a server restart drops them with the
// connections, and the reconnect's callout makes them again.
//
// id is the person's anchor, whose subject token names their own theft
// notices (RT-6.34), and their Keycloak `sub`: every consumer carries both in
// its metadata, so the emergency brake's sweep finds them (#336).
func (m *Manager) EnsurePerson(ctx context.Context, person string, id Identity, login string, channels []string, maxLogins int) error {
	if !personRE.MatchString(person) || !personLoginRE.MatchString(login) {
		return fmt.Errorf("consumers: person %q or login %q is not valid", person, login)
	}
	channels = slices.Clone(channels)
	slices.Sort(channels)
	channels = slices.Compact(channels)
	for _, ch := range channels {
		if !channelRE.MatchString(ch) {
			return fmt.Errorf("consumers: channel %q is not valid", ch)
		}
	}
	unlock := m.lock("person\x00" + person) // one person's logins one at a time: the cap holds
	defer unlock()
	presName, statsName := PersonConsumerNames(person, login)
	if err := m.capLogins(ctx, person, login, maxLogins); err != nil {
		return err
	}
	meta := func() map[string]string {
		return id.into(map[string]string{metaPerson: person, metaPersonLogin: login})
	}
	filters := m.personFilters(login, channels)
	pres := &nats.ConsumerConfig{
		Durable: presName, DeliverSubject: PersonDeliver(login, "presence"),
		AckPolicy: nats.AckNonePolicy, DeliverPolicy: nats.DeliverLastPerSubjectPolicy,
		FilterSubjects: filters, InactiveThreshold: PersonInactiveThreshold, Metadata: meta(),
		MemoryStorage: true,
	}
	pres.Metadata[metaChannels] = strings.Join(channels, ",")
	if err := m.ensurePersonConsumer(ctx, PresenceStream, pres, person); err != nil {
		return err
	}
	start := m.cfg.Now().Add(-PersonStatsHistory)
	stats := &nats.ConsumerConfig{
		Durable: statsName, DeliverSubject: PersonDeliver(login, "stats"),
		AckPolicy: nats.AckNonePolicy, DeliverPolicy: nats.DeliverByStartTimePolicy, OptStartTime: &start,
		InactiveThreshold: PersonInactiveThreshold, Metadata: meta(), MemoryStorage: true,
	}
	if err := m.ensurePersonConsumer(ctx, StatsStream, stats, person); err != nil {
		return err
	}
	return m.ensureNotices(ctx, person, ownerToken(id.Anchor), login, meta())
}

// PersonGoalsHistory is how far back the goals consumer starts: the whole GOALS stream, the
// updates the console draws a goal's trend and pace from (RT-6.43 step 13).
const PersonGoalsHistory = GoalsMaxAge

// EnsurePersonGoals makes or keeps the login's goals consumer on GOALS: the records of the
// last PersonGoalsHistory for exactly the channels it is handed, the ones the login's
// presence consumer reads and nothing wider (RT-6.46 step 4), delivered on
// deliver.person.<login>.goals. It says whether
// this login made or checked it with no error swallowed: only then may the credential read
// that subject (callout). None without the GOALS stream (GoalsOn) or without a channel (a
// consumer with no filter would read every home); with no channel an existing consumer of
// this person's own is deleted, so an older credential still connected stops receiving the
// homes the person left (at most its 15 minutes). A channel the person left changes the
// filters, so the consumer is made anew and its record is gone at the next login. A consumer
// of that name that is someone else's refuses the login; any other failure is logged like an
// agent's (goalsSoft) and the next login tries again. The consumers made before a login that
// is refused later stay until their inactive threshold ends them, as EnsurePerson's do.
// The person's lock is held here and again in EnsurePerson, one after the other: two logins
// of one person with different channel lists can end with the wider list until the next
// renewal, as the presence consumer can. Reading 90 days of the public channels' records is a
// push without flow control, like the stats consumer's history; the stream holds at most 1000
// records of 32 KiB per home.
func (m *Manager) EnsurePersonGoals(ctx context.Context, person string, id Identity, login string, channels []string) (bool, error) {
	return m.ensurePersonRecords(ctx, personRecords{
		stream: GoalsStream, what: "goals", on: m.GoalsOn, soft: m.goalsSoft, history: PersonGoalsHistory,
		filter: func(ch string) string { return m.cfg.Goals + "." + ch + ".v1" },
	}, person, id, login, channels)
}

// PersonAskCardsName is the login's askcards consumer, on ASKCARDS (#667).
// Service-side only, like the others.
func PersonAskCardsName(person, login string) string {
	return person + "_" + login + "_askcards"
}

// EnsurePersonAskCards makes or keeps the login's askcards consumer on ASKCARDS (#667, RT-6.43 step 3):
// the cards of exactly the channels it is handed, the ones whose ask records the login's
// presence consumer reads (<presence>.ask.<ch>.*, personFilters) and nothing wider, each
// as <askcards>.<ch>.*.*, from a day back (AskCardsMaxAge: the whole stream), delivered on
// deliver.person.<login>.askcards. It says whether this login made or checked it with no
// error swallowed: only then may the credential read that subject (callout). Everything
// else is EnsurePersonGoals's: none without the ASKCARDS stream (AskCardsOn) or without a
// channel, where an existing consumer of this person's own is deleted; a channel the
// person no longer sees makes the consumer anew; a consumer of that name that is someone
// else's refuses the login, any other failure is logged (askCardsSoft) and the next login
// tries again.
func (m *Manager) EnsurePersonAskCards(ctx context.Context, person string, id Identity, login string, channels []string) (bool, error) {
	return m.ensurePersonRecords(ctx, personRecords{
		stream: AskCardsStream, what: "askcards", on: m.AskCardsOn, soft: m.askCardsSoft, history: AskCardsMaxAge,
		filter: func(ch string) string { return m.cfg.AskCards + "." + ch + ".*.*" },
	}, person, id, login, channels)
}

// personRecords is one of a login's consumers made per channel it is handed
// (EnsurePersonGoals, EnsurePersonAskCards).
type personRecords struct {
	stream  string                                                           // GOALS or ASKCARDS
	what    string                                                           // the name's and the deliver subject's last token
	on      func() bool                                                      // the stream is there
	soft    func(context.Context, string, func(context.Context) error) error // goalsSoft or askCardsSoft
	history time.Duration                                                    // how far back it starts
	filter  func(ch string) string                                           // the channel's filter
}

func (m *Manager) ensurePersonRecords(ctx context.Context, r personRecords, person string, id Identity, login string,
	channels []string) (bool, error) {
	if !personRE.MatchString(person) || !personLoginRE.MatchString(login) {
		return false, fmt.Errorf("consumers: person %q or login %q is not valid", person, login)
	}
	channels = slices.Compact(slices.Sorted(slices.Values(channels)))
	for _, ch := range channels {
		if !channelRE.MatchString(ch) {
			return false, fmt.Errorf("consumers: channel %q is not valid", ch)
		}
	}
	if !r.on() {
		return false, nil
	}
	defer m.lock("person\x00" + person)()
	name := person + "_" + login + "_" + r.what
	if len(channels) == 0 {
		return false, r.soft(ctx, person, func(ctx context.Context) error {
			return m.dropPersonConsumer(ctx, r.stream, name, person)
		})
	}
	filters := make([]string, 0, len(channels))
	for _, ch := range channels {
		filters = append(filters, r.filter(ch))
	}
	start := m.cfg.Now().Add(-r.history)
	cfg := &nats.ConsumerConfig{
		Durable: name, DeliverSubject: PersonDeliver(login, r.what),
		AckPolicy: nats.AckNonePolicy, DeliverPolicy: nats.DeliverByStartTimePolicy, OptStartTime: &start,
		FilterSubjects: filters, InactiveThreshold: PersonInactiveThreshold,
		Metadata:      id.into(map[string]string{metaPerson: person, metaPersonLogin: login, metaChannels: strings.Join(channels, ",")}),
		MemoryStorage: true,
	}
	verified := false
	err := r.soft(ctx, person, func(ctx context.Context) error {
		err := m.ensurePersonConsumer(ctx, r.stream, cfg, person)
		verified = err == nil
		return err
	})
	return verified, err
}

// dropPersonConsumer deletes a login's consumer on stream when it is this person's own.
func (m *Manager) dropPersonConsumer(ctx context.Context, stream, name, person string) error {
	ci, err := m.info(ctx, stream, name)
	if err != nil || ci == nil || ci.Config.Metadata[metaPerson] != person || ci.Config.Metadata[metaAgent] != "" {
		return err
	}
	return m.delete(ctx, stream, ci.Name)
}

// SetNoticesOpen says whether the notices bucket is open (RT-6.35 step 6): a
// login service that starts without it calls it with false before its first
// login and with true once the bucket opened. While it is closed a person's
// login gets no notices consumer; the next login after it opened makes it.
// Open unless set.
func (m *Manager) SetNoticesOpen(open bool) { m.noNotices.Store(!open) }

// ensureNotices makes or keeps the login's consumer on the notices bucket:
// every record of the person's own anchor, the last per key, then each change
// (a new notice, a confirmation, one dropped at the cap), never another
// owner's; none for an anchor that is no subject token, such as "-" (RT-6.34).
// It is the last of the three and fails the login only when a consumer of its
// name belongs to someone else (RT-6.35 step 6): it takes at most half the
// time left, so the login's record after it keeps its time, and any other
// failure is logged, at most every notices.OffLogEvery with the number
// unlogged since; the person's next login tries again.
func (m *Manager) ensureNotices(ctx context.Context, person, anchor, login string, meta map[string]string) error {
	plain := strings.ReplaceAll(anchor, "~", ".")
	if anchor == "-" || ownerToken(plain) != anchor || m.noNotices.Load() {
		return nil
	}
	if dl, ok := ctx.Deadline(); ok {
		var cancel context.CancelFunc
		ctx, cancel = context.WithDeadline(ctx, time.Now().Add(time.Until(dl)/2))
		defer cancel()
	}
	nt := &nats.ConsumerConfig{
		Durable: PersonNoticesName(person, login), DeliverSubject: PersonDeliver(login, "notices"),
		AckPolicy: nats.AckNonePolicy, DeliverPolicy: nats.DeliverLastPerSubjectPolicy,
		FilterSubjects: []string{notices.Filter(plain)}, InactiveThreshold: PersonInactiveThreshold,
		Metadata: meta, MemoryStorage: true,
	}
	err := m.ensurePersonConsumer(ctx, notices.Stream, nt, person)
	if err == nil || errors.Is(err, errNotTheirs) {
		return err
	}
	m.nmu.Lock()
	now := m.cfg.Now()
	if !m.nlogged.IsZero() && now.Sub(m.nlogged) < notices.OffLogEvery {
		m.nquiet++
		m.nmu.Unlock()
		return nil
	}
	quiet := m.nquiet
	m.nlogged, m.nquiet = now, 0
	m.nmu.Unlock()
	m.log.Warn("consumers", "event", "a person's notices consumer not made; their next login tries again",
		"person", person, "unlogged", quiet, "err", err.Error())
	return nil
}

// ensurePersonConsumer keeps an existing consumer that is the same, else
// makes it (anew).
func (m *Manager) ensurePersonConsumer(ctx context.Context, stream string, want *nats.ConsumerConfig, person string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	ci, err := m.info(ctx, stream, want.Durable)
	if err != nil {
		return err
	}
	if ci != nil {
		if ci.Config.Metadata[metaPerson] != person || ci.Config.Metadata[metaAgent] != "" {
			return fmt.Errorf("consumer %s %w", want.Durable, errNotTheirs)
		}
		if samePerson(ci.Config, *want) {
			return nil
		}
		if err := m.delete(ctx, stream, want.Durable); err != nil {
			return err
		}
		m.log.Info("consumers", "event", "person consumer made anew", "person", person, "consumer", want.Durable)
	}
	if _, err := m.js.AddConsumer(stream, want, nats.Context(ctx)); err != nil {
		return fmt.Errorf("consumer %s: %w", want.Durable, err)
	}
	return nil
}

// samePerson: the existing consumer delivers where and what is wanted, and
// nothing more (no acks, no flow control, no heartbeat, no group).
func samePerson(have, want nats.ConsumerConfig) bool {
	return slices.Equal(filtersOf(have), filtersOf(want)) &&
		have.DeliverSubject == want.DeliverSubject && have.AckPolicy == nats.AckNonePolicy &&
		!have.FlowControl && have.Heartbeat == 0 && have.DeliverGroup == "" &&
		have.InactiveThreshold == want.InactiveThreshold && have.DeliverPolicy == want.DeliverPolicy &&
		have.MemoryStorage == want.MemoryStorage &&
		sameMeta(have.Metadata, want.Metadata, metaPersonLogin, metaChannels, metaAnchor, metaSub)
}

// capLogins refuses a new login when the person's other logins on PRESENCE
// reach maxLogins (< 1: no cap). The login's own consumer counts as a renewal.
func (m *Manager) capLogins(ctx context.Context, person, login string, maxLogins int) error {
	if maxLogins < 1 {
		return nil
	}
	cis, err := m.list(ctx, PresenceStream)
	if err != nil {
		return err
	}
	others := 0
	for _, ci := range cis {
		if ci.Config.Metadata[metaPerson] != person || ci.Config.Metadata[metaAgent] != "" {
			continue
		}
		if ci.Config.Metadata[metaPersonLogin] == login {
			return nil
		}
		others++
	}
	if others >= maxLogins {
		return fmt.Errorf("%w: %d", ErrTooManyLogins, others)
	}
	return nil
}
