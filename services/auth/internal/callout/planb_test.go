package callout

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// records is what f got, by subject.
func records(t *testing.T, f *fakeAttester) map[string]PlanBRecord {
	t.Helper()
	f.mu.Lock()
	defer f.mu.Unlock()
	out := map[string]PlanBRecord{}
	for _, p := range f.got {
		var r PlanBRecord
		if err := json.Unmarshal(p.body, &r); err != nil {
			t.Fatal(err)
		}
		out[p.subject] = r
	}
	return out
}

// RT-6.39 step 5, ADR-032 point 1: at a credential every granted home gets
// its record, the lobby too, with every piece on (1 to 13 and 15), whatever
// the directory holds; a home not granted gets none.
func TestACredentialWritesThePlanBRecordOfEachGrantedHome(t *testing.T) {
	l := newLab(t)
	f := &fakeAttester{}
	l.svc.SetPlanB(f)
	l.chat.Channels["alice"] = []string{"home", "some", "lobby"}
	if _, err := l.connect("alice", l.realm.Token("alice", nil),
		Hello{Home: "home", Guests: []string{"some", "secret"}, Lobby: true}, nil); err != nil {
		t.Fatal(err)
	}
	got := records(t, f)
	all := []int{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15}
	if len(got) != 3 {
		t.Errorf("records %v", got)
	}
	for _, ch := range []string{"home", "some", "lobby"} {
		r, ok := got["presence.planb."+ch+".v1"]
		if !ok || r.V != 1 || r.Channel != ch || !slices.Equal(r.Pieces, all) {
			t.Errorf("%s: %+v (%v), want %v", ch, r, ok, all)
		}
	}
	if _, ok := got["presence.planb.secret.v1"]; ok {
		t.Error("a home that was not granted got a record")
	}
	f.mu.Lock()
	for _, p := range f.got {
		if p.subject == "presence.planb.home.v1" && string(p.body) != `{"v":1,"channel":"home","pieces":[1,2,3,4,5,6,7,8,9,10,11,12,13,15]}` {
			t.Errorf("body %s", p.body)
		}
	}
	f.mu.Unlock()
}

// An unchanged record is not written again until PlanBRepublish has passed.
func TestAnUnchangedPlanBRecordWaitsForPlanBRepublish(t *testing.T) {
	l := newLab(t)
	f := &fakeAttester{}
	l.svc.SetPlanB(f)
	t0 := time.Unix(1_800_000_000, 0)
	count := func() int { f.mu.Lock(); defer f.mu.Unlock(); return len(f.got) }
	l.svc.publishPlanB(context.Background(), "agent-a", []string{"home"}, t0)
	l.svc.publishPlanB(context.Background(), "agent-b", []string{"home"}, t0.Add(time.Minute))
	if n := count(); n != 1 {
		t.Fatalf("%d writes, want 1", n)
	}
	l.svc.publishPlanB(context.Background(), "agent-a", []string{"home"}, t0.Add(PlanBRepublish))
	if n := count(); n != 2 {
		t.Fatalf("%d writes after PlanBRepublish, want 2", n)
	}
}

// The record is no condition of the credential: a write that fails refuses
// no login and is tried again at the next one.
func TestAFailedPlanBWriteRefusesNoLogin(t *testing.T) {
	l := newLab(t)
	f := &fakeAttester{err: errors.New("no route")}
	l.svc.SetPlanB(f)
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil); err != nil {
		t.Fatalf("refused when the record could not be written: %v", err)
	}
	if !strings.Contains(l.logs.String(), `"event":"plan B record not written"`) {
		t.Errorf("log:\n%s", l.logs.String())
	}
	f.mu.Lock()
	f.err = nil
	f.mu.Unlock()
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil); err != nil {
		t.Fatal(err)
	}
	if r := records(t, f)["presence.planb.home.v1"]; len(r.Pieces) != 14 {
		t.Errorf("not written again: %+v", r)
	}
}

