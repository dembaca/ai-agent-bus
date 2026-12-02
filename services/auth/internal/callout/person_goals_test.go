package callout

import (
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/auth/internal/consumers"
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
