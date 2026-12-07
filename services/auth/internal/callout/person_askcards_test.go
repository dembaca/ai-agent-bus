package callout

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/notices"
)

// #667, RT-6.43 step 3: the full ask cards. An agent publishes the card of each of its open asks on
// askcards.<home>.<agent>.<ask seq>, in its home alone; a person's login makes one askcards
// consumer on ASKCARDS for exactly the channels its presence consumer reads the ask records
// of, delivered on deliver.person.<login>.askcards, and the credential reads that subject only
// when this login made or checked the consumer (as the goals consumer, RT-6.46 step 4).

// storeCard publishes an ask card on subject as the admin and waits until ASKCARDS holds it.
func storeCard(t *testing.T, admin *nats.Conn, js nats.JetStreamContext, subject string) {
	t.Helper()
	before := uint64(0)
	if si, err := js.StreamInfo(consumers.AskCardsStream); err == nil {
		before = si.State.LastSeq
	}
	if err := admin.Publish(subject, []byte(`{"v":1,"text":"which way?"}`)); err != nil {
		t.Fatal(err)
	}
	_ = admin.Flush()
	waitFor(t, "the card in ASKCARDS", func() bool {
		si, err := js.StreamInfo(consumers.AskCardsStream)
		return err == nil && si.State.LastSeq > before
	})
}

// cardsOfLogin reads what deliver.person.<login>.askcards delivers until it is quiet.
func cardsOfLogin(t *testing.T, a *agent, login string) []string {
	t.Helper()
	sub, err := a.nc.SubscribeSync(consumers.PersonDeliver(login, "askcards"))
	if err != nil {
		t.Fatal(err)
	}
	if a.denied(t) {
		t.Fatal("the person's askcards subject was refused")
	}
	var subjects []string
	for {
		m, err := sub.NextMsg(1500 * time.Millisecond)
		if err != nil {
			return subjects
		}
		subjects = append(subjects, m.Subject)
	}
}

// A person reads the cards of the channels it sees, those it sees by an agent's trust
// included (they are the channels whose ask records its presence consumer reads), and no
// other channel's.
func TestAPersonReadsTheAskCardsOfTheChannelsItSees(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	fp.seeByTrust("trusted-home")
	admin, ajs := c.admin()
	storeCard(t, admin, ajs, "askcards.home.agent-a.17")
	storeCard(t, admin, ajs, "askcards.trusted-home.agent-b.18")
	storeCard(t, admin, ajs, "askcards.elsewhere.agent-c.19")
	key := newHost()
	a, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	login := loginToken(key)
	if got := cardsOfLogin(t, a, login); len(got) != 2 {
		t.Fatalf("%d cards, want those of the two channels the person sees: %v", len(got), got)
	}
	ci := c.info(consumers.AskCardsStream, consumers.PersonAskCardsName("person-ann~k", login))
	if ci == nil || strings.Join(ci.Config.FilterSubjects, " ") != "askcards.home.*.* askcards.trusted-home.*.*" {
		t.Fatalf("the consumer: %+v", ci)
	}
	if !ci.Config.MemoryStorage || ci.Config.DeliverSubject != consumers.PersonDeliver(login, "askcards") ||
		ci.Config.AckPolicy != nats.AckNonePolicy || ci.Config.InactiveThreshold != consumers.PersonInactiveThreshold ||
		ci.Config.Metadata["person"] != "person-ann~k" || ci.Config.Metadata["agent"] != "" {
		t.Fatalf("the consumer's settings: %+v", ci.Config)
	}
	// the presence consumer reads the ask records of the same channels
	pres, _ := consumers.PersonConsumerNames("person-ann~k", login)
	pf := strings.Join(c.info(consumers.PresenceStream, pres).Config.FilterSubjects, " ")
	for _, ch := range []string{"home", "trusted-home"} {
		if !strings.Contains(pf, "presence.ask."+ch+".*") {
			t.Errorf("the presence consumer does not read the ask records of %s: %s", ch, pf)
		}
	}
}

