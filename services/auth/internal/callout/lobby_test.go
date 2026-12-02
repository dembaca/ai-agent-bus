package callout

import (
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/ai-agent-bus/services/auth/internal/directory"
)

// lobbyRefused is the audit line of a lobby the owner is no member of.
const lobbyRefused = `"channel":"\"lobby\"","reason":"not a member"`

// publishes checks each subject's publish against want (true: denied).
func publishes(t *testing.T, a *agent, want map[string]bool) {
	t.Helper()
	for subj, denied := range want {
		if err := a.nc.Publish(subj, []byte("{}")); err != nil {
			t.Fatal(err)
		}
		if got := a.denied(t); got != denied {
			t.Errorf("publish %s: denied %v, want %v", subj, got, denied)
		}
	}
}

// RT-6.41, RT-6.35: the lobby needs a membership like any channel: the
// membership lookup is asked about it. A member keeps everything as before:
// by the flag the post right, and with the lobby as the home also its crown
// claim and its ask record, and the lobby's consumers (its posts, its people
// and the console's answers).
func TestALobbyMemberGetsTheLobby(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	c.chat.Channels["bob"] = []string{"home", "secret", "lobby"}
	rec := &recordingChannels{Channels: c.chat}
	c.svc.channels = rec

	byFlag, err := c.login("bob", newHost(), Hello{Home: "home", Lobby: true})
	if err != nil {
		t.Fatal(err)
	}
	publishes(t, byFlag, map[string]bool{
		"bus.ch.lobby." + byFlag.name: false, "bus.ch.home." + byFlag.name: false,
		"presence.crown.home." + byFlag.name: false, "presence.crown.lobby." + byFlag.name: true,
	})

	home, err := c.login("bob", newHost(), Hello{Home: "lobby", Guests: []string{"home"}})
	if err != nil {
		t.Fatal(err)
	}
	publishes(t, home, map[string]bool{
		"bus.ch.lobby." + home.name: false, "presence.crown.lobby." + home.name: false,
		"presence.ask.lobby." + home.name: false, "presence.crown.home." + home.name: true,
	})
	for name, filter := range map[string]string{"_ch_lobby": "bus.ch.lobby.*", "_hu_lobby": "bus.ans.lobby.*"} {
		ci := c.info("BUS", home.name+name)
		if ci == nil || !slices.Contains(append(ci.Config.FilterSubjects, ci.Config.FilterSubject), filter) {
			t.Errorf("lobby consumer %s: %+v", name, ci)
		}
	}
	if ci := c.info("PRESENCE", home.name+"_presence"); ci == nil || !slices.Contains(ci.Config.FilterSubjects, "presence.crown.lobby.*") {
		t.Errorf("presence consumer without the lobby: %+v", ci)
	}
	rec.mu.Lock()
	asked := slices.Clone(rec.asked)
	rec.mu.Unlock()
	if n := strings.Count(strings.Join(asked, ","), "lobby"); n != 2 {
		t.Errorf("the lookup was asked about the lobby %d times, want 2: %v", n, asked)
	}
	if strings.Contains(c.logs.String(), lobbyRefused) {
		t.Errorf("a member's lobby refused:\n%s", c.logs.String())
	}
}

// RT-6.41, RT-6.35: an owner who is no member of the lobby gets none of it,
// by the flag or by the home: no post right, no crown claim, no ask record,
// no lobby consumers; the login is issued for the channels it was granted,
// and the refusal is logged like any other.
func TestALobbyNonMemberGetsNoLobby(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup() // bob: home and secret, no lobby
	for _, hello := range []Hello{
		{Home: "home", Lobby: true},
		{Home: "home", Guests: []string{"lobby"}},
		{Home: "lobby", Guests: []string{"home"}},
		{Home: "lobby", Guests: []string{"home"}, Lobby: true},
	} {
		a, err := c.login("bob", newHost(), hello)
		if err != nil {
			t.Fatalf("%+v: %v", hello, err)
		}
		publishes(t, a, map[string]bool{
			"bus.ch.home." + a.name: false, "presence.member.home." + a.name: false,
			"bus.ch.lobby." + a.name: true, "presence.crown.lobby." + a.name: true,
			"presence.ask.lobby." + a.name: true, "presence.member.lobby." + a.name: true,
		})
		for _, name := range []string{"_ch_lobby", "_hu_lobby"} {
			if ci := c.info("BUS", a.name+name); ci != nil {
				t.Errorf("%+v: lobby consumer %s", hello, name)
			}
		}
		if ci := c.info("PRESENCE", a.name+"_presence"); ci == nil || slices.Contains(ci.Config.FilterSubjects, "presence.crown.lobby.*") {
			t.Errorf("%+v: presence consumer reads the lobby's crowns", hello)
		}
	}
	if !strings.Contains(c.logs.String(), lobbyRefused) {
		t.Errorf("no refusal of the lobby logged:\n%s", c.logs.String())
	}
}

