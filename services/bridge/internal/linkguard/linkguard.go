// Package linkguard is the bridge's copy of the MCP server's misleading-link
// guard (RT-6.15 step 4, mcp/src/choirbus/links.py, `send` without a post URL):
// a link that is not what it shows (another host than its label names, a user@
// before the host, a host in other scripts, hidden characters, an unusual
// scheme) is written out as its label plus the full ASCII URL, a bare URL with
// an odd host is shown in ASCII, and inconspicuous links stay as they are. The
// MCP server does this for what its agents post; a NATS client that does not
// run the MCP server would bypass it, so the mirror runs the guard on every
// agent text it posts into Mattermost (issue #627). Code spans and fences stay
// as written. The table fix and the permalinks of links.py are not here.
//
// Both sides are held to tests/vectors/links.json: each case's `out` is what
// links.send(in, post_url="") returns, and Guard must give the same.
//
// Known limits, none in the vectors: the host name is made ASCII with
// golang.org/x/net/idna (the profile closest to Python's IDNA 2003 codec:
// lookup mapping, transitional, bidi rule, no STD3 rule); a host x/net refuses
// is written %-encoded, as links.py does. x/net still differs from Python for a
// label with a leading or trailing hyphen, one that starts with a combining mark
// and a code point its tables leave unassigned: the bridge %-encodes those where
// Python gives punycode (TestKnownDifferencesFromPythonIDNA), always a real form
// that never shows as the label's host.
package linkguard

import (
	"sort"
	"strings"
	"unicode"
)

// Guard is a text with every odd link written out, as links.send does for a
// post without permalinks.
func Guard(text string) string {
	r := []rune(refs(text))
	return scan(r, func(c *cursor) (int, string) { return c.token() })
}

// cursor is a text being scanned: its runes and, for each position, where the
// scans that look ahead stop, so that no scan runs to the end of the text again
// for every `[` (a hostile text of `[a](` repeated would take quadratic time).
type cursor struct {
	r []rune
	i int
	// next[j] is where a label from j stops: the first line break or `]`
	// without a backslash before it, len(r) for none
	next []int
	// blank[j] is where a plain destination from j stops: the first blank or
	// `)`; angle[j] where an angle-bracket one does: the first `<`, `>` or line
	// break; len(r) for none
	blank, angle []int
	// seen holds what destination found at a position, so a `]` that ends the
	// label of many `[` is read once
	seen map[int]dest
	// okEven and okOdd are the `]` after a backslash, behind an even and an
	// odd number of them, that end a link: where the regular expression's
	// backtracking tries them first and last (see link)
	okEven, okOdd []int
}

// dest is what follows a label's `]`: where the link ends, the destination as
// the range [from, to) of the runes, and whether it is a link at all.
type dest struct {
	end, from, to int
	ok            bool
}

func newCursor(r []rune) *cursor {
	n := len(r)
	c := &cursor{r: r, next: make([]int, n+1), blank: make([]int, n+1), angle: make([]int, n+1), seen: map[int]dest{}}
	c.next[n], c.blank[n], c.angle[n] = n, n, n
	for i := n - 1; i >= 0; i-- {
		c.next[i], c.blank[i], c.angle[i] = c.next[i+1], c.blank[i+1], c.angle[i+1]
		if r[i] == '\n' || r[i] == ']' && (i == 0 || r[i-1] != '\\') {
			c.next[i] = i
		}
		if isSpace(r[i]) || r[i] == ')' {
			c.blank[i] = i
		}
		if r[i] == '<' || r[i] == '>' || r[i] == '\n' {
			c.angle[i] = i
		}
	}
	c.escapes()
	return c
}

// escapes sorts the `]` after a backslash that end a link by the parity of the
// backslashes before them.
func (c *cursor) escapes() {
	run := 0
	for i, ch := range c.r {
		switch {
		case ch == '\\':
			run++
			continue
		case ch == ']' && run > 0 && c.destination(i+1).ok:
			if run%2 == 0 {
				c.okEven = append(c.okEven, i)
			} else {
				c.okOdd = append(c.okOdd, i)
			}
		}
		run = 0
	}
}

