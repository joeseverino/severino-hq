package providers

import (
	"context"
	"time"

	"github.com/joeseverino/severino-hq/controller/providers/cfapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// alertsWindow is how far back the alert history is read: as far as
// Cloudflare keeps it on every plan but Enterprise's (List History).
const alertsWindow = 30 * 24 * time.Hour

// alertsPerPage is the largest page List History answers.
const alertsPerPage = 1000

// cloudflareAlerts is each notification Cloudflare sent for the account in
// the window, by its type, policy and time; never its body or the address
// it went to.
func (r *Registry) cloudflareAlerts(ctx context.Context) ([]runtime.CloudflareAlertRecord, error) {
	since := r.Now().UTC().Add(-alertsWindow).Format(time.RFC3339)
	return eachAccount(ctx, r, r.refs(runtime.ConnectionProviderCloudflareAPI), eachItem(ctx, accountList[cfapi.AaaHistory]("alert", alertsPerPage, func(ctx context.Context, at cloudflareAt, page int) (vendorReply, error) {
		return at.client.NotificationHistoryListHistoryWithResponse(ctx, at.account, &cfapi.NotificationHistoryListHistoryParams{Page: new(float32(page)), PerPage: new(float32(alertsPerPage)), Since: &since})
	}), func(at cloudflareAt, alert cfapi.AaaHistory) runtime.CloudflareAlertRecord {
		return runtime.CloudflareAlertRecord{
			ConnectionRef: at.ref, AccountID: at.account, ID: alert.ID, AlertType: alert.AlertType, Name: alert.Name,
			PolicyID: alert.PolicyID, Description: alert.Description, MechanismType: string(alert.MechanismType), Sent: alert.Sent,
		}
	}))
}
