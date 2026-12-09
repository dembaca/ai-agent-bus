package mattermost

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
)

type seenReq struct {
	method, path, query string
	body                map[string]string
}

type homesRig struct {
	mu   sync.Mutex
	reqs []seenReq
}

func (r *homesRig) all() []seenReq {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]seenReq(nil), r.reqs...)
}

// homesServer fakes the team lookup and records every other request; h answers
// the rest (nil: 200 {}).
func homesServer(t *testing.T, h func(w http.ResponseWriter, r *http.Request, body map[string]string)) (*Adapter, *homesRig) {
	t.Helper()
	rig := &homesRig{}
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/v4/teams/name/agents" {
			_, _ = w.Write([]byte(`{"id":"team-id","name":"agents"}`))
			return
		}
		var body map[string]string
		_ = json.NewDecoder(r.Body).Decode(&body)
		rig.mu.Lock()
		rig.reqs = append(rig.reqs, seenReq{r.Method, r.URL.Path, r.URL.RawQuery, body})
		rig.mu.Unlock()
		if h != nil {
			h(w, r, body)
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	t.Cleanup(ts.Close)
	return &Adapter{Cfg: Config{URL: ts.URL, Token: adminToken, Team: "agents"}, Log: quiet()}, rig
}

func TestHomeChannel(t *testing.T) {
	status := http.StatusOK
	m, rig := homesServer(t, func(w http.ResponseWriter, _ *http.Request, _ map[string]string) {
		w.WriteHeader(status)
		if status == http.StatusOK {
			_, _ = w.Write([]byte(`{"id":"chan1","purpose":"The choirbus home web-app (bridge-1)","delete_at":1700000000}`))
		}
	})
	facts, found, err := m.HomeChannel(context.Background(), "web-app")
	if err != nil || !found || facts.ID != "chan1" || facts.Purpose != "The choirbus home web-app (bridge-1)" ||
		facts.DeleteAt != 1700000000 {
		t.Fatalf("%+v %v %v", facts, found, err)
	}
	r := rig.all()[0]
	if r.method != "GET" || r.path != "/api/v4/teams/team-id/channels/name/web-app" || r.query != "include_deleted=true" {
		t.Fatalf("request %+v", r)
	}
	status = http.StatusNotFound
	if facts, found, err := m.HomeChannel(context.Background(), "web-app"); err != nil || found || facts != (homes.ChannelFacts{}) {
		t.Fatalf("404: %+v %v %v", facts, found, err)
	}
	status = http.StatusInternalServerError
	if _, _, err := m.HomeChannel(context.Background(), "web-app"); err == nil {
		t.Fatal("500: no error")
	}
}

func TestCreatePrivateChannel(t *testing.T) {
	m, rig := homesServer(t, func(w http.ResponseWriter, _ *http.Request, _ map[string]string) {
		_, _ = w.Write([]byte(`{"id":"newchan"}`))
	})
	id, err := m.CreatePrivateChannel(context.Background(), "web-app", "Web App", "The choirbus home (bridge-abc)")
	if err != nil || id != "newchan" {
		t.Fatalf("%q %v", id, err)
	}
	r := rig.all()[0]
	if r.method != "POST" || r.path != "/api/v4/channels" {
		t.Fatalf("request %+v", r)
	}
	for k, v := range map[string]string{"type": "P", "team_id": "team-id", "name": "web-app", "display_name": "Web App",
		"purpose": "The choirbus home (bridge-abc)"} {
		if r.body[k] != v {
			t.Errorf("body[%s] = %q, want %q", k, r.body[k], v)
		}
	}
}

func TestAddMemberOnlyPostsTheChannelMember(t *testing.T) {
	m, rig := homesServer(t, nil)
	if err := m.AddMember(context.Background(), "chan1", "u1"); err != nil {
		t.Fatal(err)
	}
	rs := rig.all()
	if len(rs) != 1 || rs[0].method != "POST" || rs[0].path != "/api/v4/channels/chan1/members" ||
		rs[0].body["user_id"] != "u1" {
		t.Fatalf("requests %+v", rs)
	}
	for _, r := range rs {
		if strings.Contains(r.path, "/teams/") {
			t.Fatalf("a team call: %+v", r)
		}
	}
}

