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
	act(r, runtime.ActionCloudflareDNSRecordReconcile, r.cloudflareRecordReconcile)
	act(r, runtime.ActionCloudflareDNSRecordDelete, r.cloudflareRecordDelete)
	act(r, runtime.ActionCloudflareContactInboxReconcile, r.contactInboxReconcile)
	act(r, runtime.ActionCloudflareZoneTLSReconcile, r.cloudflareZoneTLSReconcile)
	act(r, runtime.ActionCloudflareWorkersDevReconcile, r.cloudflareWorkersDevClose)
	act(r, runtime.ActionCloudflareAccessNamesReconcile, r.cloudflareAccessNamesRemove)
	read(r, runtime.ResourceKindCloudflareZone, r.cloudflareZoneInventory)
	read(r, runtime.ResourceKindCloudflareDNSRecord, r.cloudflareRecordInventory)
	read(r, runtime.ResourceKindCloudflareD1Database, r.cloudflareD1Databases)
	read(r, runtime.ResourceKindCloudflareContactSubmission, r.cloudflareContactSubmissions)
	read(r, runtime.ResourceKindCloudflareAccessApp, r.cloudflareAccessApps)
	read(r, runtime.ResourceKindCloudflareAccessServiceToken, r.cloudflareServiceTokens)
	read(r, runtime.ResourceKindCloudflareTunnel, r.cloudflareTunnels)
	read(r, runtime.ResourceKindCloudflareEdgeCertificate, r.cloudflareEdgeCertificates)
	read(r, runtime.ResourceKindCloudflareRedirect, r.cloudflareRedirects)
	read(r, runtime.ResourceKindCloudflareWorker, r.cloudflareWorkers)
	read(r, runtime.ResourceKindCloudflareAlert, r.cloudflareAlerts)
	read(r, runtime.ResourceKindCloudflareAPIToken, r.cloudflareTokens)
	r.probe(runtime.ConnectionProviderCloudflareAPI, r.cloudflareProbe)
}

// cloudflareAutoTTL is the TTL Cloudflare reads as automatic.
const cloudflareAutoTTL = 1

// cloudflareZoneID resolves a zone name once per controller; ids do not change.
func (r *Registry) cloudflareZoneID(ctx context.Context, zone string) (string, error) {
	wanted := hostname(zone)
	r.snapshotMu.Lock()
	id, found := r.zoneIDs[wanted]
	r.snapshotMu.Unlock()
	if found {
		return id, nil
	}
	zones, err := r.cloudflareZones(ctx, "")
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
	client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "")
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

