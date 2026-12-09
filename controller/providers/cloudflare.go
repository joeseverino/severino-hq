package providers

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/providers/cfapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The zone settings worth carrying: how a domain answers over TLS.
var zonePostureSettings = []string{"ssl", "min_tls_version", "tls_1_3", "always_use_https", "automatic_https_rewrites"}

var caaValueParts = api.MustPattern("CloudflareCAAValue")

func (r *Registry) admitCloudflare() {
	act(r, runtime.ResourceKindCloudflareDNSRecord, "reconcile", r.cloudflareRecordReconcile)
	act(r, runtime.ResourceKindCloudflareDNSRecord, "delete", r.cloudflareRecordDelete)
	act(r, runtime.ResourceKindCloudflareContactInbox, "reconcile", r.contactInboxReconcile)
	r.reader(runtime.ResourceKindCloudflareZone, r.cloudflareZoneInventory)
	r.reader(runtime.ResourceKindCloudflareDNSRecord, r.cloudflareRecordInventory)
	r.reader(runtime.ResourceKindCloudflareD1Database, r.cloudflareD1Databases)
	r.reader(runtime.ResourceKindCloudflareContactSubmission, r.cloudflareContactSubmissions)
	r.reader(runtime.ResourceKindCloudflareAccessApp, r.cloudflareAccessApps)
	r.reader(runtime.ResourceKindCloudflareAccessServiceToken, r.cloudflareServiceTokens)
	r.reader(runtime.ResourceKindCloudflareTunnel, r.cloudflareTunnels)
	r.reader(runtime.ResourceKindCloudflareEdgeCertificate, r.cloudflareEdgeCertificates)
	r.reader(runtime.ResourceKindCloudflareRedirect, r.cloudflareRedirects)
	r.reader(runtime.ResourceKindCloudflareWorker, r.cloudflareWorkers)
	r.reader(runtime.ResourceKindCloudflareAlert, r.cloudflareAlerts)
	r.reader(runtime.ResourceKindCloudflareAPIToken, r.cloudflareTokens(runtime.ConnectionProviderCloudflareAPI, r.cloudflareAPIRefs,
		func(record runtime.CloudflareAPITokenRecord) any { return record }))
	r.reader(runtime.ResourceKindCloudflareDNSToken, r.cloudflareTokens(runtime.ConnectionProviderCloudflareDNS,
		func() []string { return r.refs(runtime.ConnectionProviderCloudflareDNS) },
		func(record runtime.CloudflareAPITokenRecord) any { return runtime.CloudflareDNSTokenRecord(record) }))
	r.probe(runtime.ConnectionProviderCloudflareDNS, r.cloudflareDNSProbe)
	r.probe(runtime.ConnectionProviderCloudflareAPI, r.cloudflareAPIProbe)
}

// cloudflareAutoTTL is the TTL Cloudflare reads as automatic.
const cloudflareAutoTTL = 1

// cloudflareZones is every zone the DNS credential can see.
func (r *Registry) cloudflareZones(ctx context.Context) ([]cfapi.ZonesZone, error) {
	return r.cloudflareZoneList(ctx, runtime.ConnectionProviderCloudflareDNS, "", cloudflarePerPage)
}

// cloudflareZoneID resolves a zone name once per controller; ids do not change.
func (r *Registry) cloudflareZoneID(ctx context.Context, zone string) (string, error) {
	wanted := hostname(zone)
	r.snapshotMu.Lock()
	id, found := r.zoneIDs[wanted]
	r.snapshotMu.Unlock()
	if found {
		return id, nil
	}
	zones, err := r.cloudflareZones(ctx)
	if err != nil {
		return "", err
	}
	r.snapshotMu.Lock()
	defer r.snapshotMu.Unlock()
	for _, candidate := range zones {
		if name := strings.ToLower(strings.TrimSpace(candidate.Name)); name != "" {
			r.zoneIDs[name] = candidate.ID
		}
	}
	if id, found := r.zoneIDs[wanted]; found {
		return id, nil
	}
	return "", &ProviderError{Message: fmt.Sprintf("the cloudflare credential cannot see zone %q", wanted)}
}