func TestPerson(t *testing.T) {
	teamStatus, teamBody := http.StatusOK, `{"delete_at":0}`
	userBody := `{"auth_service":"oidc","auth_data":"sub-1","delete_at":0,"is_bot":false}`
	m, rig := homesServer(t, func(w http.ResponseWriter, r *http.Request, _ map[string]string) {
		switch r.URL.Path {
		case "/api/v4/users/u1":
			_, _ = w.Write([]byte(userBody))
		case "/api/v4/teams/team-id/members/u1":
			w.WriteHeader(teamStatus)
			if teamStatus == http.StatusOK {
				_, _ = w.Write([]byte(teamBody))
			}
		default:
			http.NotFound(w, r)
		}
	})
	ctx := context.Background()
	p, err := m.Person(ctx, "u1")
	if err != nil || p != (homes.PersonFacts{AuthService: "oidc", AuthData: "sub-1", InTeam: true}) {
		t.Fatalf("%+v %v", p, err)
	}
	rs := rig.all()
	if len(rs) != 2 || rs[0].method != "GET" || rs[0].path != "/api/v4/users/u1" ||
		rs[1].method != "GET" || rs[1].path != "/api/v4/teams/team-id/members/u1" {
		t.Fatalf("requests %+v", rs)
	}

	userBody = `{"auth_service":"oidc","auth_data":"sub-1","delete_at":5,"is_bot":true}`
	if p, err = m.Person(ctx, "u1"); err != nil || !p.Deleted || !p.Bot || !p.InTeam {
		t.Fatalf("deleted bot: %+v %v", p, err)
	}

	teamBody = `{"delete_at":9}`
	if p, err = m.Person(ctx, "u1"); err != nil || p.InTeam {
		t.Fatalf("left the team: %+v %v", p, err)
	}

	teamStatus = http.StatusNotFound
	if p, err = m.Person(ctx, "u1"); err != nil || p.InTeam || p.AuthData != "sub-1" {
		t.Fatalf("404 on the team member: %+v %v", p, err)
	}

	teamStatus = http.StatusInternalServerError
	if _, err = m.Person(ctx, "u1"); err == nil {
		t.Fatal("500 on the team member: no error")
	}
	if _, err = m.Person(ctx, "nobody"); err == nil {
		t.Fatal("unknown user: no error")
	}
}

func TestAddMemberChannelFailureIsAnError(t *testing.T) {
	m, _ := homesServer(t, func(w http.ResponseWriter, r *http.Request, _ map[string]string) {
		if r.URL.Path == "/api/v4/channels/chan1/members" {
			http.Error(w, "no", http.StatusForbidden)
			return
		}
		_, _ = w.Write([]byte(`{}`))
	})
	if err := m.AddMember(context.Background(), "chan1", "u1"); err == nil {
		t.Fatal("no error")
	}
}

func TestArchiveChannel(t *testing.T) {
	status := http.StatusOK
	m, rig := homesServer(t, func(w http.ResponseWriter, _ *http.Request, _ map[string]string) {
		w.WriteHeader(status)
	})
	if err := m.ArchiveChannel(context.Background(), "chan1"); err != nil {
		t.Fatal(err)
	}
	if r := rig.all()[0]; r.method != "DELETE" || r.path != "/api/v4/channels/chan1" {
		t.Fatalf("request %+v", r)
	}
	status = http.StatusNotFound
	if err := m.ArchiveChannel(context.Background(), "chan1"); err != nil {
		t.Fatalf("404: %v", err)
	}
	status = http.StatusInternalServerError
	if err := m.ArchiveChannel(context.Background(), "chan1"); err == nil {
		t.Fatal("500: no error")
	}
}
