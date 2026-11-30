package mirror

// Plan B piece 8 (RT-6.33, #411): a post's files go onto its copy. Mattermost
// attaches a file only to a post of the account that uploaded it, and drops
// any other id without an error; the agent's own bot uploaded them
// (internal/files), so only that same bot posts them. Each id is checked with
// that bot first — its uploader, its channel, not attached yet, not deleted —
// and Mattermost's answer is compared with what was sent. An id that fails is
// never silent: the copy carries a visible line naming how many and why, and
// the copy result (Copies) names each one; the copy op only reports it.

import (
	"context"
	"errors"
	"strconv"
	"strings"
	"sync"
	"time"
)

// FileFacts is what Mattermost keeps about an uploaded file that decides
// whether a post may carry it.
type FileFacts struct {
	UserID    string // who uploaded it
	ChannelID string // the channel it was uploaded to
	PostID    string // the post it is attached to, "" while none
	DeleteAt  int64  // 0 while it is not deleted
}

// FileSink is an agent's own bot that can post files (mm.Client): Me is its
// own user id, FileFacts reads a file as that bot, CreateWithFiles posts with
// file ids and answers those Mattermost attached, PatchMessage replaces a
// post's text.
type FileSink interface {
	Sink
	Me(ctx context.Context) (string, error)
	FileFacts(ctx context.Context, fileID string) (FileFacts, error)
	CreateWithFiles(ctx context.Context, channelID, text, rootID string, props map[string]any,
		fileIDs []string) (string, []string, error)
	PatchMessage(ctx context.Context, postID, text string) error
}

// The reasons a file is not attached, short: the copy's visible line and the
// copy result's `why` say them.
const (
	WhyNoBot       = "no agent bot"
	WhyUploader    = "not uploaded by the agent's bot"
	WhyChannel     = "uploaded to another channel"
	WhyAttached    = "already attached"
	WhyDeleted     = "deleted"
	WhyUnknown     = "unknown file"
	WhyDropped     = "dropped by Mattermost"
	WhyRefused     = "post refused by Mattermost"
	WhyNotMirrored = "post not mirrored"
)

// RefusedFile is one file id that was not attached, and why.
type RefusedFile struct {
	ID  string `json:"id"`
	Why string `json:"why"`
}

// Copy is what became of one post's copy: its Mattermost id ("" when it was
// not mirrored), the files attached and those refused.
type Copy struct {
	Sender   string
	PostID   string
	Attached []string
	Refused  []RefusedFile
}

// The copy table's bounds: an entry is kept 10 minutes, and at most 4096
// across the homes, the oldest going first.
const (
	CopyKeep = 10 * time.Minute
	CopyMax  = 4096
)

type copyKey struct {
	home string
	seq  uint64
}

type copyEntry struct {
	copy Copy
	at   time.Time
}

// Copies is the in-memory table of the posts' copies by (home, sequence),
// written by the mirror and read by the file request's copy op, which waits
// for its entry. The zero value is ready; nil records nothing.
type Copies struct {
	Now func() time.Time // nil: time.Now

	mu      sync.Mutex
	entries map[copyKey]copyEntry
	order   []copyKey
	changed chan struct{} // closed and replaced on every Record
}

func (c *Copies) now() time.Time {
	if c.Now != nil {
		return c.Now()
	}
	return time.Now()
}

// Record keeps a post's copy and wakes the waiters.
func (c *Copies) Record(home string, seq uint64, cp Copy) {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.entries == nil {
		c.entries = map[copyKey]copyEntry{}
	}
	k := copyKey{home, seq}
	if _, ok := c.entries[k]; !ok {
		c.order = append(c.order, k)
	}
	c.entries[k] = copyEntry{copy: cp, at: c.now()}
	c.pruneLocked()
	if c.changed != nil {
		close(c.changed)
		c.changed = nil
	}
}

// pruneLocked drops what is past CopyKeep and the oldest above CopyMax.
func (c *Copies) pruneLocked() {
	now := c.now()
	drop := 0
	for drop < len(c.order) {
		k := c.order[drop]
		e, ok := c.entries[k]
		if ok && len(c.order)-drop <= CopyMax && now.Sub(e.at) <= CopyKeep {
			break
		}
		delete(c.entries, k)
		drop++
	}
	if drop > 0 {
		c.order = append([]copyKey(nil), c.order[drop:]...)
	}
}

