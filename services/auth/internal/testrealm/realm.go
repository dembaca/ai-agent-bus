// Package testrealm is a Keycloak stand-in for tests, on the wire only: a
// real JWKS endpoint over httptest that serves the public half of an RSA key
// made in the test, and real access tokens signed with it by the JWT library.
package testrealm

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"math/big"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"

	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// The bus's client and the approvers' group of the test realm.
const (
	Client = "agent-bus"
	Group  = "bus-approvers"
	// MemberGroup is the bus's member group of the tests (CB_AUTH_MEMBER_GROUP): every token holds
	// it unless a test takes it away; Group (the approvers') is a different one.
	MemberGroup = "bus-members"
)

// Realm serves one signing key "k1".
type Realm struct {
	t   *testing.T
	srv *httptest.Server
	key *rsa.PrivateKey
}

// New starts a realm for the test.
func New(t *testing.T) *Realm {
	t.Helper()
	k, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	r := &Realm{t: t, key: k}
	b64 := base64.RawURLEncoding.EncodeToString
	r.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"keys": []map[string]string{{
			"kty": "RSA", "use": "sig", "alg": "RS256", "kid": "k1",
			"n": b64(k.N.Bytes()), "e": b64(big.NewInt(int64(k.E)).Bytes()),
		}}})
	}))
	t.Cleanup(r.srv.Close)
	return r
}

// Config is the token check's configuration for this realm.
func (r *Realm) Config() token.Config {
	return token.Config{Issuer: r.srv.URL + "/realms/test", JWKSURL: r.srv.URL + "/certs",
		ClientID: Client, ApproverGroup: Group}
}

// Verifier is a token check against this realm.
func (r *Realm) Verifier() *token.Verifier {
	r.t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	r.t.Cleanup(cancel)
	v, err := token.New(ctx, r.Config())
	if err != nil {
		r.t.Fatal(err)
	}
	return v
}

// Token is an access token of owner (its `sub` is "sub-<owner>"), edited by
// edit when not nil.
func (r *Realm) Token(owner string, edit func(jwt.MapClaims)) string {
	r.t.Helper()
	now := time.Now()
	c := jwt.MapClaims{
		"iss": r.srv.URL + "/realms/test", "aud": []string{Client, "account"}, "azp": Client,
		"typ": "Bearer", "sub": "sub-" + owner, "preferred_username": owner,
		"iat": now.Unix(), "exp": now.Add(5 * time.Minute).Unix(), "groups": []string{Group, MemberGroup},
	}
	if edit != nil {
		edit(c)
	}
	tok := jwt.NewWithClaims(jwt.SigningMethodRS256, c)
	tok.Header["kid"] = "k1"
	s, err := tok.SignedString(r.key)
	if err != nil {
		r.t.Fatal(err)
	}
	return s
}

// Chat is a channel directory: the channels each human is a member of.
type Chat struct {
	Channels map[string][]string // username → channels
}

// NewChat has the given humans.
func NewChat(names ...string) *Chat {
	c := &Chat{Channels: map[string][]string{}}
	for _, n := range names {
		c.Channels[n] = nil
	}
	return c
}

// Memberships implements callout.Channels.
func (c *Chat) Memberships(_ context.Context, name string, channels []string) (map[string]bool, error) {
	out := map[string]bool{}
	for _, want := range channels {
		for _, ch := range c.Channels[name] {
			if ch == want {
				out[want] = true
			}
		}
	}
	return out, nil
}

// ChatID is a chat id of a name: 26 characters of [a-z0-9], as Mattermost's
// ids are.
func ChatID(name string) string {
	h := sha256.Sum256([]byte(name))
	return hex.EncodeToString(h[:])[:26]
}
