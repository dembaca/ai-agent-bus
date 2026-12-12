package callout

import (
	"bytes"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"log/slog"
	"net/netip"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"

	"github.com/dembaca/choirbus/services/auth/internal/testrealm"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// The auth callout's limit per source (#652).

var limitT0 = time.Date(2026, 12, 7, 17, 0, 0, 0, time.UTC)

func limited(l Limit) *sources {
	return newSources(l.withDefaults(), slog.New(slog.DiscardHandler))
}

func admits(s *sources, host string, now time.Time) int {
	n := 0
	for s.admit(host, now) {
		n++
		if n > 100000 {
			break
		}
	}
	return n
}

func TestASourceOverItsBurstIsRefusedUntilItRefills(t *testing.T) {
	s := limited(Limit{Rate: 1, Burst: 3})
	if n := admits(s, "203.0.113.7", limitT0); n != 3 {
		t.Fatalf("admitted %d at once, want the burst of 3", n)
	}
	if !s.admit("203.0.113.8", limitT0) {
		t.Fatal("the next IPv4 address shares the bucket: one address is one source")
	}
	if s.admit("203.0.113.7", limitT0.Add(500*time.Millisecond)) {
		t.Fatal("admitted before a token came back")
	}
	if !s.admit("203.0.113.7", limitT0.Add(1100*time.Millisecond)) {
		t.Fatal("refused after a token came back")
	}
}

func TestARefusedLoginWeighsTenRequests(t *testing.T) {
	s := limited(Limit{Rate: 1, Burst: 30})
	if !s.admit("198.51.100.1", limitT0) {
		t.Fatal("first request refused")
	}
	s.failed("198.51.100.1", limitT0)
	if n := admits(s, "198.51.100.1", limitT0); n != 30-FailureWeight {
		t.Fatalf("after one failure %d more requests, want %d", n, 30-FailureWeight)
	}
	// A source that only fails: once its burst is spent, about one try per
	// FailureWeight seconds.
	s = limited(Limit{Rate: 1, Burst: 30})
	tries, at := 0, limitT0
	for at.Before(limitT0.Add(100 * time.Second)) {
		if s.admit("198.51.100.2", at) {
			tries++
			s.failed("198.51.100.2", at)
		}
		at = at.Add(100 * time.Millisecond)
	}
	if want := 30/FailureWeight + 100/FailureWeight; tries < want-1 || tries > want+1 {
		t.Fatalf("%d failing tries in 100 s, want about %d", tries, want)
	}
}

func TestIPv6CountsByItsSlash64(t *testing.T) {
	s := limited(Limit{Rate: 1, Burst: 2})
	if n := admits(s, "2001:db8:1:2::1", limitT0); n != 2 {
		t.Fatalf("admitted %d", n)
	}
	for _, same := range []string{"2001:db8:1:2::ffff", "[2001:db8:1:2:aaaa::9]", "2001:db8:1:2::1%eth0"} {
		if s.admit(same, limitT0) {
			t.Fatalf("%s is in the same /64 and was admitted", same)
		}
	}
	if !s.admit("2001:db8:1:3::1", limitT0) {
		t.Fatal("another /64 is another source")
	}
	if k, _ := sourceKey("::ffff:192.0.2.1"); k != "192.0.2.1" {
		t.Fatalf("an IPv4-mapped address keys as %q, want the IPv4 address", k)
	}
}

func TestAGatewayGetsTwentyTimesItsRateAndBurst(t *testing.T) {
	gw, err := ParseGateways("10.0.0.0/24, 2001:db8::5")
	if err != nil {
		t.Fatal(err)
	}
	s := limited(Limit{Rate: 1, Burst: 3, Gateways: gw})
	if n := admits(s, "10.0.0.17", limitT0); n != 3*GatewayFactor {
		t.Fatalf("the gateway admitted %d, want %d", n, 3*GatewayFactor)
	}
	if !s.admit("10.0.0.18", limitT0) {
		t.Fatal("a second gateway address shares the first's bucket")
	}
	// An IPv6 gateway is its own address, not its /64: a neighbour in the
	// /64 is an ordinary source.
	if n := admits(s, "2001:db8::6", limitT0); n != 3 {
		t.Fatalf("a neighbour of the IPv6 gateway admitted %d, want 3", n)
	}
	if n := admits(s, "2001:db8::5", limitT0); n != 3*GatewayFactor {
		t.Fatalf("the IPv6 gateway admitted %d, want %d", n, 3*GatewayFactor)
	}
}

func TestAWrongGatewayEntryIsAnError(t *testing.T) {
	for _, bad := range []string{"gateway.example.org", "10.0.0.0/33", "10.0.0.1, nope", "10.0.0.1:443"} {
		if _, err := ParseGateways(bad); err == nil {
			t.Errorf("%q was taken", bad)
		}
	}
	got, err := ParseGateways(" 192.0.2.10 ,,10.1.0.0/16, ::ffff:192.0.2.11")
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"192.0.2.10/32", "10.1.0.0/16", "192.0.2.11/32"}
	if fmt.Sprint(got) != fmt.Sprint(prefixes(t, want...)) {
		t.Fatalf("got %v, want %v", got, want)
	}
}

