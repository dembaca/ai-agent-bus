package app

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nkeys"

	"github.com/dembaca/choirbus/services/auth/internal/callout"
	"github.com/dembaca/choirbus/services/auth/internal/envname"
)

func env(over map[string]string) *envname.Env { return envname.New(envname.Map(envMap(over)), nil) }

func envMap(over map[string]string) map[string]string {
	base := map[string]string{
		"CB_AUTH_NATS_URL": "tls://nats.example:4222", "CB_AUTH_NATS_SEED_FILE": "/run/secrets/nats",
		"CB_AUTH_ISSUER_SEED_FILE": "/run/secrets/issuer", "CB_AUTH_JS_SEED_FILE": "/run/secrets/js", "CB_AUTH_XKEY_SEED_FILE": "/run/secrets/xkey", "CB_AUTH_ACCOUNT": "BUS",
		"CB_AUTH_KEYCLOAK_ISSUER": "https://kc.example/realms/x", "CB_AUTH_KEYCLOAK_JWKS_URL": "https://kc.example/certs",
		"CB_AUTH_KEYCLOAK_CLIENT_ID": "agent-bus", "CB_AUTH_MEMBER_GROUP": "bus-members",
	}
	for k, v := range over {
		base[k] = v
	}
	return base
}

func TestWithoutANATSURLThereIsNoCallout(t *testing.T) {
	_, on, err := LoadSettings(envname.New(envname.Map(nil), nil))
	if on || err != nil {
		t.Fatalf("%v, %v", on, err)
	}
}

// The callout's limit per source (#652): on by default, its three settings
// read, and 0 for the rate turns it off.
func TestTheCalloutLimitsSettings(t *testing.T) {
	s, _, err := LoadSettings(env(nil))
	if err != nil {
		t.Fatal(err)
	}
	if l := s.Callout.Limit; l.Off || l.Rate != callout.DefaultCalloutRate || l.Burst != callout.DefaultCalloutBurst || len(l.Gateways) != 0 {
		t.Fatalf("default limit %+v", l)
	}
	s, _, err = LoadSettings(env(map[string]string{"CB_AUTH_CALLOUT_RATE": "2.5", "CB_AUTH_CALLOUT_BURST": "50",
		"CB_AUTH_CALLOUT_GATEWAYS": "10.0.0.0/24, 192.0.2.7"}))
	if err != nil {
		t.Fatal(err)
	}
	if l := s.Callout.Limit; l.Off || l.Rate != 2.5 || l.Burst != 50 || len(l.Gateways) != 2 {
		t.Fatalf("limit %+v", l)
	}
	s, _, err = LoadSettings(env(map[string]string{"CB_AUTH_CALLOUT_RATE": "0"}))
	if err != nil || !s.Callout.Limit.Off {
		t.Fatalf("rate 0: %+v, %v", s.Callout.Limit, err)
	}
}

// The realm's read right (ADR-023 point 5): both names, one or none.
func TestRealmSettings(t *testing.T) {
	s, _, err := LoadSettings(env(nil))
	if err != nil || s.RealmClientID != "" || s.RealmSecretFile != "" {
		t.Fatalf("none: %+v, %v", s, err)
	}
	s, _, err = LoadSettings(env(map[string]string{"CB_AUTH_REALM_CLIENT_ID": "x", "CB_AUTH_REALM_SECRET_FILE": "/f"}))
	if err != nil || s.RealmClientID != "x" || s.RealmSecretFile != "/f" {
		t.Fatalf("both: %+v, %v", s, err)
	}
	for _, over := range []map[string]string{{"CB_AUTH_REALM_CLIENT_ID": "x"}, {"CB_AUTH_REALM_SECRET_FILE": "/f"}} {
		_, _, err := LoadSettings(env(over))
		if !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), "CB_AUTH_REALM_CLIENT_ID") || !strings.Contains(err.Error(), "CB_AUTH_REALM_SECRET_FILE") {
			t.Errorf("%v: %v", over, err)
		}
	}
}

