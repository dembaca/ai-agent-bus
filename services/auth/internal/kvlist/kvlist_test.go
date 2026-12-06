package kvlist

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// fakeKV hands out one watcher whose channel the test fills.
type fakeKV struct {
	jetstream.KeyValue
	w       *fakeWatcher
	filters []string
}

func (f *fakeKV) WatchFiltered(_ context.Context, keys []string, _ ...jetstream.WatchOpt) (jetstream.KeyWatcher, error) {
	f.filters = keys
	return f.w, nil
}

type fakeWatcher struct {
	ch      chan jetstream.KeyValueEntry
	stopped bool
}

func (w *fakeWatcher) Updates() <-chan jetstream.KeyValueEntry { return w.ch }
func (w *fakeWatcher) Stop() error                             { w.stopped = true; return nil }

type entry struct {
	jetstream.KeyValueEntry
	key string
}

func (e entry) Key() string { return e.key }

func watcherWith(keys ...string) *fakeWatcher {
	w := &fakeWatcher{ch: make(chan jetstream.KeyValueEntry, len(keys)+1)}
	for _, k := range keys {
		w.ch <- entry{key: k}
	}
	return w
}

func TestAListingEndsOnlyAtTheMarker(t *testing.T) {
	w := watcherWith("b", "a", "b")
	w.ch <- nil // the marker the watcher sends
	kv := &fakeKV{w: w}
	keys, err := Keys(context.Background(), kv, "x.*")
	if err != nil || !slices.Equal(keys, []string{"a", "b"}) {
		t.Fatalf("keys %v, err %v", keys, err)
	}
	if !w.stopped || !slices.Equal(kv.filters, []string{"x.*"}) {
		t.Fatalf("stopped %v, filters %v", w.stopped, kv.filters)
	}
}

func TestAClosedWatcherIsAShortListing(t *testing.T) {
	w := watcherWith("a", "b")
	close(w.ch) // what the subscription's closed handler does
	keys, err := Keys(context.Background(), &fakeKV{w: w})
	if !errors.Is(err, ErrShortListing) || keys != nil {
		t.Fatalf("keys %v, err %v", keys, err)
	}
	if !w.stopped {
		t.Fatal("the watcher was not stopped")
	}
}

func TestAnEndedContextIsAShortListing(t *testing.T) {
	w := watcherWith("a") // no marker, never closed
	c, cancel := context.WithCancel(context.Background())
	cancel()
	_, err := Keys(c, &fakeKV{w: w})
	if !errors.Is(err, ErrShortListing) || !errors.Is(err, context.Canceled) || !w.stopped {
		t.Fatalf("err %v, stopped %v", err, w.stopped)
	}
}

func TestAnEmptyBucketHasNoKeysFound(t *testing.T) {
	w := watcherWith()
	w.ch <- nil
	if _, err := Keys(context.Background(), &fakeKV{w: w}); !errors.Is(err, jetstream.ErrNoKeysFound) {
		t.Fatalf("err %v", err)
	}
}

// probeKeys is the bucket size of #579's probe; stall is how long a
// listing that stalls waits for its context.
const (
	probeKeys = 30_000
	stall     = 2 * time.Second
)

// TestADeniedFlowControlListsShort is #579's probe: a connection that may not
// publish the flow-control replies gets part of a large bucket from nats.go's
// own Keys with no error, and ErrShortListing from Keys here. The first half
// pins nats.go's behaviour: when an upgrade fixes it, this test says so.
func TestADeniedFlowControlListsShort(t *testing.T) {
	srv := start(t)
	full, err := nats.Connect(srv.ClientURL(), nats.UserInfo("full", "pw"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(full.Close)
	fill(t, full)

	nc, err := nats.Connect(srv.ClientURL(), nats.UserInfo("nofc", "pw"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	kv, err := js.KeyValue(context.Background(), "PROBE")
	if err != nil {
		t.Fatal(err)
	}
	before := srv.NumSubscriptions()

	// The listing stalls when the flow control goes unanswered; nats.go ends
	// it when the context ends, by closing the watcher's channel.
	c, cancel := context.WithTimeout(context.Background(), stall)
	defer cancel()
	plain, err := kv.Keys(c)
	if err != nil {
		t.Fatalf("nats.go's Keys: %v", err)
	}
	if len(plain) >= probeKeys {
		t.Fatalf("nats.go's Keys listed all %d keys: the short listing of #579 is fixed upstream; check whether kvlist is still needed", len(plain))
	}
	t.Logf("nats.go's Keys: %d of %d keys, no error", len(plain), probeKeys)

	c2, cancel2 := context.WithTimeout(context.Background(), stall)
	defer cancel2()
	keys, err := Keys(c2, kv)
	if !errors.Is(err, ErrShortListing) || !errors.Is(err, context.DeadlineExceeded) || keys != nil {
		t.Fatalf("kvlist.Keys: %d keys, err %v", len(keys), err)
	}
	t.Logf("kvlist.Keys: %v", err)
	waitFor(t, func() bool { return srv.NumSubscriptions() <= before }, "a watcher's subscription is left")
}

func TestAFullListingWithFlowControlIsComplete(t *testing.T) {
	srv := start(t)
	nc, err := nats.Connect(srv.ClientURL(), nats.UserInfo("full", "pw"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	fill(t, nc)
	js, _ := jetstream.New(nc)
	c, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	kv, err := js.KeyValue(c, "PROBE")
	if err != nil {
		t.Fatal(err)
	}
	before := srv.NumSubscriptions()
	keys, err := Keys(c, kv)
	if err != nil || len(keys) != probeKeys {
		t.Fatalf("%d keys, err %v", len(keys), err)
	}
	some, err := Keys(c, kv, "k.1.*")
	if err != nil || len(some) == 0 || len(some) >= probeKeys {
		t.Fatalf("filtered: %d keys, err %v", len(some), err)
	}
	waitFor(t, func() bool { return srv.NumSubscriptions() <= before }, "a watcher's subscription is left")
}

func start(t *testing.T) *server.Server {
	t.Helper()
	all := &server.SubjectPermission{Allow: []string{">"}}
	srv, err := server.NewServer(&server.Options{Host: "127.0.0.1", Port: -1, JetStream: true,
		StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
		Users: []*server.User{
			{Username: "full", Password: "pw", Permissions: &server.Permissions{Publish: all, Subscribe: all}},
			{Username: "nofc", Password: "pw", Permissions: &server.Permissions{
				Publish:   &server.SubjectPermission{Allow: []string{">"}, Deny: []string{"$JS.FC.>"}},
				Subscribe: all,
			}},
		}})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	return srv
}

// fill makes the bucket PROBE with probeKeys keys, published asynchronously.
func fill(t *testing.T, nc *nats.Conn) {
	t.Helper()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	c, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	if _, err := js.CreateKeyValue(c, jetstream.KeyValueConfig{Bucket: "PROBE", History: 1}); err != nil {
		t.Fatal(err)
	}
	for i := range probeKeys {
		if _, err := js.PublishAsync(fmt.Sprintf("$KV.PROBE.k.%d.%d", i%10, i), []byte("v")); err != nil {
			t.Fatal(err)
		}
	}
	select {
	case <-js.PublishAsyncComplete():
	case <-c.Done():
		t.Fatal("filling the bucket timed out")
	}
}

func waitFor(t *testing.T, ok func() bool, what string) {
	t.Helper()
	for range 100 {
		if ok() {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal(what)
}
