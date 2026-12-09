package directory

import (
	"context"
	"encoding/hex"
	"errors"
	"log/slog"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

func ctx(t *testing.T) context.Context {
	t.Helper()
	c, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	t.Cleanup(cancel)
	return c
}

// open starts a NATS server with JetStream and returns the store, and the
// connection so a test can cut it.
func open(t *testing.T) (*Store, *nats.Conn) {
	t.Helper()
	srv, err := server.NewServer(&server.Options{Host: "127.0.0.1", Port: -1, JetStream: true,
		StoreDir: t.TempDir(), NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	s, err := Open(ctx(t), js, "", false)
	if err != nil {
		t.Fatal(err)
	}
	again, err := Open(ctx(t), js, "", false) // an existing, safe bucket is taken
	if err != nil || again == nil {
		t.Fatalf("open again: %v", err)
	}
	return s, nc
}

// byName is the Mattermost lookup the directory replaces.
type byName map[string][]string

func (b byName) Memberships(_ context.Context, user string, chs []string) (map[string]bool, error) {
	out := map[string]bool{}
	for _, c := range chs {
		for _, m := range b[user] {
			out[c] = out[c] || m == c
		}
	}
	return out, nil
}

func TestMembershipsArePublicOrMemberAndUnknownIsNo(t *testing.T) {
	s, _ := open(t)
	for _, c := range []Channel{
		{Name: "home", Owner: "sub-alice", Members: []string{"sub-alice", "sub-bob"}},
		{Name: "town", Owner: "sub-alice", Public: true},
		{Name: "secret", Owner: "sub-carol", Members: []string{"sub-carol"}},
	} {
		if _, err := s.PutChannel(ctx(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	got, err := s.Memberships(ctx(t), "sub-bob", []string{"home", "town", "secret", "missing", "bad.name", "*"})
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]bool{"home": true, "town": true, "secret": false, "missing": false, "bad.name": false, "*": false}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s: %v, want %v", k, got[k], v)
		}
	}
	if _, err := s.Memberships(ctx(t), "sub.*", []string{"home"}); !errors.Is(err, ErrBadKey) {
		t.Fatalf("a sub with a wildcard: %v", err)
	}
}

func TestAReadThatFailsIsUnknownNotNo(t *testing.T) {
	s, nc := open(t)
	nc.Close()
	if got, err := s.Memberships(ctx(t), "sub-alice", []string{"home"}); err == nil {
		t.Fatalf("a closed connection answered %v", got)
	}
	ch := Channels{Store: s, Fallback: byName{"alice": {"home"}}}
	if got, err := ch.MembershipsFor(ctx(t), "alice", "sub-alice", []string{"home"}); err == nil {
		t.Fatalf("the switch answered %v without the directory", got)
	}
}

func TestAChannelIsWrittenOnlyOverTheRevisionRead(t *testing.T) {
	s, _ := open(t)
	rev, err := s.PutChannel(ctx(t), Channel{Name: "home", Owner: "sub-alice"}, 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.PutChannel(ctx(t), Channel{Name: "home", Owner: "sub-mallory"}, 0); !errors.Is(err, ErrConflict) {
		t.Fatalf("a second create: %v", err)
	}
	next, err := s.PutChannel(ctx(t), Channel{Name: "home", Owner: "sub-alice", Public: true}, rev)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.PutChannel(ctx(t), Channel{Name: "home", Owner: "sub-mallory"}, rev); !errors.Is(err, ErrConflict) {
		t.Fatalf("a write over an old revision: %v", err)
	}
	c, got, ok, err := s.Channel(ctx(t), "home")
	if err != nil || !ok || got != next || !c.Public || c.Owner != "sub-alice" {
		t.Fatalf("%+v rev %d (want %d) %v %v", c, got, next, ok, err)
	}
}

// Keycloak subs are UUIDs.
const (
	subNew   = "0b6f3c1e-1111-4222-8333-444455556666"
	subOther = "7D4C0A2B-AAAA-4BBB-8CCC-DDDDEEEEFFFF"
	subSquat = "9e8d7c6b-5a49-4382-9716-151413121110"
	// A UUID that starts with a letter has a Mattermost username's shape too.
	subLetter = "ab12cd34-0000-4111-8222-333344445555"
)

// Decisions 7 and 9, RT-6.39 step 2: an anchor is given once and never
// changed; a new identity's is today's name when it is free, before and after
// the import (#86), else its sub; no anchor twice.
func TestAnchorsAreFixedAndNeverShared(t *testing.T) {
	s, _ := open(t)
	a := Anchors{Store: s}
	anchor := func(sub, display string) string {
		t.Helper()
		got, err := a.Anchor(ctx(t), sub, display)
		if err != nil {
			t.Fatal(err)
		}
		return got
	}
	if got := anchor("sub-alice", "alice"); got != "alice" {
		t.Fatalf("before the import: %q", got)
	}
	if got := anchor("sub-dot", "first.last"); got != "first.last" {
		t.Fatalf("a name with a dot: %q (the callout hashes it as it is)", got)
	}
	long := "a.rather.long.username.of.30ch" // the server takes up to 64; the web form 22
	if len(long) != 30 {
		t.Fatal(len(long))
	}
	if got := anchor("sub-long", long); got != long {
		t.Fatalf("a 30-character name before the import: %q", got)
	}
	for _, odd := range []string{"trailing.", "two..dots"} { // valid usernames, invalid as raw KV keys
		if got := anchor("sub-"+strings.ReplaceAll(odd, ".", "x"), odd); got != odd {
			t.Fatalf("%q: %q", odd, got)
		}
	}
	// A rename in Keycloak changes nothing but the name shown.
	if got := anchor("sub-alice", "alice.renamed"); got != "alice" {
		t.Fatalf("a rename in Keycloak changed the anchor: %q", got)
	}
	if id, _, _, _ := s.Identity(ctx(t), "sub-alice"); id.Display != "alice.renamed" {
		t.Fatalf("the display name did not follow: %+v", id)
	}
	// A new person now called alice (decided, ADR-016): the name anchor is
	// held, so they get their own sub, and keep it.
	if got := anchor(subOther, "alice"); got != strings.ToLower(subOther) {
		t.Fatalf("the new alice: %q", got)
	}
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	first, err := s.kv.Get(ctx(t), importedKey)
	if err != nil {
		t.Fatal(err)
	}
	if err := s.MarkImported(ctx(t), time.Now().Add(time.Hour)); !errors.Is(err, ErrConflict) { // written once, kept
		t.Fatalf("a second mark: %v", err)
	}
	if again, err := s.kv.Get(ctx(t), importedKey); err != nil || string(again.Value()) != string(first.Value()) ||
		again.Revision() != first.Revision() {
		t.Fatalf("a second import changed the mark: %v", err)
	}
	if got := anchor("sub-alice", "alice"); got != "alice" {
		t.Fatalf("an identity known before the import: %q", got)
	}
	// An identity known before the import keeps its anchor after it, also
	// when renamed in Keycloak.
	if got := anchor("sub-alice", "alice.later"); got != "alice" {
		t.Fatalf("an imported identity's anchor moved: %q", got)
	}
	// A new identity after the import takes its free username (#86): the
	// host computes its agent name and presence token from that name.
	if got := anchor(subNew, "newbie"); got != "newbie" {
		t.Fatalf("a new identity after the import: %q", got)
	}
	if got := anchor(subNew, "newbie.renamed"); got != "newbie" {
		t.Fatalf("its anchor moved: %q", got)
	}
	// A name an identity holds is never handed out: the new one falls back
	// to its sub (its host then stops with NameMismatch, never a wrong name).
	const subLate = "5c4b3a29-1111-4222-8333-444455556666"
	if got := anchor(subLate, "first.last"); got != subLate {
		t.Fatalf("a held name after the import: %q", got)
	}
	if got := anchor(subLate, "free.now"); got != subLate {
		t.Fatalf("the fallback anchor moved: %q", got)
	}
	if _, err := a.Anchor(ctx(t), "sub.>", "x"); !errors.Is(err, ErrBadKey) {
		t.Fatalf("a sub with a wildcard: %v", err)
	}
	if _, err := a.Anchor(ctx(t), "_starts-odd", "alice"); !errors.Is(err, ErrAnchorShape) {
		t.Fatalf("a sub that is no owner token, its name held: %v", err)
	}
}

// RT-6.39 step 2, #86: two new identities that log in at once after the
// import with the same username: exactly one gets the name, the other its sub.
func TestTwoNewcomersRaceForOneName(t *testing.T) {
	s, _ := open(t)
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	a := Anchors{Store: s}
	subs := []string{subNew, subOther}
	got := make([]string, len(subs))
	errs := make([]error, len(subs))
	var wg sync.WaitGroup
	for i, sub := range subs {
		wg.Add(1)
		go func() {
			defer wg.Done()
			got[i], errs[i] = a.Anchor(ctx(t), sub, "dana")
		}()
	}
	wg.Wait()
	named := 0
	for i, sub := range subs {
		if errs[i] != nil {
			t.Fatalf("%s: %v", sub, errs[i])
		}
		switch got[i] {
		case "dana":
			named++
		case strings.ToLower(sub):
		default:
			t.Fatalf("%s got %q", sub, got[i])
		}
	}
	if named != 1 {
		t.Fatalf("the name went to %d identities: %v", named, got)
	}
}

// A username equal to another identity's sub cannot take that identity's
// place: one index key per value, and the identity whose value is held gets
// it with a suffix. No value is ever given twice.
func TestANameCannotSquatAnotherIdentitysSub(t *testing.T) {
	s, _ := open(t)
	a := Anchors{Store: s}
	squat, err := a.Anchor(ctx(t), subSquat, subLetter) // calls itself the victim's sub
	if err != nil || squat != subLetter {
		t.Fatalf("the squatter: %q %v", squat, err)
	}
	if _, err := a.Anchor(ctx(t), "sub-namesake", "victim"); err != nil { // the victim's username is held
		t.Fatal(err)
	}
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	victim, err := a.Anchor(ctx(t), subLetter, "victim")
	if err != nil || victim != subLetter+".1" {
		t.Fatalf("the victim after the import: %q %v", victim, err)
	}
	if again, err := a.Anchor(ctx(t), subLetter, "victim"); err != nil || again != victim {
		t.Fatalf("the victim's anchor moved: %q %v", again, err)
	}
}

// An identity whose record was not written after its anchor was claimed
// (a crash between the two writes) finds its anchor again, after the import
// too: the reverse key anchorof.<sub> is read first.
func TestAnOrphanedAnchorIsFoundAgainAfterTheImport(t *testing.T) {
	s, _ := open(t)
	if _, err := s.claimAnchor(ctx(t), "sub-orphan", "orphan"); err != nil {
		t.Fatal(err)
	}
	if _, _, ok, _ := s.Identity(ctx(t), "sub-orphan"); ok {
		t.Fatal("the identity was written")
	}
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	if got, err := (Anchors{Store: s}).Anchor(ctx(t), "sub-orphan", "orphan"); err != nil || got != "orphan" {
		t.Fatalf("the orphan after the import: %q %v", got, err)
	}
}

// The import's mark is expected (CB_AUTH_DIRECTORY_IMPORTED): a lost bucket is
// never made anew, and a missing mark refuses; never a fall back to the chat.
func TestALostBucketAfterTheImportRefusesEverything(t *testing.T) {
	s, nc := open(t)
	js, _ := jetstream.New(nc)
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(ctx(t), js, "", true); err != nil {
		t.Fatalf("with its mark: %v", err)
	}
	if err := js.DeleteKeyValue(ctx(t), DefaultBucket); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(ctx(t), js, "", true); !errors.Is(err, ErrImportMissing) {
		t.Fatalf("a lost bucket: %v", err)
	}
	// Made anew by someone else, without the mark: the store refuses.
	fresh, err := Open(ctx(t), js, "", false)
	if err != nil {
		t.Fatal(err)
	}
	strict, err := Open(ctx(t), js, "", true)
	if err != nil {
		t.Fatal(err)
	}
	_ = fresh
	ch := Channels{Store: strict, Fallback: byName{"alice": {"home"}}}
	if got, err := ch.MembershipsFor(ctx(t), "alice", "sub-alice", []string{"home"}); !errors.Is(err, ErrImportMissing) {
		t.Fatalf("membership without the mark: %v %v", got, err)
	}
	if got, err := (Anchors{Store: strict}).Anchor(ctx(t), "sub-alice", "alice"); !errors.Is(err, ErrImportMissing) {
		t.Fatalf("an anchor without the mark: %q %v", got, err)
	}
}

// An existing bucket is checked: one that republishes its records (to a
// subject an agent could read) is refused.
func TestAnUnsafeBucketIsRefused(t *testing.T) {
	_, nc := open(t)
	js, _ := jetstream.New(nc)
	cfg := Config("UNSAFE")
	cfg.RePublish = &jetstream.RePublish{Source: "$KV.UNSAFE.>", Destination: "bus.leak.>"}
	if _, err := js.CreateKeyValue(ctx(t), cfg); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(ctx(t), js, "UNSAFE", false); !errors.Is(err, ErrUnsafeBucket) {
		t.Fatalf("a republishing bucket: %v", err)
	}
}

// RT-6.39 step 3, decision 2: Mattermost answers until the import's last step; then only the
// directory, by sub.
func TestTheImportSwitchesMembershipToTheDirectory(t *testing.T) {
	s, _ := open(t)
	ch := Channels{Store: s, Fallback: byName{"alice": {"home"}}}
	if _, err := s.PutChannel(ctx(t), Channel{Name: "other", Owner: "sub-alice", Members: []string{"sub-alice"}}, 0); err != nil {
		t.Fatal(err)
	}
	got, err := ch.MembershipsFor(ctx(t), "alice", "sub-alice", []string{"home", "other"})
	if err != nil || !got["home"] || got["other"] {
		t.Fatalf("before the import (Mattermost): %v %v", got, err)
	}
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	got, err = ch.MembershipsFor(ctx(t), "alice", "sub-alice", []string{"home", "other"})
	if err != nil || got["home"] || !got["other"] {
		t.Fatalf("after the import (the directory): %v %v", got, err)
	}
	if _, err := ch.Memberships(ctx(t), "alice", []string{"other"}); !errors.Is(err, ErrNoSub) {
		t.Fatalf("after the import a name alone: %v", err)
	}
}

// A long sub that starts with a letter still has room for a suffix: it is
// shortened, the value stays within the 64 an owner token may have, and the
// index keeps it unique.
func TestALongSubStillGetsASuffix(t *testing.T) {
	s, _ := open(t)
	a := Anchors{Store: s}
	long := "a" + strings.Repeat("b", 63) // 64, a username's shape
	if got, err := a.Anchor(ctx(t), "sub-squatter", long); err != nil || got != long {
		t.Fatalf("the squatter: %q %v", got, err)
	}
	if _, err := a.Anchor(ctx(t), "sub-namesake", "victim"); err != nil { // the victim's username is held
		t.Fatal(err)
	}
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	got, err := a.Anchor(ctx(t), long, "victim")
	if err != nil || got != long[:62]+".1" || len(got) != 64 {
		t.Fatalf("the long sub: %q %v", got, err)
	}
}

// Nine names on the nine values lock an identity out: the issue is refused,
// never a shared anchor.
func TestNineSquattersAreRefusedNotShared(t *testing.T) {
	s, _ := open(t)
	a := Anchors{Store: s}
	if _, err := a.Anchor(ctx(t), "sub-0", subLetter); err != nil {
		t.Fatal(err)
	}
	for i := 1; i <= maxSuffix; i++ {
		if _, err := a.Anchor(ctx(t), "sub-"+strconv.Itoa(i), subLetter+"."+strconv.Itoa(i)); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := a.Anchor(ctx(t), "sub-namesake", "victim"); err != nil { // the victim's username is held
		t.Fatal(err)
	}
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	if got, err := a.Anchor(ctx(t), subLetter, "victim"); !errors.Is(err, ErrAnchorTaken) {
		t.Fatalf("the victim: %q %v", got, err)
	}
}

// The anchor recorded for a sub is checked before it is used: it must be an
// owner token, and its index must name that sub.
func TestARecordedAnchorIsCheckedBeforeUse(t *testing.T) {
	s, _ := open(t)
	if got, err := (Anchors{Store: s}).Anchor(ctx(t), "sub-alice", "alice"); err != nil || got != "alice" {
		t.Fatalf("alice: %q %v", got, err)
	}
	for name, value := range map[string]string{"another's anchor": "alice", "no owner token": "Alice*"} {
		if _, err := s.kv.Put(ctx(t), anchorOfPrefix+hex.EncodeToString([]byte("sub-mallory")), []byte(value)); err != nil {
			t.Fatal(err)
		}
		if got, err := s.claimAnchor(ctx(t), "sub-mallory", "mallory"); !errors.Is(err, ErrAnchorTaken) {
			t.Fatalf("%s: %q %v", name, got, err)
		}
	}
}

// A chat account has one identity: the index is per name, the same identity
// may set it again, another gets ErrConflict.
func TestAccountsAreOneIdentityPerName(t *testing.T) {
	s, _ := open(t)
	for _, sub := range []string{"sub-a", "sub-b"} {
		if _, err := s.Login(ctx(t), sub, "x-"+sub, ""); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.SetAccount(ctx(t), "sub-a", "mattermost", "alice"); err != nil {
		t.Fatal(err)
	}
	if err := s.SetAccount(ctx(t), "sub-a", "mattermost", "alice"); err != nil {
		t.Fatalf("again: %v", err)
	}
	if err := s.SetAccount(ctx(t), "sub-b", "mattermost", "alice"); !errors.Is(err, ErrConflict) {
		t.Fatalf("another identity: %v", err)
	}
	if err := s.SetAccount(ctx(t), "sub-nobody", "mattermost", "zed"); !errors.Is(err, ErrNoIdentity) {
		t.Fatalf("no identity: %v", err)
	}
	id, ok, err := s.ByAccount(ctx(t), "mattermost", "alice")
	if err != nil || !ok || id.Sub != "sub-a" || id.Accounts["mattermost"] != "alice" {
		t.Fatalf("ByAccount: %+v %v %v", id, ok, err)
	}
	if _, ok, _ := s.ByAccount(ctx(t), "mattermost", "nobody"); ok {
		t.Fatal("an unknown name resolved")
	}
	// A rename frees the old name.
	if err := s.SetAccount(ctx(t), "sub-a", "mattermost", "alice2"); err != nil {
		t.Fatal(err)
	}
	if _, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); ok {
		t.Fatal("the old name still resolves")
	}
	if err := s.SetAccount(ctx(t), "sub-b", "mattermost", "alice"); err != nil {
		t.Fatalf("the freed name: %v", err)
	}
}

func TestResolveTrusted(t *testing.T) {
	s, _ := open(t)
	if _, err := s.Login(ctx(t), "sub-a", "alice", ""); err != nil { // anchor: the sub
		t.Fatal(err)
	}
	if err := s.SetAccount(ctx(t), "sub-a", "mattermost", "alice"); err != nil {
		t.Fatal(err)
	}
	// Before the import the name is the anchor; a bad shape is dropped.
	got, cut, err := s.ResolveTrusted(ctx(t), []string{"alice", "bob", "Bad Name"}, false)
	if err != nil || !cut || len(got) != 2 || got[0] != (Trusted{"alice", "alice"}) || got[1] != (Trusted{"bob", "bob"}) {
		t.Fatalf("before: %+v cut=%v %v", got, cut, err)
	}
	// After it the identity's anchor; a name nobody has is dropped, not guessed.
	got, cut, err = s.ResolveTrusted(ctx(t), []string{"alice", "bob"}, true)
	if err != nil || !cut || len(got) != 1 || got[0] != (Trusted{"sub-a", "alice"}) {
		t.Fatalf("after: %+v cut=%v %v", got, cut, err)
	}
	got, cut, err = s.ResolveTrusted(ctx(t), []string{"alice"}, true)
	if err != nil || cut || len(got) != 1 {
		t.Fatalf("all resolved: %+v cut=%v %v", got, cut, err)
	}
	// More than MaxTrusted: the first ones, and cut.
	var many []string
	for i := range MaxTrusted + 3 {
		many = append(many, "u"+strconv.Itoa(i))
	}
	got, cut, err = s.ResolveTrusted(ctx(t), many, false)
	if err != nil || !cut || len(got) != MaxTrusted || got[MaxTrusted-1].Name != "u"+strconv.Itoa(MaxTrusted-1) {
		t.Fatalf("many: %d cut=%v %v", len(got), cut, err)
	}
	// A read error is an error, never a partial answer.
	s2, nc := open(t)
	nc.Close()
	if got, _, err := s2.ResolveTrusted(ctx(t), []string{"alice"}, true); err == nil || got != nil {
		t.Fatalf("a failed read: %+v %v", got, err)
	}
}

// RT-6.41 step 2, issue #59: the account index follows a verified login; the import's
// SetAccount never takes a name over.
func TestAnAccountIsClaimedOnlyAfterTheImportAndMovesWithItsHolder(t *testing.T) {
	s, _ := open(t)
	var logs strings.Builder
	a := Anchors{Store: s, Log: slog.New(slog.NewTextHandler(&logs, nil))}
	for _, sub := range []string{"sub-a", "sub-b"} {
		if _, err := s.Login(ctx(t), sub, "x", ""); err != nil {
			t.Fatal(err)
		}
	}
	// Before the import nothing is written.
	if err := a.Account(ctx(t), "sub-a", "alice"); err != nil {
		t.Fatal(err)
	}
	if _, _, _, ok, _ := s.Account(ctx(t), "mattermost", "alice"); ok {
		t.Fatal("an index entry was written before the import")
	}
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	// A new person: entry set.
	if err := a.Account(ctx(t), "sub-a", "alice"); err != nil {
		t.Fatal(err)
	}
	if id, ok, err := s.ByAccount(ctx(t), "mattermost", "alice"); err != nil || !ok || id.Sub != "sub-a" {
		t.Fatalf("new person: %+v %v %v", id, ok, err)
	}
	if err := a.Account(ctx(t), "sub-a", "alice"); err != nil || logs.Len() != 0 {
		t.Fatalf("the same holder again: %v, log %q", err, logs.String())
	}
	// Rename: the new key points at sub, the old one is gone.
	if err := a.Account(ctx(t), "sub-a", "alice2"); err != nil {
		t.Fatal(err)
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice2"); !ok || id.Sub != "sub-a" {
		t.Fatalf("renamed: %+v %v", id, ok)
	}
	if _, _, _, ok, _ := s.Account(ctx(t), "mattermost", "alice"); ok {
		t.Fatal("the old key is still there")
	}
	// The name moves to another sub.
	if err := a.Account(ctx(t), "sub-b", "alice2"); err != nil {
		t.Fatal(err)
	}
	id, ok, err := s.ByAccount(ctx(t), "mattermost", "alice2")
	if err != nil || !ok || id.Sub != "sub-b" || id.MovedFrom["mattermost"] != "sub-a" {
		t.Fatalf("moved: %+v %v %v", id, ok, err)
	}
	old, _, _, _ := s.Identity(ctx(t), "sub-a")
	if old.Accounts["mattermost"] != "" {
		t.Fatalf("the old holder keeps the name: %+v", old)
	}
	if sub, _, from, ok, _ := s.Account(ctx(t), "mattermost", "alice2"); !ok || sub != "sub-b" || from != "sub-a" {
		t.Fatalf("Account: %q %q %v", sub, from, ok)
	}
	for _, w := range []string{"level=WARN", "chat account name moved", "name=alice2", "from=sub-a", "to=sub-b"} {
		if !strings.Contains(logs.String(), w) {
			t.Errorf("log lacks %q: %s", w, logs.String())
		}
	}
	// The import's SetAccount never takes a name over.
	if err := s.SetAccount(ctx(t), "sub-a", "mattermost", "alice2"); !errors.Is(err, ErrConflict) {
		t.Fatalf("SetAccount over a held name: %v", err)
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice2"); !ok || id.Sub != "sub-b" {
		t.Fatalf("SetAccount took it over: %+v", id)
	}
	if _, err := s.ClaimAccount(ctx(t), "sub-nobody", "mattermost", "zed"); !errors.Is(err, ErrNoIdentity) {
		t.Fatalf("no identity: %v", err)
	}
	if _, _, _, ok, _ := s.Account(ctx(t), "mattermost", "zed"); ok {
		t.Fatal("a name was written for an identity that does not exist")
	}
}

func TestAHalfWrittenMoveResolvesToNotFound(t *testing.T) {
	s, _ := open(t)
	for _, sub := range []string{"sub-a", "sub-b"} {
		if _, err := s.Login(ctx(t), sub, "x", ""); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.SetAccount(ctx(t), "sub-a", "mattermost", "alice"); err != nil {
		t.Fatal(err)
	}
	// The key moved, the records did not follow.
	key, _ := accountKey("mattermost", "alice")
	if _, err := s.kv.Put(ctx(t), key, []byte("sub-b")); err != nil {
		t.Fatal(err)
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); ok {
		t.Fatalf("a half-written move resolved to %+v", id)
	}
}

func TestTheAdminsAccountWritesAreOverExactRevisions(t *testing.T) {
	s, _ := open(t)
	for _, sub := range []string{"sub-a", "sub-b"} {
		if _, err := s.Login(ctx(t), sub, "x", ""); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := s.PutAccount(ctx(t), "sub-a", "mattermost", "alice", 0); err != nil {
		t.Fatal(err)
	}
	if _, err := s.PutAccount(ctx(t), "sub-b", "mattermost", "alice", 0); !errors.Is(err, ErrConflict) {
		t.Fatalf("create over an existing key: %v", err)
	}
	if _, err := s.PutAccount(ctx(t), "sub-b", "mattermost", "nobody", 5); !errors.Is(err, ErrNotFound) {
		t.Fatalf("replace a missing key: %v", err)
	}
	if _, err := s.PutAccount(ctx(t), "sub-nobody", "mattermost", "zed", 0); !errors.Is(err, ErrNoIdentity) {
		t.Fatalf("unknown identity: %v", err)
	}
	_, rev, _, _, _ := s.Account(ctx(t), "mattermost", "alice")
	if _, err := s.PutAccount(ctx(t), "sub-b", "mattermost", "alice", rev+1); !errors.Is(err, ErrConflict) {
		t.Fatalf("replace over a wrong revision: %v", err)
	}
	mv, err := s.PutAccount(ctx(t), "sub-b", "mattermost", "alice", rev)
	from := mv.From
	if err != nil || from != "sub-a" {
		t.Fatalf("replace: %q %v", from, err)
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); !ok || id.Sub != "sub-b" {
		t.Fatalf("after replace: %+v", id)
	}
	old, _, _, _ := s.Identity(ctx(t), "sub-a")
	if old.Accounts["mattermost"] != "" {
		t.Fatalf("old holder keeps the name: %+v", old)
	}
	_, rev, _, _, _ = s.Account(ctx(t), "mattermost", "alice")
	if _, _, err := s.DropAccount(ctx(t), "mattermost", "alice", rev+1); !errors.Is(err, ErrConflict) {
		t.Fatalf("drop over a wrong revision: %v", err)
	}
	if _, _, err := s.DropAccount(ctx(t), "mattermost", "none", 1); !errors.Is(err, ErrNotFound) {
		t.Fatalf("drop a missing key: %v", err)
	}
	if sub, _, err := s.DropAccount(ctx(t), "mattermost", "alice", rev); err != nil || sub != "sub-b" {
		t.Fatalf("drop: %q %v", sub, err)
	}
	b, _, _, _ := s.Identity(ctx(t), "sub-b")
	if _, _, _, ok, _ := s.Account(ctx(t), "mattermost", "alice"); ok || b.Accounts["mattermost"] != "" {
		t.Fatalf("after drop: key %v, identity %+v", ok, b)
	}
}

// RT-6.41 step 2, issue #59: a move that stops after its key moved is
// reported at once and finished, with the old holder released, by the next
// write of that name; at no stop does the name resolve to the old holder
// once its key has moved.
func TestAnInterruptedMoveIsReportedAndFinished(t *testing.T) {
	for _, stop := range []string{"key moved", "holder written"} {
		t.Run(stop, func(t *testing.T) {
			s, _ := open(t)
			var logs strings.Builder
			a := Anchors{Store: s, Log: slog.New(slog.NewTextHandler(&logs, nil))}
			for _, sub := range []string{"sub-a", "sub-b"} {
				if _, err := s.Login(ctx(t), sub, "x", ""); err != nil {
					t.Fatal(err)
				}
			}
			if err := s.MarkImported(ctx(t), time.Now()); err != nil {
				t.Fatal(err)
			}
			if err := a.Account(ctx(t), "sub-a", "alice"); err != nil {
				t.Fatal(err)
			}
			boom := errors.New("stopped")
			accountStep = func(at string) error {
				if at == stop {
					return boom
				}
				return nil
			}
			t.Cleanup(func() { accountStep = func(string) error { return nil } })
			if err := a.Account(ctx(t), "sub-b", "alice"); !errors.Is(err, boom) {
				t.Fatalf("the stopped move: %v", err)
			}
			if !strings.Contains(logs.String(), "from=sub-a") || !strings.Contains(logs.String(), "complete=false") {
				t.Fatalf("a half move is not reported: %s", logs.String())
			}
			if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); ok && id.Sub != "sub-b" {
				t.Fatalf("after the key moved the name resolves to %+v", id)
			}
			accountStep = func(string) error { return nil }
			logs.Reset()
			if err := a.Account(ctx(t), "sub-b", "alice"); err != nil {
				t.Fatal(err)
			}
			if !strings.Contains(logs.String(), "from=sub-a") || !strings.Contains(logs.String(), "complete=true") {
				t.Fatalf("the finished move is not reported: %s", logs.String())
			}
			id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice")
			if !ok || id.Sub != "sub-b" || id.MovedFrom["mattermost"] != "sub-a" {
				t.Fatalf("finished: %+v %v", id, ok)
			}
			if old, _, _, _ := s.Identity(ctx(t), "sub-a"); old.Accounts["mattermost"] != "" {
				t.Fatalf("the old holder keeps the name: %+v", old)
			}
			if _, err := s.kv.Get(ctx(t), moveKey("mattermost", "alice")); !errors.Is(err, jetstream.ErrKeyNotFound) {
				t.Fatalf("the mark stays: %v", err)
			}
			logs.Reset()
			if err := a.Account(ctx(t), "sub-b", "alice"); err != nil || logs.Len() != 0 {
				t.Fatalf("a settled name is reported again: %v %s", err, logs.String())
			}
		})
	}
}

// The key moves only over the revision read: a holder that changed
// meanwhile is the one the name moves from.
func TestAMoveIsOverTheKeysRevision(t *testing.T) {
	s, _ := open(t)
	for _, sub := range []string{"sub-a", "sub-b", "sub-c"} {
		if _, err := s.Login(ctx(t), sub, "x", ""); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.SetAccount(ctx(t), "sub-a", "mattermost", "alice"); err != nil {
		t.Fatal(err)
	}
	once := true
	accountStep = func(at string) error {
		if at == "before key" && once {
			once = false
			if _, err := s.ClaimAccount(ctx(t), "sub-c", "mattermost", "alice"); err != nil {
				t.Error(err)
			}
		}
		return nil
	}
	t.Cleanup(func() { accountStep = func(string) error { return nil } })
	mv, err := s.ClaimAccount(ctx(t), "sub-b", "mattermost", "alice")
	from := mv.From
	if err != nil || from != "sub-c" {
		t.Fatalf("moved from %q (%v), want sub-c", from, err)
	}
	if c, _, _, _ := s.Identity(ctx(t), "sub-c"); c.Accounts["mattermost"] != "" {
		t.Fatalf("the holder of meanwhile keeps the name: %+v", c)
	}
}

// Releasing a name leaves a record alone that lists another one; a rename
// clears the note of where the old name came from.
func TestReleaseChecksTheNameAndARenameClearsMovedFrom(t *testing.T) {
	s, _ := open(t)
	for _, sub := range []string{"sub-a", "sub-b"} {
		if _, err := s.Login(ctx(t), sub, "x", ""); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "anna"); err != nil {
		t.Fatal(err)
	}
	if err := s.releaseAccount(ctx(t), "sub-a", "mattermost", "alice"); err != nil {
		t.Fatal(err)
	}
	if a, _, _, _ := s.Identity(ctx(t), "sub-a"); a.Accounts["mattermost"] != "anna" {
		t.Fatalf("a release of another name took %+v", a)
	}
	if _, err := s.ClaimAccount(ctx(t), "sub-b", "mattermost", "anna"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.ClaimAccount(ctx(t), "sub-b", "mattermost", "bea"); err != nil {
		t.Fatal(err)
	}
	if b, _, _, _ := s.Identity(ctx(t), "sub-b"); b.MovedFrom["mattermost"] != "" {
		t.Fatalf("a rename kept moved_from: %+v", b)
	}
	if _, _, from, ok, _ := s.Account(ctx(t), "mattermost", "bea"); !ok || from != "" {
		t.Fatalf("bea: %q %v", from, ok)
	}
}

// stopAt makes the move stop at one step until the returned func is called.
func stopAt(t *testing.T, step string) (restart func()) {
	restore := SetAccountStepForTest(func(at string) error {
		if at == step {
			return errors.New("stopped at " + at)
		}
		return nil
	})
	t.Cleanup(restore)
	return restore
}

func imported3(t *testing.T) (*Store, Anchors, *strings.Builder) {
	s, _ := open(t)
	var logs strings.Builder
	a := Anchors{Store: s, Log: slog.New(slog.NewTextHandler(&logs, nil))}
	for _, sub := range []string{"sub-a", "sub-b", "sub-c"} {
		if _, err := s.Login(ctx(t), sub, "x", ""); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.MarkImported(ctx(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := a.Account(ctx(t), "sub-a", "alice"); err != nil {
		t.Fatal(err)
	}
	return s, a, &logs
}

func listsAlice(t *testing.T, s *Store, sub string) bool {
	id, _, _, err := s.Identity(ctx(t), sub)
	if err != nil {
		t.Fatal(err)
	}
	return id.Accounts["mattermost"] == "alice"
}

// A move a→b stops; c then takes the name: the mark of the stopped move is
// not lost, a loses the name and that is logged.
func TestAStoppedMoveIsNotLostToTheNextOne(t *testing.T) {
	s, a, logs := imported3(t)
	restart := stopAt(t, "key moved")
	if err := a.Account(ctx(t), "sub-b", "alice"); err == nil {
		t.Fatal("the move did not stop")
	}
	restart()
	if err := a.Account(ctx(t), "sub-c", "alice"); err != nil {
		t.Fatal(err)
	}
	if listsAlice(t, s, "sub-a") || listsAlice(t, s, "sub-b") {
		t.Fatal("an earlier holder keeps the name")
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); !ok || id.Sub != "sub-c" {
		t.Fatalf("after the takeover: %+v %v", id, ok)
	}
	for _, w := range []string{"unfinished move", "released=sub-a", "from=sub-b", "to=sub-c", "complete=true"} {
		if !strings.Contains(logs.String(), w) {
			t.Errorf("log lacks %q: %s", w, logs.String())
		}
	}
	if _, err := s.kv.Get(ctx(t), moveKey("mattermost", "alice")); !errors.Is(err, jetstream.ErrKeyNotFound) {
		t.Fatalf("the mark stays: %v", err)
	}
}

// A mark whose key never moved is stale once its holder has left the name:
// the next holder of the freed name invents no move.
func TestAStaleMarkInventsNoMove(t *testing.T) {
	s, a, logs := imported3(t)
	restart := stopAt(t, "before key")
	if err := a.Account(ctx(t), "sub-b", "alice"); err == nil {
		t.Fatal("the move did not stop")
	}
	restart()
	if err := a.Account(ctx(t), "sub-a", "anna"); err != nil { // a renames, alice is free
		t.Fatal(err)
	}
	logs.Reset()
	if err := a.Account(ctx(t), "sub-c", "alice"); err != nil {
		t.Fatal(err)
	}
	if logs.Len() != 0 {
		t.Fatalf("a move was invented: %s", logs.String())
	}
	if _, _, from, ok, _ := s.Account(ctx(t), "mattermost", "alice"); !ok || from != "" {
		t.Fatalf("moved_from %q (%v), want none", from, ok)
	}
	if id, _, _, _ := s.Identity(ctx(t), "sub-a"); id.Accounts["mattermost"] != "anna" {
		t.Fatalf("a lost its new name: %+v", id)
	}
	if _, err := s.kv.Get(ctx(t), moveKey("mattermost", "alice")); !errors.Is(err, jetstream.ErrKeyNotFound) {
		t.Fatalf("the stale mark stays: %v", err)
	}
}

// An admin's DELETE while a move is unfinished: no one keeps the name.
func TestADropReleasesAnUnfinishedMove(t *testing.T) {
	s, a, _ := imported3(t)
	restart := stopAt(t, "key moved")
	if err := a.Account(ctx(t), "sub-b", "alice"); err == nil {
		t.Fatal("the move did not stop")
	}
	restart()
	_, rev, _, ok, err := s.Account(ctx(t), "mattermost", "alice")
	if err != nil || !ok {
		t.Fatal(ok, err)
	}
	if _, released, err := s.DropAccount(ctx(t), "mattermost", "alice", rev); err != nil || released != "sub-a" {
		t.Fatalf("drop: released %q, %v", released, err)
	}
	if listsAlice(t, s, "sub-a") || listsAlice(t, s, "sub-b") {
		t.Fatal("a record keeps the dropped name")
	}
	if _, err := s.kv.Get(ctx(t), moveKey("mattermost", "alice")); !errors.Is(err, jetstream.ErrKeyNotFound) {
		t.Fatalf("the mark stays: %v", err)
	}
}

// An admin's PUT that stops after its key moved is finished, and reported,
// by the next login of the new holder.
func TestAStoppedAdminPutIsFinishedByTheNextLogin(t *testing.T) {
	s, a, logs := imported3(t)
	_, rev, _, _, _ := s.Account(ctx(t), "mattermost", "alice")
	restart := stopAt(t, "key moved")
	mv, err := s.PutAccount(ctx(t), "sub-b", "mattermost", "alice", rev)
	if err == nil || mv.From != "sub-a" {
		t.Fatalf("the stopped PUT: %+v %v", mv, err)
	}
	restart()
	logs.Reset()
	if err := a.Account(ctx(t), "sub-b", "alice"); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(logs.String(), "from=sub-a") || listsAlice(t, s, "sub-a") {
		t.Fatalf("not finished: a lists alice %v, log %s", listsAlice(t, s, "sub-a"), logs.String())
	}
}

// A mark whose old holder still holds the key (the move stopped before it)
// is stale for that holder: its next login keeps its name.
func TestTheHolderOfAStaleMarkKeepsItsName(t *testing.T) {
	s, a, logs := imported3(t)
	restart := stopAt(t, "before key")
	if err := a.Account(ctx(t), "sub-b", "alice"); err == nil {
		t.Fatal("the move did not stop")
	}
	restart()
	logs.Reset()
	if err := a.Account(ctx(t), "sub-a", "alice"); err != nil {
		t.Fatal(err)
	}
	if !listsAlice(t, s, "sub-a") || logs.Len() != 0 {
		t.Fatalf("the holder lost its name or a move was told: %v %s", listsAlice(t, s, "sub-a"), logs.String())
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); !ok || id.Sub != "sub-a" {
		t.Fatalf("resolves to %+v %v", id, ok)
	}
}

// The old holder takes its name back from a stopped move: nothing is told
// as released, the name moves back from the key's holder.
func TestTakingANameBackFromAStoppedMoveReleasesNobody(t *testing.T) {
	s, a, logs := imported3(t)
	restart := stopAt(t, "key moved")
	if err := a.Account(ctx(t), "sub-b", "alice"); err == nil {
		t.Fatal("the move did not stop")
	}
	restart()
	logs.Reset()
	if err := a.Account(ctx(t), "sub-a", "alice"); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(logs.String(), "released") || !strings.Contains(logs.String(), "complete=true") {
		t.Fatalf("log: %s", logs.String())
	}
	if !listsAlice(t, s, "sub-a") || listsAlice(t, s, "sub-b") {
		t.Fatal("the name is not back with its holder alone")
	}
}

// a→b stops after its key, c's claim stops before its key: a loses the name
// (released, logged), and b, the key's holder, gets it at its next login.
// b's record is not written by c's claim (only b's own login or an admin
// writes the name into it), so this move has no moved_from: a limit RT-6.41
// step 2 names.
func TestAStoppedMoveStaysWithItsKeysHolderWhenTheNextOneStops(t *testing.T) {
	s, a, logs := imported3(t)
	restart := stopAt(t, "key moved")
	if err := a.Account(ctx(t), "sub-b", "alice"); err == nil {
		t.Fatal("the move did not stop")
	}
	restart()
	restart = stopAt(t, "before key")
	if err := a.Account(ctx(t), "sub-c", "alice"); err == nil {
		t.Fatal("c's claim did not stop")
	}
	restart()
	if !strings.Contains(logs.String(), "released=sub-a") || listsAlice(t, s, "sub-a") {
		t.Fatalf("a is not released: %s", logs.String())
	}
	if b, _, _, _ := s.Identity(ctx(t), "sub-b"); b.Accounts["mattermost"] != "" {
		t.Fatalf("c's claim wrote b's record: %+v", b)
	}
	if err := a.Account(ctx(t), "sub-b", "alice"); err != nil {
		t.Fatal(err)
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); !ok || id.Sub != "sub-b" {
		t.Fatalf("resolves to %+v %v", id, ok)
	}
}

// Two identities claim one name at the same time (the hard review of #65):
// when both claims succeed, the name resolves to the key's holder; a record
// is never released by a claim that lost the key meanwhile. Run with -race.
func TestConcurrentClaimsResolveToTheKeysHolder(t *testing.T) {
	s, _ := open(t)
	for _, sub := range []string{"sub-a", "sub-b"} {
		if _, err := s.Login(ctx(t), sub, "x", ""); err != nil {
			t.Fatal(err)
		}
	}
	lost, skipped := 0, 0
	defer func() { t.Logf("%d of 100 rounds had a claim that gave up", skipped) }()
	for i := range 100 {
		name := "n" + strconv.Itoa(i)
		if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", name); err != nil { // the old holder
			t.Fatal(err)
		}
		var wg sync.WaitGroup
		errs := make([]error, 4)
		for j, sub := range []string{"sub-a", "sub-b", "sub-a", "sub-b"} {
			wg.Add(1)
			go func() {
				defer wg.Done()
				_, errs[j] = s.ClaimAccount(ctx(t), sub, "mattermost", name)
			}()
		}
		wg.Wait()
		if errors.Join(errs...) != nil {
			skipped++
			continue // a claim that gave up is a login that failed and is tried again
		}
		holder, _, _, ok, err := s.Account(ctx(t), "mattermost", name)
		if err != nil || !ok {
			t.Fatal(name, ok, err)
		}
		if id, found, _ := s.ByAccount(ctx(t), "mattermost", name); !found || id.Sub != holder {
			lost++
			t.Errorf("%s: the key names %s, the index resolves to %+v (%v)", name, holder, id, found)
		}
	}
	if lost > 0 {
		t.Fatalf("%d of 100 names lost their holder", lost)
	}
}

// A release that checked the key, then the old holder creates the key anew
// and holds the name it still lists: its record is written all the same, so
// the release fails over the stale revision, looks again and keeps the name.
func TestAReleaseLosesToAHolderThatTookTheKeyMeanwhile(t *testing.T) {
	s, _, _ := imported3(t)
	if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "alice"); err != nil {
		t.Fatal(err)
	}
	key, _ := accountKey("mattermost", "alice")
	once := true
	t.Cleanup(SetAccountStepForTest(func(at string) error {
		if at == "release checked" && once {
			once = false
			if err := s.kv.Delete(ctx(t), key); err != nil {
				t.Error(err)
			}
			if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "alice"); err != nil {
				t.Error(err)
			}
		}
		return nil
	}))
	if _, err := s.ClaimAccount(ctx(t), "sub-b", "mattermost", "alice"); err != nil {
		t.Fatal(err)
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); !ok || id.Sub != "sub-a" {
		t.Fatalf("the key's holder lost the name: %+v %v", id, ok)
	}
}

// #72: one identity logs in with two names at once. Login 1 takes `n` and is
// about to free `m` over the revision it read; login 2, with the stale name
// `m`, writes its record back to `m` meanwhile. Login 2 touches the key of
// `m` first, so login 1's delete fails and `m` stays resolvable.
func TestTwoLoginsOfOneIdentityWithTwoNamesLeaveAKey(t *testing.T) {
	s, _, _ := imported3(t)
	if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "m"); err != nil {
		t.Fatal(err)
	}
	once := true
	t.Cleanup(SetAccountStepForTest(func(at string) error {
		if at == "free old" && once {
			once = false
			if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "m"); err != nil {
				t.Error(err)
			}
		}
		return nil
	}))
	if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "n"); err != nil {
		t.Fatal(err)
	}
	id, _, _, _ := s.Identity(ctx(t), "sub-a")
	name := id.Accounts["mattermost"]
	if got, ok, _ := s.ByAccount(ctx(t), "mattermost", name); !ok || got.Sub != "sub-a" {
		t.Fatalf("the record names %q, which resolves to %+v (%v)", name, got, ok)
	}
}

// The same under load: two logins of one identity with two names, 100 rounds
// (run with -race); the name the record lists always resolves to it.
func TestConcurrentLoginsOfOneIdentityAlwaysLeaveItsNameResolvable(t *testing.T) {
	s, _ := open(t)
	if _, err := s.Login(ctx(t), "sub-a", "x", ""); err != nil {
		t.Fatal(err)
	}
	for i := range 100 {
		m, n := "m"+strconv.Itoa(i), "n"+strconv.Itoa(i)
		if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", m); err != nil {
			t.Fatal(err)
		}
		var wg sync.WaitGroup
		errs := make([]error, 2)
		for j, name := range []string{n, m} {
			wg.Add(1)
			go func() {
				defer wg.Done()
				_, errs[j] = s.ClaimAccount(ctx(t), "sub-a", "mattermost", name)
			}()
		}
		wg.Wait()
		if errors.Join(errs...) != nil {
			continue // a login that gave up is tried again
		}
		id, _, _, _ := s.Identity(ctx(t), "sub-a")
		name := id.Accounts["mattermost"]
		if got, ok, _ := s.ByAccount(ctx(t), "mattermost", name); !ok || got.Sub != "sub-a" {
			t.Fatalf("round %d: the record names %q, which resolves to %+v (%v)", i, name, got, ok)
		}
	}
}

// settle's branch for a mark that another write replaced meanwhile: it names a
// holder other than the one this move took the key from, which still lists
// the name. That one is released too (#72).
func TestAMarkReplacedMeanwhileIsReleasedToo(t *testing.T) {
	s, a, _ := imported3(t)
	if _, err := s.Login(ctx(t), "sub-x", "x", ""); err != nil {
		t.Fatal(err)
	}
	once := true
	t.Cleanup(SetAccountStepForTest(func(at string) error {
		if at == "before key" && once {
			once = false
			if err := s.holdAccount(ctx(t), "sub-x", "mattermost", "alice", "", true); err != nil {
				t.Error(err)
			}
			if _, err := s.kv.Put(ctx(t), moveKey("mattermost", "alice"), []byte("sub-x")); err != nil {
				t.Error(err)
			}
		}
		return nil
	}))
	_ = a
	mv, err := s.ClaimAccount(ctx(t), "sub-b", "mattermost", "alice")
	if err != nil || mv.From != "sub-a" || mv.Released != "sub-x" {
		t.Fatalf("move %+v, %v", mv, err)
	}
	if listsAlice(t, s, "sub-x") || listsAlice(t, s, "sub-a") {
		t.Fatal("a former holder keeps the name")
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); !ok || id.Sub != "sub-b" {
		t.Fatalf("resolves to %+v %v", id, ok)
	}
}

// #72, Fable's sequence: login 1 (a, m -> n) has written its record; login 2
// (a, the stale m) reads it, touches m, writes m back. Login 1 frees m only
// over the revision it read before its record, so that delete fails.
func TestLogin1FreesItsOldKeyOnlyOverTheRevisionReadBeforeItsRecord(t *testing.T) {
	s, _, _ := imported3(t)
	if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "m"); err != nil {
		t.Fatal(err)
	}
	once := true
	t.Cleanup(SetAccountStepForTest(func(at string) error {
		if at == "holder put" && once {
			once = false
			if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "m"); err != nil {
				t.Error(err)
			}
		}
		return nil
	}))
	_, _ = s.ClaimAccount(ctx(t), "sub-a", "mattermost", "n") // may fail: login 2 took the record back
	id, _, _, _ := s.Identity(ctx(t), "sub-a")
	name := id.Accounts["mattermost"]
	if got, ok, _ := s.ByAccount(ctx(t), "mattermost", name); !ok || got.Sub != "sub-a" {
		t.Fatalf("the record names %q, which resolves to %+v (%v)", name, got, ok)
	}
}

// a's record names another name while the key of `alice` is still a's: the
// login with `alice` touches that key. Set up so, with a hook at the point
// before the record is written.
func staleHolder(t *testing.T) *Store {
	s, _, _ := imported3(t)
	if err := s.holdAccount(ctx(t), "sub-a", "mattermost", "zed", "", true); err != nil {
		t.Fatal(err)
	}
	if _, err := s.kv.Put(ctx(t), s.mustKey("mattermost", "alice"), []byte("sub-a")); err != nil {
		t.Fatal(err)
	}
	return s
}

// The touch never takes a key another identity holds now: the login fails,
// and the name stays the other's (d2f798's probe).
func TestTheTouchNeverTakesAnotherIdentitysKey(t *testing.T) {
	s := staleHolder(t)
	once := true
	t.Cleanup(SetAccountStepForTest(func(at string) error {
		if at == "key moved" && once {
			once = false
			_, rev, _, _, _ := s.Account(ctx(t), "mattermost", "alice")
			if _, err := s.PutAccount(ctx(t), "sub-c", "mattermost", "alice", rev); err != nil {
				t.Error(err)
			}
		}
		return nil
	}))
	if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "alice"); !errors.Is(err, ErrConflict) {
		t.Fatalf("the login did not fail: %v", err)
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); !ok || id.Sub != "sub-c" {
		t.Fatalf("alice resolves to %+v %v", id, ok)
	}
	if listsAlice(t, s, "sub-a") {
		t.Fatal("a's record names a key it does not hold")
	}
}

// A key gone before the touch is made again for the login's holder.
func TestTheTouchRecreatesAKeyThatIsGone(t *testing.T) {
	s := staleHolder(t)
	once := true
	t.Cleanup(SetAccountStepForTest(func(at string) error {
		if at == "key moved" && once {
			once = false
			if err := s.kv.Delete(ctx(t), s.mustKey("mattermost", "alice")); err != nil {
				t.Error(err)
			}
		}
		return nil
	}))
	if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "alice"); err != nil {
		t.Fatal(err)
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); !ok || id.Sub != "sub-a" {
		t.Fatalf("alice resolves to %+v %v", id, ok)
	}
}