func (r *Registry) cloudflareRecords(ctx context.Context, zoneID string) ([]cfRecord, error) {
	client := r.cloudflare(runtime.ConnectionProviderCloudflareDNS, "")
	return cloudflarePages[cfRecord]("DNS record", cloudflarePerPage, func(page int) (vendorReply, error) {
		return client.DNSRecordsForAZoneListDNSRecordsWithResponse(ctx, zoneID, &cfapi.DNSRecordsForAZoneListDNSRecordsParams{Page: new(float32(page)), PerPage: new(float32(cloudflarePerPage))})
	})
}

// caaParts splits a CAA value by the rule the spec validates with.
func caaParts(content string) (int, string, string, bool) {
	match := caaValueParts.FindStringSubmatch(content)
	if match == nil {
		return 0, "", "", false
	}
	flags, _ := strconv.Atoi(match[1])
	return flags, match[2], match[3], true
}

// normalizedRecordContent is one spelling of a value, so desired and observed
// compare: a TXT value comes back as quoted strings, a hostname lowercased, a
// CAA value re-emitted with single spaces.
func normalizedRecordContent(recordType, content string) string {
	value := strings.TrimSpace(content)
	if recordType == "TXT" {
		value = txtStrings(value)
	}
	if recordType == "CNAME" || recordType == "MX" {
		value = hostname(value)
	}
	if recordType == "CAA" {
		if flags, tag, target, ok := caaParts(value); ok {
			value = fmt.Sprintf(`%d %s %q`, flags, tag, target)
		}
	}
	return value
}

// txtStringBytes is the most bytes one TXT character-string holds (RFC 1035);
// Cloudflare splits a longer one into strings of this many.
const txtStringBytes = 255

// txtStrings is a TXT value as the quoted strings Cloudflare stores it as: one
// string over 255 bytes comes back split, never inside a character, and a
// value already written as several strings is kept as written.
func txtStrings(value string) string {
	if strings.HasPrefix(value, `"`) && strings.HasSuffix(value, `"`) {
		if len(value) < 2 || strings.Contains(value[1:len(value)-1], `"`) {
			return value
		}
		value = value[1 : len(value)-1]
	}
	var quoted []string
	for {
		cut := min(len(value), txtStringBytes)
		for cut < len(value) && !utf8.RuneStart(value[cut]) {
			cut--
		}
		quoted = append(quoted, `"`+value[:cut]+`"`)
		value = value[cut:]
		if value == "" {
			return strings.Join(quoted, " ")
		}
	}
}

type cfCAAData struct {
	Flags int    `json:"flags"`
	Tag   string `json:"tag"`
	Value string `json:"value"`
}

// cfRecordPayload is what a create or update sends. proxied goes only with the
// types that carry it: Cloudflare rejects it on a TXT or MX record.
type cfRecordPayload struct {
	Type     string     `json:"type"`
	Name     string     `json:"name"`
	TTL      int        `json:"ttl"`
	Data     *cfCAAData `json:"data,omitempty"`
	Content  *string    `json:"content,omitempty"`
	Priority *int       `json:"priority,omitempty"`
	Proxied  *bool      `json:"proxied,omitempty"`
}

func cloudflarePayload(spec CloudflareDNSRecordSpec) (cfRecordPayload, error) {
	recordType := strings.ToUpper(spec.RecordType)
	ttl := spec.TTL
	if ttl == 0 {
		ttl = cloudflareAutoTTL
	}
	payload := cfRecordPayload{Type: recordType, Name: hostname(spec.Name), TTL: ttl}
	if recordType == "CAA" {
		flags, tag, value, ok := caaParts(spec.Content)
		if !ok {
			return payload, &ProviderError{Message: `a CAA value must look like: 0 issue "letsencrypt.org"`}
		}
		payload.Data = &cfCAAData{Flags: flags, Tag: tag, Value: value}
	} else {
		content := normalizedRecordContent(recordType, spec.Content)
		payload.Content = &content
	}
	if recordType == "MX" {
		if spec.Priority == nil {
			return payload, &ProviderError{Message: "an MX record needs a priority"}
		}
		payload.Priority = spec.Priority
	}
	if recordType == "A" || recordType == "AAAA" || recordType == "CNAME" {
		proxied := spec.Proxied
		payload.Proxied = &proxied
	}
	return payload, nil
}

