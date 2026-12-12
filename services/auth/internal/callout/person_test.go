package callout

// The console on the bus as its operator (RT-6.43, the addition of 2026-11-25
// to ADR-015, points 1 to 6): a person's credential for the console's own
// Keycloak client, its rights, its consumers, and every refusal.

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	natsjwt "github.com/nats-io/jwt/v2"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nkeys"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/notices"
	"github.com/dembaca/choirbus/services/auth/internal/testrealm"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

const (
	consoleClient = "bus-console"
	operators     = "/bus-operators"
)

// fakePersons is the directory's part: anchors by sub, visible channels,
// the homes where the person may answer.
type fakePersons struct {
	mu         sync.Mutex
	anchors    map[string]string
	visible    []string
	trusted    []string // in visible only by an agent's trust (not in Readable)
	answerable []string
}

func (f *fakePersons) Answerable(context.Context, string) ([]string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.answerable), nil
}

func (f *fakePersons) Anchor(_ context.Context, sub string) (string, bool, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	a, ok := f.anchors[sub]
	return a, ok, nil
}

func (f *fakePersons) Visible(context.Context, string) ([]string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.visible), nil
}

func (f *fakePersons) Readable(context.Context, string) ([]string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.DeleteFunc(slices.Clone(f.visible), func(c string) bool { return slices.Contains(f.trusted, c) }), nil
}

func (f *fakePersons) see(chs ...string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.visible, f.trusted = chs, nil
}

// seeByTrust adds channels the person sees only because an agent there trusts them: in
// Visible, not in Readable.
func (f *fakePersons) seeByTrust(chs ...string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.visible = append(f.visible, chs...)
	f.trusted = append(f.trusted, chs...)
}

func personLab(t *testing.T) (*cl, *fakePersons) {
	t.Helper()
	l := newLabCfg(t, nil, 2800*time.Millisecond, func(c *Config) {
		c.Console = Console{ClientID: consoleClient, OperatorGroup: operators}.withDefaults()
	})
	c := &cl{lab: l}
	c.nc, c.js = l.admin()
	var err error
	if c.mgr, err = consumers.New(c.nc, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(l.logs)}); err != nil {
		t.Fatal(err)
	}
	if err := c.mgr.EnsureStreams(ctx5(t)); err != nil {
		t.Fatal(err)
	}
	// The theft notices' bucket and its confirmation handler (RT-6.34), as
	// the app wires them.
	js, err := jetstream.New(c.nc)
	if err != nil {
		t.Fatal(err)
	}
	served, stopServe := context.WithCancel(context.Background())
	t.Cleanup(stopServe)
	keeper, err := notices.Starter{JS: js, NC: c.nc, Log: slogTo(l.logs)}.Start(served)
	if err != nil || keeper.Store() == nil {
		t.Fatalf("the notices store at the start: %v", err)
	}
	c.kept = keeper.Store()
	l.svc.SetNoticeStore(keeper)
	l.svc.SetConsumers(c.mgr)
	return c, c.personPath()
}

// personPath turns on the console's path of the lab's service, as the app
// wires it, with ann (anchor ann.k) the one person; the login's record is
// published on c.nc.
func (c *cl) personPath() *fakePersons {
	t := c.t
	t.Helper()
	cfg := c.realm.Config()
	cfg.ClientID, cfg.ApproverGroup, cfg.OtherClients = consoleClient, "", []string{testrealm.Client}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	pv, err := token.New(ctx, cfg)
	if err != nil {
		t.Fatal(err)
	}
	fp := &fakePersons{anchors: map[string]string{"sub-ann": "ann.k"}, visible: []string{"home"}}
	c.svc.SetPersons(pv, fp)
	c.svc.SetAttester(NATSAttester{NC: c.nc, Stream: consumers.PresenceStream})
	return fp
}

// consoleToken is an access token of the console's client for owner, from a
// Keycloak login of this moment (`auth_time` now, #628); edit may change or
// delete it.
func (c *cl) consoleToken(owner string, edit func(jwt.MapClaims)) string {
	return c.realm.Token(owner, func(m jwt.MapClaims) {
		m["azp"], m["aud"], m["groups"] = consoleClient, []string{consoleClient}, []string{operators, testrealm.MemberGroup}
		m["auth_time"] = time.Now().Unix()
		if edit != nil {
			edit(m)
		}
	})
}

// operator connects as the console's server does for one login: its key, the
// bare access token.
func (c *cl) operator(tok string, key nkeys.KeyPair) (*agent, error) {
	c.t.Helper()
	return c.operatorAt(c.url, tok, key)
}

// operatorWait is how long a person's login may take here: above the lab server's
// authorization timeout (3 s), so the server decides a slow login, not nats.go's
// DefaultTimeout (2 s). A lab with the service's timeout at 2.8 s (JetStream is slow
// under -race) may answer after 2 s, since a goals or askcards consumer that cannot be
// made takes half the time left each (consumers.goalsSoft): seen as "i/o timeout" in
// TestAPersonLoginWithoutAGoalsConsumerIsDeniedTheSubjectAndStillLogsIn, 2 of 20 under
// -race locally and on #758's auth job.
const operatorWait = 4 * time.Second