func prefixes(t *testing.T, ps ...string) []netip.Prefix {
	t.Helper()
	var out []netip.Prefix
	for _, p := range ps {
		out = append(out, netip.MustParsePrefix(p))
	}
	return out
}

// A spray of new addresses past the bound never wipes everyone's buckets: a
// flooder in debt keeps it, and a gateway's bucket is never evicted.
func TestASprayOfAddressesKeepsTheFloodersDebtAndTheGateway(t *testing.T) {
	gw, _ := ParseGateways("10.9.9.9")
	s := limited(Limit{Rate: 1, Burst: 30, Gateways: gw})
	admits(s, "10.9.9.9", limitT0) // the gateway spent
	for s.admit("198.51.100.66", limitT0) {
		s.failed("198.51.100.66", limitT0) // the flooder in debt
	}
	for i := range 3 * maxSources {
		s.admit(fmt.Sprintf("2001:db8:%x:%x::1", i>>16, i&0xffff), limitT0.Add(time.Duration(i)*time.Microsecond))
	}
	if len(s.by) > maxSources {
		t.Fatalf("%d buckets kept, the bound is %d", len(s.by), maxSources)
	}
	// Right after the spray (30 ms of it): the flooder has not earned a token back.
	at := limitT0.Add(31 * time.Millisecond)
	if s.admit("198.51.100.66", at) {
		t.Fatal("the spray wiped the flooder's debt")
	}
	if s.admit("10.9.9.9", at) && s.admit("10.9.9.9", at) && s.admit("10.9.9.9", at) {
		t.Fatal("the spray evicted the gateway's bucket: it is full again")
	}
}

func TestABucketThatFilledUpAgainGoesFirst(t *testing.T) {
	s := limited(Limit{Rate: 1, Burst: 30})
	for i := range maxSources {
		s.admit(fmt.Sprintf("10.%d.%d.%d", i>>16, (i>>8)&0xff, i&0xff), limitT0)
	}
	// An hour later every one of them is full again; the flooder is not.
	late := limitT0.Add(time.Hour)
	for s.admit("198.51.100.77", late) {
		s.failed("198.51.100.77", late)
	}
	if len(s.by) > maxSources {
		t.Fatalf("%d buckets", len(s.by))
	}
	if _, ok := s.by["198.51.100.77"]; !ok {
		t.Fatal("the flooder's bucket was evicted before the full ones")
	}
}

func TestTheLimitLogsOncePerSourceAndMinute(t *testing.T) {
	var logs bytes.Buffer
	s := newSources(Limit{Rate: 1, Burst: 1}.withDefaults(), slog.New(slog.NewJSONHandler(&logs, nil)))
	for i := range 100 {
		s.admit("192.0.2.50", limitT0.Add(time.Duration(i)*time.Millisecond))
	}
	if n := strings.Count(logs.String(), "rate limit per source"); n != 1 {
		t.Fatalf("%d info lines for one flood, want 1: %s", n, logs.String())
	}
	// Two minutes on, a token has come back: one more is admitted, the next is
	// refused and the minute's line counts every refusal since the first.
	s.admit("192.0.2.50", limitT0.Add(2*time.Minute))
	s.admit("192.0.2.50", limitT0.Add(2*time.Minute))
	if n := strings.Count(logs.String(), "rate limit per source"); n != 2 || !strings.Contains(logs.String(), `"refused":99`) {
		t.Fatalf("the minute's line does not count the refusals: %s", logs.String())
	}
}

func TestOffAdmitsEverything(t *testing.T) {
	s := limited(Limit{Off: true})
	for range 1000 {
		if !s.admit("192.0.2.1", limitT0) {
			t.Fatal("refused with the limit off")
		}
		s.failed("192.0.2.1", limitT0)
	}
}

type countingVerifier struct {
	Verifier
	n atomic.Int32
}

func (c *countingVerifier) Verify(ctx context.Context, raw string) (token.Identity, error) {
	c.n.Add(1)
	return c.Verifier.Verify(ctx, raw)
}

