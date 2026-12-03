package callout

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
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
	botRE   = regexp.MustCompile(`^nats-[a-z2-7]{25}$`)
)

// shortLens are the short part's lengths, tried in order (#413): the first
// characters of the agent's NATS name, lengthened while another agent or a
// known chat account holds the formed name. Four first: a readable name is
// readable above all.
var shortLens = []int{4, 6, 8}

// AliasReads is what forming a readable name needs of the attester (#413):
// the agent's own last one (stickiness) and the names the live records hold.
// The NATS attester implements it; one that does not issues no alias, for the
// alias is an improvement and never a gate.
type AliasReads interface {
	// LastAlias returns the agent's own alias as its previous record on
	// subject states it, "" for none.
	LastAlias(ctx context.Context, subject string) (string, error)
	// Taken returns the names the live records hold: every fresh agent's
	// alias by agent (attestFilter), and every known chat account's name
	// (accountFilter).
	Taken(ctx context.Context, attestFilter, accountFilter string) (map[string]string, map[string]bool, error)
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
	if botRE.MatchString(a) {
		return fmt.Errorf("callout: readable name %q reads as a bridge bot's username", a)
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
	prev, err := r.LastAlias(ctx, s.attestSubject(agent))
	if err != nil {
		return ""
	}
	if prev != "" && s.cfg.checkAlias(prev) == nil {
		return prev
	}
	aliases, accounts, err := r.Taken(ctx,
		s.cfg.Subjects.Presence+".attest.*.v1",
		s.cfg.Subjects.Presence+".account.mattermost.*.v1")
	if err != nil {
		return ""
	}
	taken := func(a string) bool {
		if other, ok := aliases[a]; ok && other != agent {
			return true
		}
		return accounts[a]
	}
	for _, n := range shortLens {
		short := agent[:n]
		for _, a := range []string{joinAlias(owner, project, short), joinAlias(owner, "", short)} {
			if a == "" || len(a) > AliasMax || s.cfg.checkAlias(a) != nil || taken(a) {
				continue
			}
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
func (n NATSAttester) LastAlias(ctx context.Context, subject string) (string, error) {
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
func (n NATSAttester) Taken(ctx context.Context, attestFilter, accountFilter string) (map[string]string, map[string]bool, error) {
	aliases := map[string]string{}
	if err := n.lastPerSubject(ctx, attestFilter, func(m *nats.Msg) {
		var rec struct {
			Agent string `json:"agent"`
			Alias string `json:"alias"`
		}
		if json.Unmarshal(m.Data, &rec) == nil && rec.Alias != "" && rec.Agent != "" {
			aliases[rec.Alias] = rec.Agent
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

// lastPerSubject hands the last message of every subject that matches
// filter to `each`, through an ephemeral push consumer (deliver-last-per-
// subject, no ack, a second of inactivity) whose deliver subscription this
// call holds: it deletes itself when the subscription goes. A quiet window
// ends the read — the consumer pushes its whole backlog at once.
func (n NATSAttester) lastPerSubject(ctx context.Context, filter string, each func(*nats.Msg)) error {
	js, err := n.NC.JetStream(nats.Context(ctx))
	if err != nil {
		return err
	}
	deliver := nats.NewInbox()
	ch := make(chan *nats.Msg, 256)
	sub, err := n.NC.ChanSubscribe(deliver, ch)
	if err != nil {
		return err
	}
	defer func() { _ = sub.Unsubscribe() }()
	_, err = js.AddConsumer(n.Stream, &nats.ConsumerConfig{
		DeliverSubject: deliver, FilterSubject: filter,
		DeliverPolicy: nats.DeliverLastPerSubjectPolicy, AckPolicy: nats.AckNonePolicy,
		InactiveThreshold: time.Second,
	}, nats.Context(ctx))
	if err != nil {
		return err
	}
	const quiet = 250 * time.Millisecond
	timer := time.NewTimer(quiet)
	defer timer.Stop()
	for {
		select {
		case msg := <-ch:
			each(msg)
			timer.Reset(quiet)
		case <-timer.C:
			return nil
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}

// readableName is the agent's readable name (#413), "" when the attester has
// no alias reads or the name cannot be formed: the alias is an improvement
// and never a gate, so a login proceeds without one. Split from authorize for
// the complexity ratchet.
func (s *Service) readableName(ctx context.Context, at Attester, owner, project, agent string) string {
	r, ok := at.(AliasReads)
	if !ok {
		return ""
	}
	return s.alias(ctx, r, owner, project, agent)
}
