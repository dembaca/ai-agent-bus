package homes

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"strings"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

// The bridge's two requests, on subjects only the bridge's user may publish
// (the example NATS configuration) and only this service subscribes, in the
// queue group authd, so one replica answers. The answer goes to the request's
// reply subject, which the service's right confines to the bridge's own inbox
// prefix (`_INBOX_bridge.>`).
const (
	MembersSubject = "bridge.members.mattermost"
	ChatIDSubject  = "bridge.chatid.mattermost"
	queue          = "authd"
	// maxRequest bounds a request's body: {"v":1,"id":"<26 characters>"}.
	maxRequest = 256
)

// Members is the answer to a members request: the home's owner and members as
// anchors, the ones the account records carry.
type Members struct {
	V       int      `json:"v"`
	Channel string   `json:"channel"`
	Owner   string   `json:"owner"`
	Members []string `json:"members"`
}

// ChatIDRequest is the body of a chat id request.
type ChatIDRequest struct {
	V  int    `json:"v"`
	ID string `json:"id"`
}

// Answer is a request's answer when it is not Members: {"v":1,"ok":true} or
// {"v":1,"error":"..."}.
type Answer struct {
	V     int    `json:"v"`
	OK    bool   `json:"ok,omitempty"`
	Error string `json:"error,omitempty"`
}

// Directory is what the requests read and write (directory.Store).
type Directory interface {
	MembersOf(ctx context.Context, name, product string) (directory.HomeMembers, error)
	SetChatID(ctx context.Context, name, product, id string) error
}

// Server answers the bridge's requests.
type Server struct {
	Dir Directory
	Log *slog.Logger
}

// Serve subscribes the two request subjects on nc until ctx ends.
func (s *Server) Serve(ctx context.Context, nc *nats.Conn) error {
	members, err := nc.QueueSubscribe(MembersSubject+".*", queue, func(m *nats.Msg) { s.answer(ctx, m, s.members) })
	if err != nil {
		return err
	}
	defer func() { _ = members.Unsubscribe() }()
	chatID, err := nc.QueueSubscribe(ChatIDSubject+".*", queue, func(m *nats.Msg) { s.answer(ctx, m, s.chatID) })
	if err != nil {
		return err
	}
	defer func() { _ = chatID.Unsubscribe() }()
	if err := nc.Flush(); err != nil {
		return err
	}
	<-ctx.Done()
	return nil
}

// answer runs one request with a deadline and replies; a request without a
// reply subject is dropped (nobody waits for it, and a write it asks for is
// not made).
func (s *Server) answer(ctx context.Context, m *nats.Msg, do func(context.Context, string, []byte) any) {
	if m.Reply == "" {
		return
	}
	home := m.Subject[strings.LastIndexByte(m.Subject, '.')+1:]
	rctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	var out any
	if len(m.Data) > maxRequest {
		out = Answer{V: 1, Error: "request too large"}
	} else {
		out = do(rctx, home, m.Data)
	}
	body, err := json.Marshal(out)
	if err != nil {
		return
	}
	if err := m.Respond(body); err != nil {
		s.Log.Warn("homes", "event", "answer not sent", "subject", m.Subject, "reason", err.Error())
	}
}

func (s *Server) members(ctx context.Context, home string, _ []byte) any {
	got, err := s.Dir.MembersOf(ctx, home, "mattermost")
	if err != nil {
		s.Log.Info("homes", "event", "members refused", "channel", home, "reason", err.Error())
		return Answer{V: 1, Error: public(err)}
	}
	return Members{V: 1, Channel: home, Owner: got.Owner, Members: got.Members}
}

func (s *Server) chatID(ctx context.Context, home string, data []byte) any {
	var req ChatIDRequest
	if err := json.Unmarshal(data, &req); err != nil || req.V != 1 {
		return Answer{V: 1, Error: "not a v1 chat id request"}
	}
	if err := s.Dir.SetChatID(ctx, home, "mattermost", req.ID); err != nil {
		s.Log.Info("homes", "event", "chat id refused", "channel", home, "reason", err.Error())
		return Answer{V: 1, Error: public(err)}
	}
	s.Log.Info("homes", "event", "chat id recorded", "channel", home, "product", "mattermost", "id", req.ID)
	return Answer{V: 1, OK: true}
}

// public is the refusal as the bridge reads it: the directory's own reasons by
// a fixed word, any other error as "unavailable" (its text stays in the log).
func public(err error) string {
	for _, e := range []struct {
		err  error
		word string
	}{
		{directory.ErrNoChannel, "no such home"},
		{directory.ErrNotBound, "not bound to mattermost"},
		{directory.ErrRetired, "retired"},
		{directory.ErrChatIDSet, "already set"},
		{directory.ErrBadChatID, "not a mattermost id"},
		{directory.ErrBadKey, "not a home name"},
		{directory.ErrConflict, "changed meanwhile; ask again"},
	} {
		if errors.Is(err, e.err) {
			return e.word
		}
	}
	return "unavailable"
}
