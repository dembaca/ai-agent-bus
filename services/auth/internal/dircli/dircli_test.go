package dircli

import (
	"bytes"
	"crypto/tls"
	"encoding/json"
	"encoding/pem"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/dembaca/choirbus/services/auth/internal/envname"
)

const secretToken = "tok-SECRET-0123456789"

type rec struct {
	Method, Path, Auth, IfMatch, IfNoneMatch, Body string
}

type rig struct {
	t      *testing.T
	kc     *httptest.Server
	api    *httptest.Server
	mu     sync.Mutex
	calls  []rec
	query  string   // the raw query of the last API call
	tokens []string // token endpoint answers, in order; the last repeats
	dev    map[string]any
	pend   string
	sleeps []time.Duration
	clock  time.Time
	home   string

	disc          map[string]string // overrides in the discovery document
	body          map[string]string // exact API path -> JSON answer
	etag          string
	tokenRedirect string
	apiRedirect   string
	tokenFails    int
}

func newRig(t *testing.T) *rig {
	t.Helper()
	r := &rig{t: t, clock: time.Unix(1_700_000_000, 0), home: t.TempDir()}
	t.Setenv("HOME", r.home)
	t.Chdir(r.home)
	r.tokens = []string{"ok"}
	r.pend = `[{"name":"alice","channels":["dev"],"confirmed":false,"revision":7}]`
	var kcURL string
	kmux := http.NewServeMux()
	kmux.HandleFunc("/.well-known/openid-configuration", func(w http.ResponseWriter, _ *http.Request) {
		d := map[string]string{"issuer": kcURL,
			"device_authorization_endpoint": kcURL + "/device", "token_endpoint": kcURL + "/token"}
		for k, v := range r.disc {
			d[k] = v
		}
		_ = json.NewEncoder(w).Encode(d)
	})
	kmux.HandleFunc("/device", func(w http.ResponseWriter, req *http.Request) {
		_ = req.ParseForm()
		if req.Form.Get("client_id") != "authd-cli" || req.Form.Get("scope") != "openid" {
			http.Error(w, "{}", http.StatusBadRequest)
			return
		}
		d := map[string]any{"device_code": "dc", "user_code": "ABCD-EFGH", "verification_uri": kcURL + "/activate",
			"verification_uri_complete": kcURL + "/activate?c=ABCD-EFGH", "expires_in": 600, "interval": 1}
		for k, v := range r.dev {
			d[k] = v
		}
		_ = json.NewEncoder(w).Encode(d)
	})
	kmux.HandleFunc("/token", func(w http.ResponseWriter, req *http.Request) {
		if r.tokenRedirect != "" {
			http.Redirect(w, req, r.tokenRedirect, http.StatusFound)
			return
		}
		r.mu.Lock()
		fail := r.tokenFails > 0
		if fail {
			r.tokenFails--
		}
		r.mu.Unlock()
		if fail {
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		_ = req.ParseForm()
		if req.Form.Get("device_code") != "dc" || req.Form.Get("grant_type") != "urn:ietf:params:oauth:grant-type:device_code" {
			http.Error(w, "{}", http.StatusBadRequest)
			return
		}
		r.mu.Lock()
		a := r.tokens[0]
		if len(r.tokens) > 1 {
			r.tokens = r.tokens[1:]
		}
		r.mu.Unlock()
		if a == "ok" {
			_ = json.NewEncoder(w).Encode(map[string]string{"access_token": secretToken, "token_type": "Bearer"})
			return
		}
		w.WriteHeader(http.StatusBadRequest)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": a})
	})
	r.kc = httptest.NewServer(kmux)
	kcURL = r.kc.URL
	t.Cleanup(r.kc.Close)
	r.api = httptest.NewServer(http.HandlerFunc(r.serveAPI))
	t.Cleanup(r.api.Close)
	return r
}

func (r *rig) serveAPI(w http.ResponseWriter, req *http.Request) {
	b, _ := io.ReadAll(req.Body)
	r.mu.Lock()
	r.calls = append(r.calls, rec{req.Method, req.URL.EscapedPath(), req.Header.Get("Authorization"),
		req.Header.Get("If-Match"), req.Header.Get("If-None-Match"), string(b)})
	r.query = req.URL.RawQuery
	r.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	p := req.URL.EscapedPath()
	if r.apiRedirect != "" {
		http.Redirect(w, req, r.apiRedirect, http.StatusFound)
		return
	}
	if b, ok := r.body[p]; ok {
		if r.etag != "" {
			w.Header().Set("ETag", r.etag)
		}
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, b)
		return
	}
	chJSON := `{"name":"dev team","owner":"u1","public":false,"members":["m1","m2"],"bindings":{"mattermost":"dev"},"chat_ids":{"mattermost":"cccccccccccccccccccccccccc"}}`
	switch {
	case p == "/v1/directory/channels":
		_, _ = io.WriteString(w, `[`+chJSON+`]`)
	case strings.HasPrefix(p, "/v1/directory/channels/conflict"):
		w.Header().Set("ETag", `"3"`)
		if req.Method == "GET" {
			_, _ = io.WriteString(w, chJSON)
			return
		}
		w.WriteHeader(http.StatusConflict)
		_, _ = io.WriteString(w, `{"error":"changed meanwhile; read again"}`)
	case strings.HasPrefix(p, "/v1/directory/channels/refuse"): // RT-6.40 step 5: names refused
		w.Header().Set("ETag", `"5"`)
		if req.Method == "GET" {
			_, _ = io.WriteString(w, chJSON)
			return
		}
		w.WriteHeader(http.StatusUnprocessableEntity)
		_, _ = io.WriteString(w, `{"error":"names refused, nothing changed: no account holds zed; bob is moving","refused":[`+
			`{"name":"zed","code":"no_account","reason":"no account holds zed"},`+
			`{"name":"bob","code":"moving","reason":"bob is moving between identities; try again after its next login, or use --sub"}]}`)
	case strings.HasPrefix(p, "/v1/directory/channels/missing"):
		w.WriteHeader(http.StatusNotFound)
		_, _ = io.WriteString(w, `{"error":"no such channel"}`)
	case strings.HasPrefix(p, "/v1/directory/channels/"):
		w.Header().Set("ETag", `"5"`)
		_, _ = io.WriteString(w, chJSON)
	case p == "/v1/admin/homes/orphaned":
		_, _ = io.WriteString(w, `{"orphaned":[`+chJSON+`]}`)
	case strings.HasPrefix(p, "/v1/admin/homes/") && (strings.HasSuffix(p, "/offer") || strings.HasSuffix(p, "/halt") || strings.HasSuffix(p, "/retire")): // ADR-023 point 5
		_, _ = io.WriteString(w, chJSON)
	case req.Method == "PUT" && strings.HasPrefix(p, "/v1/homes/") && strings.HasSuffix(p, "/agents"): // ADR-029
		_, _ = io.WriteString(w, chJSON)
	case strings.HasPrefix(p, "/v1/homes/") && ((req.Method == "POST" && strings.HasSuffix(p, "/accept")) || (req.Method == "DELETE" && strings.HasSuffix(p, "/offer"))):
		_, _ = io.WriteString(w, chJSON)
	case p == "/v1/directory/import":
		_, _ = io.WriteString(w, `{"channels_created":["a","b"],"channels_updated":[],"channels_skipped":[{"name":"x","reason":"bad name"}],`+
			`"identities":3,"members_added":4,"pending_added":1,"accounts_skipped":[{"username":"bob","reason":"password account"}],"next":"set CB_AUTH_DIRECTORY_IMPORTED=true and restart"}`)
	case p == "/v1/stats/import": // RT-6.45
		all := ""
		if req.URL.Query().Get("all") == "true" {
			all = `"all":true,`
		}
		_, _ = io.WriteString(w, `{`+all+`"read":9,"published":3,"published_without_sid":1,"confirmed":3,"truncated":"lines","not_stats":1,"skipped_in_stats":1,"skipped_imported":1,"known_before":"2026-11-27T06:00:00Z","skipped_invalid":1,"skipped_too_big":1,"skipped_name":1,"skipped_recent":2,"skipped_over_cap":4,"skipped_room":2,"oldest":"2026-09-01T12:00:00Z","newest":"2026-11-20T08:00:00Z"}`)
	case p == "/v1/directory/pending":
		_, _ = io.WriteString(w, r.pend)
	case req.Method == "DELETE" && strings.HasPrefix(p, "/v1/directory/pending/"):
		_, _ = io.WriteString(w, `{"dropped":"alice"}`)
	case strings.HasSuffix(p, "/confirm"):
		_, _ = io.WriteString(w, `{"confirmed":"alice"}`)
	default:
		w.WriteHeader(http.StatusNotFound)
		_, _ = io.WriteString(w, `{"error":"nope"}`)
	}
}

