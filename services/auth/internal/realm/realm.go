// Package realm is the bus's read right on Keycloak's users (ADR-023 point 5):
// admin.Persons over the admin REST API, with a service account's token from
// the client credentials grant.
package realm

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"github.com/golang-jwt/jwt/v5"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

// ErrConfig marks a setting that refuses the start.
var ErrConfig = errors.New("realm config")

const (
	requestTimeout = 5 * time.Second
	tokenMargin    = 30 * time.Second
	maxBody        = 1 << 20
)

// Config configures the client.
type Config struct {
	Issuer   string // https://host/realms/<realm>
	ClientID string
	Secret   string
	// HTTP overrides the HTTP client (tests); nil: no redirect, 5 s.
	HTTP *http.Client
	Now  func() time.Time
}

// Client implements admin.Persons.
type Client struct {
	tokenURL  string
	adminBase string
	id        string
	secret    string
	http      *http.Client
	now       func() time.Time

	mu      sync.Mutex
	tok     string
	expires time.Time
}

// AdminBase derives https://host/admin/realms/<realm> from an issuer
// https://host/realms/<realm> (a prefix before /realms/ is kept).
func AdminBase(issuer string) (string, error) {
	u, err := url.Parse(strings.TrimRight(issuer, "/"))
	if err != nil || u.Host == "" {
		return "", fmt.Errorf("%w: issuer %q is not a URL", ErrConfig, issuer)
	}
	i := strings.LastIndex(u.Path, "/realms/")
	name := ""
	if i >= 0 {
		name = u.Path[i+len("/realms/"):]
	}
	if name == "" || strings.Contains(name, "/") {
		return "", fmt.Errorf("%w: issuer %q has no /realms/<name> path", ErrConfig, issuer)
	}
	u.Path = u.Path[:i] + "/admin/realms/" + name
	u.RawPath, u.RawQuery, u.Fragment = "", "", ""
	return u.String(), nil
}

// New checks the settings. A plain http issuer is accepted only on a
// loopback host, so that the secret never travels in the clear.
func New(c Config) (*Client, error) {
	if c.ClientID == "" || c.Secret == "" {
		return nil, fmt.Errorf("%w: client id and secret are both needed", ErrConfig)
	}
	base, err := AdminBase(c.Issuer)
	if err != nil {
		return nil, err
	}
	u, _ := url.Parse(c.Issuer)
	if u.Scheme != "https" {
		ip := net.ParseIP(u.Hostname())
		if u.Scheme != "http" || ip == nil || !ip.IsLoopback() {
			return nil, fmt.Errorf("%w: issuer must be https", ErrConfig)
		}
	}
	h := c.HTTP
	if h == nil {
		h = &http.Client{
			Timeout: requestTimeout,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return errors.New("redirect refused")
			},
		}
	}
	now := c.Now
	if now == nil {
		now = time.Now
	}
	return &Client{
		tokenURL:  strings.TrimRight(c.Issuer, "/") + "/protocol/openid-connect/token",
		adminBase: base, id: c.ClientID, secret: c.Secret, http: h, now: now,
	}, nil
}

// accessToken returns the cached token or fetches one.
func (c *Client) accessToken(ctx context.Context) (string, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.tok != "" && c.now().Before(c.expires) {
		return c.tok, nil
	}
	ctx, cancel := context.WithTimeout(ctx, requestTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.tokenURL,
		strings.NewReader(url.Values{"grant_type": {"client_credentials"}}.Encode()))
	if err != nil {
		return "", errors.New("realm token: bad request")
	}
	req.SetBasicAuth(url.QueryEscape(c.id), url.QueryEscape(c.secret))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("Accept", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return "", fmt.Errorf("realm token: %w", scrub(err))
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("realm token: status %d", resp.StatusCode)
	}
	var out struct {
		AccessToken string `json:"access_token"`
		ExpiresIn   int    `json:"expires_in"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, maxBody)).Decode(&out); err != nil || out.AccessToken == "" {
		return "", errors.New("realm token: unreadable answer")
	}
	life := time.Duration(out.ExpiresIn)*time.Second - tokenMargin
	c.tok = out.AccessToken
	c.expires = c.now().Add(max(life, 0))
	return c.tok, nil
}

// scrub keeps a transport error's text, which never holds a header.
func scrub(err error) error {
	var ue *url.Error
	if errors.As(err, &ue) {
		return ue.Err
	}
	return err
}

// status asks GET <admin base>/users/<sub> and returns the status code.
func (c *Client) status(ctx context.Context, sub string) (int, error) {
	tok, err := c.accessToken(ctx)
	if err != nil {
		return 0, err
	}
	ctx, cancel := context.WithTimeout(ctx, requestTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.adminBase+"/users/"+url.PathEscape(sub), nil)
	if err != nil {
		return 0, errors.New("realm user: bad request")
	}
	req.Header.Set("Authorization", "Bearer "+tok)
	req.Header.Set("Accept", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return 0, fmt.Errorf("realm user: %w", scrub(err))
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, maxBody))
	return resp.StatusCode, nil
}

// Exists reports whether the realm has the user: 200 yes (a disabled user
// too), 404 no, anything else an error.
func (c *Client) Exists(ctx context.Context, sub string) (bool, error) {
	if !directory.ValidKey(sub) {
		return false, fmt.Errorf("realm user: not a valid sub")
	}
	code, err := c.status(ctx, sub)
	if err != nil {
		return false, err
	}
	switch code {
	case http.StatusOK:
		return true, nil
	case http.StatusNotFound:
		return false, nil
	}
	return false, fmt.Errorf("realm user: status %d", code)
}

// Self proves the read right: the service account's own user must be
// readable.
func (c *Client) Self(ctx context.Context) error {
	tok, err := c.accessToken(ctx)
	if err != nil {
		return err
	}
	// The token came straight from the token endpoint over TLS, so its sub is
	// read without verifying it: it only names the user to read back.
	var claims jwt.RegisteredClaims
	if _, _, err := jwt.NewParser().ParseUnverified(tok, &claims); err != nil || claims.Subject == "" {
		return errors.New("realm self: the token has no sub")
	}
	exists, err := c.Exists(ctx, claims.Subject)
	if err != nil {
		return err
	}
	if !exists {
		return errors.New("realm self: the service account's user is not found")
	}
	return nil
}