// A person's own homes (ADR-023): the defaults, the values read, and a bad
// value refusing the start with its variable's name.
func TestHomesSettings(t *testing.T) {
	s, _, err := LoadSettings(env(nil))
	if err != nil || s.HomesPerPerson != 3 || s.HomesRetiredTerm != 720*time.Hour || s.HomesBridges != nil {
		t.Fatalf("default: %+v, %v", s, err)
	}
	s, _, err = LoadSettings(env(map[string]string{"CB_AUTH_HOMES_PER_PERSON": "0", "CB_AUTH_HOMES_RETIRED_TERM": "1h30m",
		"CB_AUTH_HOMES_BRIDGES": "mattermost"}))
	if err != nil || s.HomesPerPerson != 0 || s.HomesRetiredTerm != 90*time.Minute ||
		!slices.Equal(s.HomesBridges, []string{"mattermost"}) {
		t.Fatalf("read: %+v, %v", s, err)
	}
	for name, over := range map[string]map[string]string{
		"CB_AUTH_HOMES_PER_PERSON":   {"CB_AUTH_HOMES_PER_PERSON": "-1"},
		"CB_AUTH_HOMES_RETIRED_TERM": {"CB_AUTH_HOMES_RETIRED_TERM": "-1h"},
		// removed in 0.118.0 (ADR-032 point 1): set, with any value, it refuses the start
		"CB_AUTH_HOMES_PLANB":   {"CB_AUTH_HOMES_PLANB": "3,1"},
		"CB_AUTH_HOMES_BRIDGES": {"CB_AUTH_HOMES_BRIDGES": "slack"},
	} {
		if _, _, err := LoadSettings(env(over)); !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), name) {
			t.Errorf("%s: %v", name, err)
		}
	}
	for _, over := range []map[string]string{
		{"CB_AUTH_HOMES_PER_PERSON": "many"}, {"CB_AUTH_HOMES_RETIRED_TERM": "soon"},
		{"CB_AUTH_HOMES_PLANB": "a"}, {"CB_AUTH_HOMES_PLANB": "99"}, {"CB_AUTH_HOMES_BRIDGES": "mattermost,mattermost"},
	} {
		if _, _, err := LoadSettings(env(over)); !errors.Is(err, ErrConfig) {
			t.Errorf("%v: %v", over, err)
		}
	}
}

// The bus's member group (ADR-032 point 3): required, with or without a leading "/", and it
// reaches the agents' callout and the admin API's person rule.
func TestTheMemberGroupIsRequired(t *testing.T) {
	m := envMap(nil)
	delete(m, "CB_AUTH_MEMBER_GROUP")
	for _, v := range []string{"", " ", "/"} {
		m["CB_AUTH_MEMBER_GROUP"] = v
		if _, _, err := LoadSettings(envname.New(envname.Map(m), nil)); !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), "CB_AUTH_MEMBER_GROUP") {
			t.Errorf("%q: %v", v, err)
		}
	}
	delete(m, "CB_AUTH_MEMBER_GROUP")
	if _, _, err := LoadSettings(envname.New(envname.Map(m), nil)); !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), "CB_AUTH_MEMBER_GROUP") {
		t.Errorf("unset: %v", err)
	}
	for _, v := range []string{"bus-members", "/bus-members"} {
		s, _, err := LoadSettings(env(map[string]string{"CB_AUTH_MEMBER_GROUP": v}))
		if err != nil || s.MemberGroup != v || s.Callout.MemberGroup != v {
			t.Errorf("%q: %+v, %v", v, s.Callout, err)
		}
	}
}

