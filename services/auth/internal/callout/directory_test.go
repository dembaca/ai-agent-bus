package callout

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	gojwt "github.com/golang-jwt/jwt/v5"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

// RT-6.39: the channel directory (ADR-016) changes no agent's name and no presence
// token before the import: every identity's anchor is its name of today, so a
// login is byte for byte what it was without the directory. After the import
// an identity known before keeps it; a new one takes its free username (#86),
// so the name the host computes from `preferred_username` (natsbus.agent_name)
// is the one issued, its owner token too; a held name gives the `sub`, and the
// host's own name is refused, never a wrong one. And no agent reads or writes
// the bucket.
func TestTheDirectoryKeepsNamesAndPresenceTokens(t *testing.T) {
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
	l.svc.SetAnchors(directory.Anchors{Store: dir})

	// presenceOK: the agent may publish its presence under `owner` (its
	// anchor), and not under `not`.
	presenceOK := func(a *agent, not string) {
		t.Helper()
		if err := a.nc.Publish(a.presence(), []byte("{}")); err != nil || a.denied(t) {
			t.Fatalf("%s: presence %s refused", a.owner, a.presence())
		}
		if not != "" {
			if err := a.nc.Publish("presence."+ownerToken(not)+"."+a.name, []byte("{}")); err != nil || !a.denied(t) {
				t.Fatalf("%s: presence under %s allowed", a.owner, not)
			}
		}
	}

	// Before the import: exactly as without the directory. The lab computes
	// the expected name from the owner's name, as main does.
	alice, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil)
	if err != nil {
		t.Fatalf("alice before the import: %v", err)
	}
	presenceOK(alice, "sub-alice")
	if id, _, ok, err := dir.Identity(ctx5(t), "sub-alice"); err != nil || !ok || id.Anchor != "alice" || id.Display != "alice" {
		t.Fatalf("alice's identity %+v %v %v", id, ok, err)
	}

	// The import has run: alice keeps her anchor, a new identity takes its
	// free username.
	if err := dir.MarkImported(ctx5(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	again, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil)
	if err != nil {
		t.Fatalf("alice after the import: %v", err)
	}
	presenceOK(again, "sub-alice")
	const carolSub = "0b6f3c1e-1111-4222-8333-444455556666" // Keycloak subs are UUIDs
	l.chat.Channels["carol"] = []string{"home"}
	// The lab computes the name from "carol", as the host does (RT-6.39 step 2).
	carol, err := l.connect("carol", l.realm.Token("carol", func(c gojwt.MapClaims) { c["sub"] = carolSub }), Hello{Home: "home"}, nil)
	if err != nil {
		t.Fatalf("carol after the import: %v", err)
	}
	presenceOK(carol, carolSub)
	if _, err := carol.nc.SubscribeSync("deliver." + carol.name + ".>"); err != nil || carol.denied(t) {
		t.Fatalf("carol may not read her own deliver subjects as %s", carol.name)
	}
	if id, _, ok, err := dir.Identity(ctx5(t), carolSub); err != nil || !ok || id.Anchor != "carol" {
		t.Fatalf("carol's identity %+v %v %v", id, ok, err)
	}

	// A new identity whose username another identity holds (alice's, kept in the
	// account index; the old alice deleted in Keycloak and a new alice created, or
	// alice renamed): the login is refused until an administrator confirms the
	// name's move (ADR-032 point 3), so the new alice gets no credential at all,
	// and so no agent name under alice's name.
	const newAliceSub = "5c4b3a29-1111-4222-8333-444455556666"
	if _, err := l.connect("alice", l.realm.Token("alice", func(c gojwt.MapClaims) { c["sub"] = newAliceSub }), Hello{Home: "home"}, nil); err == nil ||
		!strings.Contains(err.Error(), "Authorization Violation") {
		t.Fatalf("the new alice after the import: %v", err)
	}
	if !strings.Contains(l.logs.String(), "the chat name is held by another identity") {
		t.Errorf("no reason in the log:\n%s", l.logs.String())
	}
	if id, ok, err := dir.ByAccount(ctx5(t), "mattermost", "alice"); err != nil || !ok || id.Sub != "sub-alice" {
		t.Fatalf("the name left alice: %+v %v %v", id, ok, err)
	}

	// No agent reads or writes the bucket: no $KV, no $JS right (ADR-014 point 16).
	for _, subj := range []string{
		"$KV." + directory.DefaultBucket + ".ch.home",
		"$KV." + directory.DefaultBucket + ".anchor.alice",
		"$JS.API.DIRECT.GET.KV_" + directory.DefaultBucket + ".$KV." + directory.DefaultBucket + ".id.sub-alice",
		"$JS.API.STREAM.INFO.KV_" + directory.DefaultBucket,
	} {
		if err := carol.nc.Publish(subj, []byte(`{"name":"home","public":true}`)); err != nil || !carol.denied(t) {
			t.Fatalf("an agent may publish on %s", subj)
		}
	}
	// Nor subscribe to them, nor to everything.
	for _, subj := range []string{"$KV.>", "$KV." + directory.DefaultBucket + ".>", "$JS.API.>", ">"} {
		if _, err := carol.nc.SubscribeSync(subj); err != nil || !carol.denied(t) {
			t.Fatalf("an agent may subscribe to %s", subj)
		}
	}
	if c, _, ok, err := dir.Channel(ctx5(t), "home"); err != nil || ok {
		t.Fatalf("the bucket was written by an agent: %+v %v", c, err)
	}
}

