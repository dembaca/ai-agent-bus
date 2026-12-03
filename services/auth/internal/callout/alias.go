package callout

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/ai-agent-bus/services/auth/internal/directory"
)

// AliasMax is the longest an agent's readable name may be (#413): 32, the old
// registrar's cap, so any bridge prefix (CB_BRIDGE_MM_BOT_PREFIX) plus it stays
// within Mattermost's username form.
const AliasMax = 32

// aliasRE is a readable name's form (#413): lower-case, a letter first, at
// least two characters, at most AliasMax. The owner and the short part always
// put a hyphen in it, so it can never read as a 25-character NATS name;
// botRE names the bridge bot form it must not shadow either (a lab's
// `nats-<NATS name>`).
var (
	aliasRE = regexp.MustCompile(`^[a-z][a-z0-9._-]{1,31}$`)
	// A readable name's last hyphen-separated part is never a 25-character
	// NATS name (#523's read, 7): whatever prefix a bridge configures, its bot
	// `<prefix><NATS name>` must not read as an agent's alias.
	botTailRE = regexp.MustCompile(`-[a-z2-7]{25}$`)
)

// aliasScanBudget bounds the alias's reads (#523's read, 3): a slow stream
// costs the alias, never the login that follows.
const aliasScanBudget = 300 * time.Millisecond

// shortLens are the short part's lengths, tried in order (#413): the first
// characters of the agent's NATS name, lengthened while another agent or a
// known chat account holds the formed name. Four first: a readable name is
// readable above all.
var shortLens = []int{4, 6, 8}

// aliasReads is the capability marker (#523's read, 1): only a connection
// with the right to create consumers may run the alias scan, so the reads are
// opt-in at the wiring (WithAlias on the JetStream attester) and every other
// attester — the minimal one of the negative tests included — issues no alias.
type aliasReads struct{ NATSAttester }

// WithAlias marks this attester as allowed to read the live records for the
// alias scan (#413): the app's wiring calls it for its own JetStream user.
func (n NATSAttester) WithAlias() Attester { return aliasReads{n} }

// AliasReads is what forming a readable name needs of the attester (#413):
// the agent's own last one (stickiness) and the names the live records hold.
// The NATS attester implements it; one that does not issues no alias, for the
// alias is an improvement and never a gate.
type AliasReads interface {
	// LastAlias returns the agent's own alias as its previous record on
	// subject states it, "" for none.
	LastAlias(ctx context.Context, subject string) (string, error)
	// Taken returns the names the live records hold: every fresh agent's
	// alias with every holder of it (attestFilter), and every known chat
	// account's name (accountFilter).
	Taken(ctx context.Context, attestFilter, accountFilter string) (map[string][]string, map[string]bool, error)
}

// projectRE is the hello's project word (#413): one lower-case word, at most
// 24 characters. A present one that does not fit is dropped, never refused:
// the word names a repository, it proves nothing (the alias counts only from
// the service's record, dembaca's decision 6).
var projectRE = regexp.MustCompile(`^[a-z][a-z0-9-]{0,23}$`)

// projectWord is the hello's project word as it counts: trimmed and lowered,
// "" when it is not projectRE's form.
func projectWord(p string) string {
	p = strings.ToLower(strings.TrimSpace(p))
	if !projectRE.MatchString(p) {
		return ""
	}
	return p
}

// checkAlias refuses a readable name a subject or the console could read as
// another token (#413): not aliasRE's form, a reserved token, the bridge bot
// form, the person prefix.
func (c Config) checkAlias(a string) error {
	if !aliasRE.MatchString(a) || strings.TrimRight(a, "-._") != a {
		return fmt.Errorf("callout: readable name %q: not of the form", a)
	}
	for _, r := range c.reserved() {
		if strings.EqualFold(a, r) {
			return fmt.Errorf("callout: readable name %q is a reserved subject token", a)
		}
	}
	if botTailRE.MatchString(a) {
		return fmt.Errorf("callout: readable name %q reads as a bridge bot's username", a)
	}
	// #523's read, 6: an alias always holds the hyphen of its join, so a bare
	// reserved or NATS-name form (`all`, `here`, `channel`, a 25-character
	// name) can never pass for one.
	if !strings.Contains(a, "-") {
		return fmt.Errorf("callout: readable name %q holds no hyphen", a)
	}
	if p := c.Console.PersonPrefix; c.Console.ClientID != "" && p != "" && strings.HasPrefix(a, p) {
		return fmt.Errorf("callout: readable name %q starts with the person prefix %q", a, p)
	}
	return nil
}

