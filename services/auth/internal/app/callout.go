// Package app wires the auth callout from the environment: the token check
// against Keycloak, the Mattermost directory, the keys from files and the
// connection to NATS.
package app

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nkeys"

	"github.com/dembaca/choirbus/services/auth/internal/admin"
	"github.com/dembaca/choirbus/services/auth/internal/callout"
	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/envname"
	"github.com/dembaca/choirbus/services/auth/internal/homes"
	"github.com/dembaca/choirbus/services/auth/internal/mattermost"
	"github.com/dembaca/choirbus/services/auth/internal/notices"
	"github.com/dembaca/choirbus/services/auth/internal/realm"
	"github.com/dembaca/choirbus/services/auth/internal/theft"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// ErrConfig marks a configuration the service refuses to start with.
var ErrConfig = errors.New("configuration")

// bucketRE: what NATS allows as a key-value bucket's name.
var bucketRE = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

// Settings is the callout's configuration from the environment. Secrets are
// file paths, never values.
type Settings struct {
	NATSURL        string
	NATSSeedFile   string // the service's own NATS user (an auth_user)
	IssuerSeedFile string // the account key that signs responses and user JWTs
	XKeySeedFile   string // decrypts requests; required unless PlainRequests
	PlainRequests  bool   // CB_AUTH_PLAIN_REQUESTS=allow: the server sends requests unencrypted
	NATSCAFile     string // CA for the server's TLS certificate; empty: the system's
	NATSCertFile   string // client certificate, with NATSKeyFile, if the server asks for one
	NATSKeyFile    string
	BrakeFile      string
	// Consumer management, required: the user nkey seed of the service's
	// user in the tenant account, with JetStream API rights, and the server
	// it connects to (default NATSURL). Credentials carry the deliver
	// subjects; without consumer management nobody reconciles or brakes them.
	JSSeedFile     string
	JSURL          string
	Callout        callout.Config
	Token          token.Config
	Binding        string // "open" or "openid-only"
	MattermostURL  string
	MattermostTeam string
	MattermostFile string // the Mattermost access token
	// DirectoryBucket is the channel directory's key-value bucket (ADR-016),
	// in the tenant account; empty: directory.DefaultBucket.
	DirectoryBucket string
	// DirectoryImported: the operator ran the one-time import
	// (CB_AUTH_DIRECTORY_IMPORTED=true). The directory then must hold its mark:
	// a missing bucket or mark refuses, never falls back to Mattermost.
	DirectoryImported bool
	// AdminListenAddr is where the directory's admin API listens
	// (CB_AUTH_ADMIN_LISTEN_ADDR); empty: no admin API. Without a certificate
	// it must be a loopback address.
	AdminListenAddr  string
	AdminTLSCertFile string
	AdminTLSKeyFile  string
	// DirectoryAdminGroup is the token group that makes a directory admin
	// (CB_AUTH_DIRECTORY_ADMIN_GROUP); required with AdminListenAddr.
	DirectoryAdminGroup string
	// StatsChannel is the stats channel the STATS import reads (RT-6.45,
	// CB_MM_STATS_CHANNEL as the MCP server reads it: default agents-stats,
	// off, none, 0, false or empty: no import).
	StatsChannel string
	// A person's own homes (ADR-023): CB_AUTH_HOMES_PER_PERSON (default 3, 0:
	// off), CB_AUTH_HOMES_RETIRED_TERM (default 720h), CB_AUTH_HOMES_PLANB and
	// CB_AUTH_HOMES_BRIDGES.
	HomesPerPerson   int
	HomesRetiredTerm time.Duration
	HomesPlanB       []int
	HomesBridges     []string
	// The realm's read right (ADR-023 point 5): CB_AUTH_REALM_CLIENT_ID and
	// CB_AUTH_REALM_SECRET_FILE, both or neither; neither: no orphan check.
	RealmClientID   string
	RealmSecretFile string
}