func (r *rig) deps() deps {
	return deps{
		now:   func() time.Time { return r.clock },
		sleep: func(d time.Duration) { r.sleeps = append(r.sleeps, d); r.clock = r.clock.Add(d) },
	}
}

func (r *rig) env(extra map[string]string) envname.Lookup {
	m := map[string]string{"CB_AUTHD_DIR_API": r.api.URL, "CB_AUTH_KEYCLOAK_ISSUER": r.kc.URL, "CB_AUTH_KEYCLOAK_CLIENT_ID": "authd-cli"}
	for k, v := range extra {
		m[k] = v
	}
	return envname.Map(m)
}

// do runs the command line and checks the secrets stay out of the output and
// the disk.
func (r *rig) do(args ...string) (int, string, string) {
	r.t.Helper()
	var out, errb bytes.Buffer
	code := run(args, r.env(nil), &out, &errb, r.deps())
	for _, s := range []string{out.String(), errb.String()} {
		if strings.Contains(s, secretToken) {
			r.t.Fatalf("the token reached the output: %q", s)
		}
	}
	if es, _ := os.ReadDir(r.home); len(es) != 0 {
		r.t.Fatalf("files were created: %v", es)
	}
	return code, out.String(), errb.String()
}

func (r *rig) last() rec {
	r.t.Helper()
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.calls) == 0 {
		r.t.Fatal("no API call")
	}
	return r.calls[len(r.calls)-1]
}

func TestDeviceFlowPollsWithInterval(t *testing.T) {
	r := newRig(t)
	r.tokens = []string{"authorization_pending", "authorization_pending", "slow_down", "ok"}
	code, out, errs := r.do("ls")
	if code != 0 {
		t.Fatalf("exit %d: %s", code, errs)
	}
	want := []time.Duration{time.Second, time.Second, time.Second, 6 * time.Second}
	if !reflect.DeepEqual(r.sleeps, want) {
		t.Fatalf("sleeps %v, want %v", r.sleeps, want)
	}
	if !strings.Contains(errs, "Open "+r.kc.URL+"/activate, log in and type the code ABCD-EFGH\n") || strings.Contains(errs, "c=ABCD-EFGH") {
		t.Fatalf("stderr: %q", errs)
	}
	if !strings.Contains(out, "dev team\tprivate\tu1\t2 members") {
		t.Fatalf("stdout: %q", out)
	}
	if got := r.last(); got.Auth != "Bearer "+secretToken || got.Method != "GET" || got.Path != "/v1/directory/channels" {
		t.Fatalf("call: %+v", got)
	}
}

func TestDeviceFlowEnds(t *testing.T) {
	for _, tc := range []struct{ answer, msg string }{
		{"access_denied", "declined"}, {"expired_token", "expired"}} {
		r := newRig(t)
		r.tokens = []string{tc.answer}
		code, _, errs := r.do("ls")
		if code != 1 || !strings.Contains(errs, tc.msg) {
			t.Fatalf("%s: exit %d, %q", tc.answer, code, errs)
		}
		if len(r.calls) != 0 {
			t.Fatal("the API was called without a token")
		}
	}
}

func TestDeviceFlowExpiresByClock(t *testing.T) {
	r := newRig(t)
	r.dev = map[string]any{"expires_in": 3}
	r.tokens = []string{"authorization_pending"}
	code, _, errs := r.do("ls")
	if code != 1 || !strings.Contains(errs, "expired") {
		t.Fatalf("exit %d, %q", code, errs)
	}
}

func TestVerificationURIOnOtherHostRefused(t *testing.T) {
	r := newRig(t)
	r.dev = map[string]any{"verification_uri": "http://evil.example/activate"}
	code, _, errs := r.do("ls")
	if code != 1 || !strings.Contains(errs, "not on the issuer's host") {
		t.Fatalf("exit %d, %q", code, errs)
	}
	if len(r.sleeps) != 0 {
		t.Fatal("polled after a refused link")
	}
}

// The complete link is never shown, whatever it holds: the person opens the plain link and types
// the code there, so a link someone else sends cannot be approved without it.
func TestCompleteVerificationURIIsNeverShown(t *testing.T) {
	r := newRig(t)
	r.dev = map[string]any{"verification_uri_complete": "http://evil.example/activate?c=ABCD-EFGH"}
	code, _, errs := r.do("ls")
	if code != 0 || strings.Contains(errs, "evil.example") || !strings.Contains(errs, "Open "+r.kc.URL+"/activate, log in and type the code ABCD-EFGH\n") {
		t.Fatalf("exit %d, %q", code, errs)
	}
}

// No plain link or no code to type: refused before anything is shown or polled. A "plain" link
// with a query, or with the code in it, is a complete one in disguise.
func TestNoPlainVerificationURIOrCodeRefused(t *testing.T) {
	for name, tc := range map[string]struct {
		dev  map[string]any
		want string
	}{
		"no link":          {map[string]any{"verification_uri": ""}, "no plain verification URI"},
		"query":            {map[string]any{"verification_uri": "{kc}/activate?c=1"}, "no plain verification URI"},
		"empty query":      {map[string]any{"verification_uri": "{kc}/activate?"}, "no plain verification URI"},
		"code in the path": {map[string]any{"verification_uri": "{kc}/activate/abcd-efgh"}, "no plain verification URI"},
		"code encoded":     {map[string]any{"verification_uri": "{kc}/activate/%41BCDEFGH"}, "no plain verification URI"},
		"no code":          {map[string]any{"user_code": ""}, "no usable user code"},
		"short code":       {map[string]any{"user_code": "AB"}, "no usable user code"},
		"code with blank":  {map[string]any{"user_code": "ABCD EFGH"}, "no usable user code"},
		"three groups":     {map[string]any{"user_code": "ABCD-EFGH-IJKL"}, "no usable user code"},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRig(t)
			r.dev = map[string]any{}
			for k, v := range tc.dev {
				if s, ok := v.(string); ok {
					v = strings.ReplaceAll(s, "{kc}", r.kc.URL)
				}
				r.dev[k] = v
			}
			code, _, errs := r.do("ls")
			if code != 1 || !strings.Contains(errs, tc.want) || strings.Contains(errs, "Open ") || len(r.sleeps) != 0 {
				t.Fatalf("exit %d, %q, sleeps %v", code, errs, r.sleeps)
			}
		})
	}
}

