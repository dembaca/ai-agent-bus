package store

import (
	"context"
	"fmt"
	"log/slog"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

// A bucket with `discard: new` (bucket.json) refuses every new write once it is
// full, and the bridge then stops mirroring. It has an age (400 days since #476),
// which frees the oldest keys, but traffic ten times today's would fill 256 MiB
// within the age: so the bridge says when the bucket gets near, in time for the
// operator to raise `max_bytes` or to lower the age.
const (
	sizeWarnAt  = 0.80             // a fraction of max_bytes
	sizeErrorAt = 0.95             // and the stronger line
	sizeEvery   = 10 * time.Minute // how often the size is read
	sizeRepeat  = time.Hour        // how often the line is repeated while the bucket stays at its level
)

// Usage is the bucket's size and its limit now, in bytes; the limit is -1 or 0
// for none. The limit is read with the size, from the stream's own config, so an
// operator's `nats stream edit --max-bytes` counts at the next reading; the
// value of the start stands where the status does not carry one.
func (s *KV) Usage(ctx context.Context) (used uint64, limit int64, err error) {
	st, err := s.kv.Status(ctx)
	if err != nil {
		return 0, 0, err
	}
	limit = s.maxBytes
	if b, ok := st.(*jetstream.KeyValueBucketStatus); ok && b.StreamInfo() != nil {
		limit = b.StreamInfo().Config.MaxBytes
	}
	return st.Bytes(), limit, nil
}

// WatchSize reads the bucket's size every ten minutes until ctx ends, and logs
// when it passes 80 % of max_bytes (a warning) or 95 % (an error): at once when
// the level rises, and again once an hour while it stays. A bucket without a
// limit needs none.
func (s *KV) WatchSize(ctx context.Context, log *slog.Logger) {
	watchSize(ctx, log, s.kv.Bucket(), s.Usage, sizeEvery, time.Now)
}

func watchSize(ctx context.Context, log *slog.Logger, name string,
	usage func(context.Context) (uint64, int64, error), every time.Duration, now func() time.Time) {
	var st sizeState
	tick := time.NewTicker(every)
	defer tick.Stop()
	for {
		st.check(ctx, log, name, usage, now)
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
	}
}

// sizeState is what the watch remembers of its last line: when, and at which level.
type sizeState struct {
	at    time.Time
	level int // 0 none, 1 warning, 2 error
}

// check reads the size once and logs what it finds.
func (st *sizeState) check(ctx context.Context, log *slog.Logger, name string,
	usage func(context.Context) (uint64, int64, error), now func() time.Time) {
	used, limit, err := usage(ctx)
	if err != nil {
		log.Info("bridge: the size of the post map was not read", "bucket", name, "error", err)
		return
	}
	if limit <= 0 {
		st.level = 0
		return
	}
	fill := float64(used) / float64(limit)
	level := 0
	switch {
	case fill >= sizeErrorAt:
		level = 2
	case fill >= sizeWarnAt:
		level = 1
	}
	rose := level > st.level
	due := now().Sub(st.at) >= sizeRepeat-sizeEvery/2 // a reading lands a little off the hour
	st.level = level
	if level == 0 || (!rose && !due) {
		return
	}
	st.at = now()
	l := log.With("bucket", name, "used_bytes", used, "max_bytes", limit, "percent", int(fill*100))
	how := fmt.Sprintf("at the limit it refuses new writes and the bridge stops mirroring; raise it "+
		"(nats stream edit KV_%s --max-bytes <larger>) or lower the age (--max-age)", name)
	if level == 2 {
		l.Error("bridge: the post map is almost full: " + how)
		return
	}
	l.Warn("bridge: the post map is over 80 % full: " + how)
}
