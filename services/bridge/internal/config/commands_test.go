package config

import (
	"path/filepath"
	"strings"
	"testing"
)

// The signed records (issue #151 step 3, ADR-029) are on with the bridge's
// own key alone; the slash commands' settings, removed in 0.115.0, keep the
// bridge from starting, each named.
func TestTheRecordsSettings(t *testing.T) {
	load := func(extra map[string]string) (Config, error) {
		env := loadable()
		for k, v := range extra {
			env[k] = v
		}
		return Load(mapEnv(env, nil))
	}
	if c, err := load(nil); err != nil || c.RecordsOn() || len(c.TrustedProxies) != 0 {
		t.Fatalf("off: %+v %v", c, err)
	}
	key := filepath.Join(t.TempDir(), "signing-key") // its content is not read here
	if c, err := load(map[string]string{"CB_BRIDGE_SIGNING_KEY_FILE": key}); err != nil || !c.RecordsOn() {
		t.Fatalf("on: %+v %v", c, err)
	}
	for _, name := range Gone {
		_, err := load(map[string]string{"CB_BRIDGE_SIGNING_KEY_FILE": key, name: "x"})
		if err == nil || !strings.Contains(err.Error(), name) || !strings.Contains(err.Error(), "console") {
			t.Errorf("%s: %v", name, err)
		}
	}
	// blank is unset
	if _, err := load(map[string]string{"CB_BRIDGE_COMMANDS_LISTEN_ADDR": " "}); err != nil {
		t.Fatal(err)
	}
	_, err := load(map[string]string{"CB_BRIDGE_COMMANDS_LISTEN_ADDR": "127.0.0.1:8081",
		"CB_BRIDGE_MODE_COMMAND_TOKEN_FILE": "/run/mode"})
	if err == nil || !strings.Contains(err.Error(), "CB_BRIDGE_COMMANDS_LISTEN_ADDR, CB_BRIDGE_MODE_COMMAND_TOKEN_FILE:") {
		t.Fatalf("both named: %v", err)
	}
}

// CB_BRIDGE_TRUSTED_PROXIES names the addresses whose X-Forwarded-For counts:
// one IP, a CIDR, a list; junk or a bad prefix is an error naming it.
func TestTheTrustedProxiesSetting(t *testing.T) {
	load := func(v string) (Config, error) {
		env := loadable()
		if v != "" {
			env["CB_BRIDGE_TRUSTED_PROXIES"] = v
		}
		return Load(mapEnv(env, nil))
	}
	for v, want := range map[string]int{"": 0, "10.0.0.2": 1, "10.0.0.0/8": 1,
		"10.0.0.0/8, 2001:db8::/32": 2, "10.0.0.0/8, , 192.0.2.1": 2} {
		if c, err := load(v); err != nil || len(c.TrustedProxies) != want {
			t.Errorf("%q: %v, %v", v, c.TrustedProxies, err)
		}
	}
	for _, v := range []string{"many", "10.0.0.0/33", "10.0.0.2:80"} {
		if _, err := load(v); err == nil || !strings.Contains(err.Error(), "CB_BRIDGE_TRUSTED_PROXIES") {
			t.Errorf("%q: %v", v, err)
		}
	}
}

// RT-6.30 step 2: the withdrawn list alone turns the release record on, so it
// needs the bridge's own key like the other release settings; blanks are unset.
func TestTheReleaseWithdrawnSetting(t *testing.T) {
	load := func(extra map[string]string) (Config, error) {
		env := loadable()
		for k, v := range extra {
			env[k] = v
		}
		return Load(mapEnv(env, nil))
	}
	c, err := load(map[string]string{"CB_BRIDGE_RELEASE_WITHDRAWN": "  "})
	if err != nil || c.ReleaseWithdrawn != "" || c.ReleaseOn() {
		t.Fatalf("blank: %+v %v", c, err)
	}
	// The list alone: the reason names the setting and what it misses.
	for _, tc := range []struct {
		extra map[string]string
		want  string
	}{
		{map[string]string{}, "CB_BRIDGE_RELEASE_WITHDRAWN needs CB_BRIDGE_RELEASE_SIGNERS_FILE and CB_BRIDGE_SIGNING_KEY_FILE:"},
		{map[string]string{"CB_BRIDGE_SIGNING_KEY_FILE": "/run/key"}, "CB_BRIDGE_RELEASE_WITHDRAWN needs CB_BRIDGE_RELEASE_SIGNERS_FILE:"},
		{map[string]string{"CB_BRIDGE_RELEASE_SIGNERS_FILE": "/run/signers"}, "CB_BRIDGE_RELEASE_WITHDRAWN needs CB_BRIDGE_SIGNING_KEY_FILE:"},
	} {
		tc.extra["CB_BRIDGE_RELEASE_WITHDRAWN"] = "v0.108.0"
		if _, err := load(tc.extra); err == nil || !strings.HasPrefix(err.Error(), tc.want) {
			t.Errorf("%v: %v, want %q", tc.extra, err, tc.want)
		}
	}
	// Without the list the old reason stays.
	if _, err := load(map[string]string{"CB_BRIDGE_RELEASE_VERSION": "v0.110.0"}); err == nil ||
		!strings.Contains(err.Error(), "need CB_BRIDGE_SIGNING_KEY_FILE") {
		t.Errorf("a version without the signing key: %v", err)
	}
	c, err = load(map[string]string{"CB_BRIDGE_RELEASE_WITHDRAWN": " v0.108.0 ",
		"CB_BRIDGE_SIGNING_KEY_FILE": "/run/key", "CB_BRIDGE_RELEASE_SIGNERS_FILE": "/run/signers"})
	if err != nil || c.ReleaseWithdrawn != "v0.108.0" || !c.ReleaseOn() {
		t.Fatalf("set: %+v %v", c, err)
	}
}

// CB_BRIDGE_CONSOLE_URL (RT-6.6 step 7, #541): unset no link; set, its origin by
// netloc.ConsoleOrigin; refused, the bridge does not start, and the error does
// not repeat the address (it may hold a password).
func TestTheConsoleURLSetting(t *testing.T) {
	load := func(v string) (Config, error) {
		env := loadable()
		env["CB_BRIDGE_CONSOLE_URL"] = v
		return Load(mapEnv(env, nil))
	}
	if c, err := Load(mapEnv(loadable(), nil)); err != nil || c.ConsoleURL != "" {
		t.Fatalf("unset: %q %v", c.ConsoleURL, err)
	}
	if c, err := load("  "); err != nil || c.ConsoleURL != "" {
		t.Fatalf("blank: %q %v", c.ConsoleURL, err)
	}
	if c, err := load(" https://Console.example.com:8443/ "); err != nil || c.ConsoleURL != "https://console.example.com:8443" {
		t.Fatalf("set: %q %v", c.ConsoleURL, err)
	}
	for _, bad := range []string{"http://console.example.com", "https://user:<EMAIL_ADDRESS>",
		"https://console.example.com/x)[y](https://evil.example", "https://console.example.com/?a=b"} {
		_, err := load(bad)
		if err == nil || !strings.Contains(err.Error(), "CB_BRIDGE_CONSOLE_URL") || strings.Contains(err.Error(), bad) ||
			strings.Contains(err.Error(), "secret") {
			t.Errorf("%q: %v", bad, err)
		}
	}
}
