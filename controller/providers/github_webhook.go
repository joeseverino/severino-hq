package providers

import (
	"context"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The App's webhook as GitHub reports it: the events the App is subscribed
// to and its delivery log's newest page, both read as the App itself. HQ is
// never dialed, so GitHub's delivery log is the one place a delivery the
// Worker refused, or never received, shows; HQ holds each attempt's guid
// against the events it stored (github_findings.py).

// githubWebhook is the App's webhook: its subscribed events, and its delivery
// log's newest page, newest first as GitHub orders it.
func (r *Registry) githubWebhook(ctx context.Context) ([]runtime.GitHubWebhookRecord, error) {
	c, err := r.githubConnection("")
	if err != nil {
		return nil, err
	}
	app, err := r.githubItself(ctx, c)
	if err != nil {
		return nil, err
	}
	deliveries, err := json200(r.githubAsApp(c).AppsListWebhookDeliveriesWithResponse(ctx, &githubapi.AppsListWebhookDeliveriesParams{PerPage: new(githubListPage)}))
	if err != nil {
		return nil, err
	}
	owner, err := githubNamed(app.Owner)
	if err != nil {
		return nil, err
	}
	record := runtime.GitHubWebhookRecord{ConnectionRef: c.ref, App: app.Slug, Events: app.Events, Owner: owner.Login, Organization: owner.Type == "Organization"}
	if !c.clientSecret.IsZero() {
		record.ClientID = app.ClientID
	}
	for _, item := range deliveries {
		record.Deliveries = append(record.Deliveries, runtime.Delivery{GUID: item.GUID, Event: item.Event, Action: item.Action, Status: item.Status, StatusCode: item.StatusCode, DeliveredAt: item.DeliveredAt})
	}
	return []runtime.GitHubWebhookRecord{record}, nil
}