// joinAlias is the readable name of owner, project and short: the project
// word dropped when empty. "" when what it builds is no plain string.
func joinAlias(owner, project, short string) string {
	if owner == "" || short == "" {
		return ""
	}
	if project == "" {
		return owner + "-" + short
	}
	return owner + "-" + project + "-" + short
}

// wordHeld is fcae45's stickiness rule (#523's read, 11): the previous alias
// counts only when it was formed with the project word this hello states — a
// changed or emptied word re-forms at the next credential (a resumed session
// states the same word, so the owner's decision 3 holds); and a name that
// had dropped its word for length counts as none, so the owner-short forms
// are the wordless ones.
func (s *Service) wordHeld(prev, project, owner, hash string) bool {
	for _, n := range shortLens {
		if project != "" {
			if prev == joinAlias(owner, project, hash[:n]) { // exact, not Contains:
				return true // an owner anna-chat's wordless name is no word
			}
			continue
		}
		if prev == joinAlias(owner, "", hash[:n]) {
			return true
		}
	}
	return false
}

// alias is the agent's readable name (#413, dembaca's six answers): sticky
// first — the agent's own last alias, as its previous record states it, stays
// as it is (decision 3: a resumed session keeps it; only a newcomer
// lengthens). Without one it is `<owner>-<project>-<short>` (decision 2),
// the short part the first characters of the agent's NATS name, lengthened
// while a fresh agent or a known chat account holds the formed name
// (decision 1: unique among the fresh names, refused while a Mattermost
// account of that name exists — the lengthening is that refusal, made
// useful). The project word drops before the whole name gives way, for it is
// the name's decoration, not its owner. "" when nothing fits or the records
// cannot be read: a login never fails over its readable name.
func (s *Service) alias(ctx context.Context, r AliasReads, owner, project, agent string) string {
	// #523's read, 2: the scan and the publish are one critical section under
	// s.aliasMu (issueAliasAndAttest locks), so two logins at once cannot both
	// take a free name; and stickiness gives way when another live record holds
	// the previous alias — the publish that came later by stream order keeps
	// the name, the earlier record re-forms at its next credential.
	prev, err := r.LastAlias(ctx, s.attestSubject(agent))
	if err != nil {
		return ""
	}
	aliases, accounts, err := r.Taken(ctx,
		s.cfg.Subjects.Presence+".attest.*.v1",
		s.cfg.Subjects.Presence+".account.mattermost.*.v1")
	if err != nil {
		return ""
	}
	taken := func(a string) bool {
		for _, holder := range aliases[a] { // every holder, never one of them (#523)
			if holder != agent {
				return true
			}
		}
		return accounts[a]
	}
	// the short part comes from the name's 25-character hash, never from a
	// configured prefix (#523's whole read): a prefix would be every agent's
	// short part.
	hash := strings.TrimPrefix(agent, s.cfg.NamePrefix)
	if len(hash) > NameHashLen {
		hash = hash[len(hash)-NameHashLen:]
	}
	if prev != "" && s.cfg.checkAlias(prev) == nil && !taken(prev) && s.wordHeld(prev, project, owner, hash) {
		return prev
	}
	// the word form at every length first (#523's delta read: a collision
	// lengthens the short part while the project word stays readable), and
	// only when every length is taken does the word give way to the
	// owner-short form — never the whole name to nothing without trying both.
	try := func(a string) string {
		if a == "" || len(a) > AliasMax || s.cfg.checkAlias(a) != nil || taken(a) {
			return ""
		}
		return a
	}
	for _, n := range shortLens {
		if a := try(joinAlias(owner, project, hash[:n])); a != "" {
			return a
		}
	}
	for _, n := range shortLens {
		if a := try(joinAlias(owner, "", hash[:n])); a != "" {
			return a
		}
	}
	return ""
}