// LoadSettings reads the callout's settings by their CB_AUTH_ names; an old
// AUTH_ name set without its new name refuses (envname, docs/env-names.md).
// It reports false when CB_AUTH_NATS_URL is not set: the service then runs
// without the callout.
// Two names of one setting with different values refuse, with or without it.
func LoadSettings(env *envname.Env) (Settings, bool, error) {
	if err := env.Check(envname.Service()...); err != nil {
		return Settings{}, true, fmt.Errorf("%w: %v", ErrConfig, err)
	}
	// Check above refused every disagreement, so Value reads each name right.
	get := func(k string) string { return strings.TrimSpace(env.Value(k)) }
	s := Settings{NATSURL: get("CB_AUTH_NATS_URL")}
	if s.NATSURL == "" {
		return Settings{}, false, nil
	}
	s.NATSSeedFile = get("CB_AUTH_NATS_SEED_FILE")
	s.IssuerSeedFile = get("CB_AUTH_ISSUER_SEED_FILE")
	s.XKeySeedFile = get("CB_AUTH_XKEY_SEED_FILE")
	s.NATSCAFile = get("CB_AUTH_NATS_CA_FILE")
	s.NATSCertFile = get("CB_AUTH_NATS_CERT_FILE")
	s.NATSKeyFile = get("CB_AUTH_NATS_KEY_FILE")
	switch v := get("CB_AUTH_PLAIN_REQUESTS"); v {
	case "":
	case "allow":
		s.PlainRequests = true
	default:
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_PLAIN_REQUESTS: only \"allow\", got %q", ErrConfig, v)
	}
	if (s.XKeySeedFile == "") == !s.PlainRequests {
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_XKEY_SEED_FILE must be set (or, to accept unencrypted requests, CB_AUTH_PLAIN_REQUESTS=allow instead)", ErrConfig)
	}
	if err := natsURLSecure(s.NATSURL); err != nil {
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_NATS_URL: %v", ErrConfig, err)
	}
	if (s.NATSCertFile == "") != (s.NATSKeyFile == "") {
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_NATS_CERT_FILE and CB_AUTH_NATS_KEY_FILE go together", ErrConfig)
	}
	s.BrakeFile = get("CB_AUTH_BRAKE_FILE")
	s.JSSeedFile = get("CB_AUTH_JS_SEED_FILE")
	s.JSURL = get("CB_AUTH_JS_URL")
	if s.JSSeedFile == "" {
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_JS_SEED_FILE must be set with CB_AUTH_NATS_URL: without consumer management credentials would carry deliver subjects nobody reconciles or brakes", ErrConfig)
	}
	if s.JSURL == "" {
		s.JSURL = s.NATSURL
	}
	if err := natsURLSecure(s.JSURL); err != nil {
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_JS_URL: %v", ErrConfig, err)
	}
	s.Callout = callout.Config{
		Account:    get("CB_AUTH_ACCOUNT"),
		Lobby:      get("CB_AUTH_LOBBY"),
		NamePrefix: get("CB_AUTH_NAME_PREFIX"),
		Subjects: callout.Subjects{
			Prefix:   get("CB_AUTH_SUBJECT_PREFIX"),
			Presence: get("CB_AUTH_PRESENCE_PREFIX"),
			Stats:    get("CB_AUTH_STATS_PREFIX"),
			Goals:    get("CB_AUTH_GOALS_PREFIX"),
			AskCards: get("CB_AUTH_ASKCARDS_PREFIX"),
			Req:      get("CB_AUTH_REQ_PREFIX"),
		},
		// The central bridge's key: it logs in through the callout (#318).
		Bridge: callout.Bridge{Nkey: get("CB_AUTH_BRIDGE_NKEY")},
	}
	s.Token = token.Config{
		Issuer:        get("CB_AUTH_KEYCLOAK_ISSUER"),
		JWKSURL:       get("CB_AUTH_KEYCLOAK_JWKS_URL"),
		ClientID:      get("CB_AUTH_KEYCLOAK_CLIENT_ID"),
		Audience:      get("CB_AUTH_KEYCLOAK_AUDIENCE"),
		ApproverGroup: get("CB_AUTH_APPROVER_GROUP"),
		ApproverClaim: get("CB_AUTH_APPROVER_CLAIM"),
		// The LDAP proof of a Mattermost account (RT-6.42 step 3): the claim
		// that carries the LDAP entry's id, ldap_id by default.
		LDAPIDClaim: get("CB_AUTH_LDAP_ID_CLAIM"),
	}
	s.Binding = get("CB_AUTH_NAME_BINDING")
	s.MattermostURL = get("CB_AUTH_MM_URL")
	s.MattermostTeam = get("CB_AUTH_MM_TEAM")
	s.MattermostFile = get("CB_AUTH_MM_TOKEN_FILE")
	s.DirectoryBucket = get("CB_AUTH_DIRECTORY_BUCKET")
	switch v := get("CB_AUTH_DIRECTORY_IMPORTED"); v {
	case "", "false":
	case "true":
		s.DirectoryImported = true
	default:
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_DIRECTORY_IMPORTED: true or false, got %q", ErrConfig, v)
	}
	s.AdminListenAddr = get("CB_AUTH_ADMIN_LISTEN_ADDR")
	s.AdminTLSCertFile = get("CB_AUTH_ADMIN_TLS_CERT_FILE")
	s.AdminTLSKeyFile = get("CB_AUTH_ADMIN_TLS_KEY_FILE")
	s.DirectoryAdminGroup = get("CB_AUTH_DIRECTORY_ADMIN_GROUP")
	s.StatsChannel = statsChannel(env)
	// The admin API's settings, and the callout's limit per source (#652).
	if err := cmp.Or(adminSettings(s), calloutLimit(get, &s.Callout.Limit), homesSettings(get, &s), realmSettings(get, &s)); err != nil {
		return Settings{}, true, err
	}
	if s.DirectoryBucket != "" && !bucketRE.MatchString(s.DirectoryBucket) {
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_DIRECTORY_BUCKET: letters, digits, - and _ only, got %q", ErrConfig, s.DirectoryBucket)
	}

	for k, v := range map[string]string{
		"CB_AUTH_NATS_SEED_FILE": s.NATSSeedFile, "CB_AUTH_ISSUER_SEED_FILE": s.IssuerSeedFile,
		"CB_AUTH_ACCOUNT": s.Callout.Account, "CB_AUTH_KEYCLOAK_ISSUER": s.Token.Issuer,
		"CB_AUTH_KEYCLOAK_JWKS_URL": s.Token.JWKSURL, "CB_AUTH_KEYCLOAK_CLIENT_ID": s.Token.ClientID,
		"CB_AUTH_MM_URL": s.MattermostURL, "CB_AUTH_MM_TEAM": s.MattermostTeam,
		"CB_AUTH_MM_TOKEN_FILE": s.MattermostFile,
	} {
		if v == "" {
			return Settings{}, true, fmt.Errorf("%w: %s must be set with CB_AUTH_NATS_URL", ErrConfig, k)
		}
	}
	for k, dst := range map[string]*time.Duration{
		"CB_AUTH_REQUEST_TIMEOUT": &s.Callout.Timeout, "CB_AUTH_TOKEN_LEEWAY": &s.Token.Leeway,
	} {
		if v := get(k); v != "" {
			d, err := time.ParseDuration(v)
			if err != nil {
				return Settings{}, true, fmt.Errorf("%w: %s: %v", ErrConfig, k, err)
			}
			*dst = d
		}
	}
	switch s.Binding {
	case "", "open":
		s.Token.Binding = token.Open{}
	case "openid-only":
		s.Token.Binding = token.OpenIDOnly{}
	default:
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_NAME_BINDING: open or openid-only, got %q", ErrConfig, s.Binding)
	}
	// The operator console's path (RT-6.43): a person's credential for a
	// token of the console's own client, never of the bus's.
	s.Callout.Console = callout.Console{ClientID: get("CB_AUTH_CONSOLE_CLIENT_ID"),
		OperatorGroup: get("CB_AUTH_OPERATOR_GROUP"), PersonPrefix: get("CB_AUTH_PERSON_PREFIX")}
	if v := get("CB_AUTH_PERSON_MAX_LOGINS"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 1 || n > 64 {
			return Settings{}, true, fmt.Errorf("%w: CB_AUTH_PERSON_MAX_LOGINS: a number from 1 to 64, got %q", ErrConfig, v)
		}
		s.Callout.Console.MaxLogins = n
	}
	if v := get("CB_AUTH_CONSOLE_METRICS"); v != "" {
		on, err := strconv.ParseBool(v)
		if err != nil {
			return Settings{}, true, fmt.Errorf("%w: CB_AUTH_CONSOLE_METRICS %q is neither true nor false", ErrConfig, v)
		}
		s.Callout.Console.Metrics = on
	}
	if c := s.Callout.Console.ClientID; c != "" && (c == s.Token.ClientID || c == s.Token.Audience) {
		return Settings{}, true, fmt.Errorf("%w: CB_AUTH_CONSOLE_CLIENT_ID must differ from the bus's client and audience", ErrConfig)
	}
	s.Callout = s.Callout.WithDefaults()
	return s, true, nil
}

