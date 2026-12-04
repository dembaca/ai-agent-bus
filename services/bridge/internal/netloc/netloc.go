// Package netloc says where a network host is, and how a token-bearing
// client treats a redirect: a leaf the config, the WebSocket reader, the
// REST client and the registrar's Mattermost adapter share, so all refuse
// the same plain-http URLs and follow no redirect. It also holds the console
// address rule of the channel header's link (ConsoleOrigin).
package netloc

import (
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"regexp"
	"strconv"
	"strings"
)

// NoRedirect is an http.Client's CheckRedirect that keeps a redirect from
// being followed: Mattermost's API does not redirect, and Go's client
// resends the Authorization header to a redirect on the same host, so a
// 30x from https to http would carry the token in clear text (#131). The
// 30x comes back as the response, which the caller reports as the status
// it is.
func NoRedirect(*http.Request, []*http.Request) error {
	return http.ErrUseLastResponse
}

// Loopback says whether host (a URL's Hostname) never leaves the
// machine: a loopback address, or the name localhost, which is trusted
// by name (RFC 6761 reserves it for loopback). Any other name that
// merely resolves to a loopback address does not count, since its
// resolution is not this check's to trust.
func Loopback(host string) bool {
	if strings.EqualFold(host, "localhost") {
		return true
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}

// ConsoleURLMax is the longest console address the channel header's link takes.
const ConsoleURLMax = 200

// consoleRE is the console address rule of the channel header's link (RT-6.6
// step 7, #541), the same as the MCP server's served.console_origin (both pinned
// by internal/header/testdata/console_urls.json): http(s), an ASCII host name of
// letters, digits and hyphens (no empty label, no trailing dot) or an IPv6
// literal, an optional port, the path empty or "/". Nothing else: no user, query,
// fragment, percent sign, blank, quote, backslash, pipe, backtick, parenthesis,
// angle bracket or bracket outside the IPv6 literal.
var consoleRE = regexp.MustCompile(`^(https?)://(\[[0-9A-Fa-f:.]+\]|` + label + `(?:\.` + label + `)*)(?::([0-9]{1,5}))?/?$`)

const label = `[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?`

// consoleLoopback are the hosts an http:// console address may name.
var consoleLoopback = map[string]bool{"localhost": true, "127.0.0.1": true, "[::1]": true}

// ConsoleOrigin is the console's origin, `<scheme>://<host>[:<port>]` with the
// host lowercased, when raw keeps the rule (consoleRE; http:// only to
// 127.0.0.1, [::1] or localhost); else an error that does not repeat raw (it
// may hold a password).
func ConsoleOrigin(raw string) (string, error) {
	if len(raw) > ConsoleURLMax {
		return "", fmt.Errorf("longer than %d characters", ConsoleURLMax)
	}
	m := consoleRE.FindStringSubmatch(raw)
	if m == nil {
		return "", errors.New("not an absolute http(s) address of a host with nothing after it but an optional port " +
			"and \"/\" (no user, path, query, fragment, blank, percent sign, quote or bracket)")
	}
	scheme, host, port := m[1], strings.ToLower(m[2]), m[3]
	if strings.HasPrefix(host, "[") {
		addr, err := netip.ParseAddr(host[1 : len(host)-1])
		if err != nil || !addr.Is6() {
			return "", errors.New("the host in brackets is no IPv6 address")
		}
	}
	if port != "" {
		if n, err := strconv.Atoi(port); err != nil || n < 1 || n > 65535 {
			return "", errors.New("the port is not between 1 and 65535")
		}
	}
	if scheme == "http" && !consoleLoopback[host] {
		return "", errors.New("http:// only to 127.0.0.1, [::1] or localhost; use https://")
	}
	out := scheme + "://" + host
	if port != "" {
		out += ":" + port
	}
	return out, nil
}