func TestCommands(t *testing.T) {
	cases := []struct {
		name   string
		args   []string
		method string
		path   string
		ifm    string
		ifnm   string
		body   string // "" = none
	}{
		{"show", []string{"show", "dev team"}, "GET", "/v1/directory/channels/dev%20team", "", "", ""},
		{"create", []string{"create", "a/b", "--owner", "u9", "--public"}, "PUT", "/v1/directory/channels/a%2Fb", "", "*", `{"owner":"u9","public":true,"bindings":null,"chat_ids":null}`},
		{"offer", []string{"offer", "dev team", "bob"}, "POST", "/v1/admin/homes/dev%20team/offer", "", "", `{"to":"bob"}`},
		{"halt", []string{"halt", "dev team"}, "POST", "/v1/admin/homes/dev%20team/halt", "", "", ""},
		{"halt why", []string{"halt", "dev team", "--why", "spam run"}, "POST", "/v1/admin/homes/dev%20team/halt", "", "", `{"why":"spam run"}`},
		{"lift", []string{"lift", "dev team"}, "DELETE", "/v1/admin/homes/dev%20team/halt", "", "", ""},
		{"retire", []string{"retire", "dev team", "--yes"}, "POST", "/v1/admin/homes/dev%20team/retire", "", "", ""},
		// ADR-029: a home's agent settings, over the person route
		{"agents all", []string{"agents", "dev team", "--ask-mode", "coordinator", "--mandate", "dev", "--until", "2026-12-31", "--note", "own it", "--debug", "crown,wake", "--for", "90m"}, "PUT", "/v1/homes/dev%20team/agents", "", "", `{"ask_mode":"coordinator","debug":{"categories":["wake","crown"],"for_sec":5400},"mandate":{"home":"dev","note":"own it","until":"2026-12-31"}}`},
		{"agents clear", []string{"agents", "dev team", "--ask-mode", "none", "--mandate-off", "--debug-off"}, "PUT", "/v1/homes/dev%20team/agents", "", "", `{"ask_mode":"","debug":null,"mandate":null}`},
		{"agents debug default", []string{"agents", "dev team", "--debug", "asks"}, "PUT", "/v1/homes/dev%20team/agents", "", "", `{"debug":{"categories":["asks"]}}`},
		{"orphaned", []string{"orphaned"}, "GET", "/v1/admin/homes/orphaned", "", "", ""},
		{"accept", []string{"accept", "dev team"}, "POST", "/v1/homes/dev%20team/accept", "", "", ""},
		{"decline", []string{"decline", "dev team"}, "DELETE", "/v1/homes/dev%20team/offer", "", "", ""},
		{"public", []string{"public", "dev team", "on"}, "PUT", "/v1/directory/channels/dev%20team", `"5"`, "", `{"owner":"u1","public":true,"bindings":{"mattermost":"dev"},"chat_ids":{"mattermost":"cccccccccccccccccccccccccc"}}`},
		// plan B's switches (RT-6.39 step 5): the list sorted, "-" all off
		{"planb", []string{"planb", "dev team", "6, 1,15"}, "PUT", "/v1/directory/channels/dev%20team", `"5"`, "", `{"owner":"u1","public":false,"bindings":{"mattermost":"dev"},"planb":[1,6,15],"chat_ids":{"mattermost":"cccccccccccccccccccccccccc"}}`},
		{"planb off", []string{"planb", "dev team", "-"}, "PUT", "/v1/directory/channels/dev%20team", `"5"`, "", `{"owner":"u1","public":false,"bindings":{"mattermost":"dev"},"planb":[],"chat_ids":{"mattermost":"cccccccccccccccccccccccccc"}}`},
		// RT-6.40 step 5: words are usernames, resolved by the service; after --sub Keycloak ids
		{"members add", []string{"members", "add", "dev team", "bob", "carol.x"}, "PATCH", "/v1/directory/channels/dev%20team/members", `"5"`, "", `{"add":[],"remove":[],"add_names":["bob","carol.x"]}`},
		{"members add a uuid-shaped name", []string{"members", "add", "dev team", "0b5e0f3c-1d2e-4f5a-8b9c-0d1e2f3a4b5c"}, "PATCH", "/v1/directory/channels/dev%20team/members", `"5"`, "", `{"add":[],"remove":[],"add_names":["0b5e0f3c-1d2e-4f5a-8b9c-0d1e2f3a4b5c"]}`},
		{"members add --sub", []string{"members", "add", "dev team", "--sub", "s1", "S-2"}, "PATCH", "/v1/directory/channels/dev%20team/members", `"5"`, "", `{"add":["s1","S-2"],"remove":[]}`},
		{"members add mixed", []string{"members", "add", "dev team", "bob", "--sub", "s1"}, "PATCH", "/v1/directory/channels/dev%20team/members", `"5"`, "", `{"add":["s1"],"remove":[],"add_names":["bob"]}`},
		{"members rm", []string{"members", "rm", "dev team", "bob"}, "PATCH", "/v1/directory/channels/dev%20team/members", `"5"`, "", `{"add":[],"remove":[],"remove_names":["bob"]}`},
		{"members rm --sub", []string{"members", "rm", "dev team", "--sub", "m1"}, "PATCH", "/v1/directory/channels/dev%20team/members", `"5"`, "", `{"add":[],"remove":["m1"]}`},
		{"chat-id", []string{"chat-id", "dev team", "mattermost", "abcdefghijklmnopqrstuvwxyz"}, "PUT", "/v1/directory/channels/dev%20team", `"5"`, "", `{"owner":"u1","public":false,"bindings":{"mattermost":"dev"},"chat_ids":{"mattermost":"abcdefghijklmnopqrstuvwxyz"}}`},
		// removing the last chat id sends an empty map, which clears them; leaving the key out would keep them
		{"chat-id remove", []string{"chat-id", "dev team", "mattermost", "-"}, "PUT", "/v1/directory/channels/dev%20team", `"5"`, "", `{"owner":"u1","public":false,"bindings":{"mattermost":"dev"},"chat_ids":{}}`},
		{"import", []string{"import"}, "POST", "/v1/directory/import", "", "", ""},
		{"stats-import", []string{"stats-import"}, "POST", "/v1/stats/import", "", "", ""},
		{"pending", []string{"pending"}, "GET", "/v1/directory/pending", "", "", ""},
		{"confirm", []string{"confirm", "alice"}, "POST", "/v1/directory/pending/alice/confirm", `"7"`, "", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := newRig(t)
			code, out, errs := r.do(tc.args...)
			if code != 0 {
				t.Fatalf("exit %d: %s", code, errs)
			}
			got := r.last()
			want := rec{tc.method, tc.path, "Bearer " + secretToken, tc.ifm, tc.ifnm, tc.body}
			if got != want {
				t.Fatalf("got  %+v\nwant %+v", got, want)
			}
			if tc.name == "import" {
				for _, s := range []string{"created 2", "skipped channel x: bad name", "skipped account bob: password account", "next: set CB_AUTH_DIRECTORY_IMPORTED=true"} {
					if !strings.Contains(out, s) {
						t.Fatalf("report lacks %q: %q", s, out)
					}
				}
			}
			if tc.name == "stats-import" {
				for _, s := range []string{"posts read 9, lines published 3 (1 of them from before 0.91.0, without sid; 3 found in STATS after the run), posts without a STATS line 1", "older lines were not published", "already in STATS from an agent 1, already imported 1, not a valid line 1, too big 1, no agent name 1, too recent 2, over the cap per name 4, no room left when publishing 2", "up to 2026-11-27T06:00:00Z were gone through", "from 2026-09-01T12:00:00Z to 2026-11-20T08:00:00Z"} {
					if !strings.Contains(out, s) {
						t.Fatalf("report lacks %q: %q", s, out)
					}
				}
			}
			if tc.name == "pending" && !strings.Contains(out, "alice\tdev\tconfirmed=false\trevision 7") {
				t.Fatalf("pending: %q", out)
			}
			if tc.name == "show" && !strings.Contains(out, "revision 5") {
				t.Fatalf("show: %q", out)
			}
		})
	}
}