// calloutLimit reads the auth callout's limit per source (#652):
// CB_AUTH_CALLOUT_RATE (requests per second and source, 0 turns it off),
// CB_AUTH_CALLOUT_BURST and CB_AUTH_CALLOUT_GATEWAYS (IPs and CIDRs that carry
// many clients). A bad value refuses the start.
func calloutLimit(get func(string) string, l *callout.Limit) error {
	if v := get("CB_AUTH_CALLOUT_RATE"); v != "" {
		r, err := strconv.ParseFloat(v, 64)
		if err != nil || r < 0 || r > 1000 {
			return fmt.Errorf("%w: CB_AUTH_CALLOUT_RATE: a number from 0 (off) to 1000, got %q", ErrConfig, v)
		}
		l.Rate, l.Off = r, r == 0
	}
	if v := get("CB_AUTH_CALLOUT_BURST"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 1 || n > 10000 {
			return fmt.Errorf("%w: CB_AUTH_CALLOUT_BURST: a number from 1 to 10000, got %q", ErrConfig, v)
		}
		l.Burst = n
	}
	gw, err := callout.ParseGateways(get("CB_AUTH_CALLOUT_GATEWAYS"))
	if err != nil {
		return fmt.Errorf("%w: CB_AUTH_CALLOUT_GATEWAYS: %v", ErrConfig, err)
	}
	l.Gateways = gw
	return nil
}

// withPerson lets the admin API take the console's token. Person is set only
// for a verifier that exists: a nil *token.Verifier in the interface is not nil.
func withPerson(c *admin.Config, pv *token.Verifier, client string) {
	if pv != nil {
		c.Person, c.PersonClient = pv, client
	}
}

// realmSettings reads the realm's read right: both names or neither.
func realmSettings(get func(string) string, s *Settings) error {
	s.RealmClientID, s.RealmSecretFile = get("CB_AUTH_REALM_CLIENT_ID"), get("CB_AUTH_REALM_SECRET_FILE")
	if (s.RealmClientID == "") != (s.RealmSecretFile == "") {
		return fmt.Errorf("%w: CB_AUTH_REALM_CLIENT_ID and CB_AUTH_REALM_SECRET_FILE: set both or neither", ErrConfig)
	}
	return nil
}