// With the real stream and the minimal JetStream user: the record is stored on
// its subject by the service, and no agent may write it, not even one whose
// owner is called "planb".
func TestOnlyTheServiceWritesAPlanBRecord(t *testing.T) {
	l := newLabCfg(t, nil, 2800*time.Millisecond, nil)
	adm, js := l.admin()
	if r, err := adm.Request("$JS.API.STREAM.CREATE.PRESENCE", []byte(presenceStreamCfg), 3*time.Second); err != nil || strings.Contains(string(r.Data), `"error"`) {
		t.Fatalf("stream PRESENCE: %v", err)
	}
	denied := make(chan error, 4)
	svcNC, err := nats.Connect(l.url, nats.UserInfo("jsmin", "pwd"),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { denied <- err }))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(svcNC.Close)
	l.svc.SetPlanB(NATSPlanB{NC: svcNC})
	l.chat.Users["planb"] = token.User{Username: "planb", AuthKnown: true, AuthService: token.OpenIDService, AuthData: "sub-planb"}
	l.chat.Channels["planb"] = []string{"home"}
	atk, err := l.connect("planb", l.realm.Token("planb", nil), Hello{Home: "home"}, nil)
	if err != nil {
		t.Fatal(err)
	}
	m, err := js.GetLastMsg("PRESENCE", "presence.planb.home.v1")
	if err != nil {
		t.Fatalf("no record: %v", err)
	}
	if string(m.Data) != `{"v":1,"channel":"home","pieces":[1,2,3,4,5,6,7,8,9,10,11,12,13,15]}` {
		t.Errorf("stored %s", m.Data)
	}
	for subj, want := range map[string]bool{
		"presence.planb." + atk.name: false, // its own presence, three tokens
		"presence.planb.home.v1":     true,
		"presence.planb.other.v1":    true,
	} {
		if err := atk.nc.Publish(subj, []byte(`{"v":1,"channel":"home","pieces":[1,2,3,4,5,6,7,8,9,10,11,12,13]}`)); err != nil {
			t.Fatal(err)
		}
		if got := atk.denied(t); got != want {
			t.Errorf("publish %s: denied %v, want %v", subj, got, want)
		}
	}
	if m, err := js.GetLastMsg("PRESENCE", "presence.planb.home.v1"); err != nil || string(m.Data) != `{"v":1,"channel":"home","pieces":[1,2,3,4,5,6,7,8,9,10,11,12,13,15]}` {
		t.Errorf("stored after the forgeries: %s, %v", m.Data, err)
	}
	select {
	case err := <-denied:
		t.Errorf("the service's own user was refused: %v", err)
	default:
	}
}

// One channel whose record cannot be written does not stop the others'.
func TestAFailedPlanBWriteGoesOnWithTheNextChannel(t *testing.T) {
	l := newLab(t)
	f := &fakeAttester{failOn: ".planb.bad."}
	l.svc.SetPlanB(f)
	l.svc.publishPlanB(context.Background(), "agent-a", []string{"bad", "good"}, time.Unix(1_800_000_000, 0))
	got := records(t, f)
	if _, ok := got["presence.planb.good.v1"]; !ok || len(got) != 1 {
		t.Fatalf("records %v", got)
	}
}

// The credential does not wait for plan B's records: a write that hangs
// delays no answer (RT-6.39 step 5), and is written once it goes on.
func TestThePlanBWriteDoesNotDelayTheCredential(t *testing.T) {
	l := newLab(t)
	l.noSettle = true
	b := blockingPub{entered: make(chan struct{}, 8), release: make(chan struct{})}
	l.svc.SetPlanB(b)
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil); err != nil {
		t.Fatalf("refused: %v", err)
	}
	select {
	case <-b.entered: // the write is under way, the login is through
	case <-time.After(5 * time.Second):
		t.Fatal("no record was written")
	}
	close(b.release)
	l.settle()
}

type blockingPub struct{ entered, release chan struct{} }

func (b blockingPub) Publish(ctx context.Context, _ string, _ []byte) error {
	b.entered <- struct{}{}
	select {
	case <-b.release:
	case <-ctx.Done():
	}
	return nil
}