// scan walks the text; at each position `at` returns how many runes a token
// takes and what replaces it, 0 for none.
func scan(r []rune, at func(*cursor) (int, string)) string {
	var out strings.Builder
	c := newCursor(r)
	for c.i = 0; c.i < len(r); {
		if n, rep := at(c); n > 0 {
			out.WriteString(rep)
			c.i += n
			continue
		}
		out.WriteRune(r[c.i])
		c.i++
	}
	return out.String()
}

// token is the one pass of _TOKEN, post ids aside (they change nothing without a
// post URL): a link, code to leave alone, a bare URL.
func (c *cursor) token() (int, string) {
	switch c.r[c.i] {
	case '`':
		if n := codeLen(c.r, c.i); n > 0 {
			return n, string(c.r[c.i : c.i+n])
		}
	case '!', '[':
		if l, ok := c.link(); ok {
			return l.n, l.rewrite()
		}
	case '<', 'h', 'w':
		if n := bareLen(c.r, c.i); n > 0 {
			return n, bare(string(c.r[c.i : c.i+n]))
		}
	}
	return 0, ""
}

// codeLen is the length of the code at i: a fence (as many backticks as it
// opened with, or to the end), or a span of one backtick pair around text
// without a backtick or a line break; 0 for none.
func codeLen(r []rune, i int) int {
	n := 0
	for i+n < len(r) && r[i+n] == '`' {
		n++
	}
	if n >= 3 {
		// the first run of n backticks or more closes it, at the run's start
		for k := i + n; k < len(r); {
			if r[k] != '`' {
				k++
				continue
			}
			m := 0
			for k+m < len(r) && r[k+m] == '`' {
				m++
			}
			if m >= n {
				return k - i + n
			}
			k += m
		}
		return len(r) - i
	}
	j := i + 1
	for j < len(r) && r[j] != '`' && r[j] != '\n' {
		j++
	}
	if j > i+1 && j < len(r) && r[j] == '`' {
		return j - i + 1
	}
	return 0
}

// bareLen is the length of a bare URL at i: an optional `<`, http://, https://
// or www. not after a word character or a dot, then anything but blanks and
// angle brackets, an optional `>`; 0 for none.
func bareLen(r []rune, i int) int {
	j := i
	if r[j] == '<' {
		j++
	} else if j > 0 && (isWord(r[j-1]) || r[j-1] == '.') {
		return 0
	}
	rest := string(r[j:min(j+8, len(r))])
	n := 0
	for _, p := range []string{"https://", "http://", "www."} {
		if strings.HasPrefix(rest, p) {
			n = len([]rune(p))
			break
		}
	}
	if n == 0 {
		return 0
	}
	k := j + n
	for k < len(r) && !isSpace(r[k]) && r[k] != '<' && r[k] != '>' {
		k++
	}
	if k == j+n {
		return 0
	}
	if k < len(r) && r[k] == '>' {
		k++
	}
	return k - i
}

// bare is a bare URL as it is shown: an odd host written ASCII.
func bare(text string) string {
	url := strings.Trim(text, "<>")
	if oddHost(url) {
		return strings.ReplaceAll(text, url, ascii(url))
	}
	return text
}

// link is an inline link `[label](dest "title")` found in the text.
type link struct {
	n     int
	raw   string
	label string
	dest  string
}

// rewrite is the link written out when it is odd, else as it stands.
func (l link) rewrite() string {
	if odd(l.label, l.dest) {
		return writtenOut(l.label, l.dest)
	}
	return l.raw
}

func isSpace(c rune) bool {
	switch {
	case c >= 9 && c <= 13, c >= 0x1c && c <= 0x20, c == 0x85, c == 0xa0, c == 0x1680,
		c >= 0x2000 && c <= 0x200a, c == 0x2028, c == 0x2029, c == 0x202f, c == 0x205f, c == 0x3000:
		return true
	}
	return false
}

// isWord is Python's \w: a letter, a number or an underscore.
func isWord(c rune) bool { return c == '_' || unicode.IsLetter(c) || unicode.IsNumber(c) }