// withRealm sets the orphan check when a client is configured; c is a
// *realm.Client only if it exists (no typed nil in the interface).
func withRealm(c *admin.Config, rc *realm.Client) {
	if rc != nil {
		c.Realm = rc
	}
}

// newAdmin builds the admin handler, with the orphan check when configured.
func newAdmin(acfg admin.Config, s Settings, v admin.Verifier, dir *directory.Store, mm admin.Source) (http.Handler, error) {
	rc, err := newRealm(s)
	if err != nil {
		return nil, err
	}
	withRealm(&acfg, rc)
	return admin.New(acfg, v, dir, mm)
}

// newRealm builds the realm client when the read right is configured.
func newRealm(s Settings) (*realm.Client, error) {
	if s.RealmClientID == "" {
		return nil, nil
	}
	sec, err := secret(s.RealmSecretFile, "CB_AUTH_REALM_SECRET_FILE")
	if err != nil {
		return nil, err
	}
	rc, err := realm.New(realm.Config{Issuer: s.Token.Issuer, ClientID: s.RealmClientID, Secret: sec})
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrConfig, err)
	}
	return rc, nil
}

// homesSettings reads the settings of a person's own homes (ADR-023); a bad
// value refuses the start and names its variable.
func homesSettings(get func(string) string, s *Settings) error {
	s.HomesPerPerson, s.HomesRetiredTerm = 3, 720*time.Hour
	if v := get("CB_AUTH_HOMES_PER_PERSON"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 0 {
			return fmt.Errorf("%w: CB_AUTH_HOMES_PER_PERSON: a whole number from 0 (off), got %q", ErrConfig, v)
		}
		s.HomesPerPerson = n
	}
	if v := get("CB_AUTH_HOMES_RETIRED_TERM"); v != "" {
		d, err := time.ParseDuration(v)
		if err != nil || d < 0 {
			return fmt.Errorf("%w: CB_AUTH_HOMES_RETIRED_TERM: a duration from 0, such as 720h, got %q", ErrConfig, v)
		}
		s.HomesRetiredTerm = d
	}
	if v := get("CB_AUTH_HOMES_PLANB"); v != "" {
		var pieces []int
		for _, f := range strings.Split(v, ",") {
			n, err := strconv.Atoi(strings.TrimSpace(f))
			if err != nil {
				return fmt.Errorf("%w: CB_AUTH_HOMES_PLANB: plan B pieces (1 to 15) separated by commas, got %q", ErrConfig, v)
			}
			pieces = append(pieces, n)
		}
		p, err := directory.NormalPieces(pieces)
		if err != nil {
			return fmt.Errorf("%w: CB_AUTH_HOMES_PLANB: %v", ErrConfig, err)
		}
		s.HomesPlanB = p
	}
	if v := get("CB_AUTH_HOMES_BRIDGES"); v != "" {
		for _, f := range strings.Split(v, ",") {
			if f = strings.TrimSpace(f); f != "mattermost" || slices.Contains(s.HomesBridges, f) {
				return fmt.Errorf("%w: CB_AUTH_HOMES_BRIDGES: only mattermost, once, got %q", ErrConfig, v)
			}
			s.HomesBridges = append(s.HomesBridges, f)
		}
	}
	return nil
}

// adminSettings checks the admin API's settings.
func adminSettings(s Settings) error {
	if (s.AdminTLSCertFile == "") != (s.AdminTLSKeyFile == "") {
		return fmt.Errorf("%w: CB_AUTH_ADMIN_TLS_CERT_FILE and CB_AUTH_ADMIN_TLS_KEY_FILE go together", ErrConfig)
	}
	if s.AdminListenAddr == "" {
		return nil
	}
	if s.DirectoryAdminGroup == "" {
		return fmt.Errorf("%w: CB_AUTH_DIRECTORY_ADMIN_GROUP must be set with CB_AUTH_ADMIN_LISTEN_ADDR", ErrConfig)
	}
	host, _, err := net.SplitHostPort(s.AdminListenAddr)
	if err != nil {
		return fmt.Errorf("%w: CB_AUTH_ADMIN_LISTEN_ADDR: host:port expected", ErrConfig)
	}
	if s.AdminTLSCertFile == "" {
		if ip := net.ParseIP(host); ip == nil || !ip.IsLoopback() {
			return fmt.Errorf("%w: CB_AUTH_ADMIN_LISTEN_ADDR: a loopback IP address (127.0.0.0/8, ::1; not a name) unless CB_AUTH_ADMIN_TLS_CERT_FILE and _KEY_FILE are set", ErrConfig)
		}
	}
	return nil
}

// serveAdmin listens on the admin address and serves the directory API until
// ctx ends. The listen error is returned at once; a later serve error goes to
// the returned channel.
func serveAdmin(ctx context.Context, s Settings, h http.Handler, log *slog.Logger) (<-chan error, error) {
	ln, err := net.Listen("tcp", s.AdminListenAddr)
	if err != nil {
		return nil, fmt.Errorf("admin API: %w", err)
	}
	srv := &http.Server{Handler: h, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second,
		WriteTimeout: 120 * time.Second}
	errc := make(chan error, 1)
	go func() {
		var err error
		if s.AdminTLSCertFile != "" {
			err = srv.ServeTLS(ln, s.AdminTLSCertFile, s.AdminTLSKeyFile)
		} else {
			err = srv.Serve(ln)
		}
		if !errors.Is(err, http.ErrServerClosed) {
			errc <- fmt.Errorf("admin API: %w", err)
		}
		close(errc)
	}()
	go func() {
		<-ctx.Done()
		sctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(sctx)
	}()
	log.Info("directory admin API serving", "addr", ln.Addr().String(), "tls", s.AdminTLSCertFile != "")
	return errc, nil
}

