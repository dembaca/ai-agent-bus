package callout

// Answering asks from the operator console (issue 285, the owner's go of
// 2026-11-29, ask n1:ai-agent-bus-dev:2341; RT-6.42 step 14, RT-6.43): a
// person's credential publishes <bus>.ans.<home>.<own anchor>, only in the
// homes where an agent that is the person's or trusts the person directly
// asks, by the trust index the login service writes, through the real
// server.

import (
	"encoding/base64"
	"errors"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	natsjwt "github.com/nats-io/jwt/v2"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nkeys"

	"github.com/dembaca/ai-agent-bus/services/auth/internal/consumers"
	"github.com/dembaca/ai-agent-bus/services/auth/internal/directory"
	"github.com/dembaca/ai-agent-bus/services/auth/internal/notices"
)

// answerLab is personLab with the real directory behind the console's path:
// ann (anchor ann.k) is bound; the channel "open" is public; bob's agent
// (home bobhome, guest guestx) trusts ann; cat's agent (home cathome) trusts
// nobody.
func answerLab(t *testing.T) (*cl, *directory.Store) {
	t.Helper()
	c, _ := personLab(t)
	dnc, err := nats.Connect(c.url, nats.UserInfo("admin", "pwd"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(dnc.Close)
	js, err := jetstream.New(dnc)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := directory.Open(ctx5(t), js, "", false)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := dir.Login(ctx5(t), "sub-ann", "ann.k", "ann.k"); err != nil {
		t.Fatal(err)
	}
	if _, err := dir.PutChannel(ctx5(t), directory.Channel{Name: "open", Owner: "sub-x", Public: true}, 0); err != nil {
		t.Fatal(err)
	}
	exp := time.Now().Add(Lifetime).Unix()
	for _, r := range []directory.AgentTrust{
		{Agent: "agent-bob1", Owner: "bob.k", Trusted: []string{"ann.k"}, Channels: []string{"bobhome", "guestx"}, Home: "bobhome", Exp: exp},
		{Agent: "agent-cat1", Owner: "cat.k", Channels: []string{"cathome"}, Home: "cathome", Exp: exp},
	} {
		if err := dir.PutAgentTrust(ctx5(t), r); err != nil {
			t.Fatal(err)
		}
	}
	c.svc.SetPersons(c.svc.personHooks().verifier, directory.Persons{Store: dir, Log: slogTo(c.logs)})
	return c, dir
}

// published says whether the person's publish on subject was taken: no
// permissions violation, and the BUS stream holds it.
func (c *cl) published(t *testing.T, a *agent, subject string, body []byte) bool {
	t.Helper()
	before := c.last("BUS")
	if err := a.nc.Publish(subject, body); err != nil {
		t.Fatal(err)
	}
	if a.denied(t) {
		return false
	}
	m, err := c.js.GetLastMsg("BUS", subject)
	if err != nil || m.Sequence <= before || string(m.Data) != string(body) {
		t.Fatalf("%s: not denied, but not in BUS either (%v)", subject, err)
	}
	return true
}

func answerBody(pad int) []byte {
	b := `{"v":1,"kind":"answer","ask":7,"choice":"go","card":"` + strings.Repeat("a", 64) + `","name":"Ann"}`
	return []byte(b + strings.Repeat(" ", pad))
}

func TestAPersonAnswersOnlyUnderTheirOwnAnchorInATrustingHome(t *testing.T) {
	c, _ := answerLab(t)
	key := newHost()
	a, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	if !c.published(t, a, "bus.ans.bobhome.ann~k", answerBody(0)) {
		t.Fatal("the answer in the trusting agent's home was refused")
	}
	for _, s := range []string{
		"bus.ans.bobhome.bob~k",   // another anchor
		"bus.ans.bobhome.ann",     // a prefix of the own anchor
		"bus.ans.cathome.ann~k",   // a home whose agent does not trust ann
		"bus.ans.open.ann~k",      // a public channel nobody's agent asks ann in
		"bus.ans.guestx.ann~k",    // a guest channel of the trusting agent, not its home
		"bus.ans.lobby.ann~k",     // no record names it
		"bus.ans.bobhome.ann~k.x", // a token more
		"bus.hu.bobhome.ann~k",    // the bridge's people subject
		"bus.ch.bobhome.ann~k",    // an agent's post subject
		"bus.hu.dm.agent-bob1.ann~k",
	} {
		if c.published(t, a, s, answerBody(0)) {
			t.Errorf("publish %s allowed", s)
		}
	}
	// The credential itself: the confirmation and the one answer subject,
	// exact, no wildcard; the payload limit an answer needs.
	uc := c.personClaims(t, key)
	login := loginToken(key)
	if !slices.Equal(uc.Permissions.Pub.Allow, natsjwt.StringList{"notice.confirm.ann~k." + login, "bus.ans.bobhome.ann~k"}) ||
		len(uc.Permissions.Pub.Deny) != 0 || uc.Limits.Payload != MaxAnswer || MaxAnswer != 1024 {
		t.Fatalf("permissions %+v, payload %d", uc.Permissions.Pub, uc.Limits.Payload)
	}
}

// The payload limit (RISK-14): an answer of exactly MaxAnswer bytes is
// taken; one byte more is refused by the client, and written past the client
// it closes the login before anyone reads it.
func TestAnAnswerOverTheLimitClosesTheLogin(t *testing.T) {
	c, _ := answerLab(t)
	key := newHost()
	pub, _ := key.PublicKey()
	d := &rawDialer{}
	nc, err := nats.Connect(c.url, nats.Nkey(pub, key.Sign), nats.Token(c.consoleToken("ann", nil)),
		nats.SetCustomDialer(d), nats.MaxReconnects(0))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	a := &agent{name: "person-ann~k", nc: nc, errs: make(chan error, 16)}
	waitFor(t, "the server's payload limit told to the login", func() bool { return nc.MaxPayload() == MaxAnswer })
	const subject = "bus.ans.bobhome.ann~k"
	full := answerBody(MaxAnswer - len(answerBody(0)))
	if len(full) != MaxAnswer || !c.published(t, a, subject, full) {
		t.Fatalf("an answer of %d bytes was refused", len(full))
	}
	before := c.last("BUS")
	over := append(full, ' ')
	if err := nc.Publish(subject, over); !errors.Is(err, nats.ErrMaxPayload) {
		t.Fatalf("the client sent %d bytes: %v", len(over), err)
	}
	if _, err := d.conn.Write([]byte("PUB " + subject + " " + strconv.Itoa(len(over)) + "\r\n" + string(over) + "\r\n")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the login closed for its payload", nc.IsClosed)
	if err := nc.LastError(); err == nil || !strings.Contains(strings.ToLower(err.Error()), "maximum payload") {
		t.Fatalf("closed with %v", err)
	}
	time.Sleep(200 * time.Millisecond)
	if after := c.last("BUS"); after != before {
		t.Fatalf("BUS took %d messages after the refused one", after-before)
	}
}

// The right follows the trust index at every renewal: a trust the agent's
// host dropped, a record that expired, and a newly trusting agent show in
// the person's next credential.
func TestTheAnswerRightFollowsTheTrustIndexAtRenewal(t *testing.T) {
	c, dir := answerLab(t)
	key := newHost()
	login := func() *agent {
		t.Helper()
		a, err := c.operator(c.consoleToken("ann", nil), key)
		if err != nil {
			t.Fatal(err)
		}
		return a
	}
	a := login()
	if !c.published(t, a, "bus.ans.bobhome.ann~k", answerBody(0)) || c.published(t, a, "bus.ans.cathome.ann~k", answerBody(0)) {
		t.Fatal("before the change")
	}
	exp := time.Now().Add(Lifetime).Unix()
	// bob's host drops ann; cat's agent now trusts her
	for _, r := range []directory.AgentTrust{
		{Agent: "agent-bob1", Owner: "bob.k", Channels: []string{"bobhome", "guestx"}, Home: "bobhome", Exp: exp},
		{Agent: "agent-cat1", Owner: "cat.k", Trusted: []string{"ann.k"}, Channels: []string{"cathome"}, Home: "cathome", Exp: exp},
	} {
		if err := dir.PutAgentTrust(ctx5(t), r); err != nil {
			t.Fatal(err)
		}
	}
	// the next credential (a renewal) has the changed rights
	a = login()
	if c.published(t, a, "bus.ans.bobhome.ann~k", answerBody(0)) || !c.published(t, a, "bus.ans.cathome.ann~k", answerBody(0)) {
		t.Fatal("after the renewal")
	}
	// cat's record expires: nothing left
	if err := dir.PutAgentTrust(ctx5(t), directory.AgentTrust{Agent: "agent-cat1", Owner: "cat.k", Trusted: []string{"ann.k"},
		Channels: []string{"cathome"}, Home: "cathome", Exp: time.Now().Add(-time.Second).Unix()}); err != nil {
		t.Fatal(err)
	}
	a = login()
	if c.published(t, a, "bus.ans.cathome.ann~k", answerBody(0)) {
		t.Fatal("an expired record still opens its home")
	}
	if uc := c.personClaims(t, key); !slices.Equal(uc.Permissions.Pub.Allow, natsjwt.StringList{notices.ConfirmSubject("ann~k", loginToken(key))}) {
		t.Fatalf("permissions %+v", uc.Permissions.Pub)
	}
	// The person's own agent's home opens too (owner, not only trusted).
	if err := dir.PutAgentTrust(ctx5(t), directory.AgentTrust{Agent: "agent-ann1", Owner: "ann.k", Channels: []string{"annhome"},
		Home: "annhome", Exp: exp}); err != nil {
		t.Fatal(err)
	}
	a = login()
	if !c.published(t, a, "bus.ans.annhome.ann~k", answerBody(0)) {
		t.Fatal("the own agent's home refused")
	}
}

// End to end: ann's answer from her console credential reaches the people
// deliver subject of the trusting agent's home, under its own subject.
func TestAConsoleAnswerReachesTheTrustingAgentsPeopleConsumer(t *testing.T) {
	c, dir := answerLab(t)
	c.setup() // bob is a member of home
	bob, err := c.login("bob", newHost(), Hello{Home: "home"})
	if err != nil {
		t.Fatal(err)
	}
	if err := dir.PutAgentTrust(ctx5(t), directory.AgentTrust{Agent: bob.name, Owner: "bob", Trusted: []string{"ann.k"},
		Channels: []string{"home"}, Home: "home", Exp: time.Now().Add(Lifetime).Unix()}); err != nil {
		t.Fatal(err)
	}
	in := c.listen(bob, "deliver."+bob.name+".hu.home")
	a, err := c.operator(c.consoleToken("ann", nil), newHost())
	if err != nil {
		t.Fatal(err)
	}
	if !c.published(t, a, "bus.ans.home.ann~k", answerBody(0)) {
		t.Fatal("the answer was refused")
	}
	got := take(in, time.Second)
	if len(got) != 1 || got[0].Subject != "bus.ans.home.ann~k" || string(got[0].Data) != string(answerBody(0)) {
		t.Fatalf("delivered %v", got)
	}
}

// personClaims issues a credential for ann's login key as the server's
// callout request asks for it, and returns its claims.
func (c *cl) personClaims(t *testing.T, key nkeys.KeyPair) *natsjwt.UserClaims {
	t.Helper()
	now := time.Now()
	srv, _ := nkeys.CreateServer()
	pub, _ := key.PublicKey()
	nonce := "nonce-answer"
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
	return uc
}

// Through real agent logins and the trust index the login service writes
// itself: ann's right is on the trusting agent's home alone, never on its
// guest channel, and never on the lobby, which no record holds, also when
// a hello names it as its home.
func TestARealAgentLoginGivesTheRightOnItsHomeOnly(t *testing.T) {
	c, dir := answerLab(t)
	c.setup()                                                        // bob is a member of home and secret
	c.chat.Channels["bob"] = append(c.chat.Channels["bob"], "lobby") // and of the lobby, so it is granted
	c.svc.SetTrust(trustMap{"ann": "ann.k"})
	ix := &directory.TrustIndex{Store: dir, Log: slogTo(c.logs)}
	c.svc.SetTrustIndex(ix)
	if _, err := c.login("bob", newHost(), Hello{Home: "home", Guests: []string{"secret"}, Lobby: true, Trusted: []string{"ann"}}); err != nil {
		t.Fatal(err)
	}
	lobbyAgent, err := c.login("bob", newHost(), Hello{Home: "lobby", Lobby: true, Trusted: []string{"ann"}})
	if err != nil {
		t.Fatal(err)
	}
	homes, err := (directory.Persons{Store: dir}).Answerable(ctx5(t), "sub-ann")
	if err != nil || !slices.Equal(homes, []string{"bobhome", "home"}) {
		t.Fatalf("ann answers in %v (%v); the lobby agent %s", homes, err, lobbyAgent.name)
	}
	a, err := c.operator(c.consoleToken("ann", nil), newHost())
	if err != nil {
		t.Fatal(err)
	}
	if !c.published(t, a, "bus.ans.home.ann~k", answerBody(0)) {
		t.Fatal("the trusting agent's home refused")
	}
	for _, s := range []string{"bus.ans.secret.ann~k", "bus.ans.lobby.ann~k"} {
		if c.published(t, a, s, answerBody(0)) {
			t.Errorf("publish %s allowed", s)
		}
	}
}

// A connection keeps the rights of the credential it was given: after bob's
// host drops ann, her open connection may still answer in bobhome until its
// credential's 15 minutes end (NATS closes it at the JWT's exp, which
// TestAnOperatorsCredentialReadsOnlyAndLivesFifteenMinutes pins), while her
// next credential has no such right. The expiry itself is not waited for
// here: Lifetime is a constant 15 minutes.
func TestAnOpenConnectionKeepsItsRightUntilItsCredentialEnds(t *testing.T) {
	c, dir := answerLab(t)
	key := newHost()
	old, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	if err := dir.PutAgentTrust(ctx5(t), directory.AgentTrust{Agent: "agent-bob1", Owner: "bob.k",
		Channels: []string{"bobhome"}, Home: "bobhome", Exp: time.Now().Add(Lifetime).Unix()}); err != nil {
		t.Fatal(err)
	}
	renewed, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	if c.published(t, renewed, "bus.ans.bobhome.ann~k", answerBody(0)) {
		t.Fatal("the renewed credential still answers in bobhome")
	}
	if !c.published(t, old, "bus.ans.bobhome.ann~k", answerBody(0)) {
		t.Fatal("the open connection lost its right before its credential ended")
	}
}

// The upgrade (L3 of the review of #285): an agent's people consumer made
// by a release before the <bus>.ans filter is updated in place at the next
// login, so it keeps its position: a person's post published while nobody
// listened is still delivered.
func TestAnOlderPeopleConsumerGetsTheFilterInPlace(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	host := newHost()
	pub, _ := host.PublicKey()
	agent := DefaultNamePrefix + name("bob", pub, "")
	durable := agent + "_hu_home"
	if _, err := c.js.AddConsumer("BUS", &nats.ConsumerConfig{Durable: durable, DeliverSubject: "deliver." + agent + ".hu.home",
		AckPolicy: nats.AckNonePolicy, DeliverPolicy: nats.DeliverNewPolicy, InactiveThreshold: consumers.DefaultInactiveThreshold,
		FilterSubject: "bus.hu.home.*", Metadata: map[string]string{"agent": agent, "owner": "bob"}}); err != nil {
		t.Fatal(err)
	}
	before := c.info("BUS", durable).Created
	c.publish("bus.hu.home.alice", "while nobody listened")
	bob, err := c.login("bob", host, Hello{Home: "home"})
	if err != nil {
		t.Fatal(err)
	}
	ci := c.info("BUS", durable)
	if ci == nil || !ci.Created.Equal(before) ||
		!slices.Equal(filtersOfInfo(ci)[:2], []string{"bus.hu.home.*", "bus.ans.home.*"}) {
		t.Fatalf("consumer %+v (made %v, before %v)", ci, ci.Created, before)
	}
	if !strings.Contains(c.logs.String(), "filters updated") {
		t.Errorf("no update in the log: %s", c.logs.String())
	}
	got := take(c.listen(bob, "deliver."+agent+".hu.home"), time.Second)
	if len(got) != 1 || string(got[0].Data) != "while nobody listened" {
		t.Fatalf("delivered %v", got)
	}
}