func cloudflarePayload(spec runtime.CloudflareDNSRecordSpec) (cfRecordPayload, error) {
	recordType := strings.ToUpper(string(spec.RecordType))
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

func recordMatches(live cfRecord, spec runtime.CloudflareDNSRecordSpec) bool {
	recordType := strings.ToUpper(string(spec.RecordType))
	return strings.ToUpper(live.Type) == recordType &&
		hostname(live.Name) == hostname(spec.Name) &&
		normalizedRecordContent(recordType, live.Content) == normalizedRecordContent(recordType, spec.Content)
}

func recordStatus(zone string, live *cfRecord) runtime.CloudflareDNSRecordRecord {
	if live == nil {
		return runtime.CloudflareDNSRecordRecord{Zone: zone, TTL: cloudflareAutoTTL}
	}
	return runtime.CloudflareDNSRecordRecord{
		Zone: zone, RecordID: live.ID, Name: live.Name, RecordType: strings.ToUpper(live.Type),
		Content: live.Content, Priority: live.Priority, Proxied: live.Proxied, TTL: live.TTL,
	}
}

// findRecord is identity: the recorded id first, then name/type/value. A zone
// apex commonly holds several records of one type.
func findRecord(records []cfRecord, observed runtime.CloudflareDNSRecordRecord, spec runtime.CloudflareDNSRecordSpec) *cfRecord {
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

func (r *Registry) cloudflareRecordTarget(ctx context.Context, spec runtime.CloudflareDNSRecordSpec, observed runtime.CloudflareDNSRecordRecord) (string, string, *cfRecord, error) {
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
func (r *Registry) cloudflareRecordReconcile(ctx context.Context, spec runtime.CloudflareDNSRecordSpec, observed runtime.CloudflareDNSRecordRecord, apply bool) (Result, error) {
	zone, zoneID, live, err := r.cloudflareRecordTarget(ctx, spec, observed)
	if err != nil {
		return Result{}, err
	}
	desired, err := cloudflarePayload(spec)
	if err != nil {
		return Result{}, err
	}
	client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "")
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
func (r *Registry) cloudflareRecordDelete(ctx context.Context, spec runtime.CloudflareDNSRecordSpec, observed runtime.CloudflareDNSRecordRecord, apply bool) (Result, error) {
	zone, zoneID, live, err := r.cloudflareRecordTarget(ctx, spec, observed)
	if err != nil {
		return Result{}, err
	}
	status := runtime.CloudflareDNSRecordDeleteStatus{Zone: zone, Name: spec.Name, Removed: true}
	if live == nil {
		return result(false, status, "Absent", "No such record in Cloudflare.", "Public DNS record was already absent."), nil
	}
	if apply {
		if _, err := cloudflareRead(r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "").DNSRecordsForAZoneDeleteDNSRecordWithResponse(ctx, zoneID, live.ID)); err != nil {
			return Result{}, err
		}
	}
	return result(true, status, "Removed", "DNS record was removed.", "Public DNS record removed."), nil
}

// cloudflareRegistrarDomains is what the registrar holds for every domain on the
// account, by name. A refusal is the zone sweep's refused registration part.
func (r *Registry) cloudflareRegistrarDomains(ctx context.Context) map[string]runtime.DomainRegistration {
	domains, err := r.cloudflareRegistrations(ctx)
	if err != nil {
		refuse(ctx, runtime.PartRegistration, "", "", err)
		return map[string]runtime.DomainRegistration{}
	}
	found := map[string]runtime.DomainRegistration{}
	for _, domain := range domains {
		if name := hostname(domain.DomainName); name != "" {
			found[name] = runtime.DomainRegistration{
				ExpiresAt: runtime.ISODate(domain.ExpiresAt), AutoRenew: domain.AutoRenew, Locked: domain.Locked,
				Status: string(domain.Status), Registrar: "Cloudflare",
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

// cloudflareZonePosture reads how a zone answers over TLS. A refused setting is the zone's refused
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
func (r *Registry) cloudflareZoneInventory(ctx context.Context) ([]runtime.CloudflareZoneRecord, error) {
	connectionRef, _, doer := r.cloudflareDoer(runtime.ConnectionProviderCloudflareAPI, "")
	if doer.err != nil {
		return nil, doer.err
	}
	registrars := r.cloudflareRegistrarDomains(ctx)
	zones, err := r.cloudflareZones(ctx, "")
	if err != nil {
		return nil, err
	}
	found := []runtime.CloudflareZoneRecord{}
	for _, zone := range zones {
		if zone.Name == "" {
			continue
		}
		name := hostname(zone.Name)
		record := runtime.CloudflareZoneRecord{
			Zone: zone.Name, ConnectionRef: connectionRef, AccountID: zone.Account.ID,
			Status: string(zone.Status), Plan: zone.Plan.Name,
			Posture: r.cloudflareZonePosture(ctx, zone.ID, name),
		}
		if registration, held := registrars[name]; held {
			record.Registration = &registration
		}
		found = append(found, record)
	}
	return found, nil
}

func (r *Registry) cloudflareRecordInventory(ctx context.Context) ([]runtime.CloudflareDNSRecordRecord, error) {
	connectionRef, _, _ := r.cloudflareDoer(runtime.ConnectionProviderCloudflareAPI, "")
	zones, err := r.cloudflareZones(ctx, "")
	if err != nil {
		return nil, err
	}
	found := []runtime.CloudflareDNSRecordRecord{}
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
			record := recordStatus(zone.Name, &records[i])
			record.ConnectionRef = connectionRef
			found = append(found, record)
		}
	}
	return found, nil
}

// A probe answers whether the credential still works and what it reaches.

func (r *Registry) cloudflareProbe(ctx context.Context, ref string) (ProbeResult, error) {
	expires, err := r.cloudflareTokenExpiry(ctx, runtime.ConnectionProviderCloudflareAPI, ref)
	if err != nil {
		return ProbeResult{}, err
	}
	zones, err := r.cloudflareZones(ctx, ref)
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
