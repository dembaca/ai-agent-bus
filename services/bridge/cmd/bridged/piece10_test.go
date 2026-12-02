package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mm"
)

// adminOwners, the DM relay's owner check: an owner that is a guest account
// names nobody (#486 review), as the carried posts' proof refuses it; so do a
// bot and a deactivated account, and the account fields come with the read.
func TestAdminOwnersRefusesAGuestOwner(t *testing.T) {
	users := map[string]mm.User{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.URL.Path == "/api/v4/bots/bot0000000000000000000000a":
			_, _ = w.Write([]byte(`{"owner_id":"u00000000000000000000000a"}`))
		case strings.HasPrefix(r.URL.Path, "/api/v4/users/"):
			u := users[strings.TrimPrefix(r.URL.Path, "/api/v4/users/")]
			roles := "system_user"
			if u.Guest {
				roles = "system_user system_guest"
			}
			body, _ := json.Marshal(map[string]any{
				"id": u.ID, "username": u.Username, "is_bot": u.IsBot,
				"delete_at": func() int64 {
					if u.Deactivated {
						return 1
					}
					return 0
				}(),
				"roles": roles, "auth_service": u.AuthService, "auth_data": u.AuthData,
			})
			_, _ = w.Write(body)

		default:
			http.Error(w, "no such route", http.StatusNotFound)
		}
	}))
	defer srv.Close()

	owner := mm.User{ID: "u00000000000000000000000a", Username: "alice",
		AuthService: "openid", AuthData: "k1"}
	users[owner.ID] = owner
	owners := adminOwners{mm.New(srv.URL, "t")}

	// a person: the owner and the fields that bind the account to the anchor
	native, ok := owners.NativeOwner(context.Background(), "bot0000000000000000000000a")
	if !ok || native.Username != "alice" || native.UserID != owner.ID ||
		native.AuthService != "openid" || native.AuthData != "k1" {
		t.Fatalf("a person: %+v ok=%v", native, ok)
	}
	// a guest binds an account to nobody: no owner
	users[owner.ID] = mm.User{ID: owner.ID, Username: "alice", Guest: true,
		AuthService: "openid", AuthData: "k1"}
	if _, ok = owners.NativeOwner(context.Background(), "bot0000000000000000000000a"); ok {
		t.Fatal("a guest owner names nobody")
	}
	// a bot account: no owner
	users[owner.ID] = mm.User{ID: owner.ID, Username: "alice", IsBot: true,
		AuthService: "openid", AuthData: "k1"}
	if _, ok = owners.NativeOwner(context.Background(), "bot0000000000000000000000a"); ok {
		t.Fatal("a bot owner names nobody")
	}
}
