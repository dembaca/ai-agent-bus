package directory

import (
	"context"
	"errors"
	"testing"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/auth/internal/kvlist"
)

// closedKV is the bucket whose listing's watcher closes before its end
// marker, as nats.go's does when the subscription ends (#579).
type closedKV struct{ jetstream.KeyValue }

func (closedKV) WatchFiltered(context.Context, []string, ...jetstream.WatchOpt) (jetstream.KeyWatcher, error) {
	ch := make(chan jetstream.KeyValueEntry)
	close(ch)
	return closedWatcher(ch), nil
}

type closedWatcher chan jetstream.KeyValueEntry

func (w closedWatcher) Updates() <-chan jetstream.KeyValueEntry { return w }
func (w closedWatcher) Stop() error                             { return nil }

// #579, RT-6.39: a short listing fails every directory listing, never a part
// of it: the channels, the approvals, the bindings and the trust index.
func TestAShortListingFailsTheDirectoryListings(t *testing.T) {
	s, _ := open(t)
	s.kv = closedKV{s.kv}
	c := ctx(t)
	if _, err := s.ListChannels(c); !errors.Is(err, kvlist.ErrShortListing) {
		t.Fatalf("channels: %v", err)
	}
	if _, err := s.keysWith(c, pendingPrefix); !errors.Is(err, kvlist.ErrShortListing) {
		t.Fatalf("approvals: %v", err)
	}
	if _, err := s.keysWith(c, bindingPrefix); !errors.Is(err, kvlist.ErrShortListing) {
		t.Fatalf("bindings: %v", err)
	}
	if _, err := s.keysWith(c, agentTrustPrefix); !errors.Is(err, kvlist.ErrShortListing) {
		t.Fatalf("trust index: %v", err)
	}
}
