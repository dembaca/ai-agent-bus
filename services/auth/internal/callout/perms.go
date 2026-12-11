package callout

import (
	"errors"
	"regexp"
	"strings"

	"github.com/nats-io/jwt/v2"
)

// Subjects names every subject an agent's credential opens, in one place.
// The sender is the last token of the subject, never a header or the body: the
// server, not the message, says who sent it.
//
//	channel post      <prefix>.ch.<channel>.<sender>
//	direct message    <prefix>.dm.<recipient>.<sender>
//	presence          <presence>.<owner>.<sender>
//	crown claim       <presence>.crown.<channel>.<sender>
//	membership        <presence>.member.<channel>.<sender>   (an agent's channel, apart from the crown)
//	ask record        <presence>.ask.<home>.<sender>         (its open asks, one record, only in its home; RT-6.43)
//	bot record        <presence>.bot.<agent>.v1              (the bridge's alone, RT-6.44 step 3: no agent may publish it)
//	stats line        <stats>.<sender>                       (a part of its STATS line, stream STATS; RT-6.43)
//	goal record       <goals>.<home>.v1                       (its home's, stream GOALS, read only; RT-6.46)
//	ask card          <askcards>.<home>.<sender>.<ask seq>    (its open asks' full cards, only in its home, stream ASKCARDS; #667, RT-6.43)
//	request           <req>.<kind>.<agent>                    (history, file or header; never kept; ADR-014 phase 5)
//	console answer    <prefix>.ans.<home>.<anchor>            (a person's answer to an ask, issue 285: no agent may publish it)
//	console remark    <prefix>.remark.<home>.<anchor>         (a person's remark in an ask's thread, #770: no agent may publish it)
//	reading           deliver.<agent>.<...>, only from push consumers the login
//	                  service creates (ack none, no flow control, subscribed by
//	                  their literal deliver subject)
//
// By token count: <presence>.<owner>.<sender> (3 tokens) is a presence, so an
// owner named "crown", "member" or "ask" still gives a presence; the claim, the
// membership and the ask record have 4 tokens. The ask record is one subject
// per agent, never one per ask: an agent cannot fill the PRESENCE stream with
// subjects of its own and push out presence, claims or account records. The
// ask cards are one subject per ask, so on a stream of their own (ASKCARDS,
// #667): its own max_bytes with the oldest discarded, so a flood by one agent
// pushes out only cards, never a presence; the agent reads none of them.
//
// The owner token of a presence subject is the owner from the Keycloak token's
// preferred_username, with "." written as "~" (a NATS token holds no dot, a
// Mattermost username no "~"), or "-" when that is not a lower-case username.
// The permission pins the owner exactly like the sender, so readers take the
// owner from the subject, not from a name that only hashes it.
//
// No JetStream API, no $KV, no $SYS, no _INBOX right: NATS checks only the
// subject of a publish, never its reply subject, so any service an agent may
// call (JetStream acks, the API) could be made to answer onto another agent's
// subject under its name. Streams must be created with no_ack and every allow_*
// off (ADR-014).
type Subjects struct {
	Prefix   string // subject prefix, a setting (ADR-014, point 2)
	Presence string // presence and crown subject prefix, a setting like Prefix
	Stats    string // STATS line subject prefix (CB_AUTH_STATS_PREFIX), a setting like Prefix
	Req      string // request subjects <req>.<kind>.<agent> (CB_AUTH_REQ_PREFIX), a setting like Prefix
	// Goals is the goal record subject prefix (CB_AUTH_GOALS_PREFIX, RT-6.46),
	// a setting like Prefix. No agent publishes there: the bridge writes
	// <goals>.<home>.v1 for the home's crown holder, and an agent reads its
	// home's record through the goals consumer's deliver subject.
	Goals string
	// AskCards is the ask cards' subject prefix (CB_AUTH_ASKCARDS_PREFIX,
	// #667), a setting like Prefix: an agent publishes the full card of each
	// of its open asks on <askcards>.<home>.<agent>.<ask seq>, in its home
	// alone, and reads none; the console reads them through a person's
	// askcards consumer.
	AskCards string
}

