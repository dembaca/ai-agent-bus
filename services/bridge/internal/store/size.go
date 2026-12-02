package store

import (
	"context"
	"log/slog"
	"time"
)

// A bucket with `discard: new` (bucket.json) refuses every new write once it is
// full, and the bridge then stops mirroring. It has an age (400 days since #476),
// which frees the oldest keys, but traffic ten times today's would fill 256 MiB
// within the age: so the bridge says when the bucket gets near, in time for the
// operator to raise `max_bytes` (`nats stream edit KV_BUS_BRIDGE --max-bytes …`)
// or to lower the age.
const (
	sizeWarnAt  = 0.80             // a fraction of max_bytes
	sizeErrorAt = 0.95             // and the stronger line
	sizeEvery   = 10 * time.Minute // how often the size is read
	sizeRepeat  = time.Hour        // how often the line is repeated while the bucket stays above
)

// Usage is the bucket's size and limit in bytes; the limit is -1 or 0 for none.
func (s *KV) Usage(ctx context.Context) (used uint64, limit int64, err error) {
	st, err := s.kv.Status(ctx)
	if err != nil {
		return 0, 0, err
	}
	return st.Bytes(), s.maxBytes, nil
}

// WatchSize reads the bucket's size every ten minutes until ctx ends, and warns
// (once an hour at most) when it passes 80 % of max_bytes, louder past 95 %.
// A bucket without a limit needs none.
func (s *KV) WatchSize(ctx context.Context, log *slog.Logger) {
	watchSize(ctx, log, "BUS_BRIDGE", s.Usage, sizeEvery, time.Now)
}

func watchSize(ctx context.Context, log *slog.Logger, name string,
	usage func(context.Context) (uint64, int64, error), every time.Duration, now func() time.Time) {
	var last time.Time
	tick := time.NewTicker(every)
	defer tick.Stop()
	for {
		checkSize(ctx, log, name, usage, now, &last)
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
	}
}

// checkSize reads the size once; last is when the line was last written.
func checkSize(ctx context.Context, log *slog.Logger, name string,
	usage func(context.Context) (uint64, int64, error), now func() time.Time, last *time.Time) {
	used, limit, err := usage(ctx)
	if err != nil {
		log.Info("bridge: the size of the post map was not read", "bucket", name, "error", err)
		return
	}
	if limit <= 0 {
		return
	}
	fill := float64(used) / float64(limit)
	if fill < sizeWarnAt || now().Sub(*last) < sizeRepeat {
		return
	}
	*last = now()
	l := log.With("bucket", name, "used_bytes", used, "max_bytes", limit, "percent", int(fill*100))
	if fill >= sizeErrorAt {
		l.Error("bridge: the post map is almost full: at the limit it refuses new writes and the bridge stops mirroring; raise max_bytes (nats stream edit) or lower max_age")
		return
	}
	l.Warn("bridge: the post map is over 80 % full: at the limit it refuses new writes and the bridge stops mirroring; raise max_bytes (nats stream edit) or lower max_age")
}
