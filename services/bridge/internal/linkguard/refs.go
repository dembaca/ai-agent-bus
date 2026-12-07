package linkguard

import (
	"strings"
	"unicode"
)

// refs writes out a reference link whose definition makes it odd: at its usage,
// as an odd inline link is; the definition line stays (links.py _refs).
func refs(text string) string {
	defs := definitions(text)
	if len(defs) == 0 {
		return text
	}
	r := []rune(text)
	var out strings.Builder
	for i := 0; i < len(r); {
		n, rep := refAt(r, i, defs)
		if n == 0 {
			out.WriteRune(r[i])
			i++
			continue
		}
		out.WriteString(rep)
		i += n
	}
	return out.String()
}

// refAt is the token at i of the pass over reference links: code, left as it
// is, or a usage `[text][ref]`, `[text][]`, `[text]` (not before `(` or `:`)
// with the label of an odd definition.
func refAt(r []rune, i int, defs map[string]string) (int, string) {
	switch r[i] {
	case '`':
		if n := codeLen(r, i); n > 0 {
			return n, string(r[i : i+n])
		}
	case '!', '[':
		return usage(r, i, defs)
	}
	return 0, ""
}

func usage(r []rune, i int, defs map[string]string) (int, string) {
	p := i
	if r[p] == '!' {
		p++
	}
	text, end, ok := bracket(r, p)
	if !ok {
		return 0, ""
	}
	ref, refEnd := "", end
	if t, e, ok := bracket(r, end); ok && notFollowed(r, e) {
		ref, refEnd = t, e
	} else if !notFollowed(r, end) {
		return 0, ""
	}
	if ref == "" {
		ref = text
	}
	if url, found := defs[norm(ref)]; found && odd(text, url) {
		return refEnd - i, writtenOut(text, url)
	}
	return refEnd - i, string(r[i:refEnd])
}

func notFollowed(r []rune, p int) bool { return p >= len(r) || r[p] != '(' && r[p] != ':' }

// bracket reads `[text]` at p: text holds no bracket unescaped and no line
// break (a backslash takes the next character). It gives the text and the end.
func bracket(r []rune, p int) (string, int, bool) {
	if p >= len(r) || r[p] != '[' {
		return "", 0, false
	}
	for k := p + 1; k < len(r); k++ {
		switch r[k] {
		case '\\':
			k++
		case ']':
			return string(r[p+1 : k]), k + 1, true
		case '[', '\n':
			return "", 0, false
		}
	}
	return "", 0, false
}

// norm is a reference label as CommonMark matches it: blanks folded, case
// folded (simple folding, `ß` as `ss`).
func norm(ref string) string {
	var b strings.Builder
	for i, f := range strings.FieldsFunc(ref, isSpace) {
		if i > 0 {
			b.WriteByte(' ')
		}
		for _, c := range f {
			if c == 'ß' {
				b.WriteString("ss")
				continue
			}
			b.WriteRune(fold(c))
		}
	}
	return b.String()
}

func fold(c rune) rune {
	least := c
	for f := unicode.SimpleFold(c); f != c; f = unicode.SimpleFold(f) {
		least = min(least, f)
	}
	return least
}

// definitions are the `[ref]: url` lines outside fences, by normalised label;
// the first of a label counts.
func definitions(text string) map[string]string {
	defs := map[string]string{}
	for _, line := range strings.Split(unfenced(text), "\n") {
		if ref, url, ok := definition(line); ok {
			if _, seen := defs[norm(ref)]; !seen {
				defs[norm(ref)] = url
			}
		}
	}
	return defs
}

// unfenced is the text without its fences, each from three backticks to as many.
func unfenced(text string) string {
	if !strings.Contains(text, "```") {
		return text
	}
	r := []rune(text)
	var out strings.Builder
	for i := 0; i < len(r); {
		if r[i] == '`' {
			if n := codeLen(r, i); n > 0 && r[i+1] == '`' && r[i+2] == '`' {
				i += n
				continue
			}
		}
		out.WriteRune(r[i])
		i++
	}
	return out.String()
}

// definition reads a line `   [ref]: <url> "title"`: up to three spaces, a
// label, a colon, the destination (in angle brackets or up to a blank), an
// optional title, nothing else.
func definition(line string) (string, string, bool) {
	r := []rune(line)
	ref, p, ok := defLabel(r)
	if !ok {
		return "", "", false
	}
	for p < len(r) && (r[p] == ' ' || r[p] == '\t') {
		p++
	}
	if url, ok := defAngle(r, p); ok {
		return ref, url, true
	}
	q := p
	for q < len(r) && !isSpace(r[q]) {
		q++
	}
	if q > p && defTail(r, q) {
		return ref, string(r[p:q]), true
	}
	return "", "", false
}

// defLabel reads the start of a definition, `   [ref]:`, and gives the label
// and where the rest begins.
func defLabel(r []rune) (string, int, bool) {
	p := 0
	for p < len(r) && p < 3 && r[p] == ' ' {
		p++
	}
	if p >= len(r) || r[p] != '[' {
		return "", 0, false
	}
	k := p + 1
	for k < len(r) && r[k] != ']' {
		k++
	}
	if k == p+1 || k+1 >= len(r) || r[k+1] != ':' {
		return "", 0, false
	}
	return string(r[p+1 : k]), k + 2, true
}

// defAngle reads `<url>` at p when only a title or nothing follows.
func defAngle(r []rune, p int) (string, bool) {
	if p >= len(r) || r[p] != '<' {
		return "", false
	}
	q := p + 1
	for q < len(r) && r[q] != '<' && r[q] != '>' {
		q++
	}
	if q < len(r) && r[q] == '>' && defTail(r, q+1) {
		return string(r[p+1 : q]), true
	}
	return "", false
}

// defTail is what may follow a definition's destination: blanks, or blanks and
// a title and blanks.
func defTail(r []rune, p int) bool {
	blank := func(p int) int {
		for p < len(r) && (r[p] == ' ' || r[p] == '\t') {
			p++
		}
		return p
	}
	k := blank(p)
	if k >= len(r) {
		return true
	}
	if k == p {
		return false
	}
	t := title(r, k)
	return t > k && blank(t) >= len(r)
}
