package providers

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"sync"

	"github.com/joeseverino/severino-hq/controller/providers/cfapi"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What a Cloudflare account holds beyond its DNS, each list read once per sweep.

func (r *Registry) cloudflareAccount(ctx context.Context, ref string) (string, error) {
	return cached(ctx, "cloudflare-account:"+ref, func() (string, error) { return r.cloudflareAnalyticsAccount(ctx, ref) })
}

// cloudflareAt is one account, by the connection that reads it.
type cloudflareAt struct {
	ref, account string
	client       *cfapi.ClientWithResponses
}

// eachAccount is one kind read through each connection's account.
func eachAccount[T any](ctx context.Context, r *Registry, refs []string, read func(cloudflareAt) ([]T, error)) ([]T, error) {
	return eachConnection(ctx, refs, func(ref string) ([]T, error) {
		account, err := r.cloudflareAccount(ctx, ref)
		if err != nil {
			return nil, err
		}
		return read(cloudflareAt{ref: ref, account: account, client: r.cloudflare(runtime.ConnectionProviderCloudflareAPI, ref)})
	})
}

// accountList reads one of an account's lists page by page, each entry decoded into T.
func accountList[T any](what string, perPage int, read func(ctx context.Context, at cloudflareAt, page int) (vendorReply, error)) func(context.Context, cloudflareAt) ([]T, error) {
	return func(ctx context.Context, at cloudflareAt) ([]T, error) {
		return cloudflarePages[T](what, perPage, func(page int) (vendorReply, error) { return read(ctx, at, page) })
	}
}

var cloudflareD1List = accountList[cfapi.D1DatabaseResponse]("D1 database", cloudflarePerPage, func(ctx context.Context, at cloudflareAt, page int) (vendorReply, error) {
	return at.client.D1ListDatabasesWithResponse(ctx, at.account, &cfapi.D1ListDatabasesParams{Page: new(float32(page)), PerPage: new(float32(cloudflarePerPage))})
})

var cloudflareAccessAppList = accountList[cfAccessApp]("Access application", cloudflarePerPage, func(ctx context.Context, at cloudflareAt, page int) (vendorReply, error) {
	return at.client.AccessApplicationsListAccessApplicationsWithResponse(ctx, at.account, &cfapi.AccessApplicationsListAccessApplicationsParams{Page: new(page), PerPage: new(cloudflarePerPage)})
})

// cloudflareD1Databases reads each database once more: the list omits file_size.
func (r *Registry) cloudflareD1Databases(ctx context.Context) ([]runtime.CloudflareD1DatabaseRecord, error) {
	return eachAccount(ctx, r, r.refs(runtime.ConnectionProviderCloudflareAPI), eachItem(ctx, cloudflareD1List, func(at cloudflareAt, database cfapi.D1DatabaseResponse) runtime.CloudflareD1DatabaseRecord {
		size, err := cloudflareD1Size(ctx, at, database.UUID)
		if err != nil {
			refuse(ctx, runtime.PartFileSize, at.ref, database.Name, err)
		}
		return runtime.CloudflareD1DatabaseRecord{ConnectionRef: at.ref, AccountID: at.account, Name: database.Name, UUID: database.UUID, CreatedAt: database.CreatedAt, Version: database.Version, FileSize: size}
	}))
}

// cloudflareD1Size is a database's size in bytes; the list omits it.
func cloudflareD1Size(ctx context.Context, at cloudflareAt, uuid string) (*int, error) {
	raw, err := cloudflareResult(at.client.D1GetDatabaseWithResponse(ctx, at.account, uuid))
	if err != nil || !present(raw) {
		return nil, err
	}
	detail, err := cloudflareDecode[struct {
		FileSize *int `json:"file_size"`
	}](raw, "D1 database")
	return detail.FileSize, err
}

// accessDestination is what one destination names: a public one's hostname and
// the path it is held to, any other's hostname, and "" for a CIDR.
func accessDestination(kind, uri, name string) string {
	if kind != "public" {
		return hostname(name)
	}
	if _, after, found := strings.Cut(uri, "://"); found {
		uri = after
	}
	host, path, _ := strings.Cut(uri, "/")
	if path == "" {
		return hostname(host)
	}
	return hostname(host) + "/" + path
}

// accessDestinations are the hostnames, each with its path, that an
// application's destinations name.
func accessDestinations(app cfAccessApp) []string {
	named := []string{}
	for _, destination := range app.Destinations {
		if name := accessDestination(destination.Type, destination.URI, destination.Hostname); name != "" && !slices.Contains(named, name) {
			named = append(named, name)
		}
	}
	return named
}

