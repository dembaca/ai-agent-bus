package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The slash commands (issue #151 step 3): off without a listen address, and
// with one needing the bridge's own key, the Mattermost admin token, at least
// one command's token file, and TLS off a loopback listener unless the operator
// sets the switch.
func TestTheCommandsSettings(t *testing.T) {
	dir := t.TempDir()
	write := func(name, v string, mode os.FileMode) string {
		p := filepath.Join(dir, name)
		if err := os.WriteFile(p, []byte(v), mode); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(p, mode); err != nil {
			t.Fatal(err)
		}
		return p
	}
	modeFile := write("mode-tokens", " mod-a , mod-b \n", 0o600)
	openModeFile := write("open-mode-tokens", "mod-a", 0o644)
	key := filepath.Join(dir, "signing-key") // its content is not read here
	load := func(extra map[string]string) (Config, error) {
		env := loadable()
		for k, v := range extra {
			env[k] = v
		}
		return Load(mapEnv(env, nil))
	}

	c, err := load(nil)
	if err != nil || c.CommandsListen != "" || len(c.ModeCommandTokens) != 0 ||
		c.CommandsPlainHTTP || c.RecordsBucket != "BUS_BRIDGE_RECORDS" || len(c.TrustedProxies) != 0 {
		t.Fatalf("off: %+v %v", c, err)
	}

	with := func(extra map[string]string) map[string]string {
		base := map[string]string{
			"CB_BRIDGE_COMMANDS_LISTEN_ADDR":    "127.0.0.1:8081",
			"CB_BRIDGE_SIGNING_KEY_FILE":        key,
			"CB_BRIDGE_MM_ADMIN_TOKEN_FILE":     "/run/admin",
			"CB_BRIDGE_MM_BOT_PREFIX":           "bb-",
			"CB_BRIDGE_MODE_COMMAND_TOKEN_FILE": modeFile,
		}
		for k, v := range extra {
			base[k] = v
		}
		return base
	}
	for _, tc := range []struct {
		name  string
		env   map[string]string
		ok    bool
		wants string // a part of the error, or of the accepted config
	}{
		{"no key", with(map[string]string{"CB_BRIDGE_SIGNING_KEY_FILE": ""}), false, "CB_BRIDGE_SIGNING_KEY_FILE"},
		{"no admin token", with(map[string]string{"CB_BRIDGE_MM_ADMIN_TOKEN_FILE": ""}), false, "CB_BRIDGE_MM_ADMIN_TOKEN_FILE"},
		{"no command token", with(map[string]string{"CB_BRIDGE_MODE_COMMAND_TOKEN_FILE": ""}), false, "CB_BRIDGE_MODE_COMMAND_TOKEN_FILE"},
		{"cert without key", with(map[string]string{"CB_BRIDGE_COMMANDS_TLS_CERT_FILE": "/run/cert"}), false, "together, or neither"},
		{"key without cert", with(map[string]string{"CB_BRIDGE_COMMANDS_TLS_KEY_FILE": "/run/key"}), false, "together, or neither"},
		{"world-readable token file", with(map[string]string{"CB_BRIDGE_MODE_COMMAND_TOKEN_FILE": openModeFile}), false, "0600"},
		{"all loopback", with(nil), true, ""},
		{"localhost", with(map[string]string{"CB_BRIDGE_COMMANDS_LISTEN_ADDR": "localhost:8081"}), true, ""},
		{"ipv6 loopback", with(map[string]string{"CB_BRIDGE_COMMANDS_LISTEN_ADDR": "[::1]:8081"}), true, ""},
		{"cert and key", with(map[string]string{"CB_BRIDGE_COMMANDS_TLS_CERT_FILE": "/run/cert",
			"CB_BRIDGE_COMMANDS_TLS_KEY_FILE": "/run/key"}), true, ""},
		{"no host:port", with(map[string]string{"CB_BRIDGE_COMMANDS_LISTEN_ADDR": "8081"}), false, "host:port"},
		{"all interfaces without TLS", with(map[string]string{"CB_BRIDGE_COMMANDS_LISTEN_ADDR": "0.0.0.0:8081"}),
			false, "CB_BRIDGE_COMMANDS_ALLOW_HTTP"},
		{"all interfaces, plain, allowed", with(map[string]string{"CB_BRIDGE_COMMANDS_LISTEN_ADDR": "0.0.0.0:8081",
			"CB_BRIDGE_COMMANDS_ALLOW_HTTP": "true"}), true, "plain"},
	} {
		c, err := load(tc.env)
		if (err == nil) != tc.ok {
			t.Errorf("%s: error %v, want ok %v", tc.name, err, tc.ok)
			continue
		}
		if err != nil {
			if !strings.Contains(err.Error(), tc.wants) {
				t.Errorf("%s: %v does not name %s", tc.name, err, tc.wants)
			}
			continue
		}
		switch tc.wants {
		case "plain":
			// The bridge warns about this one at start.
			if !c.CommandsPlainHTTP || !c.CommandsAllowHTTP {
				t.Errorf("%s: CommandsPlainHTTP %v, allow %v", tc.name, c.CommandsPlainHTTP, c.CommandsAllowHTTP)
			}
		default:
			if c.CommandsPlainHTTP {
				t.Errorf("%s: CommandsPlainHTTP set without the switch", tc.name)
			}
		}
	}

	c, err = load(with(nil))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(c.ModeCommandTokens, "|") != "mod-a|mod-b" {
		t.Fatalf("mode tokens: %v", c.ModeCommandTokens)
	}
	// The records bucket is the callout's default (#318, RT-6.36 step 9): set
	// to it, it starts; another one is refused (TestTheBridgeKeepsTheCalloutsNames).
	if c, err := load(with(map[string]string{"CB_BRIDGE_RECORDS_BUCKET": "BUS_BRIDGE_RECORDS"})); err != nil || c.RecordsBucket != "BUS_BRIDGE_RECORDS" {
		t.Fatalf("records bucket: %+v %v", c, err)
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
