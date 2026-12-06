package notices

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

// stuckKV is the bucket with a listing that never ends (stall) or whose
// watcher closes at once (closed): #579's two ways of a short listing.
type stuckKV struct {
	jetstream.KeyValue
	closed bool
}

func (k stuckKV) WatchFiltered(context.Context, []string, ...jetstream.WatchOpt) (jetstream.KeyWatcher, error) {
	ch := make(chan jetstream.KeyValueEntry)
	if k.closed {
		close(ch)
	}
	return stuckWatcher(ch), nil
}

type stuckWatcher chan jetstream.KeyValueEntry

func (w stuckWatcher) Updates() <-chan jetstream.KeyValueEntry { return w }
func (w stuckWatcher) Stop() error                             { return nil }

// #579, RT-6.34: a theft notice lost is worse than one over the cap, so a
// short listing of the owner's records skips the trim, logs it and the notice
// is written all the same; also when the listing stalls, since it ends at
// listWait while the caller's context still has time.
func TestAShortListingStillWritesTheNotice(t *testing.T) {
	defer func(w time.Duration) { listWait = w }(listWait)
	listWait = 100 * time.Millisecond
	for _, closed := range []bool{true, false} {
		s, _, _, logs := open(t)
		s.kv = stuckKV{KeyValue: s.kv, closed: closed}
		key, err := s.Add(ctx5(t), "ann", "host_key", "copied", "agent-a", time.Now())
		if err != nil || key == "" {
			t.Fatalf("closed %v: key %q, err %v", closed, key, err)
		}
		if _, _, ok := record(t, s, "ann", key); !ok {
			t.Fatalf("closed %v: the notice was not written", closed)
		}
		if !strings.Contains(logs.String(), "short key listing") {
			t.Fatalf("closed %v: no log line: %s", closed, logs.String())
		}
	}
}

// #579: the only caller in production (the callout's theft notice) gives Add
// 2 s, as much as listWait: the listing must end before the caller's time,
// or the stall would take the notice with it.
func TestAStalledListingLeavesATwoSecondCallerTimeToWrite(t *testing.T) {
	s, _, _, logs := open(t)
	s.kv = stuckKV{KeyValue: s.kv}
	c, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	key, err := s.Add(c, "ann", "host_key", "copied", "agent-a", time.Now())
	if err != nil || key == "" {
		t.Fatalf("key %q, err %v", key, err)
	}
	if _, _, ok := record(t, s, "ann", key); !ok || !strings.Contains(logs.String(), "short key listing") {
		t.Fatalf("written %v, logs %s", ok, logs.String())
	}
}