func accessPolicies(app cfAccessApp) []runtime.AccessPolicyRecord {
	found := []runtime.AccessPolicyRecord{}
	for _, policy := range app.Policies {
		found = append(found, runtime.AccessPolicyRecord{ID: policy.ID, Name: policy.Name})
	}
	return found
}

func (r *Registry) cloudflareAccessApps(ctx context.Context) ([]runtime.CloudflareAccessAppRecord, error) {
	return eachAccount(ctx, r, r.refs(runtime.ConnectionProviderCloudflareAPI), eachItem(ctx, cloudflareAccessAppList, func(at cloudflareAt, app cfAccessApp) runtime.CloudflareAccessAppRecord {
		return runtime.CloudflareAccessAppRecord{
			ConnectionRef: at.ref, AccountID: at.account, ID: app.ID, Name: app.Name, Type: app.Type, Domain: app.Domain,
			Destinations: accessDestinations(app), SessionDuration: app.SessionDuration, Policies: accessPolicies(app),
		}
	}))
}

// appsAdmitting names the applications whose policies include the token.
func appsAdmitting(apps []cfAccessApp, tokenID string) []runtime.AccessAppRef {
	found := []runtime.AccessAppRef{}
	for _, app := range apps {
		if appAdmits(app, tokenID) {
			found = append(found, runtime.AccessAppRef{ID: app.ID, Name: app.Name})
		}
	}
	return found
}

func appAdmits(app cfAccessApp, tokenID string) bool {
	for _, policy := range app.Policies {
		for _, rule := range policy.Include {
			if rule.AnyValidServiceToken != nil || (rule.ServiceToken != nil && rule.ServiceToken.TokenID == tokenID) {
				return true
			}
		}
	}
	return false
}

// cloudflareServiceTokens reads service tokens and the applications that admit
// them. The client ID is never read into a record.
func (r *Registry) cloudflareServiceTokens(ctx context.Context) ([]runtime.CloudflareAccessServiceTokenRecord, error) {
	return eachAccount(ctx, r, r.refs(runtime.ConnectionProviderCloudflareAPI), func(at cloudflareAt) ([]runtime.CloudflareAccessServiceTokenRecord, error) {
		// Read at the first token, once for them all.
		apps := sync.OnceValues(func() ([]cfAccessApp, error) {
			apps, err := cloudflareAccessAppList(ctx, at)
			if err != nil {
				refuse(ctx, runtime.PartApps, at.ref, "", err)
			}
			return apps, err
		})
		return eachItem(ctx, accountList[cfapi.AccessServiceTokens]("service token", cloudflarePerPage, func(ctx context.Context, at cloudflareAt, page int) (vendorReply, error) {
			return at.client.AccessServiceTokensListServiceTokensWithResponse(ctx, at.account, &cfapi.AccessServiceTokensListServiceTokensParams{Page: new(page), PerPage: new(cloudflarePerPage)})
		}), func(at cloudflareAt, token cfapi.AccessServiceTokens) runtime.CloudflareAccessServiceTokenRecord {
			record := runtime.CloudflareAccessServiceTokenRecord{ConnectionRef: at.ref, ID: token.ID, Name: token.Name, ExpiresAt: token.ExpiresAt, CreatedAt: token.CreatedAt}
			if apps, err := apps(); err == nil {
				record.Apps = new(appsAdmitting(apps, token.ID))
			}
			return record
		})(at)
	})
}

