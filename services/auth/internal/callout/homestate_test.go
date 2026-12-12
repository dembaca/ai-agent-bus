package callout

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

// RT-6.50 step 8: a halted or retired home is granted to no one, so beside the
// channel record, and after it, the credential writes the agent's home state
// record `<presence>.homestate.<agent>.v1`: of the channels the hello asked
// for, those the person would read that are closed, in the order asked, with
// who closed them and why. A closed channel the person is no member of is not
// named, a credential with no closed home writes none, and no agent may
// publish it.
func TestTheCredentialNamesTheClosedHomesItDidNotGrant(t *testing.T) {
	l := newLab(t)
	nc, _ := l.admin()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := directory.Open(ctx5(t), js, "", false)
	if err != nil {
		t.Fatal(err)
	}
	f := &fakeAttester{}
	l.svc.SetAttester(f)
	l.svc.SetAnchors(directory.Anchors{Store: dir})
	l.svc.channels = directory.Channels{Store: dir}
	if _, err := dir.Login(ctx5(t), "sub-alice", "alice", "alice"); err != nil {
		t.Fatal(err)
	}
	at := time.Date(2026, 12, 9, 18, 0, 0, 0, time.UTC)
	for _, c := range []directory.Channel{
		{Name: "home", Members: []string{"sub-alice"}, Halt: &directory.Halt{By: "sub-alice", At: at, Why: "maintenance"}},
		{Name: "guest1", Members: []string{"sub-alice"}},
		{Name: "gone", Public: true, Halt: &directory.Halt{By: "x", Why: "old"}, Retired: &directory.Retired{By: "sub-admin", Admin: true, At: at}},
		{Name: "secret", Members: []string{"someone-else"}, Halt: &directory.Halt{By: "someone-else", Why: "not for alice"}},
	} {
		if _, err := dir.PutChannel(ctx5(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	if err := dir.MarkImported(ctx5(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	a, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home", Guests: []string{"guest1", "gone", "secret"}}, nil)
	if err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	got := append([]published(nil), f.got...)
	f.mu.Unlock()
	chanAt, stateAt := -1, -1
	var rec HomeStateRecord
	for i, p := range got {
		switch {
		case strings.Contains(p.subject, ".directory."):
			chanAt = i
		case strings.Contains(p.subject, ".homestate."):
			stateAt = i
			if err := json.Unmarshal(p.body, &rec); err != nil {
				t.Fatal(err)
			}
			if want := "presence.homestate." + rec.Agent + ".v1"; p.subject != want || rec.Agent != a.name {
				t.Fatalf("subject %q for agent %q, want %q", p.subject, rec.Agent, want)
			}
		}
	}
	if chanAt < 0 || stateAt < chanAt {
		t.Fatalf("the home state record is not written after the channel record (%d, %d)", chanAt, stateAt)
	}
	want := []HomeState{
		{Channel: "home", State: "halted", By: "owner", Why: "maintenance", At: at.Unix()},
		{Channel: "gone", State: "retired", By: "admin", Why: "", At: at.Unix()},
	}
	if rec.V != 1 || len(rec.Homes) != len(want) || rec.Exp-rec.IAT != int64(Lifetime/time.Second) {
		t.Fatalf("record %+v", rec)
	}
	for i := range want {
		if rec.Homes[i] != want[i] {
			t.Fatalf("home %d: %+v, want %+v", i, rec.Homes[i], want[i])
		}
	}
	for _, s := range []string{"presence.homestate." + a.name + ".v1", "presence.home.home.v1"} {
		if err := a.nc.Publish(s, []byte("{}")); err != nil || !a.denied(t) {
			t.Fatalf("an agent may publish %s (%v)", s, err)
		}
	}

	// Nothing closed among those asked: no record.
	f.mu.Lock()
	f.got = nil
	f.mu.Unlock()
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "guest1", Guests: []string{"secret"}}, nil); err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, p := range f.got {
		if strings.Contains(p.subject, ".homestate.") {
			t.Fatalf("a home state record without a closed home: %s", p.body)
		}
	}
}

// A home state record that cannot be published is a warning: the login stands.
func TestAFailedHomeStatePublishIsAWarningNotARefusedLogin(t *testing.T) {
	l := newLab(t)
	nc, _ := l.admin()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := directory.Open(ctx5(t), js, "", false)
	if err != nil {
		t.Fatal(err)
	}
	l.svc.SetAttester(&fakeAttester{failOn: ".homestate."})
	l.svc.SetAnchors(directory.Anchors{Store: dir})
	l.svc.channels = directory.Channels{Store: dir}
	if _, err := dir.Login(ctx5(t), "sub-alice", "alice", "alice"); err != nil {
		t.Fatal(err)
	}
	if _, err := dir.PutChannel(ctx5(t), directory.Channel{Name: "home", Members: []string{"sub-alice"},
		Halt: &directory.Halt{By: "sub-alice"}}, 0); err != nil {
		t.Fatal(err)
	}
	// a halted home grants nothing, so a login needs another channel to get a credential at all
	if _, err := dir.PutChannel(ctx5(t), directory.Channel{Name: "open", Members: []string{"sub-alice"}}, 0); err != nil {
		t.Fatal(err)
	}
	if err := dir.MarkImported(ctx5(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home", Guests: []string{"open"}}, nil); err != nil {
		t.Fatalf("the login was refused: %v", err)
	}
}

// The record fits the PRESENCE stream's 4096 bytes: the last homes' reasons go
// first, then the last homes, so the hello's home, asked first, stays.
func TestTheHomeStateRecordFitsThePresenceStream(t *testing.T) {
	rec := HomeStateRecord{V: 1, Agent: strings.Repeat("a", 25), IAT: 1, Exp: 2}
	why := strings.Repeat("ü", 200) // 400 bytes, the admin API's 200 characters
	for i := range 18 {
		rec.Homes = append(rec.Homes, HomeState{Channel: strings.Repeat("c", 60) + string(rune('a'+i)), State: "halted", By: "owner", Why: why, At: 1})
	}
	body, err := fitHomeState(rec)
	if err != nil || len(body) > maxHomeState || !utf8.Valid(body) {
		t.Fatalf("%d bytes, %v", len(body), err)
	}
	var got HomeStateRecord
	if err := json.Unmarshal(body, &got); err != nil {
		t.Fatal(err)
	}
	if len(got.Homes) == 0 || got.Homes[0].Channel != rec.Homes[0].Channel || got.Homes[0].Why != why {
		t.Fatalf("the first home lost: %+v", got.Homes)
	}
	if last := got.Homes[len(got.Homes)-1]; len(got.Homes) == len(rec.Homes) && last.Why != "" {
		t.Fatalf("nothing was cut: %d homes", len(got.Homes))
	}
}

// updateLoginRecords rewrites the home state record's host fixture from the
// code, the one way it changes; without it the committed file is the contract
// the MCP server's rows read (mcp/tests/test_homestate_older_hosts.py).
var updateLoginRecords = flag.Bool("update-login-records", false, "rewrite mcp/tests/testdata/login_records/*.json")

// closedHomes is a Channels that names fixed closed homes.
type closedHomes struct {
	Channels
	homes []directory.ClosedHome
}

func (c closedHomes) ClosedHomes(context.Context, string, []string) ([]directory.ClosedHome, error) {
	return c.homes, nil
}

// RT-6.50 step 8: what the login service writes is the fixture the hosts'
// rows read, today's reader and the older hosts' own code.
func TestTheHomeStateRecordIsTheHostFixture(t *testing.T) {
	const agent = "q7k2m9x4p3r5t6v2w3y4z5a6b"
	now := time.Unix(1800000000, 0) // 2027-01-15T08:00:00Z, as the bridge's fixtures
	f := &fakeAttester{}
	s := &Service{cfg: Config{Subjects: Subjects{Presence: "presence"}}, log: slog.New(slog.DiscardHandler),
		channels: closedHomes{homes: []directory.ClosedHome{
			{Channel: "home", Why: "maintenance until noon", At: now.Add(-time.Hour)},
			{Channel: "old", Retired: true, Admin: true, At: now.Add(-48 * time.Hour)},
		}}}
	s.homeStateRecord(context.Background(), f, agent, "sub-a", []string{"home", "old"}, now.Unix(), now.Add(Lifetime).Unix())
	if len(f.got) != 1 || f.got[0].subject != "presence.homestate."+agent+".v1" {
		t.Fatalf("published %+v", f.got)
	}
	dir := filepath.Join("..", "..", "..", "..", "mcp", "tests", "testdata", "login_records")
	path := filepath.Join(dir, "home_state.json")
	if *updateLoginRecords {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, append(bytes.Clone(f.got[0].body), '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("%s: %v (rerun with -update-login-records)", path, err)
	}
	if w := strings.TrimSpace(string(want)); w != string(f.got[0].body) {
		t.Fatalf("%s is not what the login service writes; a host reads it: rerun with "+
			"-update-login-records, then the MCP rows with the tags\n got  %s\n want %s", path, f.got[0].body, w)
	}
}