func recordMatches(live cfRecord, spec CloudflareDNSRecordSpec) bool {
	recordType := strings.ToUpper(spec.RecordType)
	return strings.ToUpper(live.Type) == recordType &&
		hostname(live.Name) == hostname(spec.Name) &&
		normalizedRecordContent(recordType, live.Content) == normalizedRecordContent(recordType, spec.Content)
}

func recordStatus(zone string, live *cfRecord) CloudflareDNSRecordStatus {
	if live == nil {
		return CloudflareDNSRecordStatus{Zone: zone, TTL: cloudflareAutoTTL}
	}
	return CloudflareDNSRecordStatus{
		Zone: zone, RecordID: live.ID, Name: live.Name, RecordType: strings.ToUpper(live.Type),
		Content: live.Content, Priority: live.Priority, Proxied: live.Proxied, TTL: live.TTL,
	}
}

// findRecord is identity: the recorded id first, then name/type/value. A zone
// apex commonly holds several records of one type.
func findRecord(records []cfRecord, observed CloudflareDNSRecordObserved, spec CloudflareDNSRecordSpec) *cfRecord {
	recordID := strings.TrimSpace(observed.RecordID)
	for i := range records {
		if recordID != "" && records[i].ID == recordID {
			return &records[i]
		}
	}
	for i := range records {
		if recordMatches(records[i], spec) {
			return &records[i]
		}
	}
	return nil
}

func (r *Registry) cloudflareRecordTarget(ctx context.Context, spec CloudflareDNSRecordSpec, observed CloudflareDNSRecordObserved) (string, string, *cfRecord, error) {
	zone := hostname(spec.Zone)
	zoneID, err := r.cloudflareZoneID(ctx, zone)
	if err != nil {
		return zone, "", nil, err
	}
	records, err := r.cloudflareRecords(ctx, zoneID)
	if err != nil {
		return zone, zoneID, nil, err
	}
	return zone, zoneID, findRecord(records, observed, spec), nil
}

// writtenRecord is the record a create or update answered with.
func writtenRecord(raw json.RawMessage, err error) (*cfRecord, error) {
	if err != nil {
		return nil, err
	}
	record, err := cloudflareDecode[cfRecord](raw, "DNS record")
	if err != nil {
		return nil, err
	}
	return &record, nil
}

// cloudflareRecordReconcile makes one public DNS record match its declaration.
func (r *Registry) cloudflareRecordReconcile(ctx context.Context, spec CloudflareDNSRecordSpec, observed CloudflareDNSRecordObserved, apply bool) (Result, error) {
	zone, zoneID, live, err := r.cloudflareRecordTarget(ctx, spec, observed)
	if err != nil {
		return Result{}, err
	}
	desired, err := cloudflarePayload(spec)
	if err != nil {
		return Result{}, err
	}
	client := r.cloudflare(runtime.ConnectionProviderCloudflareDNS, "")
	if live == nil {
		if apply {
			if live, err = writtenRecord(cloudflareResult(client.DNSRecordsForAZoneCreateDNSRecordWithResponse(ctx, zoneID, desired))); err != nil {
				return Result{}, err
			}
		}
		return result(true, recordStatus(zone, live), "Created", "DNS record was created.", "Public DNS record created."), nil
	}
	if recordCurrent(*live, desired) {
		return result(false, recordStatus(zone, live), "Reconciled", "DNS record is current.", "Public DNS record unchanged."), nil
	}
	if apply {
		if live, err = writtenRecord(cloudflareResult(client.DNSRecordsForAZoneUpdateDNSRecordWithResponse(ctx, zoneID, live.ID, desired))); err != nil {
			return Result{}, err
		}
	}
	return result(true, recordStatus(zone, live), "Reconciled", "DNS record was updated.", "Public DNS record updated."), nil
}