// cloudflareTunnels reads tunnels, their ingress and live connections; the
// list's connections field is deprecated and is not read.
func (r *Registry) cloudflareTunnels(ctx context.Context) ([]runtime.CloudflareTunnelRecord, error) {
	return eachAccount(ctx, r, r.refs(runtime.ConnectionProviderCloudflareAPI), eachItem(ctx, accountList[cfapi.TunnelCfdTunnel]("tunnel", cloudflarePerPage, func(ctx context.Context, at cloudflareAt, page int) (vendorReply, error) {
		return at.client.CloudflareTunnelListCloudflareTunnelsWithResponse(ctx, at.account, &cfapi.CloudflareTunnelListCloudflareTunnelsParams{IsDeleted: new(false), Page: new(float32(page)), PerPage: new(float32(cloudflarePerPage))})
	}), func(at cloudflareAt, tunnel cfapi.TunnelCfdTunnel) runtime.CloudflareTunnelRecord {
		ref, account, client := at.ref, at.account, at.client
		record := runtime.CloudflareTunnelRecord{ConnectionRef: ref, AccountID: account, ID: tunnel.ID, Name: tunnel.Name, Status: string(tunnel.Status), CreatedAt: tunnel.CreatedAt, ConnsActiveAt: tunnel.ConnsActiveAt}
		if config, err := cloudflareOptional[cfapi.TunnelConfiguration](cloudflareResult(client.CloudflareTunnelConfigurationGetConfigurationWithResponse(ctx, account, tunnel.ID))); err != nil {
			refuse(ctx, runtime.PartConfiguration, ref, record.Name, err)
		} else {
			source := string(config.Source)
			ingress := []runtime.TunnelIngressRecord{}
			for _, rule := range config.Config.Ingress {
				if rule.Hostname != "" {
					ingress = append(ingress, runtime.TunnelIngressRecord{Hostname: rule.Hostname, Service: rule.Service})
				}
			}
			record.ConfigSource, record.Ingress = &source, &ingress
		}
		if clients, err := cloudflareOptional[[]cfapi.TunnelTunnelClient](cloudflareResult(client.CloudflareTunnelListCloudflareTunnelConnectionsWithResponse(ctx, account, tunnel.ID))); err != nil {
			refuse(ctx, runtime.PartConnections, ref, record.Name, err)
		} else {
			connections := []runtime.TunnelConnectionRecord{}
			for _, client := range clients {
				for _, connection := range client.Conns {
					version := client.Version
					if version == "" {
						version = connection.ClientVersion
					}
					connections = append(connections, runtime.TunnelConnectionRecord{Version: version, Colo: connection.ColoName, OriginIP: connection.OriginIP})
				}
			}
			record.Connections = &connections
		}
		return record
	}))
}

// cloudflareEdgeCertificates reads certificate packs on every zone the account
// credential sees. A zone whose packs are refused is a refused part on that
// zone; every zone refused is a refused read.
func (r *Registry) cloudflareEdgeCertificates(ctx context.Context) ([]runtime.CloudflareEdgeCertificateRecord, error) {
	return eachConnection(ctx, r.refs(runtime.ConnectionProviderCloudflareAPI), func(ref string) ([]runtime.CloudflareEdgeCertificateRecord, error) {
		zones, err := r.cloudflareZones(ctx, ref)
		if err != nil {
			return nil, err
		}
		client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, ref)
		return gather(namedZones(zones), "every zone refused its certificate packs", eachItem(ctx, func(ctx context.Context, zone cfapi.ZonesZone) ([]cfapi.TLSCertificatesAndHostnamesCertificatePack, error) {
			return cloudflarePages[cfapi.TLSCertificatesAndHostnamesCertificatePack]("certificate pack", cloudflareAccountPerPage, func(page int) (vendorReply, error) {
				return client.CertificatePacksListCertificatePacksWithResponse(ctx, zone.ID, &cfapi.CertificatePacksListCertificatePacksParams{Page: new(float32(page)), PerPage: new(float32(cloudflareAccountPerPage)), Status: new(cfapi.All)})
			})
		}, func(zone cfapi.ZonesZone, pack cfapi.TLSCertificatesAndHostnamesCertificatePack) runtime.CloudflareEdgeCertificateRecord {
			hosts := []string(pack.Hosts)
			if hosts == nil {
				hosts = []string{}
			}
			return runtime.CloudflareEdgeCertificateRecord{
				ConnectionRef: ref, AccountID: zone.Account.ID, Zone: hostname(zone.Name), ID: pack.ID, Type: string(pack.Type),
				Hosts: hosts, Status: string(pack.Status), CertificateAuthority: string(pack.CertificateAuthority), ExpiresOn: earliestExpiry(pack),
			}
		}), func(zone cfapi.ZonesZone, err error) { refuse(ctx, runtime.PartWhole, ref, hostname(zone.Name), err) })
	})
}

// cloudflareOptional decodes a result that may be absent or null, which reads
// as the zero value.
func cloudflareOptional[T any](raw json.RawMessage, err error) (T, error) {
	var zero T
	if err != nil || !present(raw) {
		return zero, err
	}
	return cloudflareDecode[T](raw, "result")
}

func namedZones(zones []cfapi.ZonesZone) []cfapi.ZonesZone {
	named := []cfapi.ZonesZone{}
	for _, zone := range zones {
		if zone.Name != "" {
			named = append(named, zone)
		}
	}
	return named
}

func earliestExpiry(pack cfapi.TLSCertificatesAndHostnamesCertificatePack) string {
	dates := []string{}
	for _, certificate := range pack.Certificates {
		if certificate.ExpiresOn != "" {
			dates = append(dates, certificate.ExpiresOn)
		}
	}
	slices.Sort(dates)
	if len(dates) == 0 {
		return ""
	}
	return dates[0]
}