// A person with no channel gets no consumer and may not read the subject; no login may read
// another login's askcards subject; the same login losing its last channel has its stale
// consumer deleted.
func TestAPersonWithNoChannelReadsNoAskCards(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	memberKey := newHost()
	first, err := c.operator(c.consoleToken("ann", nil), memberKey)
	if err != nil {
		t.Fatal(err)
	}
	first.nc.Close()
	name := consumers.PersonAskCardsName("person-ann~k", loginToken(memberKey))
	if c.info(consumers.AskCardsStream, name) == nil {
		t.Fatal("no askcards consumer at the first login")
	}
	fp.see()
	again, err := c.operator(c.consoleToken("ann", nil), memberKey)
	if err != nil {
		t.Fatal(err)
	}
	if c.info(consumers.AskCardsStream, name) != nil {
		t.Fatal("the stale askcards consumer stands")
	}
	if _, err := again.nc.SubscribeSync(consumers.PersonDeliver(loginToken(memberKey), "askcards")); err != nil {
		t.Fatal(err)
	}
	if !again.denied(t) {
		t.Fatal("a person with no channel may read the askcards subject")
	}
	fp.see("home")
	otherKey := newHost()
	other, err := c.operator(c.consoleToken("ann", nil), otherKey)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := other.nc.SubscribeSync(consumers.PersonDeliver(loginToken(memberKey), "askcards")); err != nil {
		t.Fatal(err)
	}
	if !other.denied(t) {
		t.Fatal("a login may read another login's askcards subject")
	}
}

// An askcards consumer of that name that is someone else's refuses the login.
func TestAPersonLoginRefusesAnAskCardsConsumerThatIsSomeoneElses(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	key := newHost()
	cfg := &nats.ConsumerConfig{
		Durable: consumers.PersonAskCardsName("person-ann~k", loginToken(key)), DeliverSubject: "deliver.elsewhere",
		AckPolicy: nats.AckNonePolicy, FilterSubjects: []string{"askcards.home.*.*"},
		Metadata: map[string]string{"person": "person-bob~k"},
	}
	if _, err := c.js.AddConsumer(consumers.AskCardsStream, cfg); err != nil {
		t.Fatal(err)
	}
	if _, err := c.operator(c.consoleToken("ann", nil), key); err == nil {
		t.Fatal("a login connected over an askcards consumer that is another person's")
	}
}

// personAskCardsLab is personLab with the login service's own JetStream user `user`, GOALS
// made and the ASKCARDS stream's starter: the console's path with the ask cards off
// (jsnoaskcards) or without the rights on ASKCARDS's consumers (jsnocardcons).
func personAskCardsLab(t *testing.T, user string) (*cl, *fakePersons, <-chan struct{}) {
	t.Helper()
	l := newLabCfg(t, nil, 2800*time.Millisecond, func(c *Config) {
		c.Console = Console{ClientID: consoleClient, OperatorGroup: operators}.withDefaults()
	})
	c := &cl{lab: l}
	c.nc, c.js = l.admin() // to look at the consumers
	var err error
	if c.mgr, err = consumers.New(l.jsUser(user), consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(l.logs)}); err != nil {
		t.Fatal(err)
	}
	if err := c.mgr.EnsureCoreStreams(ctx5(t)); err != nil {
		t.Fatal(err)
	}
	if err := c.mgr.EnsureGoals(ctx5(t)); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done, err := consumers.AskCardsStarter{M: c.mgr, Log: slogTo(l.logs), Try: 300 * time.Millisecond, Wait: 100 * time.Millisecond}.Start(ctx)
	if err != nil {
		cancel()
		t.Fatalf("the start refused: %v", err)
	}
	t.Cleanup(func() { cancel(); <-done })
	c.mgr.SetNoticesOpen(false)
	l.svc.SetConsumers(c.mgr)
	return c, c.personPath(), done
}