// accountSpy is directory.Anchors whose account step can fail and is counted.
type accountSpy struct {
	directory.Anchors
	calls []string
	err   error
}

func (a *accountSpy) Account(ctx context.Context, sub, name string) error {
	a.calls = append(a.calls, sub+"/"+name)
	if a.err != nil {
		return a.err
	}
	return a.Anchors.Account(ctx, sub, name)
}

// RT-6.41 step 2, ADR-032 point 3: the account index follows every login by the token's
// `preferred_username`; a name another identity holds refuses the login until an
// administrator confirms the move, and an index that cannot be written fails the login.
func TestTheAccountIndexFollowsEveryLoginButNeverTakesAHeldName(t *testing.T) {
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
	spy := &accountSpy{Anchors: directory.Anchors{Store: dir}}
	l.svc.SetAnchors(spy)
	const carolSub = "0b6f3c1e-1111-4222-8333-444455556666"
	const malSub = "9e8d7c6b-5a49-4382-9716-151413121110"
	l.chat.Channels["carol"] = []string{"home"}
	login := func(sub string) error {
		_, err := l.connect(sub, l.realm.Token("carol", func(c gojwt.MapClaims) { c["sub"] = sub }), Hello{Home: "home"}, nil)
		return err
	}

	// Every login sets the entry (ADR-032 point 3: the realm vouches for the name).
	if err := login(carolSub); err != nil {
		t.Fatal(err)
	}
	if id, ok, err := dir.ByAccount(ctx5(t), "mattermost", "carol"); err != nil || !ok || id.Sub != carolSub {
		t.Fatalf("after an OpenID login: %+v %v %v", id, ok, err)
	}

	// An index that cannot be written fails the login.
	spy.err = errors.New("bucket unavailable")
	if err := login(malSub); err == nil {
		t.Fatal("the login passed although the index could not be written")
	}
	spy.err = nil
	if id, ok, _ := dir.ByAccount(ctx5(t), "mattermost", "carol"); !ok || id.Sub != carolSub {
		t.Fatalf("a failed login changed the index: %+v %v", id, ok)
	}
	// With a working index the name is still carol's: a new holder (the first one deleted in
	// Keycloak, another created) is refused, nothing moves.
	if err := login(malSub); err == nil {
		t.Fatal("a held name was taken over by a login")
	}
	if id, ok, _ := dir.ByAccount(ctx5(t), "mattermost", "carol"); !ok || id.Sub != carolSub {
		t.Fatalf("the name moved: %+v %v", id, ok)
	}
	// The administrator confirms: the next login of the new holder passes and holds the name.
	_, rev, _, _, _ := dir.Account(ctx5(t), "mattermost", "carol")
	if _, err := dir.PutAccount(ctx5(t), malSub, "mattermost", "carol", rev); err != nil {
		t.Fatal(err)
	}
	if err := login(malSub); err != nil {
		t.Fatal(err)
	}
	if id, ok, _ := dir.ByAccount(ctx5(t), "mattermost", "carol"); !ok || id.Sub != malSub {
		t.Fatalf("the confirmed holder: %+v %v", id, ok)
	}
}