func TestSettings(t *testing.T) {
	s, on, err := LoadSettings(env(map[string]string{"CB_AUTH_REQUEST_TIMEOUT": "1s"}))
	if !on || err != nil {
		t.Fatalf("%v, %v", on, err)
	}
	if s.Callout.Timeout != time.Second || s.Callout.Subjects.Prefix != "bus" || s.Callout.Subjects.Presence != "presence" || s.Callout.NamePrefix != "" {
		t.Fatalf("%+v", s.Callout)
	}
	// removed in 0.118.0 (ADR-032): each of these set refuses the start with its name
	for _, name := range []string{"CB_AUTH_NAME_BINDING", "CB_AUTH_MM_URL", "CB_AUTH_MM_TEAM", "CB_AUTH_MM_TOKEN_FILE"} {
		if _, _, err := LoadSettings(env(map[string]string{name: "x"})); !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), name) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if s, _, err := LoadSettings(env(map[string]string{"CB_AUTH_DIRECTORY_IMPORTED": "true"})); err != nil || !s.DirectoryImported {
		t.Fatalf("directory imported: %v %v", s.DirectoryImported, err)
	}
	if s, _, err := LoadSettings(env(map[string]string{"CB_AUTH_DIRECTORY_BUCKET": "TENANT_A-dir"})); err != nil || s.DirectoryBucket != "TENANT_A-dir" {
		t.Fatalf("directory bucket: %q %v", s.DirectoryBucket, err)
	}
	if _, _, err := LoadSettings(env(map[string]string{"CB_AUTH_NATS_URL": "nats://127.0.0.1:4222"})); err != nil {
		t.Fatalf("plain NATS on loopback: %v", err)
	}
	if s, _, err := LoadSettings(env(map[string]string{"CB_AUTH_XKEY_SEED_FILE": "", "CB_AUTH_PLAIN_REQUESTS": "allow"})); err != nil || !s.PlainRequests {
		t.Fatalf("explicit plain requests: %+v, %v", s.PlainRequests, err)
	}
	for _, over := range []map[string]string{
		{"CB_AUTH_ADMIN_LISTEN_ADDR": "127.0.0.1:8081", "CB_AUTH_DIRECTORY_ADMIN_GROUP": "dir-admins"},
		{"CB_AUTH_ADMIN_LISTEN_ADDR": "[::1]:8081", "CB_AUTH_DIRECTORY_ADMIN_GROUP": "dir-admins"},
		{"CB_AUTH_ADMIN_LISTEN_ADDR": "127.9.9.9:8081", "CB_AUTH_DIRECTORY_ADMIN_GROUP": "dir-admins"},
		{"CB_AUTH_ADMIN_LISTEN_ADDR": "localhost:8081", "CB_AUTH_DIRECTORY_ADMIN_GROUP": "dir-admins",
			"CB_AUTH_ADMIN_TLS_CERT_FILE": "/run/secrets/c", "CB_AUTH_ADMIN_TLS_KEY_FILE": "/run/secrets/k"},
		{"CB_AUTH_ADMIN_LISTEN_ADDR": "0.0.0.0:8081", "CB_AUTH_DIRECTORY_ADMIN_GROUP": "dir-admins",
			"CB_AUTH_ADMIN_TLS_CERT_FILE": "/run/secrets/c", "CB_AUTH_ADMIN_TLS_KEY_FILE": "/run/secrets/k"},
	} {
		if s, _, err := LoadSettings(env(over)); err != nil || s.DirectoryAdminGroup != "dir-admins" {
			t.Errorf("admin settings %v: %v", over, err)
		}
	}
	for name, over := range map[string]map[string]string{
		"no account":                  {"CB_AUTH_ACCOUNT": ""},
		"no issuer seed":              {"CB_AUTH_ISSUER_SEED_FILE": ""},
		"no JetStream seed":           {"CB_AUTH_JS_SEED_FILE": ""},
		"bad timeout":                 {"CB_AUTH_REQUEST_TIMEOUT": "soon"},
		"no xkey":                     {"CB_AUTH_XKEY_SEED_FILE": ""},
		"xkey and plain":              {"CB_AUTH_PLAIN_REQUESTS": "allow"},
		"plain, wrongly":              {"CB_AUTH_XKEY_SEED_FILE": "", "CB_AUTH_PLAIN_REQUESTS": "yes"},
		"cert, no key":                {"CB_AUTH_NATS_CERT_FILE": "/run/secrets/cert"},
		"plain NATS off loopback":     {"CB_AUTH_NATS_URL": "nats://nats.example:4222"},
		"one plain URL in a list":     {"CB_AUTH_NATS_URL": "tls://a.example:4222,nats://b.example:4222"},
		"tls mixed with loopback":     {"CB_AUTH_NATS_URL": "tls://a.example:4222,nats://127.0.0.1:4222"},
		"tls mixed with wss":          {"CB_AUTH_NATS_URL": "tls://a.example:4222,wss://b.example:443"},
		"websocket URL":               {"CB_AUTH_NATS_URL": "wss://nats.example:443"},
		"websocket on loopback":       {"CB_AUTH_NATS_URL": "ws://127.0.0.1:8080"},
		"JetStream websocket":         {"CB_AUTH_JS_URL": "wss://nats.example:443"},
		"JetStream URL mixed":         {"CB_AUTH_JS_URL": "tls://a.example:4222,nats://localhost:4222"},
		"directory bucket with a dot": {"CB_AUTH_DIRECTORY_BUCKET": "BUS.DIRECTORY"},
		"directory bucket wildcard":   {"CB_AUTH_DIRECTORY_BUCKET": "*"},
		"directory imported, unclear": {"CB_AUTH_DIRECTORY_IMPORTED": "yes"},
		"admin address, no group":     {"CB_AUTH_ADMIN_LISTEN_ADDR": "127.0.0.1:8081"},
		"admin, no host":              {"CB_AUTH_ADMIN_LISTEN_ADDR": ":8081", "CB_AUTH_DIRECTORY_ADMIN_GROUP": "dir-admins"},
		"admin, localhost by name":    {"CB_AUTH_ADMIN_LISTEN_ADDR": "localhost:8081", "CB_AUTH_DIRECTORY_ADMIN_GROUP": "dir-admins"},
		"admin, all interfaces":       {"CB_AUTH_ADMIN_LISTEN_ADDR": "0.0.0.0:8081", "CB_AUTH_DIRECTORY_ADMIN_GROUP": "dir-admins"},
		"admin, non-loopback, no TLS": {"CB_AUTH_ADMIN_LISTEN_ADDR": "10.0.0.5:8081", "CB_AUTH_DIRECTORY_ADMIN_GROUP": "dir-admins"},
		"admin cert, no key":          {"CB_AUTH_ADMIN_TLS_CERT_FILE": "/run/secrets/c"},
		"admin key, no cert":          {"CB_AUTH_ADMIN_TLS_KEY_FILE": "/run/secrets/k"},
		"callout rate, no number":     {"CB_AUTH_CALLOUT_RATE": "fast"},
		"callout rate below zero":     {"CB_AUTH_CALLOUT_RATE": "-1"},
		"callout burst of zero":       {"CB_AUTH_CALLOUT_BURST": "0"},
		"callout burst, no number":    {"CB_AUTH_CALLOUT_BURST": "many"},
		"callout gateway by name":     {"CB_AUTH_CALLOUT_GATEWAYS": "10.0.0.1,gateway.example.org"},
		"callout gateway with a port": {"CB_AUTH_CALLOUT_GATEWAYS": "10.0.0.1:443"},
	} {
		if _, _, err := LoadSettings(env(over)); !errors.Is(err, ErrConfig) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestAMissingOrBadKeyFileStopsTheStart(t *testing.T) {
	dir := t.TempDir()
	notASeed := filepath.Join(dir, "issuer")
	if err := os.WriteFile(notASeed, []byte("not a seed\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	for name, path := range map[string]string{"missing": filepath.Join(dir, "nope"), "not a seed": notASeed} {
		s, _, err := LoadSettings(env(map[string]string{"CB_AUTH_ISSUER_SEED_FILE": path}))
		if err != nil {
			t.Fatal(err)
		}
		err = RunCallout(context.Background(), s, slog.New(slog.DiscardHandler))
		if !errors.Is(err, ErrConfig) {
			t.Errorf("%s: %v", name, err)
		}
		if err != nil && strings.Contains(err.Error(), "not a seed\n") {
			t.Errorf("%s: the file's content is in the error", name)
		}
	}
}

func TestConsumerManagementSettings(t *testing.T) {
	s, _, err := LoadSettings(env(nil))
	if err != nil || s.JSSeedFile != "/run/secrets/js" || s.JSURL != "tls://nats.example:4222" {
		t.Fatalf("default: %+v, %v", s, err)
	}
	s, _, err = LoadSettings(env(map[string]string{"CB_AUTH_JS_URL": "tls://js.example:4222"}))
	if err != nil || s.JSURL != "tls://js.example:4222" {
		t.Fatalf("own URL: %+v, %v", s, err)
	}
	for name, over := range map[string]map[string]string{
		"plain URL off lo":   {"CB_AUTH_JS_URL": "nats://js.example:4222"},
		"URL that is no URL": {"CB_AUTH_JS_URL": "nonsense"},
	} {
		if _, _, err := LoadSettings(env(over)); !errors.Is(err, ErrConfig) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

// No half mode: a credential carries deliver subjects, so without consumer
// management the service does not start.
func TestWithoutAJetStreamSeedTheServiceDoesNotStart(t *testing.T) {
	for name, over := range map[string]map[string]string{
		"no seed":         {"CB_AUTH_JS_SEED_FILE": ""},
		"URL, no seed":    {"CB_AUTH_JS_SEED_FILE": "", "CB_AUTH_JS_URL": "tls://js.example:4222"},
		"blank seed path": {"CB_AUTH_JS_SEED_FILE": "  "},
	} {
		_, _, err := LoadSettings(env(over))
		if !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), "CB_AUTH_JS_SEED_FILE") {
			t.Errorf("%s: %v", name, err)
		}
	}
	// RunCallout refuses settings built without it, too.
	s, _, _ := LoadSettings(env(nil))
	s.JSSeedFile = ""
	err := RunCallout(context.Background(), s, slog.New(slog.DiscardHandler))
	if !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), "CB_AUTH_JS_SEED_FILE") {
		t.Errorf("RunCallout: %v", err)
	}
}

