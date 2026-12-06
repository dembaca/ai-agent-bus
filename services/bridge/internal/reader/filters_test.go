package reader

import (
	"bytes"
	"context"
	"log/slog"
	"net"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// The check looks for the filter the reader reads its answers by: both come
// from homeSubject, and a subject of each filter is read as that filter's kind
// (RT-6.42 step 14).
func TestTheCheckAndTheReaderAgreeOnTheAnswersSubject(t *testing.T) {
	r := &Reader{Home: "payments-dev", Prefix: "bus"}
	if got := FilterSubject("bus", KindAnswer, "payments-dev"); got != "bus.ans.payments-dev.*" {
		t.Fatalf("the answers' filter %q", got)
	}
	kinds := []string{KindChat, KindPerson, KindAnswer}
	for i, f := range Filters("bus", "payments-dev") {
		subject := strings.TrimSuffix(f, "*") + "alice~example"
		if got := r.kind(strings.Split(subject, ".")); got != kinds[i] {
			t.Errorf("%s under the filter %s is read as %q, want %q", subject, f, got, kinds[i])
		}
	}
	if got := r.kind(strings.Split("bus.ans.other.alice", ".")); got != "" {
		t.Errorf("another home's answer is read as %q", got)
	}
	want := "nats consumer edit BUS bridge_payments-dev --filter 'bus.ch.payments-dev.*' " +
		"--filter 'bus.hu.payments-dev.*' --filter 'bus.ans.payments-dev.*'"
	if got := EditCommand("BUS", "bus", "payments-dev"); got != want {
		t.Errorf("the command %q, want the operator guide's %q", got, want)
	}
}

func TestAFilterCoversTheAnswersOnlyWhenItMatchesEachToken(t *testing.T) {
	for _, c := range []struct {
		filters []string
		want    bool
	}{
		{nil, true}, // no filter: the whole stream
		{[]string{"bus.ch.home.*", "bus.hu.home.*", "bus.ans.home.*"}, true},
		{[]string{"bus.ans.>"}, true},
		{[]string{"bus.*.home.*"}, true},
		{[]string{"bus.ch.home.*", "bus.hu.home.*"}, false},
		{[]string{"bus.ans.other.*"}, false},
		{[]string{"bus.ans.home.alice"}, false},
		{[]string{"bus.ans.home"}, false},
	} {
		if got := anyCovers(c.filters, "bus.ans.home.*"); got != c.want {
			t.Errorf("%v covers the answers: %v, want %v", c.filters, got, c.want)
		}
	}
}

// logs is a log the test reads while the check writes it.
type logs struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (l *logs) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.Write(p)
}

func (l *logs) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.String()
}