// WarnLobbyUnset says once, at the service's start, that no lobby is granted: with
// CB_AUTH_LOBBY unset a hello that asks for the lobby gets none, so a session without a
// Mattermost bot cannot read or post there and falls back to a bot (RT-6.22 step 7, #428).
// The setting stays the operator's; the warning only names it and its effect.
func WarnLobbyUnset(s Settings, log *slog.Logger) {
	if s.Callout.Lobby != "" || log == nil {
		return
	}
	log.Warn("CB_AUTH_LOBBY is unset: a session without a bot gets no lobby over NATS and "+
		"falls back to a Mattermost bot", "setting", "CB_AUTH_LOBBY")
}

// startStreams makes the core streams and starts the goal records (RT-6.46) and the ask cards
// (#667): without the GOALS or the ASKCARDS stream's rights (a server not updated yet) the
// service starts all the same, that stream's records off with one throttled line, and makes the
// stream once a reload grants them; an existing GOALS or ASKCARDS with unsafe settings found at
// the first try stops the start, one found later keeps them off. stop ends both starters and
// waits for them.
func startStreams(ctx, startCtx context.Context, mgr *consumers.Manager, log *slog.Logger) (stop func(), err error) {
	if err := mgr.EnsureCoreStreams(startCtx); err != nil {
		return nil, fmt.Errorf("streams: %w", err)
	}
	runCtx, stopAll := context.WithCancel(ctx)
	starters := []func(context.Context) (<-chan struct{}, error){
		consumers.GoalsStarter{M: mgr, Log: log}.Start,
		consumers.AskCardsStarter{M: mgr, Log: log}.Start,
	}
	var dones []<-chan struct{}
	stop = func() {
		stopAll()
		for _, d := range dones {
			<-d
		}
	}
	for _, start := range starters {
		done, err := start(runCtx)
		if err != nil {
			stop()
			return nil, fmt.Errorf("streams: %w", err)
		}
		dones = append(dones, done)
	}
	return stop, nil
}