// A login the askcards consumer could not be made for still logs in, with its other
// consumers, and may not read the askcards subject: with the ask cards off (no ASKCARDS
// stream), and with the stream but no right on its consumers.
func TestAPersonLoginWithoutAnAskCardsConsumerIsDeniedTheSubjectAndStillLogsIn(t *testing.T) {
	for _, user := range []string{"jsnoaskcards", "jsnocardcons"} {
		t.Run(user, func(t *testing.T) {
			c, fp, _ := personAskCardsLab(t, user)
			fp.see("home")
			key := newHost()
			a, err := c.operator(c.consoleToken("ann", nil), key)
			if err != nil {
				t.Fatalf("the login: %v", err)
			}
			login := loginToken(key)
			if c.info(consumers.AskCardsStream, consumers.PersonAskCardsName("person-ann~k", login)) != nil {
				t.Fatal("an askcards consumer without the stream or its rights")
			}
			if c.info(consumers.GoalsStream, consumers.PersonGoalsName("person-ann~k", login)) == nil {
				t.Fatal("the goals consumer is missing too")
			}
			if _, err := a.nc.SubscribeSync(consumers.PersonDeliver(login, "askcards")); err != nil {
				t.Fatal(err)
			}
			if !a.denied(t) {
				t.Fatal("the askcards subject is readable without an askcards consumer")
			}
		})
	}
}

// Without the ASKCARDS stream's rights the service starts with the ask cards off, one line
// that names the missing rights, and makes the stream once a reload grants them, without a
// restart; the next login gets its askcards consumer.
func TestTheLoginServiceStartsWithoutTheAskCardsRights(t *testing.T) {
	c, fp, done := personAskCardsLab(t, "jsnoaskcards")
	fp.see("home")
	if c.mgr.AskCardsOn() {
		t.Fatal("the ask cards are on without the ASKCARDS stream")
	}
	time.Sleep(1500 * time.Millisecond) // a few more tries, each at most 300 ms and 100 ms apart
	if n := strings.Count(c.logs.String(), "the ask cards are off"); n != 1 {
		t.Fatalf("%d lines that the ask cards are off, want 1: %s", n, c.logs.String())
	}
	if !strings.Contains(c.logs.String(), "$JS.API.STREAM.CREATE.ASKCARDS") ||
		!strings.Contains(c.logs.String(), "$JS.API.CONSUMER.*.ASKCARDS") {
		t.Fatalf("the line does not name the missing rights: %s", c.logs.String())
	}
	c.grantAskCards()
	waitDone(t, done)
	if !c.mgr.AskCardsOn() || !strings.Contains(c.logs.String(), "the ask cards are on") {
		t.Fatalf("the ask cards are not on: %s", c.logs.String())
	}
	key := newHost()
	if _, err := c.operator(c.consoleToken("ann", nil), key); err != nil {
		t.Fatal(err)
	}
	if c.info(consumers.AskCardsStream, consumers.PersonAskCardsName("person-ann~k", loginToken(key))) == nil {
		t.Fatal("no askcards consumer after the reload")
	}
}

// An unsafe ASKCARDS found at the first try stops the start.
func TestAnUnsafeAskCardsStreamAtTheStartStopsIt(t *testing.T) {
	c, _, log := goalsMgr(t, "jsmin")
	admin, _ := c.admin()
	cfg := strings.Replace(consumers.AskCardsStreamJSON("askcards", 0), `"max_msgs_per_subject":1`, `"max_msgs_per_subject":5`, 1)
	m, err := admin.Request("$JS.API.STREAM.CREATE."+consumers.AskCardsStream, []byte(cfg), 2*time.Second)
	if err != nil || strings.Contains(string(m.Data), `"error"`) {
		t.Fatalf("an unsafe ASKCARDS was not made: %v %s", err, m.Data)
	}
	_, err = consumers.AskCardsStarter{M: c.mgr, Log: log, Try: 300 * time.Millisecond, Wait: 100 * time.Millisecond}.Start(context.Background())
	if !errors.Is(err, consumers.ErrUnsafeStream) {
		t.Fatalf("the start went on with an unsafe ASKCARDS: %v", err)
	}
	if c.mgr.AskCardsOn() {
		t.Fatal("the ask cards are on with an unsafe ASKCARDS")
	}
}

