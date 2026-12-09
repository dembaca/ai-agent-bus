package mattermost

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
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
			_, _ = w.Write([]byte(`{"id":"chan1"}`))
		}
	})
	id, found, err := m.HomeChannel(context.Background(), "web-app")
	if err != nil || !found || id != "chan1" {
		t.Fatalf("%q %v %v", id, found, err)
	}
	r := rig.all()[0]
	if r.method != "GET" || r.path != "/api/v4/teams/team-id/channels/name/web-app" || r.query != "include_deleted=true" {
		t.Fatalf("request %+v", r)
	}
	status = http.StatusNotFound
	if id, found, err := m.HomeChannel(context.Background(), "web-app"); err != nil || found || id != "" {
		t.Fatalf("404: %q %v %v", id, found, err)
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
	id, err := m.CreatePrivateChannel(context.Background(), "web-app", "Web App")
	if err != nil || id != "newchan" {
		t.Fatalf("%q %v", id, err)
	}
	r := rig.all()[0]
	if r.method != "POST" || r.path != "/api/v4/channels" {
		t.Fatalf("request %+v", r)
	}
	for k, v := range map[string]string{"type": "P", "team_id": "team-id", "name": "web-app", "display_name": "Web App"} {
		if r.body[k] != v {
			t.Errorf("body[%s] = %q, want %q", k, r.body[k], v)
		}
	}
}

func TestAddMemberAddsToTeamThenChannel(t *testing.T) {
	m, rig := homesServer(t, nil)
	if err := m.AddMember(context.Background(), "chan1", "u1"); err != nil {
		t.Fatal(err)
	}
	rs := rig.all()
	if len(rs) != 2 || rs[0].path != "/api/v4/teams/team-id/members" || rs[0].body["user_id"] != "u1" ||
		rs[1].path != "/api/v4/channels/chan1/members" || rs[1].body["user_id"] != "u1" {
		t.Fatalf("requests %+v", rs)
	}
}

func TestAddMemberGoesOnWhenTheTeamAddFailsOtherwise(t *testing.T) {
	m, rig := homesServer(t, func(w http.ResponseWriter, r *http.Request, _ map[string]string) {
		if r.URL.Path == "/api/v4/teams/team-id/members" {
			http.Error(w, `{"id":"app.team.join_user_to_team.already"}`, http.StatusBadRequest)
			return
		}
		_, _ = w.Write([]byte(`{}`))
	})
	if err := m.AddMember(context.Background(), "chan1", "u1"); err != nil {
		t.Fatal(err)
	}
	if rs := rig.all(); len(rs) != 2 || rs[1].path != "/api/v4/channels/chan1/members" {
		t.Fatalf("requests %+v", rs)
	}
}

func TestAddMemberTeamFullStops(t *testing.T) {
	m, rig := homesServer(t, func(w http.ResponseWriter, r *http.Request, _ map[string]string) {
		if r.URL.Path == "/api/v4/teams/team-id/members" {
			http.Error(w, `{"id":"app.team.join_user_to_team.save_member.max_accounts.app_error"}`, http.StatusBadRequest)
			return
		}
		_, _ = w.Write([]byte(`{}`))
	})
	err := m.AddMember(context.Background(), "chan1", "u1")
	if err == nil {
		t.Fatal("team full: no error")
	}
	for _, r := range rig.all() {
		if r.path == "/api/v4/channels/chan1/members" {
			t.Fatal("channel add after team full")
		}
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
