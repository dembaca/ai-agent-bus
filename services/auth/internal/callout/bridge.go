package callout

// The central bridge's credential through the callout (#318, RT-6.39 step 7):
// with CB_AUTH_BRIDGE_NKEY set, a connection that brings that nkey, signs the
// server's nonce with it and carries no token is the bridge. It gets a user
// JWT in the tenant account like an agent, but its rights come from the
// channel directory, never from a hello: fixed rights to learn its homes and
// keep its own state, and per home the directory binds to Mattermost and
// neither halted nor retired the rights to carry that home's people, its
// signal and goal record and to read its bridge_<home> consumer. The seed
// authenticates it, as it did the static user it replaces; no Keycloak token
// is asked. The bridge connects again whenever the homes it carries change,
// so a new home gets its rights and a closed one loses them; at the latest
// the credential runs out after BridgeLifetime.

import (
	"context"
	"fmt"
	"slices"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/homes"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// BridgeLifetime is how long the bridge's credential holds: how long the
// bridge keeps running while the login service is down, and how long a key
// taken out of CB_AUTH_BRIDGE_NKEY still holds on a live connection.
const BridgeLifetime = time.Hour

// The bridge's own names, its defaults (services/bridge/internal/config): the
// only ones its credential grants; since 0.115.0 the bridge refuses to start
// with others, as no static user grants them any more.
const (
	BridgeInbox = "_INBOX_bridge"
	bridgeName  = "bridge"
)

// bridgeBuckets are the bridge's key-value buckets: its state and the people's
// events carried. BUS_BRIDGE_RECORDS, the slash commands' records, is no
// longer the bridge's since 0.115.0 (ADR-029) and gets no right.
var bridgeBuckets = []string{"BUS_BRIDGE", "BUS_BRIDGE_SEEN"}

// Bridge is the bridge's path: its public user nkey; empty: no bridge logs in
// (a bridge with its key and no token is then refused, like any such login).
type Bridge struct {
	Nkey string
}

func (b Bridge) check() error {
	if b.Nkey != "" && !nkeys.IsValidPublicUserKey(b.Nkey) {
		return fmt.Errorf("callout: CB_AUTH_BRIDGE_NKEY %.16q… is not a public user nkey", b.Nkey)
	}
	return nil
}

// ChannelLister lists the directory's channels (directory.Channels).
type ChannelLister interface {
	ListChannels(ctx context.Context) ([]directory.Channel, error)
}

// otherPath takes a login that is no agent's: the central bridge's (its own
// key, no token, #318) or a console person's (RT-6.43); handled is false for
// an agent's hello, which authorize goes on with.
func (s *Service) otherPath(ctx context.Context, req *jwt.AuthorizationRequestClaims, now time.Time) (userJWT string, who []any, handled bool, err error) {
	if s.isBridge(req.ConnectOptions) {
		userJWT, who, err = s.authorizeBridge(ctx, req, now)
		return userJWT, who, true, err
	}
	if raw, ok := s.personToken(req.ConnectOptions.Token); ok {
		userJWT, who, err = s.authorizePerson(ctx, req, raw, now)
		return userJWT, who, true, err
	}
	return "", nil, false, nil
}

// isBridge: the connection names the bridge's key and brings no token. A
// token beside it takes the agent's path, which asks for Keycloak's.
func (s *Service) isBridge(opts jwt.ConnectOptions) bool {
	return s.cfg.Bridge.Nkey != "" && opts.Nkey == s.cfg.Bridge.Nkey && opts.Token == "" &&
		opts.Username == "" && opts.Password == "" && opts.JWT == ""
}

// authorizeBridge issues the bridge's credential: the nonce signed with its
// key, the emergency brake for everyone respected, its homes read from the
// directory now. A directory that cannot be read refuses the login, since a
// credential without its homes would look whole.
func (s *Service) authorizeBridge(ctx context.Context, req *jwt.AuthorizationRequestClaims, now time.Time) (string, []any, error) {
	opts := req.ConnectOptions
	key, err := hostKey(opts.Nkey, opts.SignedNonce, req.ClientInformation.Nonce)
	if err != nil {
		return "", nil, err
	}
	who := []any{"bridge_nkey", key}
	if err := s.brake.Stopped(); err != nil {
		return "", append(who, "brake", ByAll), err
	}
	carried, err := s.bridgeHomes(ctx)
	if err != nil {
		return "", who, fmt.Errorf("%w: the bridge's homes: %v", token.ErrDirectory, err)
	}
	who = append(who, "agent", bridgeName, "homes", carried)
	uc := jwt.NewUserClaims(req.UserNkey)
	uc.Name = bridgeName
	uc.Audience = s.cfg.Account
	uc.IssuedAt = now.Unix()
	uc.Expires = now.Add(BridgeLifetime).Unix()
	uc.Permissions = s.cfg.Subjects.bridgePermissions(carried)
	uc.AllowedConnectionTypes.Add(jwt.ConnectionTypeStandard)
	uc.Tags.Add("service:bridge")
	vr := jwt.CreateValidationResults()
	uc.Validate(vr)
	if errs := vr.Errors(); len(errs) > 0 {
		return "", who, fmt.Errorf("user JWT invalid: %w", errs[0])
	}
	userJWT, err := uc.Encode(s.issuer)
	if err != nil {
		return "", who, err
	}
	return userJWT, who, nil
}

// bridgeHomes are the homes the bridge may carry now: bound to Mattermost,
// neither halted nor retired, and not a name the bridge's own subjects take.
// A Channels that lists nothing (before the directory) gives none.
func (s *Service) bridgeHomes(ctx context.Context) ([]string, error) {
	l, ok := s.channels.(ChannelLister)
	if !ok {
		return nil, nil
	}
	all, err := l.ListChannels(ctx)
	if err != nil {
		return nil, err
	}
	var out []string
	for _, c := range all {
		if homes.Carried(c) && checkToken(c.Name) == nil && !slices.Contains(consumers.BridgeReserved, c.Name) {
			out = append(out, c.Name)
		}
	}
	return out, nil
}

// bridgePermissions are the bridge's rights: those of the static user of
// 0.113.0, with each home's rights named instead of its wildcards.
//
// Fixed: its buckets, its presences consumer's acks, the pinned consumers it
// makes on PRESENCE (crowns, accounts, plan B, memberships, attestations, the
// homes), a person's DM to one agent and the DM relay's replies, the request
// answers on deliver.<agent>.req.<id>, the agents' bot records, its two
// requests to the login service; subscribe its own inbox, its deliveries and
// the agents' requests. Per home: the people's subject, its signal, its goal
// record, the acks and the info of its bridge_<home>. Never the console's
// answers or anything of an agent's.
func (s Subjects) bridgePermissions(carried []string) jwt.Permissions {
	var p jwt.Permissions
	p.Pub.Allow.Add("$JS.API.INFO", "$JS.ACK."+consumers.PresenceStream+".bridge_presence.>")
	for _, b := range bridgeBuckets {
		p.Pub.Allow.Add("$JS.API.STREAM.INFO.KV_"+b, "$JS.API.STREAM.MSG.GET.KV_"+b, "$KV."+b+".>")
	}
	pres := s.Presence
	for _, c := range [][2]string{
		{"bridge_crown", pres + ".crown.*.*"},
		{"bridge_accounts", pres + ".account.mattermost.>"},
		{"bridge_planb", pres + ".planb.*.v1"},
		{"bridge_members", pres + ".member.*.*"},
		{"bridge_attest", pres + ".attest.*.v1"},
		{"bridge_homes", pres + ".home.*.v1"},
	} {
		p.Pub.Allow.Add("$JS.API.CONSUMER.CREATE." + consumers.PresenceStream + "." + c[0] + "." + c[1])
	}
	p.Pub.Allow.Add(s.Prefix+".hu.dm.*.*", s.Prefix+"."+RelayToken+".dm.*.*",
		DeliverPrefix+".*.req.*", pres+".bot.*.v1",
		homes.MembersSubject+".*", homes.ChatIDSubject+".*")
	goals := s.Goals
	if goals == "" {
		goals = consumers.DefaultGoalsPrefix
	}
	for _, h := range carried {
		p.Pub.Allow.Add(s.Prefix+".hu."+h+".*", pres+".bridge."+h+".v1", goals+"."+h+".v1",
			"$JS.ACK."+consumers.BusStream+"."+consumers.BridgeConsumerName(h)+".>",
			"$JS.API.CONSUMER.INFO."+consumers.BusStream+"."+consumers.BridgeConsumerName(h))
	}
	p.Sub.Allow.Add(BridgeInbox+".>", DeliverPrefix+".bridge.>", s.Req+".>")
	p.Pub.Deny.Add(s.Prefix + "." + AnswerToken + ".>")
	p.Pub.Deny.Add(s.Prefix + "." + RemarkToken + ".>") // a person's remark (#770, ADR-031 point 2)
	return p
}