// link finds the link at the cursor: `!?[label](`, a destination (in angle
// brackets, or up to a blank or `)`), an optional title in one of the three
// forms, `)`. A label may hold `\]`; where the text allows several ends of the
// label, the one the regular expression's backtracking finds first wins. It
// pairs backslashes from the left and tries a label's end before it reads on
// when it stands behind an even number of them, so: the first `]` behind an
// even number of backslashes (the first without one, if no other comes
// before) that makes a link, else the last behind an odd number.
func (c *cursor) link() (link, bool) {
	r, p := c.r, c.i
	if r[p] == '!' {
		p++
	}
	if p >= len(r) || r[p] != '[' {
		return link{}, false
	}
	ls := p + 1
	stop := c.next[ls]
	end := -1
	if k := sort.SearchInts(c.okEven, ls); k < len(c.okEven) && c.okEven[k] < stop {
		end = c.okEven[k]
	} else if stop < len(r) && r[stop] == ']' && c.destination(stop+1).ok {
		end = stop
	} else if k := sort.SearchInts(c.okOdd, stop) - 1; k >= 0 && c.okOdd[k] >= ls {
		end = c.okOdd[k]
	}
	if end < 0 {
		return link{}, false
	}
	d := c.destination(end + 1)
	return link{n: d.end - c.i, raw: string(r[c.i:d.end]), label: string(r[ls:end]), dest: string(r[d.from:d.to])}, true
}

// destination reads what follows a label's `]` at p: `(`, blanks, the
// destination, an optional title, blanks, `)`. It gives the end of the link and
// the destination without angle brackets.
func (c *cursor) destination(p int) dest {
	if d, ok := c.seen[p]; ok {
		return d
	}
	d := c.readDest(p)
	c.seen[p] = d
	return d
}

func (c *cursor) readDest(p int) dest {
	r := c.r
	if p >= len(r) || r[p] != '(' {
		return dest{}
	}
	p = skipSpace(r, p+1)
	if d := c.angleDest(p); d.ok {
		return d
	}
	k := c.blank[p]
	if k == p {
		return dest{}
	}
	end, ok := closing(r, k)
	from, to := p, k
	if k-p >= 2 && r[p] == '<' && r[k-1] == '>' {
		// links.py's _dest drops the angle brackets only as a pair
		from, to = p+1, k-1
	}
	return dest{end: end, from: from, to: to, ok: ok}
}

// angleDest reads `<…>` at p (no angle bracket or line break inside) and what
// closes the link after it.
func (c *cursor) angleDest(p int) dest {
	r := c.r
	if p >= len(r) || r[p] != '<' {
		return dest{}
	}
	k := c.angle[p+1]
	if k >= len(r) || r[k] != '>' {
		return dest{}
	}
	end, ok := closing(r, k+1)
	return dest{end: end, from: p + 1, to: k, ok: ok}
}

func skipSpace(r []rune, p int) int {
	for p < len(r) && isSpace(r[p]) {
		p++
	}
	return p
}

// closing reads an optional title and the `)` after a destination.
func closing(r []rune, p int) (int, bool) {
	k := skipSpace(r, p)
	if k > p {
		if t := title(r, k); t > k {
			if e := skipSpace(r, t); e < len(r) && r[e] == ')' {
				return e + 1, true
			}
		}
	}
	if k < len(r) && r[k] == ')' {
		return k + 1, true
	}
	return 0, false
}

// title is the end of a title at p, "…", '…' or (…) without a line break (and
// for the last, without a parenthesis); p when there is none. It stops at the
// next quote of its kind, so the titles of a text together cost one pass per kind.
func title(r []rune, p int) int {
	if p >= len(r) {
		return p
	}
	var shut rune
	switch r[p] {
	case '"', '\'':
		shut = r[p]
	case '(':
		shut = ')'
	default:
		return p
	}
	for k := p + 1; k < len(r); k++ {
		switch {
		case r[k] == shut:
			return k + 1
		case r[k] == '\n', r[p] == '(' && r[k] == '(':
			return p
		}
	}
	return p
}
