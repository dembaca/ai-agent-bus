// Package kvlist lists a key-value bucket's keys and says when the listing
// ended short (#579, RT-6.39).
//
// nats.go's own listings (KeyValue.Keys, ListKeys, ListKeysFiltered) read a
// watcher's Updates channel up to the first nil. The watcher sends that nil
// once every initial value has arrived; but when the ordered consumer's
// subscription closes on the way, its closed handler closes the channel, and a
// receive from a closed channel is nil too. So a listing cut off that way
// (probed: flow-control replies the connection may not publish; the listing
// stalls, and when its context ends about half of 30,000 keys come back, the
// number varying from run to run) returns as complete, with no error. Keys
// here tells the two apart and fails with ErrShortListing instead of handing
// on part of a bucket.
package kvlist

import (
	"context"
	"errors"
	"fmt"
	"slices"

	"github.com/nats-io/nats.go/jetstream"
)

// ErrShortListing is a listing that ended before the watcher's end marker:
// its subscription closed or the context ended. What it read is not the
// bucket's keys, so a caller must not use it as such.
var ErrShortListing = errors.New("kvlist: the key listing ended short")

// Keys lists the keys of kv that match filters (every key with none), as
// KeyValue.Keys does: deleted and purged keys left out, sorted, each once,
// jetstream.ErrNoKeysFound for none. Unlike it, a listing that ends before
// the end marker fails with ErrShortListing, naming the keys read so far. The
// watcher is stopped on every path.
//
// One case this does not catch: nats.go v1.56.0 sets the watcher's expected
// count from the subscription's InitialConsumerPending, and when that call
// fails the count stays 0, so the marker comes after the first key and the
// listing is short with a sent marker. It cannot fail for a JetStream
// subscription today (jetstream/kv.go, WatchFiltered). And nats.go sends the
// marker once it has delivered as many messages as were pending at the start
// (received >= initPending), counting every one, so a key rewritten during the
// listing counts twice and the marker can come one key early per rewrite: the
// listing then misses keys with no error. nats.go's own Keys errs the same
// way, towards fewer keys.
func Keys(ctx context.Context, kv jetstream.KeyValue, filters ...string) ([]string, error) {
	// WatchFiltered writes the bucket's prefix into the slice it is given
	w, err := kv.WatchFiltered(ctx, slices.Clone(filters), jetstream.IgnoreDeletes(), jetstream.MetaOnly())
	if err != nil {
		return nil, err
	}
	defer func() { _ = w.Stop() }()
	var keys []string
	for {
		select {
		case e, open := <-w.Updates():
			if !open {
				return nil, fmt.Errorf("%w: the watcher closed after %d keys", ErrShortListing, len(keys))
			}
			if e != nil {
				keys = append(keys, e.Key())
				continue
			}
		case <-ctx.Done():
			return nil, fmt.Errorf("%w: %w after %d keys", ErrShortListing, ctx.Err(), len(keys))
		}
		break // the end marker: every initial value is in
	}
	if len(keys) == 0 {
		return nil, jetstream.ErrNoKeysFound
	}
	slices.Sort(keys)
	return slices.Compact(keys), nil
}