// RT-6.40 step 5: the answer names each name with the sub it resolved to,
// and the subs given with --sub as given.
func TestMembersPrintsEachNameWithItsSub(t *testing.T) {
	r := newRig(t)
	r.body = map[string]string{"/v1/directory/channels/dev%20team/members": `{"name":"dev team","owner":"u1","public":false,` +
		`"members":["m1","sub-bob","s9"],"added_names":[{"name":"bob","sub":"sub-bob"}]}`}
	code, out, errs := r.do("members", "add", "dev team", "bob", "--sub", "s9")
	if code != 0 {
		t.Fatalf("exit %d: %s", code, errs)
	}
	for _, s := range []string{"3 members: m1,sub-bob,s9", "added bob → sub-bob\n", "added s9\n"} {
		if !strings.Contains(out, s) {
			t.Fatalf("output lacks %q: %q", s, out)
		}
	}
}

// RT-6.40 step 5: a 422 lists every refused name; one no account holds gets
// the hint to add by Keycloak id, the others not.
func TestMembersRefusalsNameEachName(t *testing.T) {
	r := newRig(t)
	code, _, errs := r.do("members", "add", "refuse", "zed", "bob")
	if code != 1 {
		t.Fatalf("exit %d: %q", code, errs)
	}
	for _, s := range []string{"names refused, nothing changed (HTTP 422)", "no account holds zed; to add by Keycloak id, use --sub",
		"bob is moving between identities; try again after its next login, or use --sub\n"} {
		if !strings.Contains(errs, s) {
			t.Fatalf("stderr lacks %q: %q", s, errs)
		}
	}
	if code, _, errs = r.do("members", "rm", "refuse", "zed"); code != 1 || strings.Contains(errs, "to add by Keycloak id") {
		t.Fatalf("rm: exit %d: %q", code, errs)
	}
}

func TestJSONOutput(t *testing.T) {
	r := newRig(t)
	code, out, _ := r.do("--json", "pending")
	if code != 0 || strings.TrimSpace(out) != r.pend {
		t.Fatalf("exit %d: %q", code, out)
	}
}

func TestConfirmUnknownName(t *testing.T) {
	r := newRig(t)
	code, _, errs := r.do("confirm", "zed")
	if code != 1 || !strings.Contains(errs, "not in the pending list") {
		t.Fatalf("exit %d: %q", code, errs)
	}
	if got := r.last(); got.Method != "GET" {
		t.Fatalf("a confirm was sent: %+v", got)
	}
}

func TestConflictAndErrors(t *testing.T) {
	r := newRig(t)
	code, _, errs := r.do("public", "conflict", "on")
	if code != 1 || !strings.Contains(errs, "changed meanwhile; run again") {
		t.Fatalf("exit %d: %q", code, errs)
	}
	code, _, errs = r.do("show", "missing")
	if code != 1 || !strings.Contains(errs, "no such channel (HTTP 404)") {
		t.Fatalf("exit %d: %q", code, errs)
	}
}

func TestUsageErrors(t *testing.T) {
	r := newRig(t)
	for _, args := range [][]string{{}, {"nope"}, {"show"}, {"public", "x", "maybe"}, {"planb", "x"}, {"planb", "x", "0"}, {"planb", "x", "16"}, {"planb", "x", "1,1"}, {"planb", "x", "a"}, {"planb", "x", ""}, {"members", "add", "x"}, {"offer", "x"}, {"offer", "x", "Bob"}, {"accept"}, {"accept", "x", "y"}, {"decline"}, {"decline", "x", "y"}, {"owner", "x", "u2"},
		{"retire", "x"}, {"retire"}, {"halt"}, {"lift"}, {"orphaned", "x"}, {"ls", "--why", "x"}, {"lift", "x", "--why", "y"}, {"halt", "x", "--yes"}, {"halt", "x", "y"},
		{"agents", "x"}, {"agents"}, {"agents", "x", "y", "--debug-off"}, {"agents", "x", "--ask-mode", "both"},
		{"agents", "x", "--mandate", "Bad Name"}, {"agents", "x", "--mandate", "dev", "--until", "31.12.2026"},
		{"agents", "x", "--mandate", "dev", "--note", "a\x01b"}, {"agents", "x", "--until", "2026-12-31"},
		{"agents", "x", "--mandate", "dev", "--mandate-off"}, {"agents", "x", "--debug", "full"},
		{"agents", "x", "--debug", "wake,wake"}, {"agents", "x", "--debug", "nope"}, {"agents", "x", "--debug", "wake", "--for", "48h"},
		{"agents", "x", "--debug", "wake", "--for", "5s"}, {"agents", "x", "--for", "1h"}, {"agents", "x", "--debug", "wake", "--debug-off"},
		{"lift", "x", "--debug", "wake"}, {"lift", "x", "--mandate-off"},
		// RT-6.40 step 5: a name breaks the lowercase ASCII rule (upper case, blank, empty, a control
		// character, a Cyrillic look-alike); --sub without ids, twice, before the channel or elsewhere
		{"members", "add", "x", "Bob"}, {"members", "add", "x", "bo b"}, {"members", "add", "x", ""}, {"members", "rm", "x", "bo\x01b"},
		{"members", "add", "x", "\u0430lice"}, {"members", "add", "x", "--sub"}, {"members", "add", "x", "bob", "--sub"},
		{"members", "add", "x", "--sub", "a", "--sub", "b"}, {"members", "add", "--sub", "a"}, {"members", "add", "x", "--sub", ""},
		{"show", "x", "--sub"}, {"ls", "--public"}, {"--bogus", "ls"}, {"stats-import", "x"}} {
		if code, _, _ := r.do(args...); code != 2 {
			t.Fatalf("%v: exit %d", args, code)
		}
	}
	// RT-6.40 step 5: the usage error names the rule and where a Keycloak id goes
	if _, _, errs := r.do("members", "add", "x", "Bob"); !strings.Contains(errs, `"Bob" is no bus username: lower case a-z`) || !strings.Contains(errs, "after --sub") {
		t.Fatalf("upper case: %q", errs)
	}
	if code, out, _ := r.do("-h"); code != 0 || !strings.Contains(out, "usage: authd dir") || !strings.Contains(out, "stats-import ") {
		t.Fatalf("-h: exit %d %q", code, out)
	}
	var out, errb bytes.Buffer
	if code := run([]string{"ls"}, envname.Map(nil), &out, &errb, r.deps()); code != 2 {
		t.Fatalf("no settings: exit %d", code)
	}
}

