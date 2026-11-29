package config

import (
	"fmt"
	"os"
	"regexp"
)

// Lookup is os.LookupEnv's shape: the value, and whether the name is set at
// all. An empty value counts as set (docs/env-names.md, the reading rule).
type Lookup func(name string) (string, bool)

// Warn logs one warning, slog style: a message and key-value pairs.
type Warn func(msg string, args ...any)

// Env reads the bridge's settings by docs/env-names.md ("The reading rule"
// and "After the fallbacks go: refuse, never ignore"): only the new CB_ name
// is read. Since 0.106.0 an old name set without its new name refuses the
// start, naming both, instead of being ignored: an ignored old name would
// fail open (a pinned CA file dropped without a word). Both set and different
// refuse too; both equal pass with one warning that the old name can go. One
// Env is one process's reader: it warns once per old name.
type Env struct {
	lookup Lookup
	warn   Warn
	warned map[string]bool
}

// NewEnv is a reader over lookup that warns through warn (nil: no warnings).
func NewEnv(lookup Lookup, warn Warn) *Env {
	if warn == nil {
		warn = func(string, ...any) {}
	}
	return &Env{lookup: lookup, warn: warn, warned: map[string]bool{}}
}

// OSEnv is the process's environment.
func OSEnv(warn Warn) *Env { return NewEnv(os.LookupEnv, warn) }

// Get is the value of the setting newName, formerly oldName; "" when neither
// is set. oldName is never read as the value: set without newName it refuses
// with "<OLD> is no longer read since 0.106.0; set <NEW> instead". The error
// names both names, or the one that holds an unexpanded placeholder, never a
// value: a value may be a secret. An oldName of ""
// is a setting new after the rename, with no old spelling: only newName is
// read (docs/env-names.md lists it with the same name in both columns).
func (e *Env) Get(newName, oldName string) (string, error) {
	if oldName == "" || newName == oldName {
		// A setting that was never renamed: one name, one read, and no
		// warning about itself.
		v, _, err := e.read(newName)
		return v, err
	}
	nv, nset, err := e.read(newName)
	if err != nil {
		return "", err
	}
	ov, oset, err := e.read(oldName)
	if err != nil {
		return "", err
	}
	switch {
	case !oset:
		return nv, nil
	case !nset:
		return "", fmt.Errorf("%s is no longer read since 0.106.0; set %s instead", oldName, newName)
	case nv != ov:
		return "", fmt.Errorf("%s and %s are both set, to different values: set only %s",
			newName, oldName, newName)
	default:
		e.once(oldName, "config: "+oldName+" is set with the same value as "+newName+
			"; it is no longer read, the old name can go", "old", oldName, "new", newName)
		return nv, nil
	}
}

// placeholder is an unexpanded ${NAME}. The MCP server, started from a
// plugin manifest, treats it as unset (env() in its config.py). The Go
// services, the bridge and the login service, have no manifest, so there it
// is a deployment mistake, and read as unset it would silently drop the
// setting (a pinned CA file, say, and the system roots would apply): both
// refuse the start, naming the variable (docs/env-names.md, the reading
// rule).
var placeholder = regexp.MustCompile(`^\$\{[A-Za-z_][A-Za-z0-9_]*\}$`)

// read is one name: unset when absent; an unexpanded placeholder is an error
// that names the name, never the value.
func (e *Env) read(name string) (string, bool, error) {
	v, ok := e.lookup(name)
	if !ok {
		return "", false, nil
	}
	if placeholder.MatchString(v) {
		return "", true, fmt.Errorf("%s holds an unexpanded ${...} placeholder: set it to a value or unset it", name)
	}
	return v, true, nil
}

func (e *Env) once(oldName, msg string, args ...any) {
	if e.warned[oldName] {
		return
	}
	e.warned[oldName] = true
	e.warn(msg, args...)
}
