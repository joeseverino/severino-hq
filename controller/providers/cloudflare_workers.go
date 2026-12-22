package providers

import (
	"context"
	"fmt"
	"math"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/providers/cfapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Each Worker on the account as Cloudflare runs it: its latest deployments
// and each version in them with the tag its deploy gave it, the bindings of
// what it serves, its custom domains, whether it answers at its workers.dev address and at Preview URLs, and the account's workers.dev subdomain where it does either, whether its
// logs and traces are on, what Workers analytics counted of its invocations
// this month, and, where a version binds HQ's answers dataset, how it
// answered each route over the last day. Every call is one Workers Scripts
// Read grants, and the counts one Account Analytics Read grants.

// workerDeployments is how many of a Worker's latest deployments are read.
const workerDeployments = 5

// workersInvocationsQuery groups the month's invocations by Worker, so one
// query answers for every Worker on the account. CPU time is in microseconds.
const workersInvocationsQuery = `query($account: String!, $since: Time!, $until: Time!) {
  viewer {
    accounts(filter: { accountTag: $account }) {
      workersInvocationsAdaptive(limit: 1000, filter: { datetime_geq: $since, datetime_leq: $until }) {
        sum { requests errors cpuTimeUs }
        quantiles { cpuTimeP50 cpuTimeP99 }
        dimensions { scriptName }
      }
    }
  }
}`

// workersInvocations is one Worker's row of the answer.
type workersInvocations struct {
	Sum struct {
		Requests  int `json:"requests"`
		Errors    int `json:"errors"`
		CPUTimeUs int `json:"cpuTimeUs"`
	} `json:"sum"`
	Quantiles struct {
		CPUTimeP50 float64 `json:"cpuTimeP50"`
		CPUTimeP99 float64 `json:"cpuTimeP99"`
	} `json:"quantiles"`
	Dimensions struct {
		ScriptName string `json:"scriptName"`
	} `json:"dimensions"`
}

// answersWindow is how far back a route's answers are counted, and
// answersRecent the last part of it they are also counted over, which tells a
// route refusing now from one that refused earlier in the day.
const (
	answersWindow = 24 * time.Hour
	answersRecent = time.Hour
)

// workersAnswersQuery counts the answers dataset's data points by route and
// status, each weighed by its _sample_interval so a sampled point counts the
// requests it stands for. The window is given in Unix seconds.
const workersAnswersQuery = `SELECT blob1 AS route, double1 AS status, sum(_sample_interval) AS requests,
  sumIf(_sample_interval, timestamp > toDateTime(%[2]d)) AS last_hour
FROM %[1]s
WHERE timestamp > toDateTime(%[3]d) AND timestamp <= toDateTime(%[4]d)
GROUP BY route, status
FORMAT JSON`

// workersAnswers is one row of the answer. A double is a Float64 column, a
// sum of _sample_interval a UInt64 one.
type workersAnswers struct {
	Route    string      `json:"route"`
	Status   float64     `json:"status"`
	Requests engineCount `json:"requests"`
	LastHour engineCount `json:"last_hour"`
}

type workersInvocationsAnswer struct {
	Viewer struct {
		Accounts []struct {
			WorkersInvocationsAdaptive []workersInvocations `json:"workersInvocationsAdaptive"`
		} `json:"accounts"`
	} `json:"viewer"`
}

// workerSettings is a Worker's observability. A logs or traces block left
// out is not set: logs then follow observability itself, and traces are off
// (developers.cloudflare.com/workers/observability/traces/).
type workerSettings struct {
	Observability struct {
		Enabled bool `json:"enabled"`
		Logs    *struct {
			Enabled bool `json:"enabled"`
		} `json:"logs"`
		Traces *struct {
			Enabled bool `json:"enabled"`
		} `json:"traces"`
	} `json:"observability"`
}

// cloudflareWorkers reads every Worker on each account the API credential
// sees. A Worker whose reading is refused is a refused part on that Worker;
// every Worker on an account refused is that connection refused.
func (r *Registry) cloudflareWorkers(ctx context.Context) ([]runtime.CloudflareWorkerRecord, error) {
	return eachConnection(ctx, r.refs(runtime.ConnectionProviderCloudflareAPI), func(ref string) ([]runtime.CloudflareWorkerRecord, error) {
		account, err := r.cloudflareAccount(ctx, ref)
		if err != nil {
			return nil, err
		}
		client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, ref)
		scripts, err := cloudflareOptional[[]cfapi.WorkersScriptResponse](cloudflareResult(client.WorkerScriptListWorkersWithResponse(ctx, account)))
		if err != nil {
			return nil, err
		}
		domains, err := cloudflareOptional[[]cfapi.WorkersDomain](cloudflareResult(client.WorkersDomainsListWithResponse(ctx, account)))
		if err != nil {
			return nil, err
		}
		invocations, invocationsErr := r.cloudflareWorkersInvocations(ctx, account, ref)
		if invocationsErr != nil {
			refuse(ctx, runtime.PartInvocations, ref, "", invocationsErr)
		}
		named := slices.DeleteFunc(scripts, func(script cfapi.WorkersScriptResponse) bool { return script.ID == "" })
		return gather(named, "every Worker refused its reading", func(script cfapi.WorkersScriptResponse) ([]runtime.CloudflareWorkerRecord, error) {
			record, counted, err := r.cloudflareWorker(ctx, client, account, script.ID)
			if err != nil {
				return nil, err
			}
			record.ConnectionRef = ref
			record.Domains = []string{}
			for _, domain := range domains {
				if domain.Service == script.ID {
					record.Domains = append(record.Domains, domain.Hostname)
				}
			}
			if counted {
				if answers, err := r.cloudflareWorkersAnswers(ctx, account, ref); err != nil {
					refuse(ctx, runtime.PartAnswers, ref, "", err)
				} else {
					record.Answers = &answers
				}
			}
			if invocationsErr == nil {
				// A Worker nothing invoked this month has no row: none of each.
				counted := invocations[script.ID]
				record.Requests, record.Errors, record.CPUTimeUs = &counted.Sum.Requests, &counted.Sum.Errors, &counted.Sum.CPUTimeUs
				if counted.Sum.Requests > 0 {
					record.CPUTimeP50Us, record.CPUTimeP99Us = &counted.Quantiles.CPUTimeP50, &counted.Quantiles.CPUTimeP99
				}
			}
			return []runtime.CloudflareWorkerRecord{record}, nil
		}, func(script cfapi.WorkersScriptResponse, err error) {
			refuse(ctx, runtime.PartWhole, ref, script.ID, err)
		})
	})
}