// recordCurrent compares the live record in the shape of the desired payload.
func recordCurrent(live cfRecord, desired cfRecordPayload) bool {
	if strings.ToUpper(live.Type) != desired.Type || hostname(live.Name) != desired.Name || live.TTL != desired.TTL {
		return false
	}
	if desired.Data != nil {
		if live.Data == nil || *live.Data != *desired.Data {
			return false
		}
	} else if normalizedRecordContent(desired.Type, live.Content) != *desired.Content {
		return false
	}
	if desired.Priority != nil && (live.Priority == nil || *live.Priority != *desired.Priority) {
		return false
	}
	return desired.Proxied == nil || live.Proxied == *desired.Proxied
}

// cloudflareRecordDelete removes only the record this declaration owns, by id.
func (r *Registry) cloudflareRecordDelete(ctx context.Context, spec CloudflareDNSRecordSpec, observed CloudflareDNSRecordObserved, apply bool) (Result, error) {
	zone, zoneID, live, err := r.cloudflareRecordTarget(ctx, spec, observed)
	if err != nil {
		return Result{}, err
	}
	status := CloudflareDNSDeleteStatus{Zone: zone, Name: spec.Name, Removed: true}
	if live == nil {
		return result(false, status, "Absent", "No such record in Cloudflare.", "Public DNS record was already absent."), nil
	}
	if apply {
		if _, err := cloudflareRead(r.cloudflare(runtime.ConnectionProviderCloudflareDNS, "").DNSRecordsForAZoneDeleteDNSRecordWithResponse(ctx, zoneID, live.ID)); err != nil {
			return Result{}, err
		}
	}
	return result(true, status, "Removed", "DNS record was removed.", "Public DNS record removed."), nil
}

// cloudflareRegistrarDomains is what the registrar holds for every domain on the
// account, by name. A refusal is the zone sweep's refused registration part.
func (r *Registry) cloudflareRegistrarDomains(ctx context.Context) map[string]CloudflareRegistration {
	domains, err := r.cloudflareRegistrations(ctx)
	if err != nil {
		refuse(ctx, runtime.PartRegistration, "", "", err)
		return map[string]CloudflareRegistration{}
	}
	found := map[string]CloudflareRegistration{}
	for _, domain := range domains {
		if name := hostname(domain.DomainName); name != "" {
			found[name] = CloudflareRegistration{
				ExpiresAt: runtime.ISODate(domain.ExpiresAt), AutoRenew: domain.AutoRenew, Locked: domain.Locked,
				Status: string(domain.Status), Registrar: "Cloudflare", known: true,
			}
		}
	}
	return found
}

func (r *Registry) cloudflareRegistrations(ctx context.Context) ([]cfapi.RegistrarAPIRegistration, error) {
	account, err := r.cloudflareAnalyticsAccount(ctx, "")
	if err != nil {
		return nil, err
	}
	client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "")
	return cloudflareCursorPages[cfapi.RegistrarAPIRegistration]("registration", func(cursor *string) (vendorReply, error) {
		return client.RegistrarDomainRegistrationListWithResponse(ctx, account, &cfapi.RegistrarDomainRegistrationListParams{Cursor: cursor, PerPage: new(cloudflareAccountPerPage)})
	})
}

// cloudflareZonePosture reads how a zone answers over TLS through the account
// credential; the DNS token cannot. A refused setting is the zone's refused
// posture part, and the zone still reports.
func (r *Registry) cloudflareZonePosture(ctx context.Context, zoneID, zone string) map[string]string {
	found := map[string]string{}
	if zoneID == "" {
		return found
	}
	client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "")
	for _, setting := range zonePostureSettings {
		raw, err := cloudflareResult(client.ZoneSettingsGetSingleSettingWithResponse(ctx, zoneID, setting))
		var item cfStringSetting
		if err == nil && present(raw) {
			item, err = cloudflareDecode[cfStringSetting](raw, setting+" setting")
		}
		if err != nil {
			refuse(ctx, runtime.PartPosture, "", zone, err)
			return map[string]string{}
		}
		if item.Value != "" {
			found[setting] = item.Value
		}
	}
	return found
}