// --- the NATS attester's AliasReads ---------------------------------------------

// directGet is the stream's direct read API: one last message by subject
// (`last_by_subj`), or the last per subject of each of a list of subjects,
// wildcards included (`multi_last`, nats-server 2.11: the field holds the
// subjects themselves). The data is what the stream stored; a subject
// nothing is stored on answers none, which the callers read as no alias,
// never as an error of the login.
func (n NATSAttester) directGet(ctx context.Context, req map[string]any) ([]directMsg, error) {
	raw, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	m, err := n.NC.RequestWithContext(ctx, "$JS.API.STREAM.MSG.GET."+n.Stream, raw)
	if err != nil {
		return nil, err
	}
	var got struct {
		Message  *directMsg  `json:"message"`
		Messages []directMsg `json:"messages"`
		Error    *struct {
			Code        int    `json:"code"`
			Description string `json:"description"`
		} `json:"error"`
	}
	if err := json.Unmarshal(m.Data, &got); err != nil {
		return nil, err
	}
	if got.Error != nil {
		if got.Error.Code == 404 { // nothing stored on the subject
			return nil, nil
		}
		return nil, fmt.Errorf("direct get: %s", got.Error.Description)
	}
	if got.Message != nil {
		return []directMsg{*got.Message}, nil
	}
	return got.Messages, nil
}

// directMsg is one stored message of the direct read API.
type directMsg struct {
	Subject string `json:"subject"`
	Data    []byte `json:"data"`
}

// LastAlias implements AliasReads: the agent's own previous record's alias,
// "" for none and for a record that does not decode.
func (n aliasReads) LastAlias(ctx context.Context, subject string) (string, error) {
	msgs, err := n.directGet(ctx, map[string]any{"last_by_subj": subject})
	if err != nil {
		return "", err
	}
	if len(msgs) == 0 {
		return "", nil
	}
	var rec struct {
		Alias string `json:"alias"`
	}
	if json.Unmarshal(msgs[0].Data, &rec) != nil {
		return "", nil
	}
	return rec.Alias, nil
}

// Taken implements AliasReads: every fresh agent's alias by agent, and
// every known chat account's name, each read through an ephemeral consumer
// with the last-per-subject policy (#413) — the stream keeps allow_direct
// off (turning it on would put the account and proof records behind a
// second door), so the read is a consumer that deletes itself once its
// deliver subscription goes. A record that does not decode is skipped: one
// bad record costs its alias, never the newcomer's.
func (n aliasReads) Taken(ctx context.Context, attestFilter, accountFilter string) (map[string][]string, map[string]bool, error) {
	aliases := map[string][]string{}
	if err := n.lastPerSubject(ctx, attestFilter, func(m *nats.Msg) {
		var rec struct {
			Agent string `json:"agent"`
			Alias string `json:"alias"`
		}
		if json.Unmarshal(m.Data, &rec) == nil && rec.Alias != "" && rec.Agent != "" {
			aliases[rec.Alias] = append(aliases[rec.Alias], rec.Agent)
		}
	}); err != nil {
		return nil, nil, err
	}
	accounts := map[string]bool{}
	if err := n.lastPerSubject(ctx, accountFilter, func(m *nats.Msg) {
		var rec struct {
			Name string `json:"name"`
		}
		if json.Unmarshal(m.Data, &rec) == nil && rec.Name != "" {
			accounts[strings.ToLower(rec.Name)] = true
		}
	}); err != nil {
		return nil, nil, err
	}
	return aliases, accounts, nil
}

// readableName is the agent's readable name (#413), "" when the attester has
// no alias reads or the name cannot be formed: the alias is an improvement
// and never a gate, so a login proceeds without one. Split from authorize for
// the complexity ratchet; the scan runs on a budget of its own (#523's read,
// 3), so a slow stream costs the alias, never the publish that follows.
func (s *Service) readableName(ctx context.Context, at Attester, owner, project, agent string) string {
	r, ok := at.(AliasReads)
	if !ok {
		return ""
	}
	scanCtx, cancel := context.WithTimeout(ctx, aliasScanBudget)
	defer cancel()
	return s.alias(scanCtx, r, owner, project, agent)
}