// filterLab is a server with the operator (every right) and a bridge user
// that may or may not read its consumer's info.
func filterLab(t *testing.T, infoRight bool) (admin, bridge *nats.Conn, js jetstream.JetStream) {
	t.Helper()
	perms := &natsserver.Permissions{Publish: &natsserver.SubjectPermission{Allow: []string{">"}}}
	if !infoRight {
		perms.Publish.Deny = []string{"$JS.API.CONSUMER.INFO.>"}
	}
	srv, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: -1, JetStream: true,
		StoreDir: t.TempDir(), NoLog: true, NoSigs: true, Users: []*natsserver.User{
			{Username: "admin", Password: "pw"},
			{Username: "bridge", Password: "pw", Permissions: perms}}})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	admin, err = nats.Connect(srv.ClientURL(), nats.UserInfo("admin", "pw"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(admin.Close)
	bridge, err = nats.Connect(srv.ClientURL(), nats.UserInfo("bridge", "pw"),
		nats.ErrorHandler(func(*nats.Conn, *nats.Subscription, error) {}))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(bridge.Close)
	js, err = jetstream.New(admin)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := js.CreateStream(context.Background(), jetstream.StreamConfig{Name: "BUS",
		Subjects: []string{"bus.>"}, NoAck: true, Storage: jetstream.MemoryStorage}); err != nil {
		t.Fatal(err)
	}
	return admin, bridge, js
}

// homeConsumer is the operator's step: the home's push consumer with filters.
func homeConsumer(t *testing.T, js jetstream.JetStream, filters ...string) {
	t.Helper()
	if _, err := js.CreateOrUpdateConsumer(context.Background(), "BUS", jetstream.ConsumerConfig{
		Name: "bridge_home", Durable: "bridge_home", FilterSubjects: filters,
		DeliverSubject: "deliver.bridge.home", DeliverPolicy: jetstream.DeliverNewPolicy,
		AckPolicy: jetstream.AckExplicitPolicy, AckWait: 2 * time.Second, MaxAckPending: 8,
	}); err != nil {
		t.Fatal(err)
	}
}

// checkOn is a check of the home "home" writing into its own log, telling
// its verdicts on a channel, with a clock the test ticks.
func checkOn(l *logs, verdicts chan bool, tick chan time.Time) *FilterCheck {
	return &FilterCheck{Home: "home", Stream: "BUS", Prefix: "bus", Timeout: 500 * time.Millisecond,
		Log:     slog.New(slog.NewTextHandler(l, nil)),
		Ticks:   func(time.Duration) (<-chan time.Time, func()) { return tick, func() {} },
		Missing: func(_ string, missing bool) { verdicts <- missing }}
}

func verdict(t *testing.T, verdicts chan bool) bool {
	t.Helper()
	select {
	case v := <-verdicts:
		return v
	case <-time.After(5 * time.Second):
		t.Fatal("no verdict")
		return false
	}
}

func TestAConsumerWithAllThreeFiltersLogsNothing(t *testing.T) {
	_, bridge, js := filterLab(t, true)
	homeConsumer(t, js, Filters("bus", "home")...)
	l, verdicts := &logs{}, make(chan bool, 4)
	checkOn(l, verdicts, nil).Once(context.Background(), bridge)
	if verdict(t, verdicts) {
		t.Fatal("all three filters, and the answers counted missing")
	}
	if l.String() != "" {
		t.Fatalf("a check that found the filter logged: %s", l.String())
	}
}

// A consumer without the answers' filter is an error with the command, at
// the start and at every tick, until the operator fixed it; the check never
// alters the consumer.
func TestAConsumerWithoutTheAnswersIsAnErrorUntilFixed(t *testing.T) {
	admin, bridge, js := filterLab(t, true)
	homeConsumer(t, js, "bus.ch.home.*", "bus.hu.home.*")
	l, verdicts, tick := &logs{}, make(chan bool, 4), make(chan time.Time)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { checkOn(l, verdicts, tick).Run(ctx, bridge); close(done) }()
	t.Cleanup(func() { cancel(); <-done })

	if !verdict(t, verdicts) {
		t.Fatal("the answers' filter is missing, and the check found it")
	}
	out := l.String()
	if !strings.Contains(out, "level=ERROR") || !strings.Contains(out, "home=home") ||
		!strings.Contains(out, EditCommand("BUS", "bus", "home")) {
		t.Fatalf("the error line lacks the level, the home or the command: %s", out)
	}
	if n := strings.Count(out, "\n"); n != 1 {
		t.Fatalf("%d lines, want one: %s", n, out)
	}
	if fs, err := checkOn(&logs{}, nil, nil).filters(context.Background(), admin); err != nil || len(fs) != 2 {
		t.Fatalf("the check altered the consumer: %v %v", fs, err)
	}

	tick <- time.Now() // an hour later, still missing: the error again
	if !verdict(t, verdicts) || strings.Count(l.String(), "level=ERROR") != 2 {
		t.Fatalf("the hourly recheck did not log again: %s", l.String())
	}
	homeConsumer(t, js, Filters("bus", "home")...) // the operator's edit
	tick <- time.Now()
	if verdict(t, verdicts) {
		t.Fatal("the recheck missed the fixed consumer")
	}
	if strings.Count(l.String(), "level=ERROR") != 2 {
		t.Fatalf("a fixed consumer logged an error: %s", l.String())
	}
}

// Without the info right the check cannot read the filters: a warning names
// the right, and nothing is said to /healthz.
func TestAMissingInfoRightIsAWarningNamingIt(t *testing.T) {
	_, bridge, js := filterLab(t, false)
	homeConsumer(t, js, "bus.ch.home.*", "bus.hu.home.*")
	l, verdicts := &logs{}, make(chan bool, 4)
	checkOn(l, verdicts, nil).Once(context.Background(), bridge)
	out := l.String()
	if !strings.Contains(out, "level=WARN") || !strings.Contains(out, "right=$JS.API.CONSUMER.INFO.BUS.bridge_home") ||
		strings.Contains(out, "level=ERROR") || strings.Count(out, "\n") != 1 {
		t.Fatalf("want one warning naming the right: %s", out)
	}
	select {
	case v := <-verdicts:
		t.Fatalf("a check that could not run told /healthz %v", v)
	default:
	}
}

// Any other failure, a home without its consumer here, is a warning with the
// error.
func TestAnotherFailureIsAWarningWithTheError(t *testing.T) {
	_, bridge, _ := filterLab(t, true)
	l, verdicts := &logs{}, make(chan bool, 4)
	checkOn(l, verdicts, nil).Once(context.Background(), bridge)
	out := l.String()
	if !strings.Contains(out, "level=WARN") || !strings.Contains(out, "error=") ||
		strings.Contains(out, "right=") || strings.Count(out, "\n") != 1 {
		t.Fatalf("want one warning with the error: %s", out)
	}
}

// Two homes without the right check at once: each warning names its own
// home's right, also when one refusal took the connection's last error before
// the other was read, and a home "a" never matches bridge_ab's refusal.
func TestTwoHomesWithoutTheRightEachNameTheirOwn(t *testing.T) {
	_, bridge, _ := filterLab(t, false)
	l := &logs{}
	var wg sync.WaitGroup
	for _, home := range []string{"a", "ab"} {
		c := checkOn(l, make(chan bool, 4), nil)
		c.Home = home
		wg.Add(1)
		go func() { defer wg.Done(); c.Once(context.Background(), bridge) }()
	}
	wg.Wait()
	lines := strings.Split(strings.TrimSpace(l.String()), "\n")
	if len(lines) != 2 {
		t.Fatalf("want two warnings: %s", l.String())
	}
	for _, home := range []string{"a", "ab"} {
		found := false
		for _, line := range lines {
			if strings.Contains(line, " home="+home+" ") {
				found = true
				if !strings.Contains(line, "level=WARN") || !strings.HasSuffix(line, " right="+InfoRight("BUS", home)) {
					t.Errorf("home %s's warning does not name its own right: %s", home, line)
				}
			}
		}
		if !found {
			t.Errorf("no warning for home %s: %s", home, l.String())
		}
	}
}

// Once the right is granted, an old refusal still in the connection's last
// error does not make a later timeout read as the right missing.
func TestATimeoutAfterTheRightWasGrantedIsNotCalledMissingRight(t *testing.T) {
	deny := &natsserver.Permissions{Publish: &natsserver.SubjectPermission{Allow: []string{">"},
		Deny: []string{"$JS.API.CONSUMER.INFO.>"}}}
	opts := func(bridgePerms *natsserver.Permissions, port int) *natsserver.Options {
		return &natsserver.Options{Host: "127.0.0.1", Port: port, NoLog: true, NoSigs: true,
			Users: []*natsserver.User{{Username: "admin", Password: "pw"},
				{Username: "bridge", Password: "pw", Permissions: bridgePerms}}}
	}
	srv, err := natsserver.NewServer(opts(deny, -1))
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	admin, err := nats.Connect(srv.ClientURL(), nats.UserInfo("admin", "pw"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(admin.Close)
	// a JetStream that never answers: the request times out once it may be sent
	if _, err := admin.SubscribeSync(InfoRight("BUS", "home")); err != nil {
		t.Fatal(err)
	}
	_ = admin.Flush()
	bridge, err := nats.Connect(srv.ClientURL(), nats.UserInfo("bridge", "pw"),
		nats.ErrorHandler(func(*nats.Conn, *nats.Subscription, error) {}))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(bridge.Close)

	l := &logs{}
	c := checkOn(l, make(chan bool, 4), nil)
	c.Once(context.Background(), bridge)
	if out := l.String(); !strings.Contains(out, "lacks the right") {
		t.Fatalf("without the right: %s", out)
	}
	// the operator grants the right and reloads the server
	allow := &natsserver.Permissions{Publish: &natsserver.SubjectPermission{Allow: []string{">"}}}
	if err := srv.ReloadOptions(opts(allow, srv.Addr().(*net.TCPAddr).Port)); err != nil {
		t.Fatal(err)
	}
	l2 := &logs{}
	c = checkOn(l2, make(chan bool, 4), nil)
	c.Once(context.Background(), bridge)
	out := l2.String()
	if !strings.Contains(out, "level=WARN") || !strings.Contains(out, "timeout") ||
		strings.Contains(out, "lacks the right") || strings.Contains(out, "likely cause") || strings.Contains(out, "right=") {
		t.Fatalf("a timeout with the right granted reads as the right missing: %s", out)
	}
}