func TestABadJetStreamSeedFileStopsTheStart(t *testing.T) {
	dir := t.TempDir()
	write := func(name, content string) string {
		p := filepath.Join(dir, name)
		if err := os.WriteFile(p, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		return p
	}
	acct, _ := nkeys.CreateAccount()
	acctSeed, _ := acct.Seed()
	curve, _ := nkeys.CreateCurveKeys()
	curveSeed, _ := curve.Seed()
	usr, _ := nkeys.CreateUser()
	usrSeed, _ := usr.Seed()
	over := map[string]string{
		"CB_AUTH_ISSUER_SEED_FILE": write("issuer", string(acctSeed)), "CB_AUTH_XKEY_SEED_FILE": write("xkey", string(curveSeed)),
		"CB_AUTH_NATS_SEED_FILE": write("nats", string(usrSeed)),
	}
	for name, path := range map[string]string{"missing": filepath.Join(dir, "nope"), "not a seed": write("js", "not a seed\n")} {
		over["CB_AUTH_JS_SEED_FILE"] = path
		s, _, err := LoadSettings(env(over))
		if err != nil {
			t.Fatal(err)
		}
		err = RunCallout(context.Background(), s, slog.New(slog.DiscardHandler))
		if err == nil || !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), "CB_AUTH_JS_SEED_FILE") {
			t.Errorf("%s: %v", name, err)
		}
		if err != nil && strings.Contains(err.Error(), "not a seed\n") {
			t.Errorf("%s: the file's content is in the error", name)
		}
	}
}