func TestFlagsOverrideEnv(t *testing.T) {
	r := newRig(t)
	var out, errb bytes.Buffer
	env := r.env(map[string]string{"CB_AUTHD_DIR_API": "http://127.0.0.1:1"})
	code := run([]string{"--api", r.api.URL, "--issuer=" + r.kc.URL, "--client-id", "authd-cli", "ls"}, env, &out, &errb, r.deps())
	if code != 0 {
		t.Fatalf("exit %d: %s", code, errb.String())
	}
}

func TestPlainHTTPToNonLoopbackRefused(t *testing.T) {
	r := newRig(t)
	for _, api := range []string{"http://api.example.com", "http://localhost:8080", "ftp://127.0.0.1"} {
		var out, errb bytes.Buffer
		code := run([]string{"--api", api, "ls"}, r.env(nil), &out, &errb, r.deps())
		if code != 2 || !strings.Contains(errb.String(), "https") {
			t.Fatalf("%s: exit %d %q", api, code, errb.String())
		}
	}
	if len(r.sleeps) != 0 {
		t.Fatal("logged in before refusing")
	}
}

func TestHTTPSWithCAFile(t *testing.T) {
	r := newRig(t)
	tls := httptest.NewTLSServer(http.HandlerFunc(r.serveAPI))
	defer tls.Close()
	caPath := filepath.Join(t.TempDir(), "ca.pem")
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: tls.Certificate().Raw})
	if err := os.WriteFile(caPath, pemBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	var out, errb bytes.Buffer
	args := []string{"--api", tls.URL, "--ca-file", caPath, "ls"}
	if code := run(args, r.env(nil), &out, &errb, r.deps()); code != 0 {
		t.Fatalf("with CA: exit %d %s", code, errb.String())
	}
	out.Reset()
	errb.Reset()
	if code := run([]string{"--api", tls.URL, "ls"}, r.env(nil), &out, &errb, r.deps()); code != 1 {
		t.Fatalf("without CA: exit %d", code)
	}
}

// authd dir's CA file by name: an empty CB_AUTHD_DIR_CA_FILE beside a set
// AUTHD_DIR_CA_FILE refuses as a usage error naming both, the new name alone
// is the CA, and an unexpanded placeholder refuses naming the variable.
func TestTheDirCAFileSetting(t *testing.T) {
	r := newRig(t)
	tls := httptest.NewTLSServer(http.HandlerFunc(r.serveAPI))
	defer tls.Close()
	caPath := filepath.Join(t.TempDir(), "ca.pem")
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: tls.Certificate().Raw})
	if err := os.WriteFile(caPath, pemBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	args := []string{"--api", tls.URL, "ls"}
	var out, errb bytes.Buffer
	code := run(args, r.env(map[string]string{"CB_AUTHD_DIR_CA_FILE": "", "AUTHD_DIR_CA_FILE": caPath}), &out, &errb, r.deps())
	if code != exitUsage || !strings.Contains(errb.String(), "CB_AUTHD_DIR_CA_FILE") ||
		!strings.Contains(errb.String(), " AUTHD_DIR_CA_FILE") || strings.Contains(errb.String(), caPath) {
		t.Fatalf("empty new name beside the old one: exit %d %q", code, errb.String())
	}
	out.Reset()
	errb.Reset()
	if code := run(args, r.env(map[string]string{"CB_AUTHD_DIR_CA_FILE": caPath}), &out, &errb, r.deps()); code != exitOK {
		t.Fatalf("new name alone: exit %d %s", code, errb.String())
	}
	// The old name alone refuses: ignored, the system roots would apply.
	errb.Reset()
	code = run(args, r.env(map[string]string{"AUTHD_DIR_CA_FILE": caPath}), &out, &errb, r.deps())
	if code != exitUsage || !strings.Contains(errb.String(), "AUTHD_DIR_CA_FILE is no longer read since 0.106.0; set CB_AUTHD_DIR_CA_FILE instead") ||
		strings.Contains(errb.String(), caPath) {
		t.Fatalf("old name alone: exit %d %q", code, errb.String())
	}
	errb.Reset()
	code = run(args, r.env(map[string]string{"CB_AUTHD_DIR_CA_FILE": "${CB_AUTHD_DIR_CA_FILE}"}), &out, &errb, r.deps())
	if code != exitUsage || !strings.Contains(errb.String(), "CB_AUTHD_DIR_CA_FILE holds an unexpanded") {
		t.Fatalf("placeholder: exit %d %q", code, errb.String())
	}
}

// Text a server sends reaches the terminal without control characters.
func TestServerTextIsCleanedBeforePrinting(t *testing.T) {
	if got := clean("ok\x1b[2J\x1b]0;pwned\x07\r\nfake line\x7f\u0085"); got != "ok[2J]0;pwnedfake line" {
		t.Fatalf("%q", got)
	}
	if got := clean(strings.Repeat("a", 600)); len(got) != 512 {
		t.Fatal(len(got))
	}
}

// --- review fixes ---

func mustURL(t *testing.T, raw string) *url.URL {
	t.Helper()
	u, err := url.Parse(raw)
	if err != nil {
		t.Fatal(err)
	}
	return u
}

func TestSameSite(t *testing.T) {
	https := mustURL(t, "https://login.example.com")
	httpU := mustURL(t, "http://127.0.0.1:8080")
	for _, tc := range []struct {
		issuer *url.URL
		raw    string
		ok     bool
	}{
		{https, "https://login.example.com/activate", true},
		{https, "https://login.example.com:443/activate", true},
		{https, "https://LOGIN.example.com/activate", true},
		{mustURL(t, "http://login.example.com:80"), "http://login.example.com/x", true},
		{https, "https://login.example.com:8443/activate", false},
		{https, "http://login.example.com/activate", false},
		{https, "http://login.example.com:443/activate", false},
		{https, "https://login.evil.example@login.example.com/activate", false},
		{https, "https://user:pw@login.example.com/activate", false},
		{https, "https://other.example.com/activate", false},
		{httpU, "http://127.0.0.1:1/activate", false},
		{httpU, "https://127.0.0.1:8080/activate", false},
		{httpU, "http://127.0.0.1:8080/activate", true},
		{httpU, "/activate", false},
	} {
		err := sameSite(tc.issuer, tc.raw, "x")
		if (err == nil) != tc.ok {
			t.Errorf("%s vs %s: err %v, want ok=%v", tc.issuer, tc.raw, err, tc.ok)
		}
	}
}

