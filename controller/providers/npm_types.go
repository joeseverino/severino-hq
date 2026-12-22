package providers

// What HQ declares for a proxy host, what it last observed, and what an action reports.

type NPMProxyHostSpec struct {
	ConnectionRef       string   `json:"connection_ref"`
	DomainNames         []string `json:"domain_names"`
	ForwardScheme       string   `json:"forward_scheme"`
	ForwardHost         string   `json:"forward_host"`
	ForwardPort         int      `json:"forward_port"`
	ForceSSL            bool     `json:"force_ssl"`
	HTTP2               bool     `json:"http2"`
	Websocket           bool     `json:"websocket"`
	CachingEnabled      bool     `json:"caching_enabled"`
	BlockExploits       bool     `json:"block_exploits"`
	AccessListID        int      `json:"access_list_id"`
	CertificateID       int      `json:"certificate_id"`
	AdvancedConfig      string   `json:"advanced_config"`
	ClientMaxBodySize   *int     `json:"client_max_body_size"`
	HSTSEnabled         bool     `json:"hsts_enabled"`
	HSTSSubdomains      bool     `json:"hsts_subdomains"`
	TrustForwardedProto bool     `json:"trust_forwarded_proto"`
	Serving             bool     `json:"serving"`
}

type NPMProxyHostObserved struct {
	ID          int      `json:"id,omitempty"`
	DomainNames []string `json:"domain_names,omitempty"`
}

type NPMProxyHostStatus struct {
	DomainNames []string `json:"domain_names"`
	Forward     string   `json:"forward"`
}

type NPMProxyHostDeleteStatus struct {
	DomainNames []string `json:"domain_names"`
	Removed     bool     `json:"removed"`
}