// cloudflareWorker is one Worker: its latest deployments, newest first, with
// each version's number and tag; the bindings of the versions the first
// serves, and whether one binds HQ's answers dataset; whether it answers at
// its workers.dev address and at Preview URLs, both under the account's
// workers.dev subdomain; and its observability.
func (r *Registry) cloudflareWorker(ctx context.Context, client *cfapi.ClientWithResponses, account, name string) (runtime.CloudflareWorkerRecord, bool, error) {
	record := runtime.CloudflareWorkerRecord{AccountID: account, Name: name, Deployments: []runtime.WorkerDeploymentRecord{}, Bindings: []runtime.WorkerBindingRecord{}}
	listed, err := cloudflareOptional[struct {
		Deployments []cfapi.WorkersDeployment `json:"deployments"`
	}](cloudflareResult(client.WorkerDeploymentsListDeploymentsWithResponse(ctx, account, name, &cfapi.WorkerDeploymentsListDeploymentsParams{PerPage: new(workerDeployments)})))
	if err != nil {
		return record, false, err
	}
	versions := map[string]cfapi.WorkersVersion{}
	counted := false
	for index, deployment := range listed.Deployments[:min(len(listed.Deployments), workerDeployments)] {
		read := runtime.WorkerDeploymentRecord{ID: deployment.ID, CreatedOn: deployment.CreatedOn, Source: deployment.Source, AuthorEmail: deployment.AuthorEmail, Versions: []runtime.WorkerVersionRecord{}}
		for _, serving := range deployment.Versions {
			version, known := versions[serving.VersionID]
			if !known {
				if version, err = cloudflareOptional[cfapi.WorkersVersion](cloudflareResult(client.GetWorkerVersionWithResponse(ctx, account, name, serving.VersionID))); err != nil {
					return record, false, err
				}
				versions[serving.VersionID] = version
			}
			read.Versions = append(read.Versions, runtime.WorkerVersionRecord{
				ID: serving.VersionID, Number: said(version.Number), Percentage: percentage(serving.Percentage), Tag: strings.TrimSpace(version.Annotations.WorkersTag),
			})
			if index == 0 {
				if record.Bindings, err = withBindings(record.Bindings, version.Bindings); err != nil {
					return record, false, err
				}
				counted = counted || bindsAnswers(version.Bindings)
			}
		}
		record.Deployments = append(record.Deployments, read)
	}
	reach, err := cloudflareOptional[cfapi.WorkersSubdomain](cloudflareResult(client.WorkerScriptGetSubdomainWithResponse(ctx, account, name)))
	if err != nil {
		return record, false, err
	}
	record.OnWorkersDev, record.Previews = reach.Enabled, reach.PreviewsEnabled
	if reach.Enabled || reach.PreviewsEnabled {
		if record.Subdomain, err = r.cloudflareWorkersSubdomain(ctx, client, account); err != nil {
			return record, false, err
		}
	}
	settings, err := cloudflareOptional[workerSettings](cloudflareResult(client.WorkerScriptSettingsGetSettingsWithResponse(ctx, account, name)))
	if err != nil {
		return record, false, err
	}
	seen := settings.Observability
	record.Logs = seen.Enabled
	if seen.Logs != nil {
		record.Logs = seen.Logs.Enabled
	}
	record.Traces = seen.Traces != nil && seen.Traces.Enabled
	return record, counted, nil
}