// lastPerSubject hands the last message of every subject that matches filter
// to `each`, through an ephemeral push consumer (deliver-last-per-subject, no
// ack, a second of inactivity) whose deliver subscription this call holds: it
// deletes itself when the subscription goes. The read is synchronous and
// ends by count (#523's reads, 1 and 2): the consumer's answer names how many
// records it will deliver (NumPending) — 0 returns at once (a fresh stream
// hangs nobody), the count reached ends the read (no fixed quiet window, so
// a gap inside a burst ends nothing early either), and the context's end is
// a failed read, never a wait: a slow stream costs the alias, not the login.
func (n aliasReads) lastPerSubject(ctx context.Context, filter string, each func(*nats.Msg)) error {
	js, err := n.NC.JetStream(nats.Context(ctx))
	if err != nil {
		return err
	}
	deliver := nats.NewInbox()
	sub, err := n.NC.SubscribeSync(deliver)
	if err != nil {
		return err
	}
	defer func() { _ = sub.Unsubscribe() }()
	// high enough for the stream's whole record set: a message dropped here
	// would be a record the newcomer's alias silently collides with
	if err := sub.SetPendingLimits(65536, 128*1024*1024); err != nil {
		return err
	}
	ci, err := js.AddConsumer(n.Stream, &nats.ConsumerConfig{
		DeliverSubject: deliver, FilterSubject: filter,
		DeliverPolicy: nats.DeliverLastPerSubjectPolicy, AckPolicy: nats.AckNonePolicy,
		InactiveThreshold: time.Second,
	}, nats.Context(ctx))
	if err != nil {
		return err
	}
	want := int(ci.NumPending)
	for seen := 0; seen < want; {
		// every wait bounded by the scan's own deadline (#523's delta read, 1):
		// the count governs the end, the deadline bounds each wait, so 500
		// records cannot stretch a 300 ms budget into seconds.
		deadline, ok := ctx.Deadline()
		if !ok {
			deadline = time.Now().Add(aliasScanBudget)
		}
		wait := time.Until(deadline)
		if wait <= 0 {
			return ctx.Err() // the budget's end: a failed read, never a wait
		}
		if wait > 50*time.Millisecond {
			wait = 50 * time.Millisecond
		}
		msg, err := sub.NextMsg(wait)
		if err != nil {
			if err == nats.ErrTimeout {
				if ctx.Err() != nil {
					return ctx.Err()
				}
				continue // the count governs the end, not a quiet window
			}
			if err == nats.ErrSlowConsumer {
				return fmt.Errorf("alias scan: slow consumer at %d of %d records", seen, want)
			}
			return err
		}
		each(msg)
		seen++
	}
	return nil
}

// issueAliasAndAttest is #413's scan-and-publish under one lock (#523's read,
// 2): two concurrent logins cannot both take a free name, for the record that
// carries it is written inside the same critical section that scanned for it.
// The lock hears the context (#523's whole read): a login that would wait
// past its deadline skips the alias and still writes its record — the alias
// is never a gate, and a reconnect burst cannot make the tail fail.
func (s *Service) issueAliasAndAttest(ctx context.Context, at Attester, tr Trust,
	agent, home, owner string, hello Hello, anchor string, now time.Time, exp int64,
) (Attestation, error) {
	readable := ""
	select {
	case s.aliasMu <- struct{}{}: // one scan-and-publish at a time
		defer func() { <-s.aliasMu }()
		readable = s.readableName(ctx, at, owner, hello.Project, agent)
	case <-time.After(aliasScanBudget):
		// the lock is held longer than the alias's whole budget: no alias for
		// this credential (ADR-018 says so), the record still written — on the
		// request's own context, which still has its time.
	case <-ctx.Done():
		// the request itself is done: the record write below fails with it,
		// as any other login at its deadline does (never the alias's doing).
	}
	return s.attest(ctx, at, tr, agent, home, readable,
		directory.Trusted{Anchor: anchor, Name: owner},
		hello.Trusted, hello.TrustedCut, now.Unix(), exp)
}
