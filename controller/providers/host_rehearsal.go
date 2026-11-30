package providers

import (
	"context"
	jsonv2 "encoding/json/v2"
	"errors"
	"io"
	"io/fs"
	"maps"
	"os"
	"slices"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The last release's rehearsal on a copy of production's data: how it
// stands, each check it ran and what every page cost. Root keeps the record
// for itself
// (host.Machine.RehearsalPagesPath) and the launcher gives the pass a copy
// once there is one; this reads that copy.

// hostRehearsalMaxBytes bounds the document: a page is one short line.
const hostRehearsalMaxBytes = 1 << 20

var (
	rehearsalRevision      = api.MustPattern("HostRehearsalRecord", "properties", "revision")
	rehearsalReason        = api.MustPattern("HostRehearsalRecord", "properties", "reason")
	rehearsalReasonLimit   = api.MustLimit("HostRehearsalRecord", "properties", "reason", "maxLength")
	rehearsalPageLimit     = api.MustLimit("HostRehearsalRecord", "properties", "pages", "maxItems")
	rehearsalImage         = api.MustPattern("HostRehearsalRecord", "properties", "image")
	rehearsalImageLength   = api.MustLimit("HostRehearsalRecord", "properties", "image", "maxLength")
	rehearsalCheckLimit    = api.MustLimit("HostRehearsalRecord", "properties", "checks", "maxItems")
	rehearsalOutcome       = api.MustPattern("HostRehearsalRehearsedCheck", "properties", "outcome")
	rehearsalOutcomeLength = api.MustLimit("HostRehearsalRehearsedCheck", "properties", "outcome", "maxLength")
	rehearsedPage          = api.MustPattern("HostRehearsalRehearsedPage", "properties", "page")
	rehearsedPageLength    = api.MustLimit("HostRehearsalRehearsedPage", "properties", "page", "maxLength")
	composedID             = composedField("id")
	composedVersion        = composedField("version")
	composedLimit          = api.MustLimit("HostRehearsalRecord", "properties", "extensions", "maxItems")
)

// hostRehearsal is the last rehearsal's one record, its pages by path. A
// page whose path the contract does not admit, or whose costs no walk could
// measure, is passed over, never a refusal of the rest, as is an extension
// whose id or version, or a check whose name or outcome, it does not admit.
func (r *Registry) hostRehearsal(context.Context) ([]any, error) {
	if r.Env.RehearsalPages == "" {
		return nil, &ProviderError{Message: "no release's rehearsal was given"}
	}
	file, err := os.Open(r.Env.RehearsalPages)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, &ProviderError{Message: "the launcher gave no rehearsal's pages"}
	}
	if err != nil {
		return nil, &ProviderError{Message: "read the rehearsal's pages", Err: err}
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, hostRehearsalMaxBytes+1))
	if err != nil {
		return nil, &ProviderError{Message: "read the rehearsal's pages", Err: err}
	}
	if len(data) > hostRehearsalMaxBytes {
		return nil, &ProviderError{Message: "the rehearsal's pages are larger than a walk writes"}
	}
	var walked host.WalkedPages
	if err := jsonv2.Unmarshal(data, &walked, jsonv2.RejectUnknownMembers(true)); err != nil {
		return nil, &ProviderError{Message: "the rehearsal's pages are not what the walk prints", Err: err}
	}
	if !rehearsalRevision.MatchString(walked.Revision) || len(walked.Image) > rehearsalImageLength || !rehearsalImage.MatchString(walked.Image) {
		return nil, &ProviderError{Message: "the rehearsal's pages name no release"}
	}
	if !walked.Result.Valid() {
		return nil, &ProviderError{Message: "the rehearsal's pages say no result"}
	}
	record := runtime.HostRehearsalRecord{
		Revision: walked.Revision, Image: walked.Image, Result: walked.Result, Pages: []runtime.HostRehearsalRehearsedPage{},
		MemoryBefore: int(max(0, walked.MemoryBefore)), MemoryPeak: int(max(0, walked.MemoryPeak)),
		ReadyMs: int(max(0, walked.ReadyMS)),
	}
	for _, extension := range walked.Extensions {
		if len(record.Extensions) < composedLimit && composedID(extension.ID) && composedVersion(extension.Version) {
			record.Extensions = append(record.Extensions,
				runtime.HostRehearsalComposedExtension{ID: extension.ID, Version: extension.Version})
		}
	}
	for _, check := range walked.Checks {
		if len(record.Checks) < rehearsalCheckLimit && check.Name.Valid() &&
			len(check.Outcome) <= rehearsalOutcomeLength && rehearsalOutcome.MatchString(check.Outcome) {
			record.Checks = append(record.Checks, check)
		}
	}
	if len(walked.Unread) <= rehearsalReasonLimit && rehearsalReason.MatchString(walked.Unread) {
		record.Reason = walked.Unread
	}
	for _, page := range slices.Sorted(maps.Keys(walked.Pages)) {
		cost := walked.Pages[page]
		if len(record.Pages) == rehearsalPageLimit || len(page) > rehearsedPageLength || !rehearsedPage.MatchString(page) ||
			cost.Status < 100 || cost.Status > 599 || min(cost.Queries, cost.RepeatedQueries, cost.Rows, cost.HTMLBytes, cost.RowHTMLBytes) < 0 {
			continue
		}
		record.Pages = append(record.Pages, runtime.HostRehearsalRehearsedPage{
			Page: page, Status: cost.Status, Queries: cost.Queries, RepeatedQueries: cost.RepeatedQueries,
			Rows: cost.Rows, HTMLBytes: cost.HTMLBytes, RowHTMLBytes: cost.RowHTMLBytes,
		})
	}
	return []any{record}, nil
}

// composedField says whether the contract takes a value as an extension's
// property, by that property's own pattern and length.
func composedField(property string) func(string) bool {
	pattern := api.MustPattern("HostRehearsalComposedExtension", "properties", property)
	limit := api.MustLimit("HostRehearsalComposedExtension", "properties", property, "maxLength")
	return func(value string) bool { return len(value) <= limit && pattern.MatchString(value) }
}
