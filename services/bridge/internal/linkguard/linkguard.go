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

// cursor is a text being scanned: its runes and where `]` can end a label.
type cursor struct {
	r   []rune
	i   int
	esc []int // positions of a `]` after a backslash
	// next[j] is where a label from j stops: the first line break or `]`
	// without a backslash before it, len(r) for none
	next []int
}

func newCursor(r []rune) *cursor {
	c := &cursor{r: r, next: make([]int, len(r)+1)}
	c.next[len(r)] = len(r)
	for i := len(r) - 1; i >= 0; i-- {
		c.next[i] = c.next[i+1]
		if r[i] == '\n' || r[i] == ']' && (i == 0 || r[i-1] != '\\') {
			c.next[i] = i
		}
	}
	for i, ch := range r {
		if ch == ']' && i > 0 && r[i-1] == '\\' {
			c.esc = append(c.esc, i)
		}
	}
	return c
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
		fence := strings.Repeat("`", n)
		if k := strings.Index(string(r[i+n:]), fence); k >= 0 {
			return n + len([]rune(string(r[i+n:])[:k])) + n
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
// label, the last one that makes a link wins, as the regular expression's
// backtracking does.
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
	ends := c.ends(ls, stop)
	for k := len(ends) - 1; k >= 0; k-- {
		if end, dest, ok := destination(r, ends[k]+1); ok {
			return link{n: end - c.i, raw: string(r[c.i:end]), label: string(r[ls:ends[k]]), dest: dest}, true
		}
	}
	return link{}, false
}

// ends are the places in [ls, stop] where `]` can end a label: the `]` after a
// backslash (inside the span) and the first `]` after none (at stop).
func (c *cursor) ends(ls, stop int) []int {
	i := sort.SearchInts(c.esc, ls)
	var ends []int
	for ; i < len(c.esc) && c.esc[i] < stop; i++ {
		ends = append(ends, c.esc[i])
	}
	if stop < len(c.r) && c.r[stop] == ']' {
		ends = append(ends, stop)
	}
	return ends
}

// destination reads what follows a label's `]` at p: `(`, blanks, the
// destination, an optional title, blanks, `)`. It gives the end of the link and
// the destination without angle brackets.
func destination(r []rune, p int) (int, string, bool) {
	if p >= len(r) || r[p] != '(' {
		return 0, "", false
	}
	p = skipSpace(r, p+1)
	if end, dest, ok := angleDest(r, p); ok {
		return end, dest, true
	}
	k := p
	for k < len(r) && !isSpace(r[k]) && r[k] != ')' {
		k++
	}
	if k == p {
		return 0, "", false
	}
	end, ok := closing(r, k)
	dest := r[p:k]
	if len(dest) >= 2 && dest[0] == '<' && dest[len(dest)-1] == '>' {
		// links.py's _dest drops the angle brackets only as a pair
		dest = dest[1 : len(dest)-1]
	}
	return end, string(dest), ok
}

// angleDest reads `<…>` at p (no angle bracket or line break inside) and what
// closes the link after it.
func angleDest(r []rune, p int) (int, string, bool) {
	if p >= len(r) || r[p] != '<' {
		return 0, "", false
	}
	k := p + 1
	for k < len(r) && r[k] != '<' && r[k] != '>' && r[k] != '\n' {
		k++
	}
	if k >= len(r) || r[k] != '>' {
		return 0, "", false
	}
	end, ok := closing(r, k+1)
	return end, string(r[p+1 : k]), ok
}

func skipSpace(r []rune, p int) int {
	for p < len(r) && isSpace(r[p]) {
		p++
	}
	return p
}

// closing reads an optional title and the `)` after a destination.
func closing(r []rune, p int) (int, bool) {
	if k := skipSpace(r, p); k > p {
		if t := title(r, k); t > k {
			if e := skipSpace(r, t); e < len(r) && r[e] == ')' {
				return e + 1, true
			}
		}
	}
	if k := skipSpace(r, p); k < len(r) && r[k] == ')' {
		return k + 1, true
	}
	return 0, false
}

// title is the end of a title at p, "…", '…' or (…) without a line break (and
// for the last, without a parenthesis); p when there is none.
func title(r []rune, p int) int {
	if p >= len(r) {
		return p
	}
	shut, ok := map[rune]rune{'"': '"', '\'': '\'', '(': ')'}[r[p]]
	if !ok {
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