// token is a NATS subject token the bus uses: no wildcards, no dots, no
// spaces. Channel names of Mattermost fit (lowercase letters, digits, - and
// _); agent names are made by this service.
var tokenRE = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,63}$`)

var ownerRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)

// ownerToken is the owner as one subject token: "." becomes "~", which no
// Mattermost username holds, so the step is reversible. An owner that is not
// a lower-case username (nothing is lower-cased or trimmed) gives "-": no
// owner can be proven.
func ownerToken(owner string) string {
	if !ownerRE.MatchString(owner) {
		return "-"
	}
	return strings.ReplaceAll(owner, ".", "~")
}

var errBadName = errors.New("not a valid channel name")

func checkToken(s string) error {
	if !tokenRE.MatchString(s) {
		return errBadName
	}
	return nil
}

// permissions are what an agent may do: publish only under its own name as
// the last token, in the channels it was granted and to other agents' direct
// subjects, plus presence (under its owner), memberships in every granted channel and crown
// claims only in its home (the hello's Home, when it is granted): a guest could otherwise
// claim the crown of a channel it only visits and block that home (RT-6.38); its one ask
// record and its ask cards (#667), in that home alone, its STATS line (RT-6.43) and its requests, which the
// bridge answers on deliver (ADR-014 phase 5); subscribe only to its own
// deliver subjects. Nothing else. The console's answers (<prefix>.ans.>, issue
// 285) are denied outright besides: no allow above can match them (every
// prefix is one plain token, and the post and DM rights have "ch" and "dm" as
// their second token), and the deny keeps it so whatever right is added
// later, since a deny wins over every allow. The same holds for the DM relay's
// replies (<prefix>.relay.>, #460, RT-6.47), which only the bridge's static
// user publishes.
func (s Subjects) permissions(agent, owner, home string, channels []string) jwt.Permissions {
	var p jwt.Permissions
	for _, ch := range channels {
		p.Pub.Allow.Add(s.Prefix + ".ch." + ch + "." + agent)
		if ch == home {
			p.Pub.Allow.Add(s.Presence + ".crown." + ch + "." + agent)
			p.Pub.Allow.Add(s.Presence + ".ask." + ch + "." + agent)
			p.Pub.Allow.Add(s.AskCards + "." + ch + "." + agent + ".*")
		}
		p.Pub.Allow.Add(s.Presence + ".member." + ch + "." + agent)
	}
	p.Pub.Allow.Add(s.Prefix + ".dm.*." + agent)
	p.Pub.Allow.Add(s.Presence + "." + ownerToken(owner) + "." + agent)
	p.Pub.Allow.Add(s.Stats + "." + agent)
	p.Pub.Allow.Add(s.Req + ".*." + agent)
	p.Sub.Allow.Add(DeliverPrefix + "." + agent + ".>")
	p.Pub.Deny.Add(s.Prefix + "." + AnswerToken + ".>")
	p.Pub.Deny.Add(s.Prefix + "." + RemarkToken + ".>") // a person's remark (#770): no agent writes one
	p.Pub.Deny.Add(s.Prefix + "." + RelayToken + ".>")
	return p
}

// denyGoals denies the subscription on the agent's goals deliver subject
// (RT-6.46 step 4) when its login did not make or check its goals consumer for
// its current home: the GOALS rights lost, no answer, the goal records off, or
// no home. A goals consumer that login could not remove or update may still
// carry another home's record, and the agent's deliver.<agent>.> right would
// otherwise read it. A deny wins over that allow, and a wildcard subscription
// gets no message on the denied subject either. Every other deliver subject
// stays as it is.
func denyGoals(p *jwt.Permissions, agent string) {
	p.Sub.Deny.Add(DeliverPrefix + "." + agent + ".goals")
}
