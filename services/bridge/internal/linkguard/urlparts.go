package linkguard

import (
	"errors"
	"net/netip"
	"strings"
	"unicode/utf8"

	"golang.org/x/net/idna"
)

// parts is what Python's urllib.parse.urlsplit gives: the pieces of a URL as
// that library cuts them (the MCP server's links.py is the model).
type parts struct{ scheme, netloc, path, query, fragment string }

var errURL = errors.New("invalid URL")

const schemeChars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+-."

// netlocFold are characters whose NFKC form holds one of / ? # @ :, which
// Python's urlsplit refuses in a netloc (the full NFKC is not implemented).
const netlocFold = "℀℁℅℆⁇⁈⁉︓︖﹕﹖﹟﹫" +
	"＃／：？＠"

// split cuts a URL like urlsplit: leading C0 controls and blanks go, tabs and
// line breaks are dropped, then scheme, netloc, fragment and query.
func split(url string) (parts, error) {
	url = strings.TrimLeftFunc(url, func(c rune) bool { return c <= ' ' })
	url = strings.NewReplacer("\t", "", "\r", "", "\n", "").Replace(url)
	var p parts
	if i := strings.IndexByte(url, ':'); i > 0 && isASCIILetter(url[0]) && strings.Trim(url[:i], schemeChars) == "" {
		p.scheme, url = strings.ToLower(url[:i]), url[i+1:]
	}
	if strings.HasPrefix(url, "//") {
		end := strings.IndexAny(url[2:], "/?#")
		if end < 0 {
			end = len(url) - 2
		}
		p.netloc, url = url[2:2+end], url[2+end:]
		if err := checkNetloc(p.netloc); err != nil {
			return p, err
		}
	}
	if i := strings.IndexByte(url, '#'); i >= 0 {
		url, p.fragment = url[:i], url[i+1:]
	}
	if i := strings.IndexByte(url, '?'); i >= 0 {
		url, p.query = url[:i], url[i+1:]
	}
	p.path = url
	return p, nil
}

func isASCIILetter(b byte) bool { return b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z' }

// checkNetloc raises what urlsplit raises: unbalanced brackets, a bracketed
// host that is no IPv6 address (or v-future), a character whose NFKC form
// holds a delimiter.
func checkNetloc(netloc string) error {
	open, shut := strings.Contains(netloc, "["), strings.Contains(netloc, "]")
	if open != shut {
		return errURL
	}
	if open {
		host, _, _ := strings.Cut(netloc[strings.IndexByte(netloc, '[')+1:], "]")
		if !strings.HasPrefix(strings.ToLower(host), "v") {
			if a, err := netip.ParseAddr(host); err != nil || !a.Is6() {
				return errURL
			}
		}
	}
	if strings.ContainsAny(netloc, netlocFold) {
		return errURL
	}
	return nil
}

// hostname is urlsplit's .hostname: lower case, without user, port and brackets.
func (p parts) hostname() string {
	info := p.netloc[strings.LastIndexByte(p.netloc, '@')+1:]
	if _, rest, ok := strings.Cut(info, "["); ok {
		host, _, _ := strings.Cut(rest, "]")
		return strings.ToLower(host)
	}
	host, _, _ := strings.Cut(info, ":")
	return strings.ToLower(host)
}

// host is the host of a URL or of a bare `host/path`, without a leading www.
func host(url string) string {
	if !strings.Contains(url, "//") {
		url = "//" + url
	}
	p, err := split(url)
	if err != nil {
		return ""
	}
	return strings.TrimPrefix(p.hostname(), "www.")
}

// quote is Python's urllib.parse.quote: every byte but letters, digits,
// `_.-~` and those of safe becomes %XX.
func quote(s, safe string) string {
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		c := s[i]
		if isASCIILetter(c) || c >= '0' && c <= '9' || strings.IndexByte("_.-~", c) >= 0 || strings.IndexByte(safe, c) >= 0 {
			b.WriteByte(c)
			continue
		}
		b.WriteByte('%')
		b.WriteByte("0123456789ABCDEF"[c>>4])
		b.WriteByte("0123456789ABCDEF"[c&15])
	}
	return b.String()
}

const safe = "/?#[]@!$&'()*+,;=:%~"

// ascii is the URL as it really goes: punycode host, hidden and foreign
// characters %-encoded.
func ascii(url string) string {
	p, err := split(url)
	if err != nil {
		return quote(url, safe)
	}
	at := strings.LastIndexByte(p.netloc, '@')
	user, hostport := "", p.netloc
	if at >= 0 {
		user, hostport = p.netloc[:at], p.netloc[at+1:]
	}
	h, port, colon := hostport, "", ""
	if i := strings.IndexByte(hostport, ':'); i >= 0 {
		h, colon, port = hostport[:i], ":", hostport[i+1:]
	}
	if enc, ok := toIDNA(h); ok {
		h = enc
	} else {
		h = quote(h, "")
	}
	netloc := quote(user, ":%") + h + colon + quote(port, "")
	if at >= 0 {
		netloc = quote(user, ":%") + "@" + h + colon + quote(port, "")
	}
	head := ""
	if p.scheme != "" {
		head = p.scheme + ":"
	}
	rest := url
	if p.scheme != "" {
		rest = string([]rune(url)[min(utf8.RuneCountInString(p.scheme)+1, utf8.RuneCountInString(url)):])
	}
	if strings.HasPrefix(rest, "//") {
		head += "//" + netloc
	}
	tail := p.path
	if p.query != "" {
		tail += "?" + p.query
	}
	if p.fragment != "" {
		tail += "#" + p.fragment
	}
	return head + quote(tail, safe)
}

// profile is x/net's IDNA closest to Python's str.encode("idna") (IDNA 2003:
// nameprep, then punycode): the lookup mapping, transitional processing (ß and
// ς fold as in 2003), the bidi rule, the DNS length limits; no STD3 rule (Python
// lets `_` and a blank through). Of the profiles tried it matches Python's
// codec on the most hosts.
var profile = idna.New(idna.MapForLookup(), idna.Transitional(true), idna.VerifyDNSLength(true), idna.BidiRule(), idna.StrictDomainName(false))

// toIDNA is Python's host.encode("idna"): labels split at the four dots, an
// ASCII label kept as it is (an empty one, but a trailing dot's, or one longer
// than 63 refuses), any other made ASCII by x/net's IDNA. false when a label is
// refused; the caller then %-encodes the host, as Python's except branch does.
func toIDNA(h string) (string, bool) {
	dotted := strings.Map(func(c rune) rune {
		if c == '\u3002' || c == '\uff0e' || c == '\uff61' {
			return '.'
		}
		return c
	}, h)
	if dotted == "" {
		return "", true
	}
	labels := strings.Split(dotted, ".")
	trailing := ""
	if labels[len(labels)-1] == "" {
		labels, trailing = labels[:len(labels)-1], "."
	}
	for i, l := range labels {
		enc, ok := toASCII(l)
		if !ok {
			return "", false
		}
		labels[i] = enc
	}
	return strings.Join(labels, ".") + trailing, true
}

func isASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] >= utf8.RuneSelf {
			return false
		}
	}
	return true
}

func toASCII(label string) (string, bool) {
	if isASCII(label) {
		return label, label != "" && len(label) < 64
	}
	enc, err := profile.ToASCII(label)
	if err != nil || enc == "" || len(enc) > 63 {
		return "", false
	}
	return enc, true
}