// The console's path (RT-6.43): off by default, its three settings read, and
// a console client that is the bus's own refused.
func TestTheConsolesSettings(t *testing.T) {
	s, _, err := LoadSettings(env(nil))
	if err != nil || s.Callout.Console.ClientID != "" || s.Callout.Console.PersonPrefix != "person-" {
		t.Fatalf("default %+v, %v", s.Callout.Console, err)
	}
	s, _, err = LoadSettings(env(map[string]string{"CB_AUTH_CONSOLE_CLIENT_ID": "bus-console",
		"CB_AUTH_OPERATOR_GROUP": "/BGL_BUS_OPERATORS", "CB_AUTH_PERSON_PREFIX": "op-"}))
	if err != nil || s.Callout.Console != (callout.Console{ClientID: "bus-console", OperatorGroup: "/BGL_BUS_OPERATORS", PersonPrefix: "op-", MaxLogins: 8}) {
		t.Fatalf("set %+v, %v", s.Callout.Console, err)
	}
	if _, _, err := LoadSettings(env(map[string]string{"CB_AUTH_CONSOLE_CLIENT_ID": envMap(nil)["CB_AUTH_KEYCLOAK_CLIENT_ID"]})); !errors.Is(err, ErrConfig) {
		t.Fatalf("the bus's client as the console's: %v", err)
	}
}