// operatorAt is operator on another listener of the same server (the websocket one).
func (c *cl) operatorAt(url, tok string, key nkeys.KeyPair) (*agent, error) {
	c.t.Helper()
	pub, _ := key.PublicKey()
	a := &agent{name: "person-ann~k", errs: make(chan error, 16)}
	nc, err := nats.Connect(url, nats.Nkey(pub, key.Sign), nats.Token(tok), nats.Timeout(operatorWait),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { a.errs <- err }), nats.MaxReconnects(0))
	if err != nil {
		return nil, err
	}
	c.t.Cleanup(nc.Close)
	a.nc = nc
	return a, nil
}

func loginToken(key nkeys.KeyPair) string {
	pub, _ := key.PublicKey()
	return strings.ToLower(pub)
}

// ADR-014 phase 5 (RISK-36): the bridge's answer right deliver.*.req.* would
// match deliver.person.req.<x> only if a person's login were "req". A login is
// its public key lower-cased - u and 55 base32 characters - so no login is ever
// a request prefix, and the right reaches no person's console inbox.
func TestAPersonsLoginCannotBeTheRequestPrefix(t *testing.T) {
	key, _ := nkeys.CreateUser()
	pub, _ := key.PublicKey()
	login := loginOf(pub)
	ok := len(login) == 56 && strings.HasPrefix(login, "u")
	for _, r := range login[1:] {
		if !(r >= 'a' && r <= 'z' || r >= '2' && r <= '7') {
			ok = false
		}
	}
	if !ok {
		t.Fatalf("login %q is not a lower-cased user key", login)
	}
	if login == DefaultReq {
		t.Fatalf("login %q is the request prefix", login)
	}
	tokens := strings.Split(DeliverPrefix+"."+consumers.PersonDeliverToken+"."+login+".>", ".")
	if len(tokens) != 4 || tokens[2] != login {
		t.Fatalf("the console's inbox %v", tokens)
	}
}

// The user JWT itself: the name from the anchor, 15 minutes, publish only the
// login's own confirmation subject (RT-6.34) and no deny, subscribe only on
// the login's deliver subjects.
func TestAnOperatorsCredentialReadsOnlyAndLivesFifteenMinutes(t *testing.T) {
	c, _ := personLab(t)
	// One check time for the whole login: the JWT library stamps its own iat
	// when it encodes, a moment after now and possibly in the next second, so
	// the credential's lifetime is counted from now, not from its iat (#179).
	now := time.Now()
	srv, _ := nkeys.CreateServer()
	key, _ := nkeys.CreateUser()
	pub, _ := key.PublicKey()
	nonce := "nonce-console"
	sig, _ := key.Sign([]byte(nonce))
	req, err := c.svc.request(serverRequest(t, srv, func(q *natsjwt.AuthorizationRequestClaims) {
		q.ClientInformation.Nonce = nonce
		q.ConnectOptions.Nkey = pub
		q.ConnectOptions.SignedNonce = base64.RawURLEncoding.EncodeToString(sig)
		q.ConnectOptions.Token = c.consoleToken("ann", nil)
	}), now)
	if err != nil {
		t.Fatal(err)
	}
	userJWT, _, err := c.svc.authorize(ctx5(t), req, now)
	if err != nil {
		t.Fatal(err)
	}
	uc, err := natsjwt.DecodeUserClaims(userJWT)
	if err != nil {
		t.Fatal(err)
	}
	login := strings.ToLower(pub)
	p := uc.Permissions
	if uc.Name != "person-ann~k" || uc.Expires != now.Unix()+int64(Lifetime.Seconds()) || uc.IssuedAt < now.Unix() ||
		Lifetime != 15*time.Minute || uc.Subject != req.UserNkey || uc.Audience != "BUS" {
		t.Fatalf("name %q, iat %d, exp %d (check %d), subject %s, audience %s",
			uc.Name, uc.IssuedAt, uc.Expires, now.Unix(), uc.Subject, uc.Audience)
	}
	if !slices.Equal(p.Pub.Allow, natsjwt.StringList{"notice.confirm.ann~k." + login}) || len(p.Pub.Deny) != 0 ||
		!slices.Equal(p.Sub.Allow, natsjwt.StringList{"deliver.person." + login + ".>"}) || len(p.Sub.Deny) != 0 || p.Resp != nil {
		t.Fatalf("permissions %+v", p)
	}
	// RISK-12: it publishes confirmations, answers (issue 285) and remarks (#770), so the
	// largest of them is all it may send
	if uc.Limits.Payload != MaxPersonPayload || uc.Limits.Subs != maxPersonSubs {
		t.Fatalf("limits %+v", uc.Limits)
	}
	// A person's login stays on the standard listener; only agents' credentials allow the
	// websocket one too (#658).
	if !uc.AllowedConnectionTypes.Contains(natsjwt.ConnectionTypeStandard) || len(uc.AllowedConnectionTypes) != 1 {
		t.Fatalf("connection types %v", uc.AllowedConnectionTypes)
	}
}