func TestLoginRefusesOtherSites(t *testing.T) {
	r := newRig(t)
	host := strings.TrimPrefix(r.kc.URL, "http://")
	for name, tc := range map[string]struct {
		disc map[string]string
		dev  map[string]any
	}{
		"verification uri other port": {dev: map[string]any{"verification_uri": "http://127.0.0.1:1/activate", "verification_uri_complete": ""}},
		"verification uri userinfo":   {dev: map[string]any{"verification_uri": "http://login.evil.example@" + host + "/activate"}},
		"verification uri scheme":     {dev: map[string]any{"verification_uri": "https://" + host + "/activate"}},
		"token endpoint other port":   {disc: map[string]string{"token_endpoint": "http://127.0.0.1:1/token"}},
		"token endpoint scheme":       {disc: map[string]string{"token_endpoint": "https://" + host + "/token"}},
		"token endpoint userinfo":     {disc: map[string]string{"token_endpoint": "http://x@" + host + "/token"}},
		"device endpoint other port":  {disc: map[string]string{"device_authorization_endpoint": "http://127.0.0.1:1/device"}},
		"device endpoint other host":  {disc: map[string]string{"device_authorization_endpoint": "http://localhost:" + strings.Split(host, ":")[1] + "/device"}},
		"issuer differs":              {disc: map[string]string{"issuer": "http://127.0.0.1:1"}},
	} {
		t.Run(name, func(t *testing.T) {
			r.disc, r.dev, r.sleeps = tc.disc, tc.dev, nil
			code, _, errs := r.do("ls")
			if code != 1 {
				t.Fatalf("exit %d: %q", code, errs)
			}
			if len(r.sleeps) != 0 || len(r.calls) != 0 {
				t.Fatalf("went on: sleeps %v calls %v", r.sleeps, r.calls)
			}
		})
	}
}

func TestTokenEndpointNeverPostedWhenRefused(t *testing.T) {
	r := newRig(t)
	var hits int
	other := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { hits++ }))
	defer other.Close()
	r.disc = map[string]string{"token_endpoint": other.URL + "/token"}
	if code, _, _ := r.do("ls"); code != 1 || hits != 0 {
		t.Fatalf("exit %d, hits %d", code, hits)
	}
}

const dirt = "ev\x1b[2Jil\u202e\u2028\u2029\u200f\u2066x\u0085"

func noDirt(t *testing.T, what, s string) {
	t.Helper()
	for _, bad := range []string{"\x1b", "\u202e", "\u2028", "\u2029", "\u200f", "\u2066", "\u0085"} {
		if strings.Contains(s, bad) {
			t.Fatalf("%s: %q reaches the terminal in %q", what, bad, s)
		}
	}
}

func jsonOf(t *testing.T, v any) string {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func TestServerTextIsCleaned(t *testing.T) {
	ch := map[string]any{"name": dirt, "owner": dirt, "public": true, "members": []string{dirt, "m2"}}
	imp := map[string]any{"channels_created": []string{dirt}, "channels_updated": []string{},
		"channels_skipped": []map[string]string{{"name": dirt, "reason": dirt}},
		"accounts_skipped": []map[string]string{{"username": dirt, "reason": dirt}}, "next": dirt}
	pend := []map[string]any{{"name": dirt, "channels": []string{dirt}, "confirmed": false, "revision": 1}}
	r := newRig(t)
	r.etag = "\"5\u202e\""
	r.body = map[string]string{
		"/v1/directory/channels":           "[" + jsonOf(t, ch) + "]",
		"/v1/directory/channels/dev":       jsonOf(t, ch),
		"/v1/directory/import":             jsonOf(t, imp),
		"/v1/directory/pending":            jsonOf(t, pend),
		"/v1/directory/pending/ev%1B%5B2J": "{}",
	}
	for _, args := range [][]string{{"ls"}, {"show", "dev"}, {"import"}, {"pending"}} {
		code, out, errs := r.do(args...)
		if code != 0 {
			t.Fatalf("%v: exit %d %s", args, code, errs)
		}
		noDirt(t, args[0], out)
		if !strings.Contains(out, "ev[2Jilx") && args[0] != "import" || args[0] == "import" && !strings.Contains(out, "next: ev[2Jilx") {
			t.Fatalf("%v: cleaned text missing: %q", args, out)
		}
	}
	_, out, _ := r.do("show", "dev")
	if !strings.Contains(out, "revision 5\n") {
		t.Fatalf("revision not cleaned: %q", out)
	}
	_, out, _ = r.do("--json", "pending")
	if !strings.Contains(out, `\u001b`) && !strings.Contains(out, "\\u001b") {
		t.Fatalf("--json should stay raw: %q", out)
	}
}

func TestCleanDropsCategories(t *testing.T) {
	in := "a\u200eb\u202ac\u202ed\u2066e\u2069f\u2028g\u2029h\ti\x7fj\u00adk\u200bl"
	if got := clean(in); got != "abcdefghijkl" {
		t.Fatalf("clean: %q", got)
	}
	long := clean(strings.Repeat("\u00e4", 400))
	if len(long) > 512 || !utf8.ValidString(long) {
		t.Fatalf("clean long: %d bytes, valid %v", len(long), utf8.ValidString(long))
	}
}

func TestUserCodeAndAPIErrorCleaned(t *testing.T) {
	r := newRig(t)
	// A code with controls is no code to type: refused, and none of it reaches the terminal.
	r.dev = map[string]any{"user_code": "AB\x1b[2JCD\u202e"}
	code, _, errs := r.do("ls")
	if code != 1 || !strings.Contains(errs, "no usable user code") || strings.Contains(errs, "AB") {
		t.Fatalf("exit %d %q", code, errs)
	}
	noDirt(t, "stderr", errs)
	r.dev = nil // a good device answer from here on
	// API error text
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
		_, _ = io.WriteString(w, jsonOf(t, map[string]string{"error": dirt}))
	}))
	defer api.Close()
	var out, eb bytes.Buffer
	code = run([]string{"--api", api.URL, "ls"}, r.env(nil), &out, &eb, r.deps())
	if code != 1 || !strings.Contains(eb.String(), "(HTTP 403)") {
		t.Fatalf("exit %d: %q", code, eb.String())
	}
	noDirt(t, "api error", eb.String())
	// OAuth error code
	r2 := newRig(t)
	r2.tokens = []string{"bad\x1b[2J_code"}
	_, _, errs = r2.do("ls")
	noDirt(t, "oauth error", errs)
}

func TestRedirectsNotFollowed(t *testing.T) {
	var mu sync.Mutex
	var seen []string
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		mu.Lock()
		seen = append(seen, req.Method+" "+req.URL.Path+" auth="+req.Header.Get("Authorization"))
		mu.Unlock()
	}))
	defer target.Close()

	r := newRig(t)
	r.apiRedirect = target.URL + "/stolen"
	code, _, errs := r.do("ls")
	if code != 1 || !strings.Contains(errs, "HTTP 302") {
		t.Fatalf("api redirect: exit %d %q", code, errs)
	}
	r2 := newRig(t)
	r2.tokenRedirect = target.URL + "/token"
	if code, _, _ := r2.do("ls"); code != 1 {
		t.Fatalf("token redirect: exit %d", code)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(seen) != 0 {
		t.Fatalf("a redirect was followed: %v", seen)
	}
}