// Through the service: a source over its limit is refused before the token
// is checked (the verifier is never called), with ErrTooMany as the answer,
// while another source still reaches the check.
func TestASourceOverItsLimitNeverReachesTheTokenCheck(t *testing.T) {
	issuer, _ := nkeys.CreateAccount()
	r := testrealm.New(t)
	chat := testrealm.NewChat("alice")
	chat.Channels["alice"] = []string{"home", "lobby"}
	v := &countingVerifier{Verifier: r.Verifier()}
	s, err := New(Config{Account: "BUS", MemberGroup: testrealm.MemberGroup, Lobby: "lobby", Limit: Limit{Rate: 0.01, Burst: 10}}.WithDefaults(),
		issuer, nil, v, chat, nil, slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatal(err)
	}
	srv, _ := nkeys.CreateServer()
	login := func(from, tok string) error {
		t.Helper()
		host, _ := nkeys.CreateUser()
		hostPub, _ := host.PublicKey()
		sig, _ := host.Sign([]byte("nonce-652"))
		req, err := s.request(serverRequest(t, srv, func(q *jwt.AuthorizationRequestClaims) {
			q.ClientInformation.Host = from
			q.ClientInformation.Nonce = "nonce-652"
			q.ConnectOptions.Nkey = hostPub
			q.ConnectOptions.SignedNonce = base64.RawURLEncoding.EncodeToString(sig)
		}), time.Now())
		if err != nil {
			t.Fatal(err)
		}
		raw, _ := jsonMarshal(Hello{Token: tok, Home: "home"})
		req.ConnectOptions.Token = string(raw)
		_, _, err = s.answer(context.Background(), req, time.Now())
		return err
	}
	// One bad token costs the whole burst of 10 (FailureWeight).
	if err := login("203.0.113.9", "not-a-token"); err == nil || errors.Is(err, ErrTooMany) {
		t.Fatalf("a bad token: %v, want the token check's refusal", err)
	}
	if v.n.Load() != 1 {
		t.Fatalf("the verifier was called %d times, want 1", v.n.Load())
	}
	if err := login("203.0.113.9", r.Token("alice", nil)); !errors.Is(err, ErrTooMany) {
		t.Fatalf("the source over its limit: %v, want ErrTooMany", err)
	}
	if v.n.Load() != 1 {
		t.Fatal("a refused source reached the token check")
	}
	if err := login("198.51.100.9", r.Token("alice", nil)); err != nil {
		t.Fatalf("another source with a good token: %v", err)
	}
}

// Through a real nats-server: after one bad token the source's burst is spent,
// so the next connect from it, with a good token, is refused by the limit
// before its token is checked (#652); the server shows both as an
// authorization error.
func TestTheLimitHoldsThroughTheServer(t *testing.T) {
	l := newLabCfg(t, nil, 0, func(c *Config) { c.Limit = Limit{Rate: 0.001, Burst: 10} })
	if _, err := l.connect("alice", "not-a-token", Hello{Home: "home"}, nil); err == nil {
		t.Fatal("a bad token got in")
	}
	_, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil)
	if err == nil {
		t.Fatal("a source over its limit got in")
	}
	if !strings.Contains(l.logs.String(), "rate limit per source") {
		t.Fatalf("no refusal by the limit in the log: %s", l.logs.String())
	}
}

type failingVerifier struct {
	err error
	n   atomic.Int32
}

func (f *failingVerifier) Verify(context.Context, string) (token.Identity, error) {
	f.n.Add(1)
	return token.Identity{}, f.err
}

// A refusal the service caused itself (its deadline, the chat not answering)
// weighs one request; one the client caused weighs FailureWeight.
func TestAnOutageWeighsOneRequestABadTokenTen(t *testing.T) {
	for _, c := range []struct {
		err  error
		want int32 // logins that reach the check within a burst of 10
	}{{token.ErrDirectory, 10}, {context.DeadlineExceeded, 10}, {token.ErrInvalid, 1}} {
		issuer, _ := nkeys.CreateAccount()
		chat := testrealm.NewChat("alice")
		v := &failingVerifier{err: c.err}
		s, err := New(Config{Account: "BUS", MemberGroup: testrealm.MemberGroup, Limit: Limit{Rate: 0.001, Burst: 10}}.WithDefaults(),
			issuer, nil, v, chat, nil, slog.New(slog.DiscardHandler))
		if err != nil {
			t.Fatal(err)
		}
		srv, _ := nkeys.CreateServer()
		for range 20 {
			host, _ := nkeys.CreateUser()
			hostPub, _ := host.PublicKey()
			sig, _ := host.Sign([]byte("n"))
			req, err := s.request(serverRequest(t, srv, func(q *jwt.AuthorizationRequestClaims) {
				q.ClientInformation.Host, q.ClientInformation.Nonce = "203.0.113.40", "n"
				q.ConnectOptions.Nkey = hostPub
				q.ConnectOptions.SignedNonce = base64.RawURLEncoding.EncodeToString(sig)
			}), time.Now())
			if err != nil {
				t.Fatal(err)
			}
			raw, _ := jsonMarshal(Hello{Token: "t", Home: "home"})
			req.ConnectOptions.Token = string(raw)
			_, _, _ = s.answer(context.Background(), req, limitT0)
		}
		if got := v.n.Load(); got != c.want {
			t.Errorf("%v: %d logins reached the check, want %d", c.err, got, c.want)
		}
	}
}
