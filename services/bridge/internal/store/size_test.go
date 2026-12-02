package store

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mirror"
)

// usageOf is a bucket of used bytes in a limit.
func usageOf(used uint64, limit int64) func(context.Context) (uint64, int64, error) {
	return func(context.Context) (uint64, int64, error) { return used, limit, nil }
}

func logTo(buf *bytes.Buffer) *slog.Logger {
	return slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelDebug}))
}

func TestTheBucketsSizeIsWarnedAboutFromEightyPercentAndLoudestFromNinetyFive(t *testing.T) {
	now := time.Unix(1_800_000_000, 0)
	clock := func() time.Time { return now }
	for _, c := range []struct {
		used     uint64
		limit    int64
		want     string // a fragment of the line, "" for none
		wantNone bool
	}{
		{used: 79, limit: 100, wantNone: true},
		{used: 80, limit: 100, want: "level=WARN"},
		{used: 94, limit: 100, want: "level=WARN"},
		{used: 95, limit: 100, want: "level=ERROR"},
		{used: 100, limit: 100, want: "level=ERROR"},
		{used: 500, limit: 0, wantNone: true},  // no limit: nothing to warn of
		{used: 500, limit: -1, wantNone: true}, // as NATS says "unlimited"
	} {
		var buf bytes.Buffer
		var last time.Time
		checkSize(context.Background(), logTo(&buf), "BUS_BRIDGE", usageOf(c.used, c.limit), clock, &last)
		got := buf.String()
		if c.wantNone && got != "" {
			t.Errorf("%d of %d: %q", c.used, c.limit, got)
		}
		if !c.wantNone && (!strings.Contains(got, c.want) || !strings.Contains(got, "BUS_BRIDGE") ||
			!strings.Contains(got, "refuses new writes")) {
			t.Errorf("%d of %d: %q, want %s", c.used, c.limit, got, c.want)
		}
	}
}

func TestTheLineIsRepeatedOnlyOncePerHourWhileTheBucketStaysFull(t *testing.T) {
	var buf bytes.Buffer
	now := time.Unix(1_800_000_000, 0)
	var last time.Time
	check := func() int {
		buf.Reset()
		checkSize(context.Background(), logTo(&buf), "BUS_BRIDGE", usageOf(90, 100), func() time.Time { return now }, &last)
		return strings.Count(buf.String(), "level=")
	}
	if check() != 1 {
		t.Fatal("the first reading above 80 % must warn")
	}
	now = now.Add(sizeEvery)
	if check() != 0 {
		t.Fatal("ten minutes later is no reason to repeat")
	}
	now = now.Add(sizeRepeat)
	if check() != 1 {
		t.Fatal("an hour later the line comes again")
	}
}

func TestAReadThatFailsIsLoggedQuietlyAndTheWatchGoesOn(t *testing.T) {
	var buf bytes.Buffer
	var last time.Time
	failing := func(context.Context) (uint64, int64, error) { return 0, 0, errors.New("no nats") }
	checkSize(context.Background(), logTo(&buf), "BUS_BRIDGE", failing, time.Now, &last)
	if !strings.Contains(buf.String(), "level=INFO") || strings.Contains(buf.String(), "WARN") {
		t.Fatalf("%q", buf.String())
	}
}

func TestTheWatchEndsWithItsContext(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	var buf bytes.Buffer
	go func() {
		watchSize(ctx, logTo(&buf), "BUS_BRIDGE", usageOf(1, 100), time.Hour, time.Now)
		close(done)
	}()
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("the watch did not end")
	}
}

// The real bucket: Usage reads its size from NATS and its limit from the operator's file.
func TestUsageReadsTheRealBucketsSizeAndItsMaxBytes(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	before, limit, err := kv.Usage(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if limit != 256<<20 {
		t.Fatalf("max_bytes %d, want 256 MiB (bucket.json)", limit)
	}
	for seq := uint64(1); seq <= 20; seq++ {
		if err := kv.Save(ctx, "home", seq, mirror.Post{ID: "post" + strings.Repeat("x", 22)}); err != nil {
			t.Fatal(err)
		}
	}
	after, _, err := kv.Usage(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if after <= before {
		t.Fatalf("the size did not grow: %d then %d", before, after)
	}
}
