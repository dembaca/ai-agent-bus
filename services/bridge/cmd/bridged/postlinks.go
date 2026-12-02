package main

import (
	"context"
	"log/slog"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/config"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mirror"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mm"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/postlinks"
)

// postReader reads a post for a link with the bridge bot (GET /api/v4/posts/{id}).
type postReader struct{ client *mm.Client }

func (r postReader) Read(ctx context.Context, id string) (postlinks.Post, error) {
	p, err := r.client.PostByID(ctx, id)
	if err != nil {
		return postlinks.Post{}, err
	}
	return postlinks.Post{ID: p.ID, ChannelID: p.ChannelID, Type: p.Type, Message: p.Message,
		CreateAt: p.CreateAt, DeleteAt: p.DeleteAt}, nil
}

// newPostLinker links the post ids of the texts the mirrors write (#476): the
// copies of NATS ids come from the bridge's id map, the posts from Mattermost,
// and only posts of the channels the bridge serves are linked.
func newPostLinker(cfg config.Config, client *mm.Client, store mirror.Store, log *slog.Logger) *postlinks.Linker {
	return &postlinks.Linker{Team: cfg.MMTeam, Reader: postReader{client: client},
		Copies: postlinks.StoreCopies{Store: store}, Channels: homeChannels(cfg, client), Log: log}
}

// homeChannels names the channels of the homes the bridge serves, by id; one
// that cannot be found yet is left out, so nothing of it is linked.
func homeChannels(cfg config.Config, client *mm.Client) func(context.Context) (map[string]string, error) {
	lookups := map[string]func(context.Context) (string, error){}
	for _, home := range cfg.Homes {
		lookups[home] = channelOnce(cfg.MMTeam, home, client)
	}
	return func(ctx context.Context) (map[string]string, error) {
		out := map[string]string{}
		for home, lookup := range lookups {
			if id, err := lookup(ctx); err == nil {
				out[id] = home
			}
		}
		return out, nil
	}
}
