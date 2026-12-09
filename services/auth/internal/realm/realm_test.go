package realm

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

const secretValue = "s3cr3t-value"

type fake struct {
	tokens   atomic.Int32
	userCode int
	expires  int
	srv      *httptest.Server
}

func newFake(t *testing.T, code int) (*fake, *Client) {
	t.Helper()
	f := &fake{userCode: code, expires: 300}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/realms/bus/protocol/openid-connect/token":
			u, p, ok := r.BasicAuth()
			if !ok || u != "cl" || p != secretValue || r.FormValue("grant_type") != "client_credentials" {
				w.WriteHeader(401)
				return
			}
			f.tokens.Add(1)
			tok, _ := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.RegisteredClaims{Subject: "svc-1"}).SignedString([]byte("k"))
			_, _ = w.Write([]byte(`{"access_token":"` + tok + `","expires_in":` + strconv.Itoa(f.expires) + `}`))
		case strings.HasPrefix(r.URL.Path, "/admin/realms/bus/users/"):
			if !strings.HasPrefix(r.Header.Get("Authorization"), "Bearer ") {
				w.WriteHeader(401)
				return
			}
			w.WriteHeader(f.userCode)
			_, _ = w.Write([]byte(`{"enabled":false}`))
		default:
			w.WriteHeader(404)
		}
	}))
	t.Cleanup(f.srv.Close)
	c, err := New(Config{Issuer: f.srv.URL + "/realms/bus", ClientID: "cl", Secret: secretValue})
	if err != nil {
		t.Fatal(err)
	}
	return f, c
}

func TestExistsAnswers(t *testing.T) {
	for _, tc := range []struct {
		code   int
		exists bool
		err    bool
	}{{200, true, false}, {404, false, false}, {403, false, true}, {401, false, true}, {500, false, true}} {
		_, c := newFake(t, tc.code)
		ok, err := c.Exists(context.Background(), "abc-123")
		if ok != tc.exists || (err != nil) != tc.err {
			t.Errorf("%d: got %v, %v", tc.code, ok, err)
		}
		if err != nil && strings.Contains(err.Error(), secretValue) {
			t.Errorf("secret in error: %v", err)
		}
	}
}

func TestExistsRejectsBadSub(t *testing.T) {
	f, c := newFake(t, 200)
	for _, s := range []string{"", "a/b", "../x", "a b"} {
		if ok, err := c.Exists(context.Background(), s); ok || err == nil {
			t.Errorf("%q accepted", s)
		}
	}
	if f.tokens.Load() != 0 {
		t.Error("a bad sub fetched a token")
	}
}

func TestSelf(t *testing.T) {
	_, c := newFake(t, 200)
	if err := c.Self(context.Background()); err != nil {
		t.Fatal(err)
	}
	_, c = newFake(t, 403)
	if err := c.Self(context.Background()); err == nil {
		t.Fatal("forbidden accepted")
	}
}

func TestTokenCache(t *testing.T) {
	f, c := newFake(t, 200)
	now := time.Unix(1000, 0)
	c.now = func() time.Time { return now }
	for range 3 {
		if _, err := c.Exists(context.Background(), "u1"); err != nil {
			t.Fatal(err)
		}
	}
	if n := f.tokens.Load(); n != 1 {
		t.Fatalf("tokens %d", n)
	}
	now = now.Add(269 * time.Second)
	_, _ = c.Exists(context.Background(), "u1")
	if n := f.tokens.Load(); n != 1 {
		t.Fatalf("refetched early: %d", n)
	}
	now = now.Add(2 * time.Second) // 271 s: within 30 s of 300
	_, _ = c.Exists(context.Background(), "u1")
	if n := f.tokens.Load(); n != 2 {
		t.Fatalf("not refetched: %d", n)
	}
}

func TestTokenRefused(t *testing.T) {
	f, _ := newFake(t, 200)
	c, _ := New(Config{Issuer: f.srv.URL + "/realms/bus", ClientID: "cl", Secret: "wrong"})
	_, err := c.Exists(context.Background(), "u1")
	if err == nil || strings.Contains(err.Error(), "wrong") {
		t.Fatalf("err %v", err)
	}
}

func TestAdminBase(t *testing.T) {
	for in, want := range map[string]string{
		"https://kc.example/realms/bus":      "https://kc.example/admin/realms/bus",
		"https://kc.example/realms/bus/":     "https://kc.example/admin/realms/bus",
		"https://kc.example/auth/realms/bus": "https://kc.example/auth/admin/realms/bus",
	} {
		got, err := AdminBase(in)
		if err != nil || got != want {
			t.Errorf("%s: %q, %v", in, got, err)
		}
	}
	for _, in := range []string{"https://kc.example", "https://kc.example/realms/", "https://kc.example/realms/a/b", "nonsense", ""} {
		if _, err := AdminBase(in); err == nil {
			t.Errorf("%q accepted", in)
		}
	}
}

func TestNewRefuses(t *testing.T) {
	if _, err := New(Config{Issuer: "http://kc.example/realms/bus", ClientID: "a", Secret: "b"}); err == nil {
		t.Error("plain http accepted")
	}
	if _, err := New(Config{Issuer: "https://kc.example/realms/bus", ClientID: "a"}); err == nil {
		t.Error("missing secret accepted")
	}
}