// Lookup answers a post's copy when it is recorded, and a channel closed by
// the next Record, to wait on before looking again.
func (c *Copies) Lookup(home string, seq uint64) (Copy, bool, <-chan struct{}) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.pruneLocked()
	if e, ok := c.entries[copyKey{home, seq}]; ok {
		return e.copy, true, nil
	}
	if c.changed == nil {
		c.changed = make(chan struct{})
	}
	return Copy{}, false, c.changed
}

// copyFiles posts a post's copy with its files under the sender's own bot:
// only ids that pass the checks are sent, Mattermost's answer is compared,
// and every id that was not attached gets the visible line. A bot that cannot
// post files posts the text with every id refused. An error is the reader's
// to retry, as Create's.
func (m *Mirror) copyFiles(ctx context.Context, own Sink, sender, cid, text, root string,
	props map[string]any, files []string) (string, []string, []RefusedFile, error) {
	fs, ok := own.(FileSink)
	if !ok {
		refused := refuseAll(files, WhyNoBot)
		pid, err := own.Create(ctx, cid, text+notAttached(refused), root, props)
		m.failed(sender, err)
		return pid, nil, refused, err
	}
	me, err := fs.Me(ctx)
	if err != nil {
		m.failed(sender, err)
		return "", nil, nil, err
	}
	var send []string
	var refused []RefusedFile
	for _, id := range files {
		f, err := fs.FileFacts(ctx, id)
		if err != nil {
			if !fileGone(err) {
				// A revoked token (401) drops the bot as a post's refusal
				// does: the retry posts through the bridge bot, every file
				// refused with no agent bot, and the home moves on.
				m.failed(sender, err)
				return "", nil, nil, err
			}
			// Mattermost lets only the uploader read a file not yet attached:
			// 403 and 404 alike say it is none the agent's bot may attach, and
			// 400 an id it does not take.
			refused = append(refused, RefusedFile{id, WhyUnknown})
			continue
		}
		switch {
		case f.DeleteAt != 0:
			refused = append(refused, RefusedFile{id, WhyDeleted})
		case f.UserID != me:
			refused = append(refused, RefusedFile{id, WhyUploader})
		case f.ChannelID != cid:
			refused = append(refused, RefusedFile{id, WhyChannel})
		case f.PostID != "":
			refused = append(refused, RefusedFile{id, WhyAttached})
		default:
			send = append(send, id)
		}
	}
	posted := text + notAttached(refused)
	pid, got, err := fs.CreateWithFiles(ctx, cid, posted, root, props, send)
	m.failed(sender, err)
	if err != nil {
		return "", nil, nil, err
	}
	in := map[string]bool{}
	for _, id := range got {
		in[id] = true
	}
	attached := []string{}
	dropped := false
	for _, id := range send {
		if in[id] {
			attached = append(attached, id)
		} else {
			refused = append(refused, RefusedFile{id, WhyDropped})
			dropped = true
		}
	}
	if dropped {
		// The post stands; its line is put right after, best effort: the
		// copy result names the drop whatever the edit answers.
		if err := fs.PatchMessage(ctx, pid, text+notAttached(refused)); err != nil {
			m.Log.Warn("bridge: the line of files Mattermost dropped was not added",
				"home", m.Home, "agent", sender, "post", pid, "error", err)
		}
	}
	if len(refused) > 0 {
		m.Log.Info("bridge: files not attached", "home", m.Home, "agent", sender, "post", pid,
			"refused", len(refused), "attached", len(attached))
	}
	return pid, attached, refused, nil
}

// fileGone is a file read's refusal that no retry changes: 400, 403 or 404
// (mm.Client's FileInfo answers a status error, never a Refused).
func fileGone(err error) bool {
	var st interface{ HTTPStatus() int }
	if !errors.As(err, &st) {
		return false
	}
	s := st.HTTPStatus()
	return s == 400 || s == 403 || s == 404
}

func refuseAll(files []string, why string) []RefusedFile {
	out := make([]RefusedFile, 0, len(files))
	for _, id := range files {
		out = append(out, RefusedFile{id, why})
	}
	return out
}

// notAttached is the copy's visible line for the files not attached, "" for
// none: their number and their distinct reasons.
func notAttached(refused []RefusedFile) string {
	if len(refused) == 0 {
		return ""
	}
	var whys []string
	seen := map[string]bool{}
	for _, r := range refused {
		if !seen[r.Why] {
			seen[r.Why] = true
			whys = append(whys, r.Why)
		}
	}
	return "\n\nfiles not attached: " + strconv.Itoa(len(refused)) + " (" + strings.Join(whys, ", ") + ")"
}