// cloudflareWorkersSubdomain is the account's workers.dev subdomain, read
// once per sweep and only for a Worker that answers under it.
func (r *Registry) cloudflareWorkersSubdomain(ctx context.Context, client *cfapi.ClientWithResponses, account string) (string, error) {
	return cached(ctx, "cloudflare-workers-subdomain:"+account, func() (string, error) {
		found, err := cloudflareOptional[cfapi.WorkersSubdomain2](cloudflareResult(client.WorkerSubdomainGetSubdomainWithResponse(ctx, account)))
		if err == nil && found.Subdomain == "" {
			err = &ProviderError{Message: "cloudflare answered no workers.dev subdomain for a Worker served under it"}
		}
		return found.Subdomain, err
	})
}

// withBindings adds each binding not already held, by its type and name.
func withBindings(held []runtime.WorkerBindingRecord, bindings cfapi.WorkersBindings) ([]runtime.WorkerBindingRecord, error) {
	for _, binding := range bindings {
		raw, err := binding.MarshalJSON()
		if err != nil {
			return held, err
		}
		read, err := cloudflareDecode[runtime.WorkerBindingRecord](raw, "Worker binding")
		if err != nil {
			return held, err
		}
		found := runtime.WorkerBindingRecord{Type: read.Type, Name: read.Name}
		if found.Type != "" && found.Name != "" && !slices.Contains(held, found) {
			held = append(held, found)
		}
	}
	return held, nil
}

// bindsAnswers is whether one of a version's bindings is HQ's answers dataset.
func bindsAnswers(bindings cfapi.WorkersBindings) bool {
	for _, binding := range bindings {
		if kind, _ := binding.Discriminator(); kind != string(cfapi.AnalyticsEngine) {
			continue
		}
		if engine, err := binding.AsWorkersBindingKindAnalyticsEngine(); err == nil && engine.Dataset == string(runtime.WorkerAnswersDatasetHQEvents) {
			return true
		}
	}
	return false
}

// cloudflareWorkersAnswers is the answers dataset's count of each route and
// status over the window and its last hour.
func (r *Registry) cloudflareWorkersAnswers(ctx context.Context, account, ref string) ([]runtime.WorkerAnswersRecord, error) {
	until := r.Now().UTC().Truncate(time.Minute)
	query := fmt.Sprintf(workersAnswersQuery, runtime.WorkerAnswersDatasetHQEvents, until.Add(-answersRecent).Unix(), until.Add(-answersWindow).Unix(), until.Unix())
	data, err := r.cloudflareSQL(ctx, account, query, ref)
	if err != nil {
		return nil, err
	}
	rows, err := cloudflareDecode[[]workersAnswers](data, "Analytics Engine rows")
	if err != nil {
		return nil, err
	}
	found := make([]runtime.WorkerAnswersRecord, 0, len(rows))
	for _, row := range rows {
		found = append(found, runtime.WorkerAnswersRecord{Route: row.Route, Status: int(row.Status), Requests: int(row.Requests), LastHour: int(row.LastHour)})
	}
	return found, nil
}

// cloudflareWorkersInvocations is each Worker's invocations this month, by
// name: since the first of the month in UTC, which the dataset's one-month
// range always holds.
func (r *Registry) cloudflareWorkersInvocations(ctx context.Context, account, ref string) (map[string]workersInvocations, error) {
	until := r.Now().UTC().Truncate(time.Minute)
	since := time.Date(until.Year(), until.Month(), 1, 0, 0, 0, 0, time.UTC)
	data, err := r.cloudflareGraphQL(ctx, workersInvocationsQuery, map[string]string{
		"account": account, "since": since.Format(time.RFC3339), "until": until.Format(time.RFC3339),
	}, ref)
	if err != nil {
		return nil, err
	}
	var answer workersInvocationsAnswer
	if present(data) {
		if answer, err = cloudflareDecode[workersInvocationsAnswer](data, "Workers analytics answer"); err != nil {
			return nil, err
		}
	}
	if len(answer.Viewer.Accounts) != 1 {
		return nil, &ProviderError{Message: "cloudflare Workers analytics returned no matching account"}
	}
	found := map[string]workersInvocations{}
	for _, row := range answer.Viewer.Accounts[0].WorkersInvocationsAdaptive {
		found[row.Dimensions.ScriptName] = row
	}
	return found, nil
}

// percentage is a share of traffic at the hundredth Cloudflare takes one to,
// which its generated client holds in too few digits to widen as it is.
func percentage(share float32) float64 { return math.Round(float64(share)*100) / 100 }