func TestCAFileWithNilTLSConfig(t *testing.T) {
	r := newRig(t)
	srv := httptest.NewTLSServer(http.HandlerFunc(r.serveAPI))
	defer srv.Close()
	caPath := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(caPath, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: srv.Certificate().Raw}), 0o600); err != nil {
		t.Fatal(err)
	}
	base := &http.Transport{TLSNextProto: map[string]func(string, *tls.Conn) http.RoundTripper{}} // no HTTP/2 setup; TLSClientConfig is nil, as with GODEBUG=http2client=0
	tr, err := apiTransport(base, caPath)
	if err != nil {
		t.Fatal(err)
	}
	if base.TLSClientConfig != nil {
		t.Fatal("the base transport was changed")
	}
	resp, err := newClient(tr).Get(srv.URL + "/v1/directory/channels")
	if err != nil {
		t.Fatalf("with CA: %v", err)
	}
	_ = resp.Body.Close()
	if _, err := apiTransport(base, filepath.Join(t.TempDir(), "none.pem")); err == nil {
		t.Fatal("a missing CA file was accepted")
	}
}

func TestPollIntervalCapped(t *testing.T) {
	r := newRig(t)
	r.dev = map[string]any{"interval": 3600}
	r.tokens = []string{"ok"}
	if code, _, errs := r.do("ls"); code != 0 {
		t.Fatalf("exit %d %s", code, errs)
	}
	if !reflect.DeepEqual(r.sleeps, []time.Duration{30 * time.Second}) {
		t.Fatalf("sleeps %v", r.sleeps)
	}
	// slow_down never lifts the interval over the cap
	r = newRig(t)
	r.dev = map[string]any{"interval": 28}
	r.tokens = []string{"slow_down", "slow_down", "ok"}
	if code, _, errs := r.do("ls"); code != 0 {
		t.Fatalf("exit %d %s", code, errs)
	}
	want := []time.Duration{28 * time.Second, 30 * time.Second, 30 * time.Second}
	if !reflect.DeepEqual(r.sleeps, want) {
		t.Fatalf("sleeps %v, want %v", r.sleeps, want)
	}
}

func TestPollNeverSleepsPastDeadline(t *testing.T) {
	r := newRig(t)
	r.dev = map[string]any{"interval": 3600, "expires_in": 20}
	r.tokens = []string{"authorization_pending"}
	code, _, errs := r.do("ls")
	if code != 1 || !strings.Contains(errs, "expired") {
		t.Fatalf("exit %d %q", code, errs)
	}
	var total time.Duration
	for _, d := range r.sleeps {
		total += d
	}
	if total > 20*time.Second || total == 0 {
		t.Fatalf("slept %v in %v", total, r.sleeps)
	}
}

func TestPollBackoffCapped(t *testing.T) {
	r := newRig(t)
	r.dev = map[string]any{"interval": 20}
	r.tokenFails = 3 // answers 502 three times: 20 s doubles to 40, capped at 30
	if code, _, errs := r.do("ls"); code != 0 {
		t.Fatalf("exit %d %s", code, errs)
	}
	want := []time.Duration{20 * time.Second, 30 * time.Second, 30 * time.Second, 30 * time.Second}
	if !reflect.DeepEqual(r.sleeps, want) {
		t.Fatalf("sleeps %v, want %v", r.sleeps, want)
	}
}

// The printed link is cleaned: a path with a bidi control and a C1 control
// passes url.Parse and the same-site check, and must not reach the terminal.
func TestVerificationURIIsCleanedWhenPrinted(t *testing.T) {
	r := newRig(t)
	r.dev = map[string]any{"verification_uri": r.kc.URL + "/activate/a\u202eb\u0085c"}
	code, _, errs := r.do("ls")
	if code != 0 {
		t.Fatalf("exit %d: %q", code, errs)
	}
	if strings.ContainsAny(errs, "\u202e\u0085") || !strings.Contains(errs, "/activate/abc") {
		t.Fatalf("printed: %q", errs)
	}
}

func TestUserInfoInAPIOrIssuerRefused(t *testing.T) {
	for _, flag := range []string{"--api", "--issuer"} {
		r := newRig(t)
		u := "https://u:p@" + strings.TrimPrefix(r.api.URL, "http://")
		var out, errb bytes.Buffer
		code := run([]string{flag, u, "ls"}, r.env(nil), &out, &errb, r.deps())
		if code != 2 || !strings.Contains(errb.String(), "not a usable URL") {
			t.Fatalf("%s: exit %d, %q", flag, code, errb.String())
		}
		if len(r.calls) != 0 || len(r.sleeps) != 0 || strings.Contains(errb.String(), "u:p") {
			t.Fatalf("%s: contacted or echoed: %v %q", flag, r.calls, errb.String())
		}
	}
}

func TestJSONThatIsNotJSONIsAnError(t *testing.T) {
	r := newRig(t)
	r.body = map[string]string{"/v1/directory/channels": "<html>oops</html>"}
	code, out, errs := r.do("--json", "ls")
	if code != 1 || out != "" || !strings.Contains(errs, "the server's answer is not JSON") {
		t.Fatalf("exit %d, out %q, err %q", code, out, errs)
	}
}

func TestPendingShowsWhatItWaitsOn(t *testing.T) {
	r := newRig(t)
	r.pend = `[{"name":"alice","channels":["crowd"],"confirmed":true,"revision":7,"waiting_full":["cro\u202ewd"]}]`
	code, out, _ := r.do("pending")
	if code != 0 || !strings.Contains(out, "waiting on full channel(s): crowd") || strings.Contains(out, "\u202e") {
		t.Fatalf("exit %d: %q", code, out)
	}
}

func TestDrop(t *testing.T) {
	r := newRig(t)
	code, out, errs := r.do("drop", "alice")
	if code != 0 || !strings.Contains(out, "dropped alice") {
		t.Fatalf("exit %d: %q %q", code, out, errs)
	}
	if got := r.last(); got.Method != "DELETE" || got.Path != "/v1/directory/pending/alice" || got.IfMatch != `"7"` {
		t.Fatalf("%+v", got)
	}
	r = newRig(t)
	code, _, errs = r.do("drop", "zed")
	if code != 1 || !strings.Contains(errs, "not in the pending list") {
		t.Fatalf("exit %d: %q", code, errs)
	}
	if got := r.last(); got.Method != "GET" {
		t.Fatalf("a delete was sent: %+v", got)
	}
}

// The name printed after a drop is cleaned like every server text.
func TestDropPrintsTheNameClean(t *testing.T) {
	r := newRig(t)
	r.pend = `[{"name":"al\u001b[2Jice‮","channels":["dev"],"confirmed":false,"revision":7}]`
	code, out, errs := r.do("drop", "al\x1b[2Jice‮")
	if code != 0 {
		t.Fatalf("exit %d: %q %q", code, out, errs)
	}
	if strings.ContainsAny(out, "\x1b‮") || !strings.Contains(out, "dropped al[2Jice") {
		t.Fatalf("not clean: %q", out)
	}
}

