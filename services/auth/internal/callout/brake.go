package callout

import (
	"bufio"
	"errors"
	"fmt"
	"os"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// anchorRE is an anchor as a brake line names it (RT-6.39 step 2): a username
// as the chat takes it, or a `sub` in lower case with its suffix, up to 64
// characters, compared in lower case.
var anchorRE = regexp.MustCompile(`^[a-z0-9._-]{1,64}$`)

// subRE is a Keycloak `sub` after "sub:", compared as it is: the characters
// the directory takes for a key (directory.keyRE).
var subRE = regexp.MustCompile(`^[A-Za-z0-9_=-]{1,128}$`)

// subPrefix starts a line that holds a Keycloak identity by its `sub`.
const subPrefix = "sub:"

// holdsByName: a plain line also holds the token's username of today, the
// brake's old key, so nobody it held before 0.111.0 escapes while the keys
// switch (#336). 0.113.0 drops it; the sweep keeps matching a consumer that
// carries no identity by its owner (consumers.Manager.SweepBrake).
var holdsByName = func() *atomic.Bool { var b atomic.Bool; b.Store(true); return &b }()

// ErrStopped: the emergency brake holds this owner, or everyone.
var ErrStopped = errors.New("stopped by the emergency brake")

// The keys a hold is found by, for the log (RT-6.35 step 5, RT-6.39 step 4).
const (
	ByAll    = "all"
	BySub    = "sub"
	ByAnchor = "anchor"
	ByName   = "name"
)

// Brake is the emergency brake: a file with one key per line, or a line "*"
// for everyone; "#" starts a comment. A line "sub:<sub>" holds the Keycloak
// identity with that `sub`, compared as it is; any other line holds the
// identity whose anchor it is (RT-6.39 step 2), compared in lower case. Neither
// changes when the person is renamed in Keycloak (#336). Before the
// directory's import every identity's anchor is its username, so a brake file
// of usernames keeps its meaning. A line that is neither is reported to warn,
// with its number, once per reading of the file, and holds nobody. Replace the
// file atomically (write a new one, rename it over the old), so the service
// never reads half a list. It is read again whenever its size or modification
// time changes, so an edit takes effect at the next issue, without a restart,
// and thus within one credential lifetime (15 min).
// Ending a connection at once needs a disconnect through the server's system
// account; that is not this service's job.
//
// A brake file that is configured but cannot be read stops everyone: a
// missing brake must not mean an open door.
type Brake struct {
	path string
	warn func(n int, line string)

	mu      sync.Mutex
	size    int64
	mod     time.Time
	all     bool
	anchors map[string]bool
	subs    map[string]bool
	readErr error
}

// NewBrake returns a brake on path; an empty path is a brake that never
// holds. warn, if set, hears of every line that is no key, with its number.
func NewBrake(path string, warn func(n int, line string)) *Brake {
	return &Brake{path: path, warn: warn}
}

// Stopped returns ErrStopped when the brake holds everyone: a line "*", or a
// configured file that cannot be read.
func (b *Brake) Stopped() error {
	if b.Holds("", "", "") != "" {
		return ErrStopped
	}
	return nil
}

// Keyed says whether the brake may hold anyone by a key: everyone, or at
// least one line. A login reads the directory for the brake only then.
func (b *Brake) Keyed() bool {
	if b == nil || b.path == "" {
		return false
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.reload()
	return b.readErr != nil || b.all || len(b.anchors) > 0 || len(b.subs) > 0
}

// Holds says by which key the brake holds an identity: ByAll, BySub, ByAnchor
// or ByName, "" when it does not. An empty argument is not compared; name is
// the token's username, compared while holdsByName is on.
func (b *Brake) Holds(sub, anchor, name string) string {
	if b == nil || b.path == "" {
		return ""
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.reload()
	switch {
	case b.readErr != nil || b.all:
		return ByAll
	case sub != "" && b.subs[sub]:
		return BySub
	case anchor != "" && b.anchors[strings.ToLower(anchor)]:
		return ByAnchor
	case holdsByName.Load() && name != "" && b.anchors[strings.ToLower(name)]:
		return ByName
	}
	return ""
}

// brakeLine reads one line without its comment: "" for none, "*" for
// everyone, BySub or ByAnchor with the key, "?" with the line for one that is
// neither.
func brakeLine(line string) (kind, key string) {
	line = strings.TrimSpace(line)
	rest, isSub := strings.CutPrefix(line, subPrefix)
	rest = strings.TrimSpace(rest)
	switch {
	case line == "" || line == "*":
		return line, ""
	case isSub && subRE.MatchString(rest):
		return BySub, rest
	case !isSub && anchorRE.MatchString(strings.ToLower(line)):
		return ByAnchor, strings.ToLower(line)
	}
	return "?", line
}

// reload reads the file again when it changed. Called with mu held.
func (b *Brake) reload() {
	fi, err := os.Stat(b.path)
	if err != nil {
		b.readErr, b.size, b.mod = err, -1, time.Time{}
		return
	}
	if b.readErr == nil && b.anchors != nil && fi.Size() == b.size && fi.ModTime().Equal(b.mod) {
		return
	}
	f, err := os.Open(b.path)
	if err != nil {
		b.readErr = err
		return
	}
	defer f.Close()
	all, anchors, subs := false, map[string]bool{}, map[string]bool{}
	sc := bufio.NewScanner(f)
	for n := 1; sc.Scan(); n++ {
		line := sc.Text()
		if i := strings.IndexByte(line, '#'); i >= 0 {
			line = line[:i]
		}
		switch kind, key := brakeLine(line); kind {
		case "*":
			all = true
		case BySub:
			subs[key] = true
		case ByAnchor:
			anchors[key] = true
		case "?":
			if b.warn != nil {
				b.warn(n, fmt.Sprintf("%.64q", key))
			}
		}
	}
	if err := sc.Err(); err != nil {
		b.readErr = err
		return
	}
	b.all, b.anchors, b.subs, b.readErr = all, anchors, subs, nil
	b.size, b.mod = fi.Size(), fi.ModTime()
}
