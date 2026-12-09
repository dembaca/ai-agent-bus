package admin

import (
	"context"
	"net/http"
	"slices"
	"strconv"
	"strings"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// maxNamesPerCall bounds the usernames one members call names, add_names and
// remove_names together, checked before any lookup, so that one call cannot
// walk the account index (RT-6.40 step 5).
const maxNamesPerCall = 100

// membersBody is a members change: Keycloak ids (add, remove) and usernames
// of the chat (add_names, remove_names), which the service resolves; all
// optional, at least one entry in all.
type membersBody struct {
	Add         []string `json:"add"`
	Remove      []string `json:"remove"`
	AddNames    []string `json:"add_names"`
	RemoveNames []string `json:"remove_names"`
}

// nameSub is a username and the `sub` it resolved to.
type nameSub struct {
	Name string `json:"name"`
	Sub  string `json:"sub"`
}

// nameRefusal says why a username was not taken; Code is for clients.
type nameRefusal struct {
	Name   string `json:"name"`
	Code   string `json:"code"`
	Reason string `json:"reason"`
}

// membersReply is the channel after the change, with each username's `sub`,
// so that the owner sees whom a name brought in or took out.
type membersReply struct {
	directory.Channel
	AddedNames   []nameSub `json:"added_names,omitempty"`
	RemovedNames []nameSub `json:"removed_names,omitempty"`
}

// patchMembers is RT-6.40 step 5: only the channel's owner changes its
// members, by `sub` or by username. Names are resolved only after the owner
// and revision checks, all or nothing.
func (h *handler) patchMembers(w http.ResponseWriter, r *http.Request, id token.Identity) {
	name := r.PathValue("name")
	ctx := r.Context()
	cur, have, ok := h.ownedChannel(w, r, id, name)
	if !ok {
		return
	}
	if cur.Retired != nil {
		fail(w, http.StatusConflict, "retired")
		return
	}
	var b membersBody
	if !h.membersRequest(w, r, have, &b) {
		return
	}
	added, removed, refused, err := h.resolveNames(ctx, b, cur.Members)
	if err != nil {
		h.storeError(w, err)
		return
	}
	if len(refused) > 0 {
		h.refuseNames(w, id, name, refused)
		return
	}
	if both := contradictions(b, added, removed); len(both) > 0 {
		fail(w, http.StatusBadRequest, "the call both adds and removes "+strings.Join(both, ", ")+"; nothing changed")
		return
	}
	set := memberSet(cur.Members, b, added, removed)
	if len(set) > directory.MaxMembers {
		fail(w, http.StatusBadRequest, "too many members")
		return
	}
	next := cur
	next.Members = set
	n, err := h.store.PutChannel(ctx, next, have)
	if err != nil {
		h.storeError(w, err)
		return
	}
	h.logWrite(id, "members changed", name, map[string]any{"add": b.Add, "remove": b.Remove,
		"add_names": pairs(added), "remove_names": pairs(removed)})
	w.Header().Set("ETag", etag(n))
	reply(w, http.StatusOK, membersReply{Channel: next, AddedNames: added, RemovedNames: removed})
}

// ownedChannel reads the channel and answers 404 to whoever does not see it
// and 403 to whoever sees it but does not own it.
func (h *handler) ownedChannel(w http.ResponseWriter, r *http.Request, id token.Identity, name string) (directory.Channel, uint64, bool) {
	cur, have, ok, err := h.store.Channel(r.Context(), name)
	switch {
	case err != nil:
		h.storeError(w, err)
	case !ok || !h.sees(id, cur): // a private channel one is not in looks missing, as on GET
		fail(w, http.StatusNotFound, "no such channel")
	case cur.Owner == "" || cur.Owner != id.Subject:
		h.refuse(w, r, http.StatusForbidden, "only the channel's owner keeps its members", "not the channel's owner", &id)
	default:
		return cur, have, true
	}
	return directory.Channel{}, 0, false
}

// membersRequest checks the precondition and reads the body: 428 or 400
// without a usable If-Match, 409 over a stale revision, 400 for nothing to
// change or more names than maxNamesPerCall; before any name is looked up.
func (h *handler) membersRequest(w http.ResponseWriter, r *http.Request, have uint64, b *membersBody) bool {
	ifMatch := r.Header.Get("If-Match")
	if ifMatch == "" {
		fail(w, http.StatusPreconditionRequired, "If-Match required")
		return false
	}
	want, valid := parseRev(ifMatch)
	if !valid {
		fail(w, http.StatusBadRequest, "If-Match must be a revision")
		return false
	}
	if !h.decode(w, r, b) {
		return false
	}
	names := len(b.AddNames) + len(b.RemoveNames)
	switch {
	case want != have:
		fail(w, http.StatusConflict, "stale revision; read again")
	case names+len(b.Add)+len(b.Remove) == 0:
		fail(w, http.StatusBadRequest, "nothing to add or remove")
	case names > maxNamesPerCall:
		fail(w, http.StatusBadRequest, "at most "+strconv.Itoa(maxNamesPerCall)+" names per call")
	default:
		return true
	}
	return false
}

// resolveNames resolves every username of the call, each once, and collects
// the refusals of all of them (RT-6.40 step 5).
func (h *handler) resolveNames(ctx context.Context, b membersBody, members []string) (added, removed []nameSub, refused []nameRefusal, err error) {
	for _, n := range uniq(b.AddNames) {
		ns, no, err := h.resolveName(ctx, n, false, members)
		if err != nil {
			return nil, nil, nil, err
		}
		if no != nil {
			refused = append(refused, *no)
		} else {
			added = append(added, ns)
		}
	}
	for _, n := range uniq(b.RemoveNames) {
		ns, no, err := h.resolveName(ctx, n, true, members)
		if err != nil {
			return nil, nil, nil, err
		}
		if no != nil {
			refused = append(refused, *no)
		} else {
			removed = append(removed, ns)
		}
	}
	return added, removed, refused, nil
}

// resolveName checks the name's form before any lookup, then resolves it by
// the strict reader; a name to remove must resolve to a member.
func (h *handler) resolveName(ctx context.Context, name string, removing bool, members []string) (nameSub, *nameRefusal, error) {
	if !accountNameRE.MatchString(name) {
		shown := shortName(name)
		return nameSub{}, &nameRefusal{Name: shown, Code: "bad_name",
			Reason: shown + " is no bus username (a-z, 0-9, . _ -; at most 64)"}, nil
	}
	sub, state, err := h.store.ResolveName(ctx, accountProduct, name)
	if err != nil {
		return nameSub{}, nil, err
	}
	if state != directory.NameHeld {
		no := unresolved(name, state, removing)
		return nameSub{}, &no, nil
	}
	if removing && !slices.Contains(members, sub) {
		return nameSub{}, &nameRefusal{Name: name, Code: "not_member",
			Reason: name + " is no member by that name; if the name moved to another identity, use --sub"}, nil
	}
	return nameSub{Name: name, Sub: sub}, nil, nil
}

// unresolved is the refusal of a name that no identity holds by the strict rule.
func unresolved(name string, state directory.NameState, removing bool) nameRefusal {
	switch state {
	case directory.NameMoving:
		return nameRefusal{Name: name, Code: "moving",
			Reason: name + " is moving between identities; try again after its next login, or use --sub"}
	case directory.NamePending:
		return nameRefusal{Name: name, Code: "pending",
			Reason: name + " is claimed but not confirmed by an administrator"}
	}
	reason := "no account holds " + name
	if removing { // a person who left has no account to resolve
		reason += "; if the person left, remove them with --sub and the sub show lists"
	}
	return nameRefusal{Name: name, Code: "no_account", Reason: reason}
}

// refuseNames answers one 422 naming every refused name; nothing changed.
// Only the channel's owner gets here.
func (h *handler) refuseNames(w http.ResponseWriter, id token.Identity, channel string, refused []nameRefusal) {
	reasons := make([]string, len(refused))
	codes := make(map[string]string, len(refused))
	for i, no := range refused {
		reasons[i] = no.Reason
		codes[no.Name] = no.Code
	}
	h.cfg.Log.Info("directory write refused", "event", "members names refused", "sub", id.Subject,
		"user", id.Owner, "channel", channel, "names", codes)
	reply(w, http.StatusUnprocessableEntity, map[string]any{
		"error":   "names refused, nothing changed: " + strings.Join(reasons, "; "),
		"refused": refused,
	})
}

// shortName is a name that breaks the username rule as the answer and the
// log show it: quoted, escaped to ASCII and cut to about 70 characters, so a
// long or odd name is never echoed whole.
func shortName(name string) string {
	q := strconv.QuoteToASCII(name)
	if len(q) > 72 {
		q = q[:70] + `..."`
	}
	return q
}

// contradictions names each identity the call both adds and removes, after
// the names are resolved: by its names, or by its `sub` when given as one.
func contradictions(b membersBody, added, removed []nameSub) []string {
	adds, drops := map[string][]string{}, map[string][]string{}
	for _, s := range b.Add {
		adds[s] = append(adds[s], s)
	}
	for _, ns := range added {
		adds[ns.Sub] = append(adds[ns.Sub], ns.Name)
	}
	for _, s := range b.Remove {
		drops[s] = append(drops[s], s)
	}
	for _, ns := range removed {
		drops[ns.Sub] = append(drops[ns.Sub], ns.Name)
	}
	var out []string
	for sub, labels := range adds {
		if more, ok := drops[sub]; ok {
			all := uniq(append(slices.Clone(labels), more...))
			out = append(out, strings.Join(all, " and "))
		}
	}
	slices.Sort(out)
	return out
}

// memberSet is the new member list: the removals first, then the additions,
// sorted, each `sub` once.
func memberSet(cur []string, b membersBody, added, removed []nameSub) []string {
	drop := slices.Clone(b.Remove)
	for _, ns := range removed {
		drop = append(drop, ns.Sub)
	}
	set := slices.DeleteFunc(slices.Clone(cur), func(m string) bool { return slices.Contains(drop, m) })
	set = append(set, b.Add...)
	for _, ns := range added {
		set = append(set, ns.Sub)
	}
	slices.Sort(set)
	return slices.Compact(set)
}

// uniq is the names sorted, each once.
func uniq(names []string) []string {
	out := slices.Clone(names)
	slices.Sort(out)
	return slices.Compact(out)
}

// pairs is the log's view of the resolved names: name to `sub`.
func pairs(ns []nameSub) map[string]string {
	out := make(map[string]string, len(ns))
	for _, x := range ns {
		out[x.Name] = x.Sub
	}
	return out
}