// Another identity takes the key after the touch, before the record is
// checked: the login fails instead of leaving a record without its key.
func TestAKeyTakenAfterTheTouchFailsTheLogin(t *testing.T) {
	s := staleHolder(t)
	once := true
	t.Cleanup(SetAccountStepForTest(func(at string) error {
		if at == "holder put" && once {
			once = false
			// c's move, stopped before it released a: the key and c's record only
			if _, err := s.kv.Put(ctx(t), s.mustKey("mattermost", "alice"), []byte("sub-c")); err != nil {
				t.Error(err)
			}
			if err := s.holdAccount(ctx(t), "sub-c", "mattermost", "alice", "sub-a", true); err != nil {
				t.Error(err)
			}
		}
		return nil
	}))
	if _, err := s.ClaimAccount(ctx(t), "sub-a", "mattermost", "alice"); !errors.Is(err, ErrConflict) {
		t.Fatalf("the login did not fail: %v", err)
	}
	if id, ok, _ := s.ByAccount(ctx(t), "mattermost", "alice"); !ok || id.Sub != "sub-c" {
		t.Fatalf("alice resolves to %+v %v", id, ok)
	}
	if listsAlice(t, s, "sub-a") {
		t.Fatal("a's record names a key another identity holds")
	}
}

// A channel's chat ids are checked on write (RT-6.39 step 6): one known product,
// a 26-character a-z0-9 id; one bad id would drop an agent's whole channel record.
func TestAChannelsChatIdsAreChecked(t *testing.T) {
	s, _ := open(t)
	good := "abcdefghijklmnopqrstuvwxyz"
	for name, ids := range map[string]map[string]string{
		"product": {"slack": good},
		"short":   {"mattermost": "abc"},
		"upper":   {"mattermost": "ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
		"long":    {"mattermost": good + "a"},
		"empty":   {"mattermost": ""},
	} {
		if _, err := s.PutChannel(ctx(t), Channel{Name: "bad" + name, ChatIDs: ids}, 0); !errors.Is(err, ErrBadKey) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if _, err := s.PutChannel(ctx(t), Channel{Name: "good", ChatIDs: map[string]string{"mattermost": good}}, 0); err != nil {
		t.Fatal(err)
	}
}

// A retired home takes no writes: the redeem of a confirmed claim skips it
// (RT-6.50).
func TestARetiredHomeTakesNoMemberFromAClaim(t *testing.T) {
	s, _ := open(t)
	if _, err := s.PutChannel(ctx(t), Channel{Name: "gone", Owner: "sub-o", Members: []string{"sub-o"},
		Retired: &Retired{By: "sub-o", At: time.Now()}}, 0); err != nil {
		t.Fatal(err)
	}
	if _, err := s.PutChannel(ctx(t), Channel{Name: "live", Owner: "sub-o", Members: []string{"sub-o"}}, 0); err != nil {
		t.Fatal(err)
	}
	if err := s.addMember(ctx(t), "gone", "sub-new"); err != nil {
		t.Fatal(err)
	}
	if err := s.addMember(ctx(t), "live", "sub-new"); err != nil {
		t.Fatal(err)
	}
	if c, _, _, _ := s.Channel(ctx(t), "gone"); len(c.Members) != 1 {
		t.Fatalf("a retired home took a member: %+v", c)
	}
	if c, _, _, _ := s.Channel(ctx(t), "live"); len(c.Members) != 2 {
		t.Fatalf("a live home did not: %+v", c)
	}
}

// ADR-023 point 5, RT-6.50 step 8: a halted or retired channel grants nothing,
// public or not, and lifting the halt grants again.
func TestAHaltedOrRetiredChannelGrantsNothing(t *testing.T) {
	s, _ := open(t)
	for _, c := range []Channel{
		{Name: "halted", Owner: "sub-a", Members: []string{"sub-a", "sub-bob"}, Halt: &Halt{By: "sub-a"}},
		{Name: "retired", Owner: "sub-a", Members: []string{"sub-a", "sub-bob"}, Retired: &Retired{By: "sub-a"}},
		{Name: "pubhalt", Owner: "sub-a", Public: true, Halt: &Halt{By: "sub-a"}},
	} {
		if _, err := s.PutChannel(ctx(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	names := []string{"halted", "retired", "pubhalt"}
	got, err := s.Memberships(ctx(t), "sub-bob", names)
	if err != nil {
		t.Fatal(err)
	}
	for _, n := range names {
		if got[n] {
			t.Errorf("%s granted while halted or retired", n)
		}
	}
	c, rev, _, err := s.Channel(ctx(t), "halted")
	if err != nil {
		t.Fatal(err)
	}
	c.Halt = nil
	if _, err := s.PutChannel(ctx(t), c, rev); err != nil {
		t.Fatal(err)
	}
	if got, err := s.Memberships(ctx(t), "sub-bob", []string{"halted"}); err != nil || !got["halted"] {
		t.Fatalf("after the lift: %v, %v", got, err)
	}
}