// RT-6.39 step 6 (ADR-014 phase 5 piece 1): with the credential the login service
// writes the agent's channel record, `<presence>.directory.<agent>.v1`: the channels
// the credential grants, each with the chat's own id from the directory. Only a
// granted channel is in it; one without an id is named with "" (the session has no
// id for it). Before the import the directory holds no ids and the record names every
// granted channel with "". And no agent may publish it.
func TestTheCredentialWritesTheChannelRecordWithTheChatsIds(t *testing.T) {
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

	record := func() ChannelRecord {
		t.Helper()
		f.mu.Lock()
		defer f.mu.Unlock()
		for i := len(f.got) - 1; i >= 0; i-- {
			if strings.Contains(f.got[i].subject, ".directory.") {
				var r ChannelRecord
				if err := json.Unmarshal(f.got[i].body, &r); err != nil {
					t.Fatal(err)
				}
				if want := "presence.directory." + r.Agent + ".v1"; f.got[i].subject != want {
					t.Fatalf("subject %q, want %q", f.got[i].subject, want)
				}
				return r
			}
		}
		t.Fatal("no channel record was published")
		return ChannelRecord{}
	}

	// An empty directory grants nothing: no credential, no record (ADR-032 point 3).
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil); err == nil {
		t.Fatal("a login with an empty directory connected")
	}
	// and it wrote nothing: no identity, no anchor, no account of that name (ADR-032 point 3)
	if _, _, ok, err := dir.Identity(ctx5(t), "sub-alice"); err != nil || ok {
		t.Fatalf("a refused login made an identity: %v %v", ok, err)
	}
	if sub, state, err := dir.ResolveName(ctx5(t), "mattermost", "alice"); err != nil || sub != "" || state == directory.NameHeld {
		t.Fatalf("a refused login holds the name: %q %v %v", sub, state, err)
	}

	// With records: the directory grants by sub and gives the ids.
	if _, err := dir.Login(ctx5(t), "sub-alice", "alice", "alice"); err != nil {
		t.Fatal(err)
	}
	for _, c := range []directory.Channel{
		{Name: "home", Members: []string{"sub-alice"}, ChatIDs: map[string]string{"mattermost": "homeidhomeidhomeidhomeid12"}},
		{Name: "guest1", Members: []string{"sub-alice"}},
		{Name: "secret", Members: []string{"someone-else"}, ChatIDs: map[string]string{"mattermost": "secretidsecretidsecretid12"}},
	} {
		if _, err := dir.PutChannel(ctx5(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	if err := dir.MarkImported(ctx5(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	a, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home", Guests: []string{"guest1", "secret"}}, nil)
	if err != nil {
		t.Fatal(err)
	}
	r := record()
	if len(r.Channels) != 2 || r.Channels["home"] != "homeidhomeidhomeidhomeid12" || r.Channels["guest1"] != "" || r.Exp-r.IAT != int64(Lifetime/time.Second) {
		t.Fatalf("after the import: %+v", r)
	}
	if _, ok := r.Channels["secret"]; ok {
		t.Fatalf("a channel that was not granted is in the record: %+v", r)
	}
	if err := a.nc.Publish("presence.directory."+a.name+".v1", []byte("{}")); err != nil || !a.denied(t) {
		t.Fatalf("an agent may publish its channel record (%v)", err)
	}
}

// A record that cannot be published is a warning, not a refused login: the session
// (switch on) then fails closed for lack of the record.
func TestAFailedChannelRecordPublishIsAWarningNotARefusedLogin(t *testing.T) {
	l := newLab(t)
	f := &fakeAttester{failOn: ".directory."}
	l.svc.SetAttester(f)
	l.svc.channels = chatIDsChannels{l.svc.channels}
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil); err != nil {
		t.Fatalf("the login was refused: %v", err)
	}
}

// chatIDsChannels gives any Channels the ChatIDs lookup, with no ids.
type chatIDsChannels struct{ Channels }

func (chatIDsChannels) ChatIDs(_ context.Context, _ string, _ []string) (map[string]string, error) {
	return map[string]string{}, nil
}
