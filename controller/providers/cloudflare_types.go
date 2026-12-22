package providers

import "encoding/json"

// Cloudflare kind payloads: spec and observed arrive opaque in the bridge
// contract; statuses and records are what HQ stores for the kind.

type CloudflareDNSRecordSpec struct {
	Zone       string `json:"zone"`
	Name       string `json:"name"`
	RecordType string `json:"record_type"`
	Content    string `json:"content"`
	TTL        int    `json:"ttl"` // 1 is automatic
	Priority   *int   `json:"priority"`
	Proxied    bool   `json:"proxied"`
}

type CloudflareDNSRecordObserved struct {
	RecordID string `json:"record_id"`
}

// CloudflareDNSRecordStatus carries the live record: priority is null on a
// record type that has none.
type CloudflareDNSRecordStatus struct {
	Zone       string `json:"zone"`
	RecordID   string `json:"record_id"`
	Name       string `json:"name"`
	RecordType string `json:"record_type"`
	Content    string `json:"content"`
	Priority   *int   `json:"priority"`
	Proxied    bool   `json:"proxied"`
	TTL        int    `json:"ttl"`
}

type CloudflareDNSDeleteStatus struct {
	Zone    string `json:"zone"`
	Name    string `json:"name"`
	Removed bool   `json:"removed"`
}

type CloudflareZoneRecord struct {
	Zone          string                  `json:"zone"`
	ConnectionRef string                  `json:"connection_ref"`
	AccountID     string                  `json:"account_id"`
	Status        string                  `json:"status"`
	Plan          string                  `json:"plan"`
	Posture       map[string]string       `json:"posture"`
	Registration  *CloudflareRegistration `json:"registration"`
}

// CloudflareRegistration marshals as {} when the registrar holds nothing.
type CloudflareRegistration struct {
	ExpiresAt string `json:"expires_at,omitempty"`
	AutoRenew bool   `json:"auto_renew,omitempty"`
	Locked    bool   `json:"locked,omitempty"`
	Status    string `json:"status,omitempty"`
	Registrar string `json:"registrar,omitempty"`
	known     bool
}

func (c CloudflareRegistration) MarshalJSON() ([]byte, error) {
	if !c.known {
		return []byte("{}"), nil
	}
	return json.Marshal(struct {
		ExpiresAt string `json:"expires_at"`
		AutoRenew bool   `json:"auto_renew"`
		Locked    bool   `json:"locked"`
		Status    string `json:"status"`
		Registrar string `json:"registrar"`
	}{c.ExpiresAt, c.AutoRenew, c.Locked, c.Status, c.Registrar})
}

type CloudflareAnalyticsSite struct {
	SiteTag       string `json:"site_tag"`
	Host          string `json:"host"`
	Account       string `json:"account,omitempty"`
	ConnectionRef string `json:"connection_ref,omitempty"`
}

// Cloudflare answers the generated cfapi types cannot decode, each typed here
// with the fields read. Each names why.

// cfRecord: the spec models a DNS record as a 20-way oneOf with no accessor
// for the fields every variant shares.
type cfRecord struct {
	ID       string     `json:"id"`
	Type     string     `json:"type"`
	Name     string     `json:"name"`
	Content  string     `json:"content"`
	Priority *int       `json:"priority"`
	TTL      int        `json:"ttl"`
	Proxied  bool       `json:"proxied"`
	Data     *cfCAAData `json:"data"`
}

// cfStringSetting: a zone setting's value is a 60-way oneOf; every posture
// setting read (zonePostureSettings) is a string.
type cfStringSetting struct {
	Value string `json:"value"`
}

// cfAccessApp: the spec's application list is 11 anonymous oneOf variants with
// no discriminator; these are the fields every variant shares.
type cfAccessApp struct {
	ID              string `json:"id"`
	Name            string `json:"name"`
	Type            string `json:"type"`
	Domain          string `json:"domain"`
	SessionDuration string `json:"session_duration"`
	Destinations    []struct {
		Type     string `json:"type"`
		URI      string `json:"uri"`
		Hostname string `json:"hostname"`
	} `json:"destinations"`
	Policies []struct {
		ID      string `json:"id"`
		Name    string `json:"name"`
		Include []struct {
			AnyValidServiceToken *struct{} `json:"any_valid_service_token"`
			ServiceToken         *struct {
				TokenID string `json:"token_id"`
			} `json:"service_token"`
		} `json:"include"`
	} `json:"policies"`
}

// cfRuleset is a ruleset as listed and as read: rules are a oneOf over every
// action, so each is decoded as a redirect only when its action is one.
type cfRuleset struct {
	ID    string          `json:"id"`
	Phase string          `json:"phase"`
	Rules []cfRulesetRule `json:"rules"`
}

type cfRulesetRule struct {
	ID               string          `json:"id"`
	Action           string          `json:"action"`
	Description      string          `json:"description"`
	Expression       string          `json:"expression"`
	Enabled          *bool           `json:"enabled"` // absent means enabled
	ActionParameters json.RawMessage `json:"action_parameters"`
}

// cfPageRule: page rule actions are a oneOf of about thirty settings with no
// accessor for the id that tells them apart; only forwarding_url is decoded.
type cfPageRule struct {
	ID      string             `json:"id"`
	Status  string             `json:"status"`
	Actions []cfPageRuleAction `json:"actions"`
	Targets []struct {
		Target     string `json:"target"`
		Constraint struct {
			Value string `json:"value"`
		} `json:"constraint"`
	} `json:"targets"`
}

type cfPageRuleAction struct {
	ID    string          `json:"id"`
	Value json.RawMessage `json:"value"`
}

type cfForwardingURL struct {
	URL        string `json:"url"`
	StatusCode *int   `json:"status_code"`
}