// The console's token check refuses the bus's client and the bus's audience
// in `aud`; the logins per person are bounded (RT-6.43).
func TestTheConsolesTokenCheckRefusesBothOfTheBus(t *testing.T) {
	s, _, err := LoadSettings(env(map[string]string{"CB_AUTH_CONSOLE_CLIENT_ID": "bus-console",
		"CB_AUTH_OPERATOR_GROUP": "/ops", "CB_AUTH_KEYCLOAK_AUDIENCE": "bus-api", "CB_AUTH_PERSON_MAX_LOGINS": "3"}))
	if err != nil || s.Callout.Console.MaxLogins != 3 {
		t.Fatalf("%+v, %v", s.Callout.Console, err)
	}
	pc := personTokenConfig(s, s.Token)
	// the approvers' group stays: a console login writes the account record with its flag (#266)
	if pc.ClientID != "bus-console" || pc.Audience != "" || !slices.Equal(pc.OtherClients, []string{"agent-bus", "bus-api"}) ||
		pc.ApproverGroup != s.Token.ApproverGroup {
		t.Fatalf("%+v", pc)
	}
	for _, v := range []string{"0", "65", "x"} {
		if _, _, err := LoadSettings(env(map[string]string{"CB_AUTH_PERSON_MAX_LOGINS": v})); !errors.Is(err, ErrConfig) {
			t.Errorf("CB_AUTH_PERSON_MAX_LOGINS=%s: %v", v, err)
		}
	}
	if _, _, err := LoadSettings(env(map[string]string{"CB_AUTH_CONSOLE_CLIENT_ID": "bus-api", "CB_AUTH_KEYCLOAK_AUDIENCE": "bus-api"})); !errors.Is(err, ErrConfig) {
		t.Fatalf("the bus's audience as the console's client: %v", err)
	}
}

// The protective settings of docs/env-names.md that the callout reads: each
// old name alone refuses the start, naming its new name and no value, also
// beside a working configuration under the new names; ignored, it would
// switch a protection off.
func TestTheProtectiveOldNamesRefuseTheCallout(t *testing.T) {
	for _, old := range []string{"AUTH_NATS_CA_FILE", "AUTH_BRAKE_FILE", "AUTH_DIRECTORY_IMPORTED", "AUTH_APPROVER_GROUP",
		"AUTH_OPERATOR_GROUP", "AUTH_DIRECTORY_ADMIN_GROUP", "AUTH_KEYCLOAK_AUDIENCE", "AUTH_NAME_BINDING"} {
		_, _, err := LoadSettings(env(map[string]string{old: "/run/a-secret-value"}))
		if !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), old+" is no longer read since 0.106.0; set CB_"+old+" instead") ||
			strings.Contains(err.Error(), "a-secret-value") {
			t.Errorf("%s alone: %v", old, err)
		}
	}
}

// The callout's CA file: an empty new name beside a set old name refuses
// (empty is set, it never falls back), the new name alone is read, and an
// unexpanded placeholder refuses instead of dropping the pinned CA.
func TestTheNATSCAFileSetting(t *testing.T) {
	_, _, err := LoadSettings(env(map[string]string{"CB_AUTH_NATS_CA_FILE": "", "AUTH_NATS_CA_FILE": "/run/ca.pem"}))
	if !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), "CB_AUTH_NATS_CA_FILE") ||
		!strings.Contains(err.Error(), " AUTH_NATS_CA_FILE") || strings.Contains(err.Error(), "/run/ca.pem") {
		t.Fatalf("empty new name beside the old one: %v", err)
	}
	s, on, err := LoadSettings(env(map[string]string{"CB_AUTH_NATS_CA_FILE": "/run/ca.pem"}))
	if err != nil || !on || s.NATSCAFile != "/run/ca.pem" {
		t.Fatalf("new name alone: %q %v %v", s.NATSCAFile, on, err)
	}
	_, _, err = LoadSettings(env(map[string]string{"CB_AUTH_NATS_CA_FILE": "${CB_AUTH_NATS_CA_FILE}"}))
	if !errors.Is(err, ErrConfig) || !strings.Contains(err.Error(), "CB_AUTH_NATS_CA_FILE") {
		t.Fatalf("placeholder: %v", err)
	}
}

