package mattermost

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/registrar/core"
)

// #505: a Mattermost team takes members up to MaxUsersPerTeam, active ones only. The adapter reads
// both numbers, and a bot refused a place for want of one says so instead of failing on a missing
// team member two calls later.

func teamServer(t *testing.T, active int, limit string, refuse bool, channelCalls *atomic.Int32) *httptest.Server {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/v4/teams/name/agents", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"id":"team-id","name":"agents"}`))
	})
	mux.HandleFunc("GET /api/v4/teams/team-id/stats", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"team_id":"team-id","total_member_count":99,"active_member_count":` + itoa(active) + `}`))
	})
	mux.HandleFunc("GET /api/v4/config", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"TeamSettings":{"MaxUsersPerTeam":` + limit + `,"SiteName":"x"}}`))
	})
	mux.HandleFunc("POST /api/v4/teams/team-id/members", func(w http.ResponseWriter, _ *http.Request) {
		if refuse {
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"id":"app.team.join_user_to_team.save_member.max_accounts.app_error","message":"Unable to create team member"}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	})
	mux.HandleFunc("/api/v4/teams/team-id/channels/", func(w http.ResponseWriter, _ *http.Request) {
		channelCalls.Add(1)
		http.Error(w, "no", http.StatusNotFound)
	})
	ts := httptest.NewServer(mux)
	t.Cleanup(ts.Close)
	return ts
}

func itoa(n int) string { return strconv.Itoa(n) }

func TestTeamUsageReadsTheActiveMembersAndTheLimit(t *testing.T) {
	var calls atomic.Int32
	ts := teamServer(t, 41, "50", false, &calls)
	m := &Adapter{Cfg: Config{URL: ts.URL, Token: adminToken, Team: "agents"}, Log: quiet()}
	active, limit, err := m.TeamUsage(context.Background())
	if err != nil || active != 41 || limit != 50 {
		t.Fatalf("usage %d of %d, %v", active, limit, err)
	}
}

func TestABotRefusedForWantOfAPlaceGetsTheTeamFullErrorAndNoChannelCall(t *testing.T) {
	var calls atomic.Int32
	ts := teamServer(t, 50, "50", true, &calls)
	m := &Adapter{Cfg: Config{URL: ts.URL, Token: adminToken, Team: "agents"}, Log: quiet()}
	_, err := m.JoinChannel(context.Background(), core.Agent{ID: "bot-id", Username: "agent-x"}, "web-app")
	if !errors.Is(err, ErrTeamFull) {
		t.Fatalf("error %v, want ErrTeamFull", err)
	}
	for _, want := range []string{"50 of 50 active members", "MaxUsersPerTeam", "CB_BRIDGE_MM_BOT_KEEP"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("%q misses %q", err, want)
		}
	}
	if calls.Load() != 0 {
		t.Fatalf("%d channel calls after a refused team add: the cause would be hidden by a 404", calls.Load())
	}
}
