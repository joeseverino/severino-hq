package providers

import (
	"context"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The App's webhook as GitHub reports it: the events the App is subscribed
// to and its delivery log, both read as the App itself. HQ is never dialed,
// so GitHub's delivery log is the one place a delivery the Worker refused,
// or never received, shows. HQ holds each attempt's guid against the events
// it stored and names, in its plan, the attempts to redeliver
// (inbound_events.py, webhook_plan).

// githubDeliveriesKept is the most attempts a record holds, as its schema bounds them.
var githubDeliveriesKept = api.MustLimit("GitHubWebhookRecord", "properties", "deliveries", "maxItems")

// githubWebhook is the App's webhook: its subscribed events, and every
// attempt its delivery log holds since the newest HQ held, newest first as
// GitHub orders them, once each redelivery HQ's plan names is asked for.
func (r *Registry) githubWebhook(ctx context.Context) ([]any, error) {
	c, err := r.githubConnection("")
	if err != nil {
		return nil, err
	}
	client := r.githubAsApp(ctx, c)
	app, err := json200(client.AppsGetAuthenticatedWithResponse(ctx))
	if err != nil {
		return nil, err
	}
	// A redelivery is GitHub's own resend of an attempt it logged, signed
	// with the webhook's secret as the first was; the plan names only an id
	// from that log. One GitHub refuses is asked for again by the next plan,
	// until the log lets the attempt go.
	for _, id := range r.Webhook.Redeliver {
		if _, err := client.AppsRedeliverWebhookDeliveryWithResponse(ctx, strconv.Itoa(id)); err != nil && ctx.Err() != nil {
			return nil, ctx.Err()
		}
	}
	newest, deliveries, err := githubDeliveryLog(ctx, client, r.Webhook.Since)
	if err != nil {
		return nil, err
	}
	record := runtime.GitHubWebhookRecord{ConnectionRef: c.ref, App: app.Slug, Events: app.Events, Newest: newest, Deliveries: deliveries}
	if owner, err := app.Owner.AsSimpleUser(); err == nil {
		record.Owner, record.Organization = owner.Login, owner.Type == "Organization"
	}
	return []any{record}, nil
}

// githubDeliveryLog is the newest attempt GitHub's delivery log holds, and
// each attempt delivered at since or after it, newest first, a page at a
// time down to since; with no since, every attempt the log holds, up to
// githubDeliveriesKept.
func githubDeliveryLog(ctx context.Context, client *githubapi.ClientWithResponses, since string) (runtime.GitHubWebhookDelivery, []runtime.GitHubWebhookDelivery, error) {
	stop, _ := time.Parse(time.RFC3339, since)
	var newest runtime.GitHubWebhookDelivery
	found := []runtime.GitHubWebhookDelivery{}
	params := &githubapi.AppsListWebhookDeliveriesParams{PerPage: new(githubListPage)}
	for range githubPageLimit {
		reply, err := client.AppsListWebhookDeliveriesWithResponse(ctx, params)
		if err != nil {
			return newest, nil, err
		}
		for _, item := range deref(reply.JSON200) {
			delivery := runtime.GitHubWebhookDelivery{ID: item.ID, GUID: item.GUID, Event: item.Event, Action: item.Action, Status: item.Status, StatusCode: item.StatusCode, DeliveredAt: item.DeliveredAt, Redelivery: item.Redelivery}
			if newest.GUID == "" {
				newest = delivery
			}
			at, err := time.Parse(time.RFC3339, item.DeliveredAt)
			if (err == nil && at.Before(stop)) || len(found) == githubDeliveriesKept {
				return newest, found, nil
			}
			found = append(found, delivery)
		}
		cursor := githubNextCursor(reply.HTTPResponse.Header.Get("Link"))
		if cursor == "" {
			return newest, found, nil
		}
		params.Cursor = &cursor
	}
	return newest, found, nil
}

// githubNextCursor is the cursor of a Link header's next page, as GitHub
// pages its delivery log, or "" on the last page.
func githubNextCursor(link string) string {
	for part := range strings.SplitSeq(link, ",") {
		target, rel, _ := strings.Cut(part, ";")
		if strings.TrimSpace(rel) != `rel="next"` {
			continue
		}
		next, err := url.Parse(strings.Trim(strings.TrimSpace(target), "<>"))
		if err != nil {
			return ""
		}
		return next.Query().Get("cursor")
	}
	return ""
}