// RunCallout starts the callout and serves until ctx ends. Errors before it
// serves wrap ErrConfig when the configuration is at fault.
func RunCallout(ctx context.Context, s Settings, log *slog.Logger) error {
	if s.JSSeedFile == "" {
		return fmt.Errorf("%w: CB_AUTH_JS_SEED_FILE must be set", ErrConfig)
	}
	issuer, err := seed(s.IssuerSeedFile, "CB_AUTH_ISSUER_SEED_FILE")
	if err != nil {
		return err
	}
	var xkey nkeys.KeyPair
	if s.XKeySeedFile != "" {
		if xkey, err = seed(s.XKeySeedFile, "CB_AUTH_XKEY_SEED_FILE"); err != nil {
			return err
		}
	}
	user, err := seed(s.NATSSeedFile, "CB_AUTH_NATS_SEED_FILE")
	if err != nil {
		return err
	}
	jsUser, err := seed(s.JSSeedFile, "CB_AUTH_JS_SEED_FILE")
	if err != nil {
		return err
	}
	mmToken, err := secret(s.MattermostFile, "CB_AUTH_MM_TOKEN_FILE")
	if err != nil {
		return err
	}

	startCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	mm, err := mattermost.New(startCtx, s.MattermostURL, s.MattermostTeam, mmToken)
	if err != nil {
		return err
	}
	if !mm.AuthVisible() {
		log.Warn("the Mattermost token cannot see how accounts log in; every login is refused until it can",
			"needs", "a system admin's token")
	}
	tc := s.Token
	tc.KeyFetchError = func(err error) { log.Warn("JWKS fetch failed", "reason", err.Error()) }
	if s.Callout.Console.ClientID != "" {
		tc.OtherClients = []string{s.Callout.Console.ClientID}
	}
	v, err := token.New(ctx, tc, mm)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrConfig, err)
	}
	pv, err := personVerifier(ctx, s, tc, mm)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrConfig, err)
	}
	brake := callout.NewBrake(s.BrakeFile, func(n int, line string) {
		log.Warn("emergency brake: a line that is neither an anchor nor sub:<sub> holds nobody", "line_no", n, "line", line)
	})
	connect := func(url, name string, kp nkeys.KeyPair) (*nats.Conn, error) {
		return nats.Connect(url, connectOptions(s, url, name, kp, log)...)
	}
	nc, err := connect(s.NATSURL, "authd", user)
	if err != nil {
		return fmt.Errorf("NATS: %w", err)
	}
	defer nc.Close()
	jsnc, err := connect(s.JSURL, "authd-js", jsUser)
	if err != nil {
		return fmt.Errorf("NATS (JetStream): %w", err)
	}
	defer jsnc.Close()
	mgr, err := consumers.New(jsnc, consumers.Config{Bus: s.Callout.Subjects.Prefix, Presence: s.Callout.Subjects.Presence,
		Stats: s.Callout.Subjects.Stats, Goals: s.Callout.Subjects.Goals, AskCards: s.Callout.Subjects.AskCards, Req: s.Callout.Subjects.Req,
		Log: log})
	if err != nil {
		return fmt.Errorf("%w: %v", ErrConfig, err)
	}
	stopGoals, err := startStreams(ctx, startCtx, mgr, log)
	if err != nil {
		return err
	}
	defer stopGoals()
	// The STATS history (RT-6.45): an existing STATS stream gets the current
	// age, size and cap per subject in place, and its fill is looked at now
	// and every hour.
	stats := mgr.Stats()
	if err := stats.Update(startCtx); err != nil {
		return fmt.Errorf("streams: %w", err)
	}
	stats.WatchFill(ctx, time.Hour)
	// The console's unattended metrics page (#158): its two consumers are
	// made at this start and kept, idempotent, like every consumer of the
	// bus — the console's service account itself has no JetStream right.
	// Off unless CB_AUTH_CONSOLE_METRICS=true: nobody's consumers exist
	// while the page is off.
	if s.Callout.Console.Metrics {
		if err := mgr.EnsureMetrics(startCtx); err != nil {
			return fmt.Errorf("metrics consumers: %w", err)
		}
		metricsTick(ctx, mgr, log, time.Hour, 5*time.Minute)
	}
	if err := mgr.WatchByes(ctx); err != nil {
		return err
	}
	mgr.WatchBrake(ctx, brake)
	js, err := jetstream.New(jsnc)
	if err != nil {
		return fmt.Errorf("JetStream: %w", err)
	}
	dir, err := directory.Open(startCtx, js, s.DirectoryBucket, s.DirectoryImported)
	if err != nil {
		return err
	}
	runCtx, stop := context.WithCancel(ctx)
	defer stop()
	// The theft notices for the console (RT-6.34): their bucket, which only
	// this service writes; a person's consumers read from it. The owners'
	// "Seen" on them is taken on notice.confirm.*.*, checked against the
	// record of the sender's own anchor, never answered, on a connection of
	// its own (the JetStream user, whose right that subscribe is): a flood of
	// confirmations queues there, never beside every login's consumers on
	// authd-js. Without the bucket's rights (a server not updated yet), the
	// subscribe right on notice.confirm.*.* or JetStream the service starts
	// all the same, with the console's notices off, and takes the bucket once
	// it opens; a bucket with unsafe settings found at the first try stops the
	// start, one found later keeps the notices off (RT-6.35 step 6).
	confirmnc, err := connect(s.JSURL, "authd-notices", jsUser)
	if err != nil {
		return fmt.Errorf("NATS (notices): %w", err)
	}
	defer confirmnc.Close()
	mgr.SetNoticesOpen(false)
	kept, err := notices.Starter{JS: js, NC: confirmnc, Log: log, Up: func() { mgr.SetNoticesOpen(true) }}.Start(runCtx)
	if err != nil {
		return err
	}
	defer func() { stop(); <-kept.Done() }()
	// The directory answers membership once the import has run; until then
	// Mattermost does, by username, as before (ADR-016, decision 2).
	svc, err := callout.New(s.Callout, issuer, xkey, v, directory.Channels{Store: dir, Fallback: mm}, brake, log)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrConfig, err)
	}
	svc.SetAnchors(directory.Anchors{Store: dir, Log: log})
	svc.SetTrust(directory.Trust{Store: dir})
	trustIndex := &directory.TrustIndex{Store: dir, Log: log}
	svc.SetTrustIndex(trustIndex)
	// A session alternating between networks is refused, a host key reported (#154 step 3).
	svc.SetWatcher(&theft.Guard{Log: log})
	svc.SetAttester(callout.NATSAttester{NC: jsnc, Stream: consumers.PresenceStream}.WithAlias()) // #413
	// Plan B's switches of each granted channel, beside every credential (RT-6.39 step 5).
	svc.SetPlanB(dir, callout.NATSPlanB{NC: jsnc})
	// A copied session or host key is noticed for the owner (#154 step 3).
	svc.SetNoticer(callout.NATSNoticer{NC: jsnc})
	svc.SetNoticeStore(kept)
	if pv != nil {
		svc.SetPersons(pv, directory.Persons{Store: dir, Log: log})
		log.Info("the console's path on", "client", s.Callout.Console.ClientID, "operators", s.Callout.Console.OperatorGroup)
	}
	// The trust index's sweep runs beside the logins, never inside one; it
	// stops with the service.
	swept := make(chan struct{})
	go func() {
		defer close(swept)
		trustIndex.Sweep(runCtx)
	}()
	defer func() { stop(); <-swept }()
	// The proven bindings of Mattermost accounts (RT-6.42 step 3): checked
	// against Mattermost and their records published again, at once and
	// every hour, beside the logins.
	bound := make(chan struct{})
	go func() {
		defer close(bound)
		svc.SweepBindings(runCtx, mm, callout.BindingSweepEvery)
	}()
	defer func() { stop(); <-bound }()
	// The homes for the bridge and the bridge's requests (#318, RT-6.50 step 12).
	defer startHomes(runCtx, stop, func() (*nats.Conn, error) { return connect(s.JSURL, "authd-homes", jsUser) },
		jsnc, dir, mgr, s.Callout.Subjects.Presence, log)()
	var adminErr <-chan error
	if s.AdminListenAddr != "" {
		binding := s.Binding
		if binding == "" {
			binding = "open"
		}
		acfg := admin.Config{AdminGroup: s.DirectoryAdminGroup, NameBinding: binding, Log: log,
			HomesPerPerson: s.HomesPerPerson, HomesRetiredTerm: s.HomesRetiredTerm,
			HomesPlanB: s.HomesPlanB, HomesBridges: s.HomesBridges,
			Rooms: mgr} // mgr is never nil here, so no typed nil in the interface
		withPerson(&acfg, pv, s.Callout.Console.ClientID)
		if s.StatsChannel != "" { // the STATS import (RT-6.45)
			acfg.Stats = &admin.StatsImport{Channel: s.StatsChannel, Source: mm, Store: stats}
		}
		h, err := newAdmin(acfg, s, v, dir, mm)
		if err != nil {
			return fmt.Errorf("%w: %v", ErrConfig, err)
		}
		if adminErr, err = serveAdmin(runCtx, s, h, log); err != nil {
			return err
		}
	}
	svc.SetConsumers(mgr)
	log.Info("consumer management on", "bus", s.Callout.Subjects.Prefix, "presence", s.Callout.Subjects.Presence, "stats", s.Callout.Subjects.Stats)
	log.Info("auth callout serving", "account", s.Callout.Account, "binding", s.Binding)
	if adminErr != nil {
		go func() {
			if err := <-adminErr; err != nil {
				log.Error("directory admin API stopped", "reason", err.Error())
				stop()
			}
		}()
	}
	err = svc.Serve(runCtx, nc)
	if err == nil && ctx.Err() == nil && runCtx.Err() != nil {
		return errors.New("the directory admin API stopped")
	}
	return err
}