// cloudflareZoneInventory reports every zone the credential can see, declared
// or not: which of them HQ manages is an operator's decision.
func (r *Registry) cloudflareZoneInventory(ctx context.Context) ([]any, error) {
	connectionRef, _, doer := r.cloudflareDoer(runtime.ConnectionProviderCloudflareDNS, "")
	if doer.err != nil {
		return nil, doer.err
	}
	registrars := r.cloudflareRegistrarDomains(ctx)
	zones, err := r.cloudflareZones(ctx)
	if err != nil {
		return nil, err
	}
	found := []any{}
	for _, zone := range zones {
		if zone.Name == "" {
			continue
		}
		name := hostname(zone.Name)
		record := CloudflareZoneRecord{
			Zone: zone.Name, ConnectionRef: connectionRef, AccountID: zone.Account.ID,
			Status: string(zone.Status), Plan: zone.Plan.Name,
			Posture: r.cloudflareZonePosture(ctx, zone.ID, name),
		}
		registration := registrars[name]
		record.Registration = &registration
		found = append(found, record)
	}
	return found, nil
}

func (r *Registry) cloudflareRecordInventory(ctx context.Context) ([]any, error) {
	zones, err := r.cloudflareZones(ctx)
	if err != nil {
		return nil, err
	}
	found := []any{}
	for _, zone := range zones {
		if zone.Name == "" {
			continue
		}
		records, err := r.cloudflareRecords(ctx, zone.ID)
		if err != nil {
			return nil, err
		}
		for i := range records {
			if records[i].Type == "" || records[i].Name == "" {
				continue
			}
			found = append(found, recordStatus(zone.Name, &records[i]))
		}
	}
	return found, nil
}

// A probe answers whether the credential still works and what it reaches.

func (r *Registry) cloudflareDNSProbe(ctx context.Context, ref string) (ProbeResult, error) {
	expires, err := r.cloudflareTokenExpiry(ctx, runtime.ConnectionProviderCloudflareDNS, ref)
	if err != nil {
		return ProbeResult{}, err
	}
	zones, err := r.cloudflareZoneList(ctx, runtime.ConnectionProviderCloudflareDNS, ref, cloudflarePerPage)
	if err != nil {
		return ProbeResult{}, err
	}
	names := []string{}
	for _, zone := range namedZones(zones) {
		names = append(names, zone.Name)
	}
	slices.Sort(names)
	return ProbeResult{Detail: fmt.Sprintf("%d zones.", len(names)), Reaches: names, ExpiresAt: &expires}, nil
}

// cloudflareAPIProbe reports the analytics sites the account credential
// observes: both credentials see the same zones, so the sites tell them apart.
func (r *Registry) cloudflareAPIProbe(ctx context.Context, ref string) (ProbeResult, error) {
	expires, err := r.cloudflareTokenExpiry(ctx, runtime.ConnectionProviderCloudflareAPI, ref)
	if err != nil {
		return ProbeResult{}, err
	}
	account, err := r.cloudflareAnalyticsAccount(ctx, ref)
	if err != nil {
		return ProbeResult{}, err
	}
	sites, err := r.cloudflareAccountSites(ctx, account, ref)
	if err != nil {
		return ProbeResult{}, err
	}
	hosts := make([]string, 0, len(sites))
	for _, site := range sites {
		hosts = append(hosts, site.Host)
	}
	slices.Sort(hosts)
	measured := "sites"
	if len(hosts) == 1 {
		measured = "site"
	}
	return ProbeResult{Detail: fmt.Sprintf("%d analytics %s.", len(hosts), measured), Reaches: hosts, ExpiresAt: &expires}, nil
}

// cloudflareTokenExpiry verifies a credential and says when it expires; empty
// when it does not.
func (r *Registry) cloudflareTokenExpiry(ctx context.Context, provider runtime.ConnectionProvider, ref string) (string, error) {
	body, err := replyBody(r.cloudflare(provider, ref).UserAPITokensVerifyTokenWithResponse(ctx))
	if err != nil {
		return "", err
	}
	verified, err := cloudflareDecode[cfapi.IamTokenVerifyResponseSingleSegment](body, "token verification")
	return verified.Result.ExpiresOn, err
}