// #658: the console's server connects on the standard listener, and a person's credential
// allows nothing else, so the server's websocket listener refuses it while the same
// person's login on the standard listener of the same rig goes through.
func TestAnOperatorsCredentialIsRefusedOnTheWebsocketListener(t *testing.T) {
	c, _ := personLab(t)
	if c.wsURL == "" {
		t.Fatal("the lab's server has no websocket listener")
	}
	key, _ := nkeys.CreateUser()
	if _, err := c.operatorAt(c.wsURL, c.consoleToken("ann", nil), key); !errors.Is(err, nats.ErrAuthorization) {
		t.Fatalf("a person's login on the websocket listener: %v, want nats.ErrAuthorization", err)
	}
	other, _ := nkeys.CreateUser()
	if _, err := c.operator(c.consoleToken("ann", nil), other); err != nil {
		t.Fatalf("the same person on the standard listener: %v", err)
	}
}

// RISK-12, the review of #386: through the real server, a person's login
// publishes at most MaxPersonPayload bytes (a remark, #770; an answer is held to
// MaxAnswer by its decoders, a confirmation to notices.MaxRequest by the service
// itself) — more closes the login before the service sees it — while what is
// delivered to it is not bound by it: the limit is on its publishes only.
func TestAnOperatorPublishesOnlySmallConfirmations(t *testing.T) {
	c, _ := personLab(t)
	key := newHost()
	pub, _ := key.PublicKey()
	// the socket under the client: a captured console server need not keep to
	// its client library's check, so the server's own is tried below it
	d := &rawDialer{}
	nc, err := nats.Connect(c.url, nats.Nkey(pub, key.Sign), nats.Token(c.consoleToken("ann", nil)),
		nats.SetCustomDialer(d), nats.MaxReconnects(0))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	a := &agent{name: "person-ann~k", nc: nc, errs: make(chan error, 16)}
	login := loginToken(key)
	// the server tells the login its limit in the INFO it sends after the
	// first PONG, which may come in after Connect returned
	waitFor(t, "the server's payload limit told to the login", func() bool { return nc.MaxPayload() == MaxPersonPayload })
	got := c.listen(a, "deliver.person."+login+".presence")
	big := []byte(`{"v":1,"pad":"` + strings.Repeat("x", 3072) + `"}`) // within PRESENCE's 4096
	if err := c.nc.Publish("presence.alice.agent-x", big); err != nil {
		t.Fatal(err)
	}
	deadline := time.After(3 * time.Second)
	for delivered := false; !delivered; {
		select {
		case m := <-got:
			delivered = m.Subject == "presence.alice.agent-x" && len(m.Data) == len(big)
		case <-deadline:
			t.Fatal("a presence was not delivered")
		}
	}
	over := []byte(`{"v":1,"key":"` + strings.Repeat("z", MaxPersonPayload) + `"}`)
	subject := notices.ConfirmSubject("ann~k", login)
	if err := nc.Publish(subject, over); !errors.Is(err, nats.ErrMaxPayload) {
		t.Fatalf("the client sent %d bytes: %v", len(over), err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	if _, err := d.conn.Write([]byte("PUB " + subject + " " + strconv.Itoa(len(over)) + "\r\n" + string(over) + "\r\n")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the login closed for its payload", nc.IsClosed)
	if err := nc.LastError(); err == nil || !strings.Contains(strings.ToLower(err.Error()), "maximum payload") {
		t.Fatalf("closed with %v", err)
	}
	time.Sleep(200 * time.Millisecond)
	if n := c.kept.Refused(); n != 0 {
		t.Fatalf("the service saw %d confirmations", n)
	}
}

// rawDialer keeps the client's socket for a test to write to.
type rawDialer struct{ conn net.Conn }

func (d *rawDialer) Dial(network, address string) (net.Conn, error) {
	c, err := net.Dial(network, address)
	d.conn = c
	return c, err
}

// Through the real server: the login's two consumers deliver presence, ask
// records, the theft notices of the person's own anchor (RT-6.34) and STATS
// lines; every other right is refused.
func TestAnOperatorReadsThroughTheirOwnConsumersOnly(t *testing.T) {
	c, _ := personLab(t)
	key := newHost()
	a, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	login := loginToken(key)
	pres, stats := consumers.PersonConsumerNames("person-ann~k", login)
	ci := c.info("PRESENCE", pres)
	if ci == nil {
		t.Fatal("no presence consumer")
	}
	want := []string{"presence.person." + login + ".v1", "presence.*.*", "presence.attest.*.v1",
		"presence.crown.home.*", "presence.member.home.*", "presence.ask.home.*"}
	if !slices.Equal(ci.Config.FilterSubjects, want) || ci.Config.InactiveThreshold != 15*time.Minute ||
		ci.Config.DeliverPolicy != nats.DeliverLastPerSubjectPolicy || ci.Config.AckPolicy != nats.AckNonePolicy ||
		ci.Config.DeliverSubject != "deliver.person."+login+".presence" || ci.Config.Metadata["agent"] != "" {
		t.Fatalf("presence consumer %+v", ci.Config)
	}
	si := c.info("STATS", stats)
	if si == nil || si.Config.InactiveThreshold != 15*time.Minute || si.Config.DeliverPolicy != nats.DeliverByStartTimePolicy ||
		si.Config.OptStartTime == nil || time.Since(*si.Config.OptStartTime) < 7*24*time.Hour-time.Minute ||
		si.Config.DeliverSubject != "deliver.person."+login+".stats" {
		t.Fatalf("stats consumer %+v", si)
	}
	// The theft notices of the own anchor (RT-6.34): a consumer of their own
	// on the notices bucket, filtered to that anchor alone.
	ni := c.info(notices.Stream, consumers.PersonNoticesName("person-ann~k", login))
	if ni == nil || !slices.Equal(ni.Config.FilterSubjects, []string{notices.Filter("ann.k")}) ||
		ni.Config.DeliverSubject != "deliver.person."+login+".notices" || ni.Config.InactiveThreshold != 15*time.Minute ||
		ni.Config.DeliverPolicy != nats.DeliverLastPerSubjectPolicy || ni.Config.AckPolicy != nats.AckNonePolicy {
		t.Fatalf("notices consumer %+v", ni)
	}

	got := c.listen(a, "deliver.person."+login+".presence", "deliver.person."+login+".stats",
		"deliver.person."+login+".notices")
	own, err := c.kept.Add(ctx5(t), "ann.k", "session", "copied", "agent-x", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.kept.Add(ctx5(t), "bob", "session", "copied", "agent-y", time.Now()); err != nil {
		t.Fatal(err)
	}
	ownSubject := "$KV." + notices.Bucket + "." + notices.AnchorKey("ann.k") + "." + own
	for _, s := range []string{"presence.alice.agent-x", "presence.ask.home.agent-x", "presence.ask.secret.agent-y",
		"presence.notice.bob.copied.v1", "presence.notice.ann~k.copied.v1", "stats.agent-x"} {
		if err := c.nc.Publish(s, []byte(`{"v":1}`)); err != nil {
			t.Fatal(err)
		}
	}
	seen := map[string]bool{}
	deadline := time.After(3 * time.Second)
	for len(seen) < 5 {
		select {
		case m := <-got:
			seen[m.Subject] = true
		case <-deadline:
			t.Fatalf("delivered %v", seen)
		}
	}
	// a moment more: nothing else may come
	for quiet := time.After(300 * time.Millisecond); ; {
		select {
		case m := <-got:
			seen[m.Subject] = true
			continue
		case <-quiet:
		}
		break
	}
	if !seen["presence.person."+login+".v1"] || !seen["presence.alice.agent-x"] || !seen["presence.ask.home.agent-x"] ||
		!seen["stats.agent-x"] || seen["presence.ask.secret.agent-y"] || !seen[ownSubject] ||
		seen["presence.notice.ann~k.copied.v1"] || seen["presence.notice.bob.copied.v1"] || len(seen) != 5 {
		t.Fatalf("delivered %v", seen)
	}

	// The one publish: the login's own confirmation subject (RT-6.34).
	if err := a.nc.Publish(notices.ConfirmSubject("ann~k", login), []byte(`{"v":1,"key":"`+own+`"}`)); err != nil {
		t.Fatal(err)
	}
	if a.denied(t) {
		t.Fatal("the own confirmation subject refused")
	}
	// No other publish: no presence, no post, no JetStream API (no other
	// consumer, no pull, no direct get, no delete, no bucket), no inbox, and
	// no confirmation under another anchor or another login.
	other := loginToken(newHost())
	for _, s := range []string{"presence.ann~k.person-ann~k", "bus.ch.home.person-ann~k", "stats.person-ann~k",
		"$JS.API.CONSUMER.CREATE.PRESENCE.other", "$JS.API.CONSUMER.MSG.NEXT.PRESENCE." + pres,
		"$JS.API.DIRECT.GET.PRESENCE", "$JS.API.CONSUMER.DELETE.PRESENCE." + pres, "$JS.API.STREAM.INFO.PRESENCE",
		"$KV." + notices.Bucket + "." + notices.AnchorKey("ann.k") + "." + own, "$JS.API.DIRECT.GET." + notices.Stream + ".x",
		notices.ConfirmSubject("bob", login), notices.ConfirmSubject("ann~k", other), "notice.confirm.ann~k",
		"_INBOX.x", "deliver.person." + login + ".presence"} {
		if err := a.nc.Publish(s, nil); err != nil {
			t.Fatal(err)
		}
		if !a.denied(t) {
			t.Errorf("publish %s allowed", s)
		}
	}
	for _, s := range []string{"deliver.agent-x.>", "deliver.person-ann~k.other.>", "presence.>", "_INBOX.>", "stats.>"} {
		if _, err := a.nc.Subscribe(s, func(*nats.Msg) {}); err != nil {
			t.Fatal(err)
		}
		if !a.denied(t) {
			t.Errorf("subscribe %s allowed", s)
		}
	}
}

// A renewal keeps both consumers; changed channels make the presence one
// anew; a second login of the same person has consumers of its own.
func TestRenewalsAndSecondLoginsOfAnOperator(t *testing.T) {
	c, fp := personLab(t)
	key := newHost()
	if _, err := c.operator(c.consoleToken("ann", nil), key); err != nil {
		t.Fatal(err)
	}
	pres, stats := consumers.PersonConsumerNames("person-ann~k", loginToken(key))
	before, beforeStats := c.info("PRESENCE", pres).Created, c.info("STATS", stats).Created
	if _, err := c.operator(c.consoleToken("ann", nil), key); err != nil {
		t.Fatal(err)
	}
	if c.info("PRESENCE", pres).Created != before || c.info("STATS", stats).Created != beforeStats {
		t.Fatal("a renewal made the consumers anew")
	}
	fp.see("home", "lobby")
	if _, err := c.operator(c.consoleToken("ann", nil), key); err != nil {
		t.Fatal(err)
	}
	ci := c.info("PRESENCE", pres)
	if ci.Created == before || !slices.Contains(ci.Config.FilterSubjects, "presence.ask.lobby.*") ||
		c.info("STATS", stats).Created != beforeStats {
		t.Fatalf("changed channels: %+v", ci.Config.FilterSubjects)
	}
	other := newHost()
	if _, err := c.operator(c.consoleToken("ann", nil), other); err != nil {
		t.Fatal(err)
	}
	p2, _ := consumers.PersonConsumerNames("person-ann~k", loginToken(other))
	if p2 == pres || c.info("PRESENCE", p2) == nil || c.info("PRESENCE", pres) == nil {
		t.Fatal("a second login shares or drops consumers")
	}
}

// #856 (RT-6.43 step 1): since ADR-032 no import makes a person known, so a
// console login writes the person's directory entry as an agent's login does:
// the anchor, then the account index from preferred_username. The same checks:
// the realm role offline_access, and a name another identity holds refused.
func TestAConsoleLoginMakesTheOperatorKnown(t *testing.T) {
	c, _ := personLab(t)
	js, err := jetstream.New(c.nc)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := directory.Open(ctx5(t), js, "", false)
	if err != nil {
		t.Fatal(err)
	}
	c.svc.SetAnchors(directory.Anchors{Store: dir})
	offline := func(m jwt.MapClaims) { m["realm_access"] = map[string]any{"roles": []any{"offline_access"}} }

	seen := len(c.logs.String())
	if _, err := c.operator(c.consoleToken("bob", nil), newHost()); err == nil {
		t.Fatal("connected without offline_access")
	}
	if !strings.Contains(c.logs.String()[seen:], ErrNoOfflineAccess.Error()) {
		t.Fatal("no offline_access refusal in the log")
	}
	if _, _, ok, _ := dir.Identity(ctx5(t), "sub-bob"); ok {
		t.Fatal("a refused login wrote the identity")
	}

	if _, err := c.operator(c.consoleToken("bob", offline), newHost()); err != nil {
		t.Fatalf("bob, never an agent's login: %v", err)
	}
	if id, _, ok, err := dir.Identity(ctx5(t), "sub-bob"); err != nil || !ok || id.Anchor != "bob" {
		t.Fatalf("bob's identity %+v %v %v", id, ok, err)
	}
	if sub, state, err := dir.ResolveName(ctx5(t), "mattermost", "bob"); err != nil || state != directory.NameHeld || sub != "sub-bob" {
		t.Fatalf("bob's name %q %v %v", sub, state, err)
	}

	seen = len(c.logs.String())
	other := func(m jwt.MapClaims) { offline(m); m["sub"] = "sub-other" }
	if _, err := c.operator(c.consoleToken("bob", other), newHost()); err == nil {
		t.Fatal("another identity took bob's name")
	}
	if !strings.Contains(c.logs.String()[seen:], ErrNameHeld.Error()) {
		t.Fatal("no held-name refusal in the log")
	}
}

func TestOperatorsRefused(t *testing.T) {
	c, _ := personLab(t)
	for name, tc := range map[string]struct {
		tok, reason string
	}{
		"the bus's token, bare": {c.realm.Token("ann", nil), ErrRequest.Error()},
		"azp console, aud the bus's": {c.consoleToken("ann", func(m jwt.MapClaims) { m["aud"] = []string{testrealm.Client} }),
			token.ErrAudience.Error()},
		"aud naming both": {c.consoleToken("ann", func(m jwt.MapClaims) { m["aud"] = []string{consoleClient, testrealm.Client} }),
			token.ErrAudience.Error()},
		"not an operator": {c.consoleToken("ann", func(m jwt.MapClaims) { m["groups"] = []string{testrealm.Group} }), ErrNotOperator.Error()},
		"no group claim":  {c.consoleToken("ann", func(m jwt.MapClaims) { delete(m, "groups") }), ErrNotOperator.Error()},
		// ADR-032 point 3: an operator is first one of the bus's members
		"an operator outside the bus's group": {c.consoleToken("ann", func(m jwt.MapClaims) { m["groups"] = []string{operators} }), ErrNotMember.Error()},
		"unbound sub":                         {c.consoleToken("bob", nil), ErrUnbound.Error()},
		"expired":                             {c.consoleToken("ann", func(m jwt.MapClaims) { m["exp"] = time.Now().Add(-time.Hour).Unix() }), token.ErrExpired.Error()},
		"other issuer":                        {c.consoleToken("ann", func(m jwt.MapClaims) { m["iss"] = "https://evil.example/realms/test" }), token.ErrIssuer.Error()},
		"in an agent hello": {func() string {
			raw, _ := jsonMarshal(Hello{Token: c.consoleToken("ann", nil), Home: "home"})
			return string(raw)
		}(), token.ErrAudience.Error()},
	} {
		seen := len(c.logs.String())
		if _, err := c.operator(tc.tok, newHost()); err == nil {
			t.Errorf("%s: connected", name)
		}
		if !strings.Contains(c.logs.String()[seen:], tc.reason) {
			t.Errorf("%s: no %q in the log", name, tc.reason)
		}
	}
	for name := range c.js.ConsumerNames("PRESENCE") {
		if strings.HasPrefix(name, "person-") {
			t.Fatalf("a person's consumer after refusals: %s", name)
		}
	}
}

func TestTheConsolesConfigurationIsChecked(t *testing.T) {
	base := Config{Account: "BUS"}.WithDefaults()
	if base.Console.PersonPrefix != DefaultPersonPrefix || base.check() != nil {
		t.Fatalf("defaults: %+v", base.Console)
	}
	for name, con := range map[string]Console{
		"no operators' group":     {ClientID: "c", PersonPrefix: "person-"},
		"a group without a path":  {ClientID: "c", OperatorGroup: "g", PersonPrefix: "person-"},
		"only the root":           {ClientID: "c", OperatorGroup: "/", PersonPrefix: "person-"},
		"prefix = name prefix":    {ClientID: "c", OperatorGroup: "/g", PersonPrefix: "agent-"},
		"prefix starts the other": {ClientID: "c", OperatorGroup: "/g", PersonPrefix: "a-"},
		"other starts the prefix": {ClientID: "c", OperatorGroup: "/g", PersonPrefix: "agent-p-"},
		"not ending in -":         {ClientID: "c", OperatorGroup: "/g", PersonPrefix: "brid"},
		"a dot":                   {ClientID: "c", OperatorGroup: "/g", PersonPrefix: "p.x-"},
		"more than 64 logins":     {ClientID: "c", OperatorGroup: "/g", PersonPrefix: "person-", MaxLogins: 65},
	} {
		c := base
		c.Console = con.withDefaults()
		switch name {
		case "prefix starts the other":
			c.NamePrefix = "a-b-"
		case "prefix = name prefix", "other starts the prefix":
			c.NamePrefix = "agent-" // a configured one (#274: none by default)
		}
		if c.check() == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	c := base
	c.Console = Console{ClientID: "c", OperatorGroup: "/g", PersonPrefix: "person-"}.withDefaults()
	if err := c.check(); err != nil || c.Console.MaxLogins != DefaultMaxLogins {
		t.Fatal(err)
	}
}

// The login service's JetStream user makes an operator's consumers with the
// rights the README documents (jsmin): PRESENCE's and STATS' consumer API,
// and the notices bucket with its consumer API and the confirmations'
// subscription (RT-6.34).
func TestTheDocumentedMinimalRightsMakeAnOperatorsConsumers(t *testing.T) {
	l := newLabCfg(t, nil, 2800*time.Millisecond, nil)
	errs := make(chan error, 8)
	nc, err := nats.Connect(l.url, nats.UserInfo("jsmin", "pwd"),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { errs <- err }))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	mgr, err := consumers.New(nc, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(l.logs)})
	if err != nil {
		t.Fatal(err)
	}
	if err := mgr.EnsureStreams(ctx5(t)); err != nil {
		t.Fatal(err)
	}
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	var kept *notices.Store
	for range 2 { // made, then found
		if kept, err = notices.Open(ctx5(t), js, slogTo(l.logs)); err != nil {
			t.Fatalf("the notices bucket: %v", err)
		}
	}
	if _, err := kept.Add(ctx5(t), "ann.k", "session", "copied", "", time.Now()); err != nil {
		t.Fatalf("a notice kept: %v", err)
	}
	served, stop := context.WithCancel(context.Background())
	defer stop()
	if err := kept.Serve(served, nc); err != nil {
		t.Fatalf("the confirmations: %v", err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-errs:
		t.Fatalf("the confirmations' subscription: %v", err)
	case <-time.After(300 * time.Millisecond):
	}
	login := loginToken(newHost())
	// the login's record, with the documented publish right
	if err := (NATSAttester{NC: nc, Stream: consumers.PresenceStream}).Publish(ctx5(t),
		consumers.PersonRecordSubject("presence", login), []byte(`{"v":1}`)); err != nil {
		t.Fatalf("the login's record: %v", err)
	}
	for range 2 { // made, then kept
		if err := mgr.EnsurePerson(ctx5(t), "person-ann~k", consumers.Identity{Anchor: "ann.k"}, login, []string{"home"}, 8); err != nil {
			t.Fatalf("EnsurePerson: %v", err)
		}
	}
	if err := mgr.EnsurePerson(ctx5(t), "person-ann~k", consumers.Identity{Anchor: "ann.k"}, login, []string{"home", "lobby"}, 8); err != nil {
		t.Fatalf("EnsurePerson with other channels: %v", err)
	}
	for _, bad := range [][2]string{{"person.x", login}, {"person-x", strings.ToUpper(login)}, {"person-x", login[:26]}, {"person-*", login}} {
		if mgr.EnsurePerson(ctx5(t), bad[0], consumers.Identity{Anchor: "ann.k"}, bad[1], nil, 8) == nil {
			t.Errorf("EnsurePerson(%q, %q) accepted", bad[0], bad[1])
		}
	}
}

// One person holds consumers for at most MaxLogins logins at once: a new one
// above it is refused, a renewal of a held one passes (RT-6.43).
func TestAnOperatorsLoginsAreCapped(t *testing.T) {
	c, _ := personLab(t)
	c.svc.cfg.Console.MaxLogins = 2
	keys := []nkeys.KeyPair{newHost(), newHost()}
	for _, k := range keys {
		if _, err := c.operator(c.consoleToken("ann", nil), k); err != nil {
			t.Fatal(err)
		}
	}
	seen := len(c.logs.String())
	if _, err := c.operator(c.consoleToken("ann", nil), newHost()); err == nil {
		t.Fatal("a third login connected")
	}
	if !strings.Contains(c.logs.String()[seen:], "too many logins") {
		t.Fatal("no reason in the log")
	}
	if _, err := c.operator(c.consoleToken("ann", nil), keys[0]); err != nil {
		t.Fatalf("a renewal: %v", err)
	}
	pres, stats := consumers.PersonConsumerNames("person-ann~k", loginToken(keys[0]))
	if !c.info("PRESENCE", pres).Config.MemoryStorage || !c.info("STATS", stats).Config.MemoryStorage {
		t.Fatal("not in memory")
	}
}

// match is NATS's subject match of a filter (* one token, > the rest).
func match(filter, subject string) bool {
	f, s := strings.Split(filter, "."), strings.Split(subject, ".")
	for i, t := range f {
		switch {
		case t == ">":
			return len(s) > i
		case i >= len(s):
			return false
		case t != "*" && t != s[i]:
			return false
		}
	}
	return len(f) == len(s)
}

// The login's own record (its name and anchor) reaches that login only: no
// other consumer on PRESENCE, an agent's, another person's or another login
// of the same person, filters on it, and it holds what the console shows.
func TestTheLoginsRecordReachesThatLoginOnly(t *testing.T) {
	c, fp := personLab(t)
	fp.anchors["sub-bob"] = "bob"
	c.setup()
	if _, err := c.login("bob", newHost(), Hello{Home: "home"}); err != nil {
		t.Fatalf("an agent: %v", err)
	}
	mine, other, bobs := newHost(), newHost(), newHost()
	a, err := c.operator(c.consoleToken("ann", nil), mine)
	if err != nil {
		t.Fatal(err)
	}
	for _, x := range []struct {
		who string
		key nkeys.KeyPair
	}{{"ann", other}, {"bob", bobs}} {
		if _, err := c.operator(c.consoleToken(x.who, nil), x.key); err != nil {
			t.Fatal(err)
		}
	}
	login := loginToken(mine)
	subject := consumers.PersonRecordSubject("presence", login)
	m, err := c.js.GetLastMsg("PRESENCE", subject)
	if err != nil {
		t.Fatal(err)
	}
	var rec PersonRecord
	if err := json.Unmarshal(m.Data, &rec); err != nil || rec.Name != "person-ann~k" || rec.Anchor != "ann~k" || rec.V != 1 ||
		rec.Exp-rec.IAT != int64(Lifetime.Seconds()) {
		t.Fatalf("record %s: %v", m.Data, err)
	}
	own, _ := consumers.PersonConsumerNames("person-ann~k", login)
	n := 0
	for ci := range c.js.ConsumersInfo("PRESENCE") {
		filters := append(slices.Clone(ci.Config.FilterSubjects), ci.Config.FilterSubject)
		for _, f := range filters {
			if f != "" && match(f, subject) && ci.Name != own {
				t.Errorf("%s filters on another login's record by %s", ci.Name, f)
			}
		}
		n++
	}
	if n < 4 {
		t.Fatalf("only %d consumers looked at", n)
	}
	got := c.listen(a, "deliver.person."+login+".presence")
	deadline := time.After(3 * time.Second)
	for {
		select {
		case m := <-got:
			if m.Subject == subject {
				return
			}
		case <-deadline:
			t.Fatal("the own record not delivered")
		}
	}
}

// noticeState waits for the notices consumer to deliver the record of key and
// returns its state ("" for a delete).
func noticeState(t *testing.T, got chan *nats.Msg, key, want string) {
	t.Helper()
	deadline := time.After(3 * time.Second)
	for {
		select {
		case m := <-got:
			if !strings.HasSuffix(m.Subject, "."+key) {
				continue
			}
			var r notices.Record
			if len(m.Data) > 0 {
				if err := json.Unmarshal(m.Data, &r); err != nil {
					t.Fatal(err)
				}
			}
			if r.State == want {
				return
			}
		case <-deadline:
			t.Fatalf("no %q record of %s delivered", want, key)
		}
	}
}

// RT-6.34, the owner's go of 2026-11-29: a confirmation on another owner's
// subject is refused by NATS itself; the service never sees it and the other
// owner's notice stays open.
func TestAConfirmationOnAnotherOwnersSubjectIsRefusedByNATS(t *testing.T) {
	c, _ := personLab(t)
	key := newHost()
	a, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	bob, err := c.kept.Add(ctx5(t), "bob", "session", "copied", "", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range []string{notices.ConfirmSubject("bob", loginToken(key)), notices.ConfirmSubject("ann~k", loginToken(newHost()))} {
		if err := a.nc.Publish(s, []byte(`{"v":1,"key":"`+bob+`"}`)); err != nil {
			t.Fatal(err)
		}
		if !a.denied(t) {
			t.Fatalf("publish on %s allowed", s)
		}
	}
	got := c.listen(a, "deliver.person."+loginToken(key)+".notices")
	if c.kept.Refused() != 0 {
		t.Fatalf("the service saw %d confirmations", c.kept.Refused())
	}
	select {
	case m := <-got:
		t.Fatalf("ann's login was delivered %s", m.Subject)
	case <-time.After(300 * time.Millisecond):
	}
}

// RT-6.34: a confirmation naming another owner's key on the own subject is
// refused as unknown, counted, and changes nothing.
func TestAConfirmationOfAnotherOwnersKeyIsRefused(t *testing.T) {
	c, _ := personLab(t)
	key := newHost()
	a, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	bob, err := c.kept.Add(ctx5(t), "bob", "session", "copied", "", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	if err := a.nc.Publish(notices.ConfirmSubject("ann~k", loginToken(key)), []byte(`{"v":1,"key":"`+bob+`"}`)); err != nil {
		t.Fatal(err)
	}
	if a.denied(t) {
		t.Fatal("the own subject refused")
	}
	waitFor(t, "the refusal counted", func() bool { return c.kept.Refused() == 1 })
	if !strings.Contains(c.logs.String(), "unknown key") {
		t.Fatalf("no refusal logged: %s", c.logs.String())
	}
	// bob's record is open still
	js, err := jetstream.New(c.nc)
	if err != nil {
		t.Fatal(err)
	}
	kv, err := js.KeyValue(ctx5(t), notices.Bucket)
	if err != nil {
		t.Fatal(err)
	}
	e, err := kv.Get(ctx5(t), notices.AnchorKey("bob")+"."+bob)
	if err != nil {
		t.Fatal(err)
	}
	var r notices.Record
	if err := json.Unmarshal(e.Value(), &r); err != nil || r.State != notices.StateOpen || e.Revision() != 1 {
		t.Fatalf("bob's record %+v (revision %d, %v)", r, e.Revision(), err)
	}
}

// RT-6.34, issue #373: an owner's "Seen" from one console login is gone in
// every login of that owner: each login's own consumer delivers the
// confirmed record.
func TestAConfirmedNoticeIsGoneForEveryLoginOfTheOwner(t *testing.T) {
	c, _ := personLab(t)
	k1, k2 := newHost(), newHost()
	a1, err := c.operator(c.consoleToken("ann", nil), k1)
	if err != nil {
		t.Fatal(err)
	}
	a2, err := c.operator(c.consoleToken("ann", nil), k2)
	if err != nil {
		t.Fatal(err)
	}
	got1 := c.listen(a1, "deliver.person."+loginToken(k1)+".notices")
	got2 := c.listen(a2, "deliver.person."+loginToken(k2)+".notices")
	own, err := c.kept.Add(ctx5(t), "ann.k", "session", "copied", "agent-x", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	noticeState(t, got1, own, notices.StateOpen)
	noticeState(t, got2, own, notices.StateOpen)
	if err := a1.nc.Publish(notices.ConfirmSubject("ann~k", loginToken(k1)), []byte(`{"v":1,"key":"`+own+`"}`)); err != nil {
		t.Fatal(err)
	}
	noticeState(t, got1, own, notices.StateConfirmed)
	noticeState(t, got2, own, notices.StateConfirmed)
	if c.kept.Refused() != 0 {
		t.Fatalf("%d refused", c.kept.Refused())
	}
	// a third login later still gets the confirmed record, not an open one
	k3 := newHost()
	a3, err := c.operator(c.consoleToken("ann", nil), k3)
	if err != nil {
		t.Fatal(err)
	}
	noticeState(t, c.listen(a3, "deliver.person."+loginToken(k3)+".notices"), own, notices.StateConfirmed)
}
