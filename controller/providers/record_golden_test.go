package providers

import (
	"bytes"
	"encoding/json"
	"flag"
	"maps"
	"os"
	"reflect"
	"slices"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// recordsGolden is every record type each reader reports, every member set,
// as the controller writes it. HQ holds every member in it to the contract
// (hq/domains/control_plane/tests/test_bridge_record_names.py): one the
// contract leaves undeclared HQ drops, and the bridge's door strikes any
// named as a secret.
const recordsGolden = "testdata/golden/records.json"

var updateGolden = flag.Bool("update", false, "rewrite "+recordsGolden)

// recordTypes is each reader's record types, one value of each.
var recordTypes = map[runtime.ResourceKind][]any{
	runtime.ResourceKindAdGuardRewrite:               {AdGuardRewriteInventoryRecord{}},
	runtime.ResourceKindAdGuardClient:                {runtime.AdGuardClientRecord{}},
	runtime.ResourceKindAdGuardDNS:                   {runtime.AdGuardDNSRecord{}},
	runtime.ResourceKindAdGuardQuerySummary:          {runtime.AdGuardQuerySummaryRecord{}},
	runtime.ResourceKindCaddyRoute:                   {CaddyRouteRecord{}},
	runtime.ResourceKindCloudflareZone:               {CloudflareZoneRecord{}},
	runtime.ResourceKindCloudflareDNSRecord:          {CloudflareDNSRecordStatus{}},
	runtime.ResourceKindCloudflareD1Database:         {runtime.CloudflareD1DatabaseRecord{}},
	runtime.ResourceKindCloudflareContactSubmission:  {runtime.CloudflareContactSubmissionRecord{}},
	runtime.ResourceKindCloudflareAccessApp:          {runtime.CloudflareAccessAppRecord{}},
	runtime.ResourceKindCloudflareAccessServiceToken: {runtime.CloudflareAccessServiceTokenRecord{}},
	runtime.ResourceKindCloudflareTunnel:             {runtime.CloudflareTunnelRecord{}},
	runtime.ResourceKindCloudflareEdgeCertificate:    {runtime.CloudflareEdgeCertificateRecord{}},
	runtime.ResourceKindCloudflareRedirect:           {runtime.CloudflareRedirectRecord{}},
	runtime.ResourceKindCloudflareWorker:             {runtime.CloudflareWorkerRecord{}},
	runtime.ResourceKindCloudflareAlert:              {runtime.CloudflareAlertRecord{}},
	runtime.ResourceKindCloudflareAPIToken:           {runtime.CloudflareAPITokenRecord{}},
	runtime.ResourceKindGitHubRepository:             {GitHubRepositoryRecord{}, githubCarried{}},
	runtime.ResourceKindGitHubWorkflowRun:            {GitHubWorkflowRunRecord{}, githubCarried{}},
	runtime.ResourceKindGitHubOpenPullRequest:        {GitHubOpenPullRequestRecord{}, githubCarried{}},
	runtime.ResourceKindGitHubAllowance:              {runtime.GitHubAllowanceRecord{}},
	runtime.ResourceKindGitHubWebhook:                {runtime.GitHubWebhookRecord{}},
	runtime.ResourceKindGitHubInstallation:           {runtime.GitHubInstallationRecord{}},
	runtime.ResourceKindGitHubDelivery:               {GitHubDeliveryRecord{}},
	runtime.ResourceKindGitHubDependencyRun:          {runtime.GitHubDependencyRunRecord{}},
	runtime.ResourceKindGitHubProfile:                {GitHubProfileRecord{}},
	runtime.ResourceKindHostFirewall:                 {HostFirewallRecord{}},
	runtime.ResourceKindHostPerimeter:                {runtime.HostPerimeterRecord{}},
	runtime.ResourceKindHostRenderStatus:             {HostRenderStatusRecord{}},
	runtime.ResourceKindHostUnit:                     {runtime.HostUnitRecord{}},
	runtime.ResourceKindHostTailnetLock:              {runtime.HostTailnetLockRecord{}},
	runtime.ResourceKindHostFilesystem:               {runtime.HostFilesystemRecord{}},
	runtime.ResourceKindHostReboot:                   {runtime.HostRebootRecord{}},
	runtime.ResourceKindHostEdgeReboot:               {runtime.HostEdgeRebootRecord{}},
	runtime.ResourceKindHostRehearsal:                {runtime.HostRehearsalRecord{}},
	runtime.ResourceKindNPMProxyHost:                 {NPMProxyHostRecord{}},
	runtime.ResourceKindNPMCertificate:               {runtime.NPMCertificateRecord{}},
	runtime.ResourceKindNPMRedirect:                  {runtime.NPMRedirectRecord{}},
	runtime.ResourceKindNPMDeadHost:                  {runtime.NPMDeadHostRecord{}},
	runtime.ResourceKindNPMStream:                    {runtime.NPMStreamRecord{}},
	runtime.ResourceKindNPMAccessList:                {runtime.NPMAccessListRecord{}},
	runtime.ResourceKindPortainerContainer:           {PortainerContainerRecord{}},
	runtime.ResourceKindPortainerEnvironment:         {runtime.PortainerEnvironmentRecord{}},
	runtime.ResourceKindPortainerNetwork:             {runtime.PortainerNetworkRecord{}},
	runtime.ResourceKindPortainerVolume:              {runtime.PortainerVolumeRecord{}},
	runtime.ResourceKindPortainerImage:               {runtime.PortainerImageRecord{}},
	runtime.ResourceKindPortainerRuntime:             {runtime.PortainerRuntimeRecord{}},
	runtime.ResourceKindPortainerComposeProject:      {runtime.PortainerComposeProjectRecord{}},
	runtime.ResourceKindR2Backup:                     {runtime.R2BackupRecord{}},
	runtime.ResourceKindCalendarFeed:                 {runtime.CalendarFeedRecord{}},
	runtime.ResourceKindTailscaleDevice:              {TailscaleDeviceRecord{}},
	runtime.ResourceKindTailscalePolicy:              {TailscalePolicyRecord{}},
	runtime.ResourceKindTailscaleDNS:                 {runtime.TailscaleDNSRecord{}},
	runtime.ResourceKindTailscaleSettings:            {runtime.TailscaleSettingsRecord{}},
	runtime.ResourceKindTailscaleUser:                {runtime.TailscaleUserRecord{}},
	runtime.ResourceKindTailscaleOAuthClient:         {runtime.TailscaleOAuthClientRecord{}},
}

// instant is how a record states a moment: UTC, to the second.
const instant = "2030-01-01T00:00:00Z"

// admitted is the value a member holds where HQ admits only some strings (a
// closed set of words, a pattern) and "example" is not one, by its type and
// field name. HQ holds every golden record to its kind's schema
// (hq/domains/control_plane/tests/test_golden_records_admitted.py), so a
// member missing here fails there. A record read is not carried, as
// githubCarried is.
var admittedMembers = map[string]any{
	"GitHubDependencyRunRecord.Repositories": []string{"example/example"},
	"GitHubDependencyRunRecord.Outcome":      "ok",
	"Branch.Repository":                      "example/example",
	"Upgrade.Digest":                         "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
	"GitHubRepositoryRecord.Alerts":          map[runtime.ReadingPartName]map[string]int{runtime.PartDependabot: {"high": 1}},
	"GitHubOpenPullRequestRecord.Alerts":     map[runtime.ReadingPartName]map[string]int{runtime.PartCodeScanning: {"high": 1}},
	"GitHubAccess.Token":                     "read",
	"GitHubInstallationRecord.Selection":     runtime.GitHubInstallationRecordSelection("selected"),
	"HostRenderStatusRecord.State":           runtime.HostRenderStatusRecordStateRead,
	"HostRenderStatusRecord.Reason":          runtime.HostRenderStatusRecordReasonMissing,
	"CalendarFeedRecord.Occurrence":          instant,
	"CalendarFeedRecord.Starts":              instant,
	"CalendarFeedRecord.Ends":                instant,
	"HostUnitRecord.Unit":                    "example.service",
	"HostUnitRecord.Activates":               "example.service",
	"HostUnitRecord.Requires":                []string{"example.mount"},
	"HostUnitRecord.StartedAt":               instant,
	"HostUnitRecord.EndedAt":                 instant,
	"HostUnitRecord.ConditionAt":             instant,
	"HostUnitRecord.LastTriggerAt":           instant,
	"HostUnitRecord.NextElapseAt":            instant,
	"HostUnitRecord.ActiveAt":                instant,
	"HostUnitRecord.ReadAt":                  instant,
	"HostFilesystemRecord.Mount":             "/",
	"HostFilesystemRecord.ReadAt":            instant,
	"HostRebootRecord.Since":                 instant,
	"HostRebootRecord.ScheduledAction":       "reboot",
	"HostRebootRecord.ScheduledAt":           instant,
	"HostRebootRecord.ReadAt":                instant,
	"HostEdgeRebootRecord.Since":             instant,
	"HostEdgeRebootRecord.ScheduledAction":   "reboot",
	"HostEdgeRebootRecord.ScheduledAt":       instant,
	"HostEdgeRebootRecord.ReadAt":            instant,
	"TailnetLockSigner.Key":                  "tlpub:0f4e1c9a2b7d3e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7",
	"HostRehearsalRecord.Revision":           "0123456789abcdef0123456789abcdef01234567",
	"HostRehearsalRecord.Image":              "ghcr.io/example/hq@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210",
	"HostRehearsalRecord.Result":             runtime.Fail,
	"RehearsedCheck.Name":                    runtime.Migrate,
	"RehearsedCheck.Outcome":                 "failed,3",
	"RehearsedPage.Page":                     "/",
	"RehearsedPage.Status":                   200,
	"GitHubRepositoryRecord.Carried":         false,
	"GitHubOpenPullRequestRecord.Carried":    false,
}

// filled is a value of the type with every member it can hold set: each
// pointer allocated, each list and map one entry long, each scalar non-zero,
// and each member HQ holds to some strings one it admits (admittedMembers).
func filled(t reflect.Type, depth int) reflect.Value {
	value := reflect.New(t).Elem()
	if depth > 8 {
		return value
	}
	switch {
	case t == reflect.TypeFor[json.RawMessage]():
		value.SetBytes([]byte(`"example"`))
		return value
	case t == reflect.TypeFor[time.Time]():
		value.Set(reflect.ValueOf(time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC)))
		return value
	}
	switch t.Kind() {
	case reflect.String:
		value.SetString("example")
	case reflect.Bool:
		value.SetBool(true)
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		value.SetInt(1)
	case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
		value.SetUint(1)
	case reflect.Float32, reflect.Float64:
		value.SetFloat(1)
	case reflect.Interface:
		value.Set(reflect.ValueOf("example"))
	case reflect.Pointer:
		inner := reflect.New(t.Elem())
		inner.Elem().Set(filled(t.Elem(), depth+1))
		value.Set(inner)
	case reflect.Slice:
		value.Set(reflect.Append(reflect.MakeSlice(t, 0, 1), filled(t.Elem(), depth+1)))
	case reflect.Array:
		for i := range t.Len() {
			value.Index(i).Set(filled(t.Elem(), depth+1))
		}
	case reflect.Map:
		value.Set(reflect.MakeMap(t))
		value.SetMapIndex(filled(t.Key(), depth+1), filled(t.Elem(), depth+1))
	case reflect.Struct:
		for i := range t.NumField() {
			field := t.Field(i)
			if !field.IsExported() {
				continue
			}
			if example, ok := admittedMembers[t.Name()+"."+field.Name]; ok {
				value.Field(i).Set(reflect.ValueOf(example))
				continue
			}
			value.Field(i).Set(filled(field.Type, depth+1))
		}
	}
	return value
}