// RT-6.41: after the import the directory answers; a lobby it holds no record
// of, or one it holds without the owner among its members (bridged, with its
// chat id, but no member list yet), is refused with its reason and the login
// issued for the rest, at once. A record naming the owner's sub grants it.
func TestALobbyTheDirectoryDoesNotHoldIsRefused(t *testing.T) {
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
	l.svc.channels = directory.Channels{Store: dir, Fallback: l.chat}
	l.chat.Channels["alice"] = []string{"home", "lobby"} // Mattermost would say yes: the directory decides now
	if _, err := dir.Login(ctx5(t), "sub-alice", "alice", "alice"); err != nil {
		t.Fatal(err)
	}
	if _, err := dir.PutChannel(ctx5(t), directory.Channel{Name: "home", Members: []string{"sub-alice"}}, 0); err != nil {
		t.Fatal(err)
	}
	if err := dir.MarkImported(ctx5(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	login := func(hello Hello) *agent {
		t.Helper()
		start := time.Now()
		a, err := l.connect("alice", l.realm.Token("alice", nil), hello, nil)
		if err != nil {
			t.Fatalf("%+v: %v", hello, err)
		}
		if d := time.Since(start); d > 2*time.Second {
			t.Errorf("%+v: the login took %v", hello, d)
		}
		return a
	}
	refused := func(stage string) {
		t.Helper()
		for _, hello := range []Hello{{Home: "home", Lobby: true}, {Home: "lobby", Guests: []string{"home"}}} {
			a := login(hello)
			publishes(t, a, map[string]bool{
				"bus.ch.home." + a.name:  false,
				"bus.ch.lobby." + a.name: true, "presence.crown.lobby." + a.name: true, "presence.ask.lobby." + a.name: true,
			})
		}
		if !strings.Contains(l.logs.String(), lobbyRefused) {
			t.Errorf("%s: no refusal of the lobby logged:\n%s", stage, l.logs.String())
		}
	}

	refused("no record")
	// Bridged: the record with the chat's id, but no member list.
	lobby := directory.Channel{Name: "lobby", ChatIDs: map[string]string{"mattermost": "lobbyidlobbyidlobbyidlob12"}}
	rev, err := dir.PutChannel(ctx5(t), lobby, 0)
	if err != nil {
		t.Fatal(err)
	}
	refused("no members")

	lobby.Members = []string{"sub-alice"}
	if _, err := dir.PutChannel(ctx5(t), lobby, rev); err != nil {
		t.Fatal(err)
	}
	a := login(Hello{Home: "lobby", Guests: []string{"home"}})
	publishes(t, a, map[string]bool{
		"bus.ch.lobby." + a.name: false, "presence.crown.lobby." + a.name: false, "presence.ask.lobby." + a.name: false,
	})
}

// #428: a hello that asks for the lobby while CB_AUTH_LOBBY is unset is told so in the log,
// and no lobby is granted: before, it was silent and the session lost the lobby without a trace.
func TestAnUnsetLobbyWarnsAndGrantsNone(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	c.chat.Channels["bob"] = []string{"home", "secret", "lobby"}
	c.svc.cfg.Lobby = ""
	before := len(c.logs.String())
	a, err := c.login("bob", newHost(), Hello{Home: "home", Lobby: true, LobbyName: "agents"})
	if err != nil {
		t.Fatal(err)
	}
	logged := c.logs.String()[before:]
	if !strings.Contains(logged, "CB_AUTH_LOBBY is unset") {
		t.Errorf("no warning that the lobby is unconfigured: %s", logged)
	}
	publishes(t, a, map[string]bool{"bus.ch.lobby." + a.name: true, "bus.ch.home." + a.name: false})
}

// #428: the hello names its lobby; another name than this service's CB_AUTH_LOBBY warns, and
// the configured lobby is granted as before.
func TestALobbyNameMismatchWarns(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	c.chat.Channels["bob"] = []string{"home", "lobby"}
	before := len(c.logs.String())
	a, err := c.login("bob", newHost(), Hello{Home: "home", Lobby: true, LobbyName: "agents"})
	if err != nil {
		t.Fatal(err)
	}
	logged := c.logs.String()[before:]
	if !strings.Contains(logged, "names another lobby") || !strings.Contains(logged, "CB_AUTH_LOBBY") {
		t.Errorf("no mismatch warning: %s", logged)
	}
	publishes(t, a, map[string]bool{"bus.ch.lobby." + a.name: false})
}

// #428's review: a hello from a host before this release carries the flag and no name; it gets
// the lobby as before and no warning.
func TestAnOldHelloWithoutTheLobbyNameStaysSilent(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	c.chat.Channels["bob"] = []string{"home", "lobby"}
	before := len(c.logs.String())
	a, err := c.login("bob", newHost(), Hello{Home: "home", Lobby: true})
	if err != nil {
		t.Fatal(err)
	}
	logged := c.logs.String()[before:]
	if strings.Contains(logged, "CB_AUTH_LOBBY") || strings.Contains(logged, "another lobby") {
		t.Errorf("a hello without a lobby name was warned about: %s", logged)
	}
	publishes(t, a, map[string]bool{"bus.ch.lobby." + a.name: false})
}

// #428's review: a lobby name a log line would drown in is cut (`%.64q`), never logged whole.
func TestALongLobbyNameIsCutInTheLog(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	c.chat.Channels["bob"] = []string{"home", "lobby"}
	long := strings.Repeat("a", 100)
	before := len(c.logs.String())
	if _, err := c.login("bob", newHost(), Hello{Home: "home", Lobby: true, LobbyName: long}); err != nil {
		t.Fatal(err)
	}
	logged := c.logs.String()[before:]
	if !strings.Contains(logged, "names another lobby") {
		t.Fatalf("no mismatch warning: %s", logged)
	}
	if strings.Contains(logged, long) {
		t.Errorf("the long name went into the log whole: %s", logged)
	}
}