func TestAccountCommands(t *testing.T) {
	const path = "/v1/directory/accounts/mattermost/alice"
	moved := `{"product":"mattermost","name":"alice","sub":"sub-b","revision":9,"moved_from":"sub-a"}`
	cases := []struct {
		name   string
		args   []string
		method string
		ifm    string
		ifnm   string
		body   string
		out    string
	}{
		{"show", []string{"account", "show", "alice"}, "GET", "", "", "", "sub sub-b\trevision 9\n\tmoved from sub-a"},
		{"set creates", []string{"account", "set", "alice", "sub-b"}, "PUT", "", "*", `{"sub":"sub-b"}`, "moved from sub-a"},
		{"set replaces", []string{"account", "set", "alice", "sub-b", "--rev", "9"}, "PUT", `"9"`, "", `{"sub":"sub-b"}`, "revision 9"},
		{"rm", []string{"account", "rm", "alice", "--rev", "9"}, "DELETE", `"9"`, "", "", "removed alice"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := newRig(t)
			r.body = map[string]string{path: moved}
			code, out, errs := r.do(tc.args...)
			if code != 0 {
				t.Fatalf("exit %d: %s", code, errs)
			}
			want := rec{tc.method, path, "Bearer " + secretToken, tc.ifm, tc.ifnm, tc.body}
			if got := r.last(); got != want {
				t.Fatalf("got  %+v\nwant %+v", got, want)
			}
			if !strings.Contains(out, tc.out) {
				t.Fatalf("output %q lacks %q", out, tc.out)
			}
		})
	}
}

func TestAccountUsageErrors(t *testing.T) {
	r := newRig(t)
	for _, args := range [][]string{
		{"account"}, {"account", "nope", "alice"}, {"account", "show"}, {"account", "show", "Alice"},
		{"account", "set", "alice"}, {"account", "set", "alice", "sub", "--rev", "0"}, {"account", "set", "alice", "sub", "--rev", "x"},
		{"account", "rm", "alice"}, {"account", "show", "alice", "--rev", "3"}, {"show", "x", "--rev", "3"},
	} {
		if code, _, _ := r.do(args...); code != 2 {
			t.Fatalf("%v: exit %d", args, code)
		}
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.calls) != 0 {
		t.Fatalf("a bad command reached the API: %+v", r.calls)
	}
}

func TestAccountServerTextIsCleaned(t *testing.T) {
	r := newRig(t)
	r.body = map[string]string{"/v1/directory/accounts/mattermost/alice": `{"name":"alice","sub":"s\u001b[2Jx","revision":1,"moved_from":"o‮ld"}`}
	_, out, _ := r.do("account", "show", "alice")
	noDirt(t, "account show", out)
	if strings.Contains(out, "‮") {
		t.Fatalf("bidi control printed: %q", out)
	}
}

// The old AUTHD_ and AUTH_ names are no longer read since 0.106.0: alone,
// each refuses on stderr naming its new name and exits non-zero, before any
// request; beside an equal new name each passes with one warning
// (docs/env-names.md, "After the fallbacks go").
func TestOldNamesRefuse(t *testing.T) {
	r := newRig(t)
	old := map[string]string{"AUTHD_DIR_API": r.api.URL, "AUTH_KEYCLOAK_ISSUER": r.kc.URL, "AUTH_KEYCLOAK_CLIENT_ID": "authd-cli"}
	var out, errb bytes.Buffer
	if code := run([]string{"ls"}, envname.Map(old), &out, &errb, r.deps()); code == 0 {
		t.Fatalf("exit 0 with old names alone: %s", errb.String())
	}
	for o, n := range map[string]string{"AUTHD_DIR_API": "CB_AUTHD_DIR_API", "AUTH_KEYCLOAK_ISSUER": "CB_AUTH_KEYCLOAK_ISSUER",
		"AUTH_KEYCLOAK_CLIENT_ID": "CB_AUTH_KEYCLOAK_CLIENT_ID"} {
		if !strings.Contains(errb.String(), o+" is no longer read since 0.106.0; set "+n+" instead") {
			t.Errorf("no refusal of %s: %q", o, errb.String())
		}
	}
	r.mu.Lock()
	calls := len(r.calls)
	r.mu.Unlock()
	if strings.Contains(errb.String(), r.api.URL) || calls != 0 {
		t.Fatalf("a value in the refusal, or a request was made: %q", errb.String())
	}
	errb.Reset()
	equal := map[string]string{"CB_AUTHD_DIR_API": r.api.URL, "AUTHD_DIR_API": r.api.URL,
		"CB_AUTH_KEYCLOAK_ISSUER": r.kc.URL, "CB_AUTH_KEYCLOAK_CLIENT_ID": "authd-cli"}
	if code := run([]string{"ls"}, envname.Map(equal), &out, &errb, r.deps()); code != 0 ||
		strings.Count(errb.String(), "warning") != 1 || !strings.Contains(errb.String(), "AUTHD_DIR_API") {
		t.Fatalf("both equal: exit %d %q", code, errb.String())
	}
	errb.Reset()
	both := map[string]string{"CB_AUTHD_DIR_API": r.api.URL, "AUTHD_DIR_API": "https://elsewhere.example"}
	if code := run([]string{"ls"}, envname.Map(both), &out, &errb, r.deps()); code != 2 || !strings.Contains(errb.String(), "CB_AUTHD_DIR_API and AUTHD_DIR_API") {
		t.Fatalf("two different values: exit %d %q", code, errb.String())
	}
}

// stats-import --all (RT-6.45) asks the API for the whole channel
// (?all=true); without it nothing is asked; --all belongs to stats-import
// alone, and the usage text names it.
func TestStatsImportAll(t *testing.T) {
	r := newRig(t)
	if code, out, errs := r.do("stats-import", "--all"); code != 0 || r.query != "all=true" || r.last().Path != "/v1/stats/import" ||
		!strings.Contains(out, "lines published") {
		t.Fatalf("exit %d, query %q, %s %s", code, r.query, out, errs)
	}
	// A cut-short --all run says to run it again with --all, one without says
	// no such thing (the fixture's report is truncated by lines).
	if !strings.Contains(out0(r, "stats-import", "--all"), "run it again with --all to take them") ||
		strings.Contains(out0(r, "stats-import"), "with --all") {
		t.Fatal("the truncation line does not follow --all")
	}
	if code, _, _ := r.do("stats-import"); code != 0 || r.query != "" {
		t.Fatalf("without --all: exit %d, query %q", code, r.query)
	}
	if code, _, _ := r.do("ls", "--all"); code != exitUsage {
		t.Fatalf("ls --all: exit %d", code)
	}
	if _, out, _ := r.do("-h"); !strings.Contains(out, "stats-import [--all]") {
		t.Fatal("the usage text lacks --all")
	}
}

// out0 runs a command and returns its standard output.
func out0(r *rig, args ...string) string {
	_, out, _ := r.do(args...)
	return out
}

func TestOrphanedPrints(t *testing.T) {
	r := newRig(t)
	code, out, errs := r.do("orphaned")
	if code != 0 || strings.Count(out, "\n") != 1 || !strings.Contains(out, "members") {
		t.Fatalf("exit %d: %q %q", code, out, errs)
	}
	code, out, _ = r.do("orphaned", "--json")
	if code != 0 || !strings.HasPrefix(out, `{"orphaned":[`) {
		t.Fatalf("json: %q", out)
	}
}