// startHomes follows the directory for the bridge (#318, RT-6.50 step 12): each
// channel's home record and the bridge's consumer of every open home bound to
// Mattermost, following the directory and again every hour, published on pub;
// and the bridge's two requests (its people, the chat id), on a connection of
// their own, the JetStream user's rights. Without those rights (a server not
// updated yet) the logins go on; the records and answers then fail with the
// server's permission errors in the log, and so does a connection that cannot
// be made. It returns the wait for its goroutines, which end with ctx (stop
// ends it).
func startHomes(ctx context.Context, stop func(), connect func() (*nats.Conn, error), pub *nats.Conn,
	dir *directory.Store, mgr *consumers.Manager, presence string, log *slog.Logger) (wait func()) {
	watched := make(chan struct{})
	go func() {
		defer close(watched)
		(&homes.Watcher{Source: dir, Pub: callout.NATSPlanB{NC: pub}, Rooms: mgr, Presence: presence, Log: log}).Run(ctx)
	}()
	asked := make(chan struct{})
	go func() {
		defer close(asked)
		nc, err := connect()
		if err != nil {
			log.Warn("homes", "event", "the bridge's requests not served", "reason", "NATS (homes): "+err.Error())
			return
		}
		defer nc.Close()
		if err := (&homes.Server{Dir: dir, Log: log}).Serve(ctx, nc); err != nil {
			log.Warn("homes", "event", "the bridge's requests not served", "reason", err.Error())
		}
	}()
	return func() { stop(); <-watched; <-asked }
}

// connectOptions: one NATS connection of the login service (RT-6.35). To a
// tls:// server the TLS handshake comes first, before the server's INFO, as
// the agents' hosts do: the server then needs handshake_first in its tls block
// (services/auth/README.md). A loopback nats:// stays plain.
func connectOptions(s Settings, urls, name string, kp nkeys.KeyPair, log *slog.Logger) []nats.Option {
	pub, _ := kp.PublicKey()
	opts := []nats.Option{nats.Name(name), nats.Nkey(pub, kp.Sign),
		nats.MaxReconnects(-1), nats.ReconnectWait(2 * time.Second),
		nats.DisconnectErrHandler(func(_ *nats.Conn, err error) {
			log.Warn("NATS disconnected", "connection", name, "reason", fmt.Sprint(err))
		}),
		nats.ReconnectHandler(func(nc *nats.Conn) {
			log.Info("NATS reconnected", "connection", name, "server", nc.ConnectedUrlRedacted())
		}),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
			log.Error("NATS error", "connection", name, "reason", err.Error())
		})}
	if s.NATSCAFile != "" {
		opts = append(opts, nats.RootCAs(s.NATSCAFile))
	}
	if s.NATSCertFile != "" {
		opts = append(opts, nats.ClientCert(s.NATSCertFile, s.NATSKeyFile))
	}
	if tlsFirst(urls) {
		opts = append(opts, nats.TLSHandshakeFirst())
	}
	return opts
}