// unread is the filled record with each list it may leave unread (a pointer
// to a slice) not read, or nothing when it has none.
func unread(record reflect.Value) []any {
	cleared := reflect.New(record.Type()).Elem()
	cleared.Set(record)
	found := false
	for i := range record.NumField() {
		if field := cleared.Field(i); field.Kind() == reflect.Pointer && field.Type().Elem().Kind() == reflect.Slice {
			field.SetZero()
			found = true
		}
	}
	if !found {
		return nil
	}
	return []any{cleared.Interface()}
}

// Every reader's record types are named here, and the golden file is each
// of them filled, and again with its lists unread, as the bridge carries
// it to HQ.
func TestRecordsGoldenHoldsEveryReadersRecords(t *testing.T) {
	readers := slices.Sorted(maps.Keys(New(runtime.Environment{}, supplied(), &fakeHTTP{}).readers))
	named := []string{}
	for kind := range recordTypes {
		named = append(named, string(kind))
	}
	slices.Sort(named)
	if !slices.Equal(named, readers) {
		t.Fatalf("recordTypes names %v\nthe readers are %v\nName each reader's record types in recordTypes.", named, readers)
	}
	records := map[runtime.ResourceKind][]any{}
	for kind, types := range recordTypes {
		for _, record := range types {
			value := filled(reflect.TypeOf(record), 0)
			records[kind] = append(append(records[kind], value.Interface()), unread(value)...)
		}
	}
	sent, err := runtime.EncodePayload(records)
	if err != nil {
		t.Fatal(err)
	}
	var indented bytes.Buffer
	if err := json.Indent(&indented, sent, "", "  "); err != nil {
		t.Fatal(err)
	}
	written := indented.Bytes()
	written = append(written, '\n')
	if *updateGolden {
		if err := os.WriteFile(recordsGolden, written, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	held, err := os.ReadFile(recordsGolden)
	if err != nil || !bytes.Equal(held, written) {
		t.Fatalf("%s is not every reader's records as the controller writes them. Run: go test ./providers -run TestRecordsGoldenHoldsEveryReadersRecords -update (in controller/)", recordsGolden)
	}
}
