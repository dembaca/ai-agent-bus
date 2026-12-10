package main

import (
	"context"
	"log/slog"
	"slices"
	"sync"
	"testing"
	"time"
)

// #318, RT-6.36: the bridge connects again when its carried homes change, once
// per burst of changes, never before the records are read, and takes the first
// list once they are read as its first credential's.
func TestTheBridgeConnectsAgainWhenItsHomesChange(t *testing.T) {
	var mu sync.Mutex
	homes, caught, reconnects := []string{}, false, 0
	r := &renewer{
		reconnect: func() error { mu.Lock(); reconnects++; mu.Unlock(); return nil },
		list:      func() []string { mu.Lock(); defer mu.Unlock(); return slices.Clone(homes) },
		caughtUp:  func() bool { mu.Lock(); defer mu.Unlock(); return caught },
		log:       slog.New(slog.DiscardHandler), debounce: 20 * time.Millisecond,
	}
	changed := make(chan struct{}, 1)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); r.run(ctx, changed) }()
	set := func(h []string, c bool) {
		mu.Lock()
		homes, caught = h, c
		mu.Unlock()
		changed <- struct{}{}
		time.Sleep(80 * time.Millisecond)
	}
	count := func() int { mu.Lock(); defer mu.Unlock(); return reconnects }

	set([]string{"dev"}, false) // not read yet: nothing
	if count() != 0 {
		t.Fatalf("a reconnect before the records were read: %d", count())
	}
	set([]string{"dev"}, true) // read: the first credential's list
	if count() != 0 {
		t.Fatalf("a reconnect for the first list: %d", count())
	}
	set([]string{"dev", "ops"}, true) // a new home
	if count() != 1 {
		t.Fatalf("no reconnect for a new home: %d", count())
	}
	r.connected() // the reconnect's handler takes the new list
	set([]string{"dev", "ops"}, true)
	if count() != 1 {
		t.Fatalf("a reconnect without a change: %d", count())
	}
	set([]string{"ops"}, true) // a closed home loses its rights too
	if count() != 2 {
		t.Fatalf("no reconnect for a closed home: %d", count())
	}
	// A burst within the debounce: one reconnect.
	r.connected()
	mu.Lock()
	homes = []string{"a", "ops"}
	mu.Unlock()
	changed <- struct{}{}
	mu.Lock()
	homes = []string{"a", "b", "ops"}
	mu.Unlock()
	changed <- struct{}{}
	time.Sleep(100 * time.Millisecond)
	if count() != 3 {
		t.Fatalf("a burst gave %d reconnects in all, want 3", count())
	}
	cancel()
	<-done
}

// #318, RT-6.36 step 9: the first list once the records are read is taken as
// the first credential's, also when a home was bound in between (its record
// came after the credential was issued): that home waits for the next change
// of the carried homes, at the latest for the credential's hour; a reconnect
// before the records are read takes nothing.
func TestTheFirstListIsTakenAsTheFirstCredentials(t *testing.T) {
	var mu sync.Mutex
	homes, caught, reconnects := []string{"dev", "bound-meanwhile"}, false, 0
	r := &renewer{
		reconnect: func() error { mu.Lock(); reconnects++; mu.Unlock(); return nil },
		list:      func() []string { mu.Lock(); defer mu.Unlock(); return slices.Clone(homes) },
		caughtUp:  func() bool { mu.Lock(); defer mu.Unlock(); return caught },
		log:       slog.New(slog.DiscardHandler), debounce: time.Millisecond,
	}
	count := func() int { mu.Lock(); defer mu.Unlock(); return reconnects }

	r.connected() // a reconnect before the records are read takes no list
	r.check()
	if count() != 0 {
		t.Fatalf("a reconnect before the records were read: %d", count())
	}
	mu.Lock()
	caught = true
	mu.Unlock()
	r.check() // the first list, the home bound meanwhile in it: taken, no reconnect
	r.check()
	if count() != 0 {
		t.Fatalf("the first list reconnected: %d", count())
	}
	mu.Lock()
	homes = []string{"dev", "bound-meanwhile", "ops"}
	mu.Unlock()
	r.check() // the next change brings every carried home's rights
	if count() != 1 {
		t.Fatalf("no reconnect at the next change: %d", count())
	}
}