// tlsFirst: every URL of the list is tls://. natsURLSecure refuses a list that
// mixes tls:// with another scheme: one connection has one order, and a
// handshake_first server never lets a classic client in.
func tlsFirst(urls string) bool {
	for raw := range strings.SplitSeq(urls, ",") {
		u, err := url.Parse(strings.TrimSpace(raw))
		if err != nil || u.Scheme != "tls" {
			return false
		}
	}
	return true
}

// natsURLSecure: every URL of the list must be tls://, except on a loopback
// host, since the callout's connection carries hosts' tokens. A list is tls://
// throughout or not at all: over tls:// the handshake comes first (tlsFirst),
// and a list that mixes would reach a handshake_first server in the classic
// order, which it refuses.
//
// Websockets (ws://, wss://) are refused for the service's own connection: it
// runs beside NATS, and its TLS-first rule has no meaning inside a WebSocket
// handshake. Agents' credentials allow the WebSocket listener (#658, RT-6.36;
// the sender suite runs over it, native_sender_test.go); that is theirs, not this
// connection's.
func natsURLSecure(urls string) error {
	var tlsURLs, others int
	for raw := range strings.SplitSeq(urls, ",") {
		u, err := url.Parse(strings.TrimSpace(raw))
		if err != nil || u.Host == "" {
			return fmt.Errorf("%q is not a URL", raw)
		}
		if u.Scheme == "ws" || u.Scheme == "wss" {
			return fmt.Errorf("%q: the login service does not speak websockets yet; use tls:// (RT-6.36)", raw)
		}
		if u.Scheme == "tls" {
			tlsURLs++
			continue
		}
		others++
		h := u.Hostname()
		if ip := net.ParseIP(h); h == "localhost" || (ip != nil && ip.IsLoopback()) {
			continue
		}
		return fmt.Errorf("%q: tls:// required off a loopback host", raw)
	}
	if tlsURLs > 0 && others > 0 {
		return fmt.Errorf("tls:// mixed with another scheme: every URL tls:// or none, since over tls:// the TLS handshake comes first")
	}
	return nil
}

func secret(path, name string) (string, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", fmt.Errorf("%w: %s: cannot read the file", ErrConfig, name)
	}
	v := strings.TrimSpace(string(b))
	if v == "" {
		return "", fmt.Errorf("%w: %s: the file is empty", ErrConfig, name)
	}
	return v, nil
}

func seed(path, name string) (nkeys.KeyPair, error) {
	v, err := secret(path, name)
	if err != nil {
		return nil, err
	}
	kp, err := nkeys.FromSeed([]byte(v))
	if err != nil {
		return nil, fmt.Errorf("%w: %s: not an nkey seed", ErrConfig, name)
	}
	return kp, nil
}

// personVerifier is the token check of the console's path (RT-6.43): the same
// realm and keys as the agents', the console's client as `azp` and audience,
// the bus's client refused in `aud`. nil when the path is off.
func personVerifier(ctx context.Context, s Settings, bus token.Config, dir token.Directory) (*token.Verifier, error) {
	if s.Callout.Console.ClientID == "" {
		return nil, nil
	}
	return token.New(ctx, personTokenConfig(s, bus), dir)
}

// personTokenConfig: the console's client as `azp` and audience; a token
// whose `aud` names the bus's client or the bus's audience is refused.
func personTokenConfig(s Settings, bus token.Config) token.Config {
	pc := bus
	// The approvers' group stays: a console login writes the account record of
	// a proven Mattermost account too (RT-6.42 step 3), with the flag its own
	// token gives; a console client without the group mapper gives false.
	pc.ClientID, pc.Audience = s.Callout.Console.ClientID, ""
	pc.OtherClients = []string{bus.ClientID}
	if bus.Audience != "" && bus.Audience != bus.ClientID {
		pc.OtherClients = append(pc.OtherClients, bus.Audience)
	}
	return pc
}

// metricsTick re-ensures the console's metrics consumers hourly: their
// InactiveThreshold (5 min) ages them out while the console is down, and
// the tick makes them again with their full 7-day replay (#168's round:
// a kept consumer never replays, so a console restart would lose the
// history otherwise).
func metricsTick(ctx context.Context, mgr *consumers.Manager, log *slog.Logger,
	every, threshold time.Duration) {
	go func() {
		for {
			select {
			case <-ctx.Done():
				return
			case <-time.After(every):
				cctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
				if err := mgr.EnsureMetrics(cctx); err != nil {
					log.Warn("metrics consumers: re-ensure failed", "err", err)
				}
				cancel()
			}
		}
	}()
}

// defaultStatsChannel is the MCP server's default stats channel.
const defaultStatsChannel = "agents-stats"

// statsChannel reads CB_MM_STATS_CHANNEL the way the MCP server does
// (stats.channel()): unset gives agents-stats, a leading ~ goes, and off,
// none, 0, false or empty switch the STATS import off ("").
func statsChannel(env *envname.Env) string {
	v, set, _ := env.Get("CB_MM_STATS_CHANNEL") // checked in LoadSettings
	if !set {
		v = defaultStatsChannel
	}
	v = strings.TrimLeft(strings.TrimSpace(v), "~")
	switch strings.ToLower(v) {
	case "", "off", "none", "0", "false":
		return ""
	}
	return v
}