// An agent publishes the cards of its asks in its home alone and under its own name, one
// subject per ask (askcards.<home>.<agent>.<ask seq>), and reads none: a guest channel,
// another agent's name, a deeper subject and a subscription on the cards are refused.
func TestAnAgentPublishesItsOwnAskCardsInItsHomeOnly(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.chat.Channels["alice"] = []string{"home", "secret"}
	a, err := c.login("alice", newHost(), Hello{Home: "home"})
	if err != nil {
		t.Fatal(err)
	}
	_, ajs := c.admin()
	if err := a.nc.Publish("askcards.home."+a.name+".17", []byte(`{"v":1}`)); err != nil {
		t.Fatal(err)
	}
	if a.denied(t) {
		t.Fatal("the agent's own card in its home was refused")
	}
	waitFor(t, "the card in ASKCARDS", func() bool {
		si, err := ajs.StreamInfo(consumers.AskCardsStream)
		return err == nil && si.State.Msgs == 1
	})
	for _, s := range []string{"askcards.secret." + a.name + ".17", "askcards.home.someone-else.17",
		"askcards.home." + a.name + ".17.x", "askcards.home." + a.name} {
		if err := a.nc.Publish(s, []byte(`{"v":1}`)); err != nil {
			t.Fatal(err)
		}
		if !a.denied(t) {
			t.Errorf("published %s", s)
		}
	}
	if _, err := a.nc.SubscribeSync("askcards.>"); err != nil {
		t.Fatal(err)
	}
	if !a.denied(t) {
		t.Error("an agent may read the ask cards")
	}
}

// The emergency brake's sweep removes a held console login's askcards consumer too.
func TestTheBrakeSweepsAConsoleLoginsAskCardsConsumer(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	key := newHost()
	if _, err := c.operator(c.consoleToken("ann", nil), key); err != nil {
		t.Fatal(err)
	}
	name := consumers.PersonAskCardsName("person-ann~k", loginToken(key))
	if c.info(consumers.AskCardsStream, name) == nil {
		t.Fatal("no askcards consumer")
	}
	setBrake(t, c.brake, "ann.k\n")
	if err := c.mgr.SweepBrake(ctx5(t), NewBrake(c.brake, nil)); err != nil {
		t.Fatal(err)
	}
	if c.info(consumers.AskCardsStream, name) != nil {
		t.Fatal("the held login's askcards consumer stayed")
	}
}

// The ask cards' prefix (CB_AUTH_ASKCARDS_PREFIX) defaults to askcards and must be a plain
// token apart from every other prefix: an agent's right there would otherwise be one on
// another kind of subject.
func TestTheAskCardsPrefixIsChecked(t *testing.T) {
	ok := Config{Account: "BUS"}.WithDefaults()
	if ok.Subjects.AskCards != consumers.DefaultAskCardsPrefix {
		t.Fatalf("askcards default %q", ok.Subjects.AskCards)
	}
	if err := ok.check(); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"bus", "presence", "stats", "req", "goals", DeliverPrefix, inboxPrefix, notices.ConfirmRoot, "a.b", "a*"} {
		c := ok
		c.Subjects.AskCards = bad
		if err := c.check(); err == nil {
			t.Errorf("askcards prefix %q accepted", bad)
		}
	}
	c := ok
	c.Subjects.Goals, c.Subjects.AskCards = "gl", "gl"
	if err := c.check(); err == nil {
		t.Error("an askcards prefix equal to a configured goals prefix accepted")
	}
}