// The old AUTH_ names no longer configure the callout since 0.106.0: alone,
// each one refuses, naming both; two names of one setting that differ refuse
// (docs/env-names.md, "After the fallbacks go").
func TestOldNamesRefuseTheCallout(t *testing.T) {
	old := map[string]string{}
	for k, v := range envMap(nil) {
		if k == "CB_AUTH_MEMBER_GROUP" {
			continue // new with 0.118.0: no old spelling
		}
		k = strings.TrimPrefix(k, "CB_")
		k = strings.Replace(k, "AUTH_MM_", "AUTH_MATTERMOST_", 1)
		old[k] = v
	}
	old["CB_AUTH_MEMBER_GROUP"] = "bus-members"
	_, _, err := LoadSettings(envname.New(envname.Map(old), nil))
	if !errors.Is(err, ErrConfig) {
		t.Fatalf("old names alone: %v", err)
	}
	for k := range old {
		if k == "CB_AUTH_MEMBER_GROUP" {
			continue
		}
		n := "CB_" + strings.Replace(k, "AUTH_MATTERMOST_", "AUTH_MM_", 1)
		if !strings.Contains(err.Error(), k+" is no longer read since 0.106.0; set "+n+" instead") {
			t.Errorf("no refusal of %s: %v", k, err)
		}
	}
	if strings.Contains(err.Error(), "/run/secrets") {
		t.Fatalf("a value in the refusal: %v", err)
	}
	both := envMap(map[string]string{"AUTH_NATS_SEED_FILE": "/run/secrets/other"})
	if _, _, err := LoadSettings(envname.New(envname.Map(both), nil)); !errors.Is(err, ErrConfig) ||
		!strings.Contains(err.Error(), "CB_AUTH_NATS_SEED_FILE") {
		t.Fatalf("two different values: %v", err)
	}
	// Even without a NATS URL a disagreement refuses.
	if _, _, err := LoadSettings(envname.New(envname.Map(map[string]string{"CB_AUTH_LOBBY": "a", "AUTH_LOBBY": "b"}), nil)); !errors.Is(err, ErrConfig) {
		t.Fatalf("without a NATS URL: %v", err)
	}
}

// #428 way 2: with CB_AUTH_LOBBY unset the start warns once, naming the setting and what it
// costs; set, it says nothing.
func TestAnUnsetLobbyWarnsOnceAtTheStart(t *testing.T) {
	var buf bytes.Buffer
	log := slog.New(slog.NewJSONHandler(&buf, nil))
	WarnLobbyUnset(Settings{}, log)
	line := strings.TrimSpace(buf.String())
	if line == "" {
		t.Fatal("no warning with CB_AUTH_LOBBY unset")
	}
	var rec map[string]any
	if err := json.Unmarshal([]byte(line), &rec); err != nil {
		t.Fatalf("not JSON: %q (%v)", line, err)
	}
	msg, _ := rec["msg"].(string)
	if rec["level"] != "WARN" || !strings.Contains(msg, "CB_AUTH_LOBBY") ||
		!strings.Contains(msg, "falls back to a Mattermost bot") {
		t.Errorf("warning = %v", rec)
	}
	if rec["setting"] != "CB_AUTH_LOBBY" {
		t.Errorf("setting = %v", rec["setting"])
	}

	buf.Reset()
	WarnLobbyUnset(Settings{Callout: callout.Config{Lobby: "agents"}}, log)
	if buf.Len() != 0 {
		t.Errorf("a set lobby warned: %s", buf.String())
	}
}
