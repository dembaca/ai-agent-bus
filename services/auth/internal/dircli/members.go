package dircli

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
)

// membersPatch is the members change the API takes (RT-6.40 step 5). The
// names' keys are left out when there are none, so a call by --sub alone is
// the body an older service takes.
type membersPatch struct {
	Add         []string `json:"add"`
	Remove      []string `json:"remove"`
	AddNames    []string `json:"add_names,omitempty"`
	RemoveNames []string `json:"remove_names,omitempty"`
}

type nameSub struct {
	Name string `json:"name"`
	Sub  string `json:"sub"`
}

// members runs `members add|rm <channel> <name>... [--sub <sub>...]` over the
// revision just read and prints each name with the `sub` it resolved to.
func (c *cli) members(pos []string) error {
	names, subs, err := memberWords(pos[3:])
	if err != nil {
		return err
	}
	path := "/v1/directory/channels/" + esc(pos[2])
	cur, _, err := c.read(path)
	if err != nil {
		return err
	}
	adding := pos[1] == "add"
	b := membersPatch{Add: []string{}, Remove: []string{}}
	if adding {
		b.Add, b.AddNames = nonNil(subs), names
	} else {
		b.Remove, b.RemoveNames = nonNil(subs), names
	}
	r, err := c.call("PATCH", path+"/members", map[string]string{"If-Match": cur.etag}, b)
	if err != nil {
		if r.status == http.StatusUnprocessableEntity {
			if e := refusedNames(r.body, adding); e != nil {
				return e
			}
		}
		return err
	}
	if err := c.printChannel(r); err != nil || c.s.json {
		return err
	}
	var got struct {
		Added   []nameSub `json:"added_names"`
		Removed []nameSub `json:"removed_names"`
	}
	_ = json.Unmarshal(r.body, &got) // printChannel read it already
	verb := "removed"
	if adding {
		verb = "added"
	}
	for _, ns := range append(got.Added, got.Removed...) {
		fmt.Fprintf(c.out, "%s %s → %s\n", verb, clean(ns.Name), clean(ns.Sub))
	}
	for _, s := range subs {
		fmt.Fprintf(c.out, "%s %s\n", verb, clean(s))
	}
	return nil
}

func nonNil(ss []string) []string {
	if ss == nil {
		return []string{}
	}
	return ss
}

// refusedNames turns the service's 422 into one line per refused name; a
// name no account holds gets the hint to add by Keycloak id. nil when the
// answer lists none.
func refusedNames(body []byte, adding bool) error {
	var e struct {
		Refused []struct {
			Code   string `json:"code"`
			Reason string `json:"reason"`
		} `json:"refused"`
	}
	if json.Unmarshal(body, &e) != nil || len(e.Refused) == 0 {
		return nil
	}
	lines := []string{"names refused, nothing changed (HTTP 422):"}
	for _, no := range e.Refused {
		line := "  " + clean(no.Reason)
		if adding && no.Code == "no_account" {
			line += "; to add by Keycloak id, use --sub"
		}
		lines = append(lines, line)
	}
	return errors.New(strings.Join(lines, "\n"))
}
