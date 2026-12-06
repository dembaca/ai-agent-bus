package callout

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
)

// RT-6.46 step 4, decision 9 (0.108.0): a person's login makes one goals consumer on GOALS for
// the channels it is a member of and nothing wider, delivered on
// deliver.person.<login>.goals; the credential reads that subject only when this login made or
// checked the consumer. The bridge stays the one writer: no person publishes on the goals subject.

func goalsOfLogin(t *testing.T, a *agent, login string) []string {
	t.Helper()
	sub, err := a.nc.SubscribeSync(consumers.PersonDeliver(login, "goals"))
	if err != nil {
		t.Fatal(err)
	}
	if a.denied(t) {
		t.Fatal("the person's goals subject was refused")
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

func TestAPersonReadsTheGoalRecordsOfTheirChannelsOnly(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	admin, ajs := c.admin()
	storeGoal(t, admin, ajs, "goals.home.v1")
	storeGoal(t, admin, ajs, "goals.elsewhere.v1")
	key := newHost()
	a, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	login := loginToken(key)
	got := goalsOfLogin(t, a, login)
	if len(got) != 1 {
		t.Fatalf("%d records, want the one of the channel the person is a member of: %v", len(got), got)
	}
	ci := c.info("GOALS", consumers.PersonGoalsName("person-ann~k", login))
	if ci == nil || len(ci.Config.FilterSubjects) != 1 || ci.Config.FilterSubjects[0] != "goals.home.v1" {
		t.Fatalf("the consumer: %+v", ci)
	}
	if !ci.Config.MemoryStorage || ci.Config.DeliverSubject != consumers.PersonDeliver(login, "goals") {
		t.Fatalf("the consumer is not in memory or delivers elsewhere: %+v", ci.Config)
	}
}

// A person who left a channel loses its record at the next login: the filter changed, so the
// consumer is made anew and delivers only what the person may still see.
func TestAPersonWhoLeftAChannelLosesItsRecordAtTheNextLogin(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home", "other")
	admin, ajs := c.admin()
	storeGoal(t, admin, ajs, "goals.home.v1")
	storeGoal(t, admin, ajs, "goals.other.v1")
	key := newHost()
	first, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	login := loginToken(key)
	if got := goalsOfLogin(t, first, login); len(got) != 2 {
		t.Fatalf("%d records before leaving, want 2: %v", len(got), got)
	}
	first.nc.Close()
	fp.see("home") // the person left `other`
	second, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	if got := goalsOfLogin(t, second, login); len(got) != 1 {
		t.Fatalf("%d records after leaving, want only the one of `home`: %v", len(got), got)
	}
}

// A person with no channel gets no consumer (one without a filter would read every home) and
// its credential may not read the subject; a second person's login cannot read another login's
// goals subject either.
func TestAPersonWithNoChannelReadsNoGoalsAndNoOneReadsAnothersSubject(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	admin, ajs := c.admin()
	storeGoal(t, admin, ajs, "goals.home.v1")
	memberKey := newHost()
	if _, err := c.operator(c.consoleToken("ann", nil), memberKey); err != nil {
		t.Fatal(err)
	}
	fp.see() // the same person, now a member of nothing, on another login
	otherKey := newHost()
	other, err := c.operator(c.consoleToken("ann", nil), otherKey)
	if err != nil {
		t.Fatal(err)
	}
	if ci := c.info("GOALS", consumers.PersonGoalsName("person-ann~k", loginToken(otherKey))); ci != nil {
		t.Fatalf("a consumer without a channel: %+v", ci)
	}
	if _, err := other.nc.SubscribeSync(consumers.PersonDeliver(loginToken(otherKey), "goals")); err != nil {
		t.Fatal(err)
	}
	if !other.denied(t) {
		t.Fatal("a login that made no goals consumer may read its goals subject")
	}
	if _, err := other.nc.SubscribeSync(consumers.PersonDeliver(loginToken(memberKey), "goals")); err != nil {
		t.Fatal(err)
	}
	if !other.denied(t) {
		t.Fatal("a login may read another login's goals subject")
	}
}

// Decision 9: a channel the person sees only because an agent there trusts them is visible
// (the presence reads it) but its goal records are not read: no filter for it.
func TestAPersonGetsNoGoalsFilterForAChannelItSeesOnlyByTrust(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	fp.seeByTrust("trusted-home")
	admin, ajs := c.admin()
	storeGoal(t, admin, ajs, "goals.home.v1")
	storeGoal(t, admin, ajs, "goals.trusted-home.v1")
	key := newHost()
	a, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	login := loginToken(key)
	if got := goalsOfLogin(t, a, login); len(got) != 1 {
		t.Fatalf("%d records, want only the one of `home`: %v", len(got), got)
	}
	ci := c.info("GOALS", consumers.PersonGoalsName("person-ann~k", login))
	if ci == nil || len(ci.Config.FilterSubjects) != 1 || ci.Config.FilterSubjects[0] != "goals.home.v1" {
		t.Fatalf("the consumer: %+v", ci)
	}
	// the presence consumer still reads the trusting agent's channel, as today
	pres, _ := consumers.PersonConsumerNames("person-ann~k", login)
	pi := c.info("PRESENCE", pres)
	found := false
	for _, f := range pi.Config.FilterSubjects {
		found = found || strings.Contains(f, ".trusted-home.")
	}
	if !found {
		t.Fatalf("the presence consumer lost the trusted channel: %v", pi.Config.FilterSubjects)
	}
}

// No person publishes on the goals subject: the credential's publish allow list names the
// confirmation subject and the answers only.
func TestAPersonCannotPublishAGoalRecord(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	a, err := c.operator(c.consoleToken("ann", nil), newHost())
	if err != nil {
		t.Fatal(err)
	}
	if err := a.nc.Publish("goals.home.v1", []byte(`{"v":1}`)); err != nil {
		t.Fatal(err)
	}
	if !a.denied(t) {
		t.Fatal("a person published on the goals subject")
	}
}

// personGoalsLab is personLab with the login service's own JetStream user `user` (one of the
// lab's limited ones), the GOALS stream's starter and no notices bucket: the console's path with
// the goal records off (jsnogoals) or without the rights on GOALS's consumers (jsnogoalcons).
func personGoalsLab(t *testing.T, user string) (*cl, *fakePersons, *consumers.Manager) {
	t.Helper()
	l := newLabCfg(t, nil, 2800*time.Millisecond, func(c *Config) {
		c.Console = Console{ClientID: consoleClient, OperatorGroup: operators}.withDefaults()
	})
	c := &cl{lab: l}
	c.nc, c.js = l.admin() // to look at the consumers
	jsnc := l.jsUser(user)
	var err error
	if c.mgr, err = consumers.New(jsnc, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(l.logs)}); err != nil {
		t.Fatal(err)
	}
	if err := c.mgr.EnsureCoreStreams(ctx5(t)); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done, err := consumers.GoalsStarter{M: c.mgr, Log: slogTo(l.logs), Try: 300 * time.Millisecond, Wait: 100 * time.Millisecond}.Start(ctx)
	if err != nil {
		cancel()
		t.Fatalf("the start refused: %v", err)
	}
	t.Cleanup(func() { cancel(); <-done })
	c.mgr.SetNoticesOpen(false)
	l.svc.SetConsumers(c.mgr)
	return c, c.personPath(), c.mgr
}

// Decision 9, RT-6.46 step 4: a login the goals consumer could not be made for still logs in,
// with the other consumers, and may not read the goals subject — with the goal records off (no
// GOALS stream), and with the stream but no right on its consumers.
func TestAPersonLoginWithoutAGoalsConsumerIsDeniedTheSubjectAndStillLogsIn(t *testing.T) {
	for _, user := range []string{"jsnogoals", "jsnogoalcons"} {
		t.Run(user, func(t *testing.T) {
			c, fp, _ := personGoalsLab(t, user)
			fp.see("home")
			key := newHost()
			a, err := c.operator(c.consoleToken("ann", nil), key)
			if err != nil {
				t.Fatalf("the login: %v", err)
			}
			login := loginToken(key)
			if c.info("GOALS", consumers.PersonGoalsName("person-ann~k", login)) != nil {
				t.Fatal("a goals consumer without the stream or its rights")
			}
			pres, _ := consumers.PersonConsumerNames("person-ann~k", login)
			if c.info("PRESENCE", pres) == nil {
				t.Fatal("the presence consumer is missing too")
			}
			if _, err := a.nc.SubscribeSync(consumers.PersonDeliver(login, "goals")); err != nil {
				t.Fatal(err)
			}
			if !a.denied(t) {
				t.Fatal("the goals subject is readable without a goals consumer")
			}
		})
	}
}

// A goals consumer of that name that is someone else's refuses the login (it is no deny).
func TestAPersonLoginRefusesAGoalsConsumerThatIsSomeoneElses(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	key := newHost()
	login := loginToken(key)
	cfg := &nats.ConsumerConfig{
		Durable: consumers.PersonGoalsName("person-ann~k", login), DeliverSubject: "deliver.elsewhere",
		AckPolicy: nats.AckNonePolicy, FilterSubjects: []string{"goals.home.v1"},
		Metadata: map[string]string{"person": "person-bob~k"},
	}
	if _, err := c.js.AddConsumer("GOALS", cfg); err != nil {
		t.Fatal(err)
	}
	if _, err := c.operator(c.consoleToken("ann", nil), key); err == nil {
		t.Fatal("a login connected over a goals consumer that is another person's")
	}
}

// The same login loses its last channel: the credential is denied the subject, and the stale
// consumer is deleted, so an older credential still connected stops receiving the old homes.
func TestAPersonWhoLosesTheLastChannelIsDeniedAndTheStaleConsumerGoes(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	key := newHost()
	login := loginToken(key)
	first, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	first.nc.Close()
	name := consumers.PersonGoalsName("person-ann~k", login)
	if c.info("GOALS", name) == nil {
		t.Fatal("no goals consumer at the first login")
	}
	fp.see()
	second, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	if c.info("GOALS", name) != nil {
		t.Fatal("the stale goals consumer stands")
	}
	if _, err := second.nc.SubscribeSync(consumers.PersonDeliver(login, "goals")); err != nil {
		t.Fatal(err)
	}
	if !second.denied(t) {
		t.Fatal("a person with no channel may read the goals subject")
	}
}

// A Consumers that does not offer EnsurePersonGoals gives no login the goals.
type noGoalsConsumers struct{ m *consumers.Manager }

func (n noGoalsConsumers) ReconcileGoals(ctx context.Context, agent, owner string, id consumers.Identity, channels []string, home string, since map[string]uint64) (bool, error) {
	return n.m.ReconcileGoals(ctx, agent, owner, id, channels, home, since)
}

func (n noGoalsConsumers) EnsurePerson(ctx context.Context, person string, id consumers.Identity, login string, channels []string, maxLogins int) error {
	return n.m.EnsurePerson(ctx, person, id, login, channels, maxLogins)
}

func TestAConsumersWithoutTheGoalsMethodGivesNoPersonTheGoals(t *testing.T) {
	c, fp := personLab(t)
	fp.see("home")
	c.svc.SetConsumers(noGoalsConsumers{c.mgr})
	key := newHost()
	a, err := c.operator(c.consoleToken("ann", nil), key)
	if err != nil {
		t.Fatal(err)
	}
	login := loginToken(key)
	if _, err := a.nc.SubscribeSync(consumers.PersonDeliver(login, "goals")); err != nil {
		t.Fatal(err)
	}
	if !a.denied(t) {
		t.Fatal("the goals subject is readable without the method")
	}
}
