package providers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"reflect"
	"regexp"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/providers/npmapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// NPM's records decode into the vendored spec's models (npmapi), corrected to
// NPM's wire types by api/vendor/npm/overlay.yaml. A record that does not
// decode fails the read; nothing is coerced.

func (r *Registry) admitNPM() {
	act(r, runtime.ActionNPMProxyHostReconcile, r.npmReconcile)
	act(r, runtime.ActionNPMProxyHostDelete, r.npmDelete)
	read(r, runtime.ResourceKindNPMProxyHost, r.npmInventory)
	read(r, runtime.ResourceKindNPMCertificate, npmEachConnection(r, r.npmCertificates, func(rec *runtime.NPMCertificateRecord, ref string) { rec.ConnectionRef = ref }))
	read(r, runtime.ResourceKindNPMRedirect, npmEachConnection(r, r.npmRedirects, func(rec *runtime.NPMRedirectRecord, ref string) { rec.ConnectionRef = ref }))
	read(r, runtime.ResourceKindNPMDeadHost, npmEachConnection(r, r.npmDeadHosts, func(rec *runtime.NPMDeadHostRecord, ref string) { rec.ConnectionRef = ref }))
	read(r, runtime.ResourceKindNPMStream, npmEachConnection(r, r.npmStreams, func(rec *runtime.NPMStreamRecord, ref string) { rec.ConnectionRef = ref }))
	read(r, runtime.ResourceKindNPMAccessList, npmEachConnection(r, r.npmAccessLists, func(rec *runtime.NPMAccessListRecord, ref string) { rec.ConnectionRef = ref }))
	r.probe(runtime.ConnectionProviderNPM, func(ctx context.Context, ref string) (ProbeResult, error) {
		if _, _, _, err := r.npmSession(ctx, ref); err != nil {
			return ProbeResult{}, err
		}
		return ProbeResult{Detail: "Authenticated.", Reaches: []string{}}, nil
	})
}

// npmEachConnection gathers one kind across every NPM connection, stamping
// each record with the connection it came from.
func npmEachConnection[T any](r *Registry, read func(context.Context, string) ([]T, error), stamp func(*T, string)) func(context.Context) ([]T, error) {
	return func(ctx context.Context) ([]T, error) {
		return eachConnection(ctx, r.refs(runtime.ConnectionProviderNPM), eachItem(ctx, read, func(ref string, record T) T {
			stamp(&record, ref)
			return record
		}))
	}
}

// npmSession signs in to one NPM connection, once per sweep: the ref the
// connection is held under, NPM's API address, and the token's header.
func (r *Registry) npmSession(ctx context.Context, ref string) (string, string, map[string]string, error) {
	connection, err := r.Supplied.For(runtime.ConnectionProviderNPM, ref)
	if err != nil {
		return "", "", nil, err
	}
	login, err := runtime.Need(connection.Login)
	if err != nil {
		return "", "", nil, err
	}
	base, err := npmBase(login.URL)
	if err != nil {
		return "", "", nil, err
	}
	token, err := cached(ctx, "npm-token:"+base+":"+connection.Ref, func() (string, error) {
		signIn := &npmapi.ClientWithResponses{ClientInterface: &npmapi.API{Server: base, Client: vendorDoer{r: r}}}
		answer, err := json200(signIn.RequestTokenWithResponse(ctx, npmapi.RequestTokenJSONRequestBody{Identity: login.Username, Secret: login.Password.Reveal()}))
		if err != nil {
			return "", fmt.Errorf("npm sign-in: %w", err)
		}
		token, err := answer.AsTokenObject()
		if err != nil || token.Token == "" {
			return "", &ProviderError{Message: "npm sign-in returned no token", Err: err}
		}
		return token.Token, nil
	})
	if err != nil {
		return "", "", nil, err
	}
	mask.Learn(token)
	return connection.Ref, base, map[string]string{"Authorization": "Bearer " + token}, nil
}

// npm is the generated client for one NPM connection, signed in. Within a
// sweep it reads each list once whichever kinds need it (cached). A sign-in
// that fails fails every call, as npmSessionFailed.
func (r *Registry) npm(ctx context.Context, ref string) *npmapi.ClientWithResponses {
	held, base, headers, err := r.npmSession(ctx, ref)
	doer := vendorDoer{r: r, headers: headers, cache: "npm:" + held}
	if err != nil {
		doer.err = npmSessionFailed{err}
	}
	return &npmapi.ClientWithResponses{ClientInterface: &npmapi.API{Server: base, Client: doer}}
}

// npmBase is NPM's API address, under /api whether or not the connection names it.
func npmBase(address string) (string, error) {
	base, err := url.Parse(strings.TrimRight(address, "/"))
	if err != nil {
		return "", &ProviderError{Message: "npm API address is not a URL", Failure: runtime.FailureClassAddress}
	}
	base.Path = strings.TrimRight(base.Path, "/")
	if !strings.HasSuffix(base.Path, "/api") {
		base.Path += "/api"
	}
	return base.String() + "/", nil
}

// npmSource is one NPM list, the call that reads it, and what NPM's
// permission for it is called.
type npmSource[T any] struct {
	list  func(context.Context, *npmapi.ClientWithResponses) ([]T, error)
	needs string
	what  string
}

var (
	npmProxyHosts = npmSource[npmapi.ProxyHostObject]{func(ctx context.Context, c *npmapi.ClientWithResponses) ([]npmapi.ProxyHostObject, error) {
		return json200(c.GetProxyHostsWithResponse(ctx, nil))
	}, "proxy_hosts: view", "proxy host list"}
	npmRedirectionHosts = npmSource[npmapi.RedirectionHostObject]{func(ctx context.Context, c *npmapi.ClientWithResponses) ([]npmapi.RedirectionHostObject, error) {
		return json200(c.GetRedirectionHostsWithResponse(ctx, nil))
	}, "redirection_hosts: view", "redirection host list"}
	npmDeadHostsSource = npmSource[npmapi.DeadHostObject]{func(ctx context.Context, c *npmapi.ClientWithResponses) ([]npmapi.DeadHostObject, error) {
		return json200(c.GetDeadHostsWithResponse(ctx, nil))
	}, "dead_hosts: view", "404 host list"}
	npmStreamsSource = npmSource[npmapi.StreamObject]{func(ctx context.Context, c *npmapi.ClientWithResponses) ([]npmapi.StreamObject, error) {
		return json200(c.GetStreamsWithResponse(ctx, nil))
	}, "streams: view", "stream list"}
	npmCertificatesSource = npmSource[npmapi.CertificateObject]{func(ctx context.Context, c *npmapi.ClientWithResponses) ([]npmapi.CertificateObject, error) {
		return json200(c.GetCertificatesWithResponse(ctx, nil))
	}, "certificates: view", "certificate list"}
	npmAccessListsSource = npmSource[npmapi.AccessListObject]{func(ctx context.Context, c *npmapi.ClientWithResponses) ([]npmapi.AccessListObject, error) {
		return json200(c.GetAccessListsWithResponse(ctx, &npmapi.GetAccessListsParams{Expand: &[]npmapi.GetAccessListsParamsExpand{npmapi.GetAccessListsParamsExpandItems, npmapi.GetAccessListsParamsExpandClients}}))
	}, "access_lists: view", "access list list"}
)

// npmSessionFailed marks an error from signing in, as opposed to one from the
// list endpoint, which npmRead words with the list's name.
type npmSessionFailed struct{ error }

func (e npmSessionFailed) Unwrap() error { return e.error }

// npmFetchFailure is a list read's failure as the reader reports it.
func npmFetchFailure(err error, what, needs string) error {
	if session, ok := errors.AsType[npmSessionFailed](err); ok {
		return session.error
	}
	return readRefused(err, what, needs)
}

// npmRead is one list endpoint's records, read through the sweep's snapshot.
func npmRead[T any](ctx context.Context, r *Registry, ref string, src npmSource[T]) ([]T, error) {
	items, err := src.list(ctx, r.npm(ctx, ref))
	if err != nil {
		return nil, npmFetchFailure(err, src.what, src.needs)
	}
	return items, nil
}

// npmProxyHostList reads the proxy hosts through client: the actions that
// write pass a fresh one, deciding from the live list, never the sweep's.
func npmProxyHostList(ctx context.Context, client *npmapi.ClientWithResponses) ([]npmapi.ProxyHostObject, error) {
	hosts, err := npmProxyHosts.list(ctx, client)
	if session, ok := errors.AsType[npmSessionFailed](err); ok {
		return nil, session.error
	}
	if err != nil {
		return nil, fmt.Errorf("npm %s: %w", npmProxyHosts.what, err)
	}
	return hosts, nil
}

// npmID is a record's id; NPM always gives one, so a record without it is malformed.
func npmID(id *npmapi.Id, what string) (int, error) {
	if id == nil {
		return 0, &ProviderError{Message: "npm " + what + " record has no id"}
	}
	return int(*id), nil
}

func matchingHosts(hosts []npmapi.ProxyHostObject, domains []string) []npmapi.ProxyHostObject {
	out := []npmapi.ProxyHostObject{}
	for _, host := range hosts {
		if reflect.DeepEqual(sortedCopy(host.DomainNames), domains) {
			out = append(out, host)
		}
	}
	return out
}

// npmProxyHostRequest is the body NPM takes to create a proxy host, and
// whole, to update one. Locations and Meta are NPM's own, carried forward on
// update; HQ never decides them.
type npmProxyHostRequest = npmapi.CreateProxyHostJSONRequestBody

func npmDesired(spec runtime.NPMProxyHostSpec, domains []string) npmProxyHostRequest {
	return npmProxyHostRequest{
		DomainNames:           domains,
		CertificateId:         new(npmapi.CertificateId(deref(spec.CertificateID))),
		Locations:             new(json.RawMessage("[]")),
		Meta:                  new(json.RawMessage("{}")),
		ForwardScheme:         npmapi.ForwardScheme(spec.ForwardScheme),
		ForwardHost:           spec.ForwardHost,
		ForwardPort:           spec.ForwardPort,
		CachingEnabled:        new(npmapi.Flag(spec.CachingEnabled)),
		BlockExploits:         new(npmapi.Flag(spec.BlockExploits)),
		AccessListId:          new(npmapi.AccessListId(spec.AccessListID)),
		HstsEnabled:           new(npmapi.Flag(spec.HstsEnabled)),
		HstsSubdomains:        new(npmapi.Flag(spec.HstsSubdomains)),
		TrustForwardedProto:   new(npmapi.Flag(spec.TrustForwardedProto)),
		AdvancedConfig:        new(npmAdvanced(spec)),
		AllowWebsocketUpgrade: new(npmapi.Flag(spec.Websocket)),
		SslForced:             new(npmapi.Flag(spec.ForceSsl)),
		Http2Support:          new(npmapi.Flag(spec.Http2)),
		Enabled:               new(npmapi.Flag(spec.Serving)),
	}
}

// NPM has no field for the largest request a proxy host takes, so HQ's own
// is written into the host's advanced config as nginx's directive, on its
// first line, and read back out of it as the field again.
var npmBodyLimit = regexp.MustCompile(`(?im)^[ \t]*client_max_body_size[ \t]+(\d+)([kmg]?)[ \t]*;[ \t]*(?:\r?\n|$)`)

// npmAdvanced is the advanced config NPM is given for spec: its body limit
// in MiB, nginx's m, where it sets one (0 lets any size through, as nginx
// reads it), then what the spec holds as advanced config.
func npmAdvanced(spec runtime.NPMProxyHostSpec) string {
	if spec.ClientMaxBodySize == nil {
		return spec.AdvancedConfig
	}
	line := fmt.Sprintf("client_max_body_size %dm;", *spec.ClientMaxBodySize)
	if spec.AdvancedConfig == "" {
		return line
	}
	return line + "\n" + spec.AdvancedConfig
}

// npmSplitAdvanced is the body limit an advanced config sets, in MiB rounded
// up (nil for none, and 0, as nginx reads it, for any size), and the config
// without that directive.
func npmSplitAdvanced(config string) (*int, string) {
	at := npmBodyLimit.FindStringSubmatchIndex(config)
	if at == nil {
		return nil, config
	}
	size, err := strconv.Atoi(config[at[2]:at[3]])
	if err != nil {
		return nil, config
	}
	per := map[string]int{"": 1 << 20, "k": 1 << 10, "m": 1, "g": 0}[strings.ToLower(config[at[4]:at[5]])]
	mib := size * 1024
	if per > 0 {
		mib = (size + per - 1) / per
	}
	return &mib, config[:at[0]] + config[at[1]:]
}

// npmHeld is the request that would leave a proxy host as NPM holds it.
func npmHeld(host npmapi.ProxyHostObject) npmProxyHostRequest {
	return npmProxyHostRequest{
		DomainNames:           sortedCopy(host.DomainNames),
		CertificateId:         new(host.CertificateId),
		Locations:             new(host.Locations),
		Meta:                  new(host.Meta),
		ForwardScheme:         npmapi.ForwardScheme(host.ForwardScheme),
		ForwardHost:           host.ForwardHost,
		ForwardPort:           host.ForwardPort,
		CachingEnabled:        new(host.CachingEnabled),
		BlockExploits:         new(host.BlockExploits),
		AccessListId:          new(host.AccessListId),
		HstsEnabled:           new(host.HstsEnabled),
		HstsSubdomains:        new(host.HstsSubdomains),
		TrustForwardedProto:   new(host.TrustForwardedProto),
		AdvancedConfig:        new(host.AdvancedConfig),
		AllowWebsocketUpgrade: new(host.AllowWebsocketUpgrade),
		SslForced:             new(host.SslForced),
		Http2Support:          new(host.Http2Support),
		Enabled:               new(host.Enabled),
	}
}

// npmDiffers is whether NPM holds anything HQ decides differently from
// desired. Locations and meta are NPM's own and never compared.
func npmDiffers(held, desired npmProxyHostRequest) bool {
	held.Locations, held.Meta = nil, nil
	desired.Locations, desired.Meta = nil, nil
	return !reflect.DeepEqual(held, desired)
}

// npmUpdate is a create's body as the update that writes every field of it:
// NPM takes the same fields for both.
func npmUpdate(body npmProxyHostRequest) (npmapi.UpdateProxyHostJSONRequestBody, error) {
	var update npmapi.UpdateProxyHostJSONRequestBody
	data, err := json.Marshal(body)
	if err == nil {
		err = json.Unmarshal(data, &update)
	}
	return update, err
}

const npmDuplicateHosts = "npm holds more than one proxy host for the domain set"

func (r *Registry) npmReconcile(ctx context.Context, spec, observed runtime.NPMProxyHostSpec, apply bool) (Result, error) {
	client := r.npm(ctx, "")
	hosts, err := npmProxyHostList(ctx, client)
	if err != nil {
		return Result{}, err
	}
	domains := sortedCopy(spec.DomainNames)
	matches := matchingHosts(hosts, domains)
	if len(matches) == 0 {
		previous := sortedCopy(observed.DomainNames)
		if len(previous) > 0 && !reflect.DeepEqual(previous, domains) {
			matches = matchingHosts(hosts, previous)
		}
	}
	if len(matches) > 1 {
		return Result{}, &ProviderError{Message: npmDuplicateHosts}
	}
	desired := npmDesired(spec, domains)
	changed := true
	id := 0
	if len(matches) == 1 {
		current := matches[0]
		if id, err = npmID(current.Id, "proxy host"); err != nil {
			return Result{}, err
		}
		if spec.ForceSsl && current.CertificateId == 0 {
			return Result{}, &ProviderError{Message: "proxy host forces HTTPS but has no certificate; attach one, then apply again"}
		}
		if deref(spec.CertificateID) == 0 {
			desired.CertificateId = new(current.CertificateId)
		}
		if len(current.Locations) > 0 {
			desired.Locations = new(current.Locations)
		}
		if len(current.Meta) > 0 {
			desired.Meta = new(current.Meta)
		}
		changed = npmDiffers(npmHeld(current), desired)
	} else if spec.ForceSsl && deref(spec.CertificateID) == 0 {
		return Result{}, &ProviderError{Message: "an HTTPS proxy host needs an issued certificate and none is set yet"}
	}
	if changed && apply {
		if id == 0 {
			_, err = client.CreateProxyHostWithResponse(ctx, desired)
		} else if update, encoded := npmUpdate(desired); encoded != nil {
			err = encoded
		} else {
			_, err = client.UpdateProxyHostWithResponse(ctx, id, update)
		}
		if err != nil {
			return Result{}, fmt.Errorf("npm write proxy host: %w", err)
		}
	}
	message := "NPM proxy host unchanged."
	if changed {
		message = "NPM proxy host updated."
	}
	return result(changed, runtime.NPMProxyHostStatus{
		DomainNames: domains,
		Forward:     fmt.Sprintf("%s://%s:%d", spec.ForwardScheme, spec.ForwardHost, spec.ForwardPort),
	}, "Reconciled", "NPM proxy host is current.", message), nil
}

func (r *Registry) npmDelete(ctx context.Context, spec runtime.NPMProxyHostSpec, _ struct{}, apply bool) (Result, error) {
	client := r.npm(ctx, "")
	hosts, err := npmProxyHostList(ctx, client)
	if err != nil {
		return Result{}, err
	}
	domains := sortedCopy(spec.DomainNames)
	matches := matchingHosts(hosts, domains)
	status := runtime.NPMProxyHostDeleteStatus{DomainNames: domains, Removed: true}
	if len(matches) > 1 {
		return Result{}, &ProviderError{Message: npmDuplicateHosts}
	}
	if len(matches) == 0 {
		return result(false, status, "Absent", "No such proxy host in NPM.", "NPM proxy host was already absent."), nil
	}
	id, err := npmID(matches[0].Id, "proxy host")
	if err != nil {
		return Result{}, err
	}
	if apply {
		if _, err := client.DeleteProxyHostWithResponse(ctx, id); err != nil {
			return Result{}, fmt.Errorf("npm delete proxy host: %w", err)
		}
	}
	return result(true, status, "Removed", "NPM proxy host was removed.", "NPM proxy host removed."), nil
}

func npmClients(list npmapi.AccessListObject) []runtime.AccessRule {
	clients := []runtime.AccessRule{}
	for _, rule := range deref(list.Clients) {
		directive, address := string(deref(rule.Directive)), deref(rule.Address)
		if directive != "" && address != "" {
			clients = append(clients, runtime.AccessRule{Directive: directive, Address: address})
		}
	}
	return clients
}

// npmEnrichment is an optional list the proxy host inventory joins: a refused
// or unreachable read, which the transport answers as a ProviderError, leaves
// it out; a malformed one fails the inventory.
func npmEnrichment[T any](ctx context.Context, r *Registry, src npmSource[T]) ([]T, error) {
	items, err := src.list(ctx, r.npm(ctx, ""))
	if _, refused := errors.AsType[*ProviderError](err); refused {
		return []T{}, nil
	}
	if err != nil {
		return nil, &ProviderError{Message: "npm " + src.what + " did not decode", Err: err}
	}
	return items, nil
}

func (r *Registry) npmInventory(ctx context.Context) ([]runtime.NPMProxyHostRecord, error) {
	hosts, err := npmProxyHostList(ctx, r.npm(ctx, ""))
	if err != nil {
		return nil, err
	}
	connectionRef, _, _, err := r.npmSession(ctx, "")
	if err != nil {
		return nil, err
	}
	lists, err := npmEnrichment(ctx, r, npmAccessListsSource)
	if err != nil {
		return nil, err
	}
	policies := map[int]*runtime.NPMAccessPolicy{}
	for _, list := range lists {
		id, err := npmID(list.Id, "access list")
		if err != nil {
			return nil, err
		}
		clients := npmClients(list)
		policies[id] = &runtime.NPMAccessPolicy{
			Name:               list.Name,
			SatisfyAny:         bool(list.SatisfyAny),
			PassAuth:           bool(list.PassAuth),
			AuthorizationCount: len(deref(list.Items)),
			Clients:            clients,
			ImplicitDeny:       len(clients) > 0,
		}
	}
	certs, err := npmEnrichment(ctx, r, npmCertificatesSource)
	if err != nil {
		return nil, err
	}
	certificates := map[int]*runtime.NPMCertificateSummary{}
	for _, cert := range certs {
		id, err := npmID(cert.Id, "certificate")
		if err != nil {
			return nil, err
		}
		certificates[id] = &runtime.NPMCertificateSummary{Name: cert.NiceName, Domains: cert.DomainNames, ExpiresOn: deref(cert.ExpiresOn), Provider: cert.Provider}
	}
	found := []runtime.NPMProxyHostRecord{}
	for _, host := range hosts {
		if len(host.DomainNames) == 0 {
			continue
		}
		bodyLimit, advanced := npmSplitAdvanced(host.AdvancedConfig)
		found = append(found, runtime.NPMProxyHostRecord{
			ConnectionRef:         connectionRef,
			DomainNames:           host.DomainNames,
			ForwardScheme:         string(host.ForwardScheme),
			ForwardHost:           host.ForwardHost,
			ForwardPort:           host.ForwardPort,
			SslForced:             bool(host.SslForced),
			Http2Support:          bool(host.Http2Support),
			AllowWebsocketUpgrade: bool(host.AllowWebsocketUpgrade),
			CachingEnabled:        bool(host.CachingEnabled),
			BlockExploits:         bool(host.BlockExploits),
			AccessListID:          int(host.AccessListId),
			AdvancedConfig:        advanced,
			ClientMaxBodySize:     bodyLimit,
			HstsEnabled:           bool(host.HstsEnabled),
			HstsSubdomains:        bool(host.HstsSubdomains),
			TrustForwardedProto:   bool(host.TrustForwardedProto),
			Enabled:               bool(host.Enabled),
			Certificate:           certificates[int(host.CertificateId)],
			AccessPolicy:          policies[int(host.AccessListId)],
		})
	}
	return found, nil
}

// npmCertificateNames names each certificate by id for the readers that show
// one. Best effort: the certificate kind reports its own read's failure.
func (r *Registry) npmCertificateNames(ctx context.Context, ref string) map[int]string {
	names := map[int]string{}
	certs, err := npmRead(ctx, r, ref, npmCertificatesSource)
	if err != nil {
		return names
	}
	for _, cert := range certs {
		if cert.Id != nil {
			names[int(*cert.Id)] = cert.NiceName
		}
	}
	return names
}

// npmUse is what one host or stream answers with a certificate: a host its
// names, a stream its port.
type npmUse struct {
	certificate int
	enabled     bool
	names       []string
	port        int
}

// npmUses is every host and stream holding a certificate, and each list NPM
// refused: what it holds is not known.
func npmUses(ctx context.Context, client *npmapi.ClientWithResponses) (uses []npmUse, refused map[runtime.ReadingPartName]error) {
	refused = map[runtime.ReadingPartName]error{}
	npmUsesOf(ctx, client, npmProxyHosts, runtime.PartProxyHosts, &uses, refused, func(host npmapi.ProxyHostObject) npmUse {
		return npmUse{int(host.CertificateId), bool(host.Enabled), host.DomainNames, 0}
	})
	npmUsesOf(ctx, client, npmRedirectionHosts, runtime.PartRedirectionHosts, &uses, refused, func(host npmapi.RedirectionHostObject) npmUse {
		return npmUse{int(host.CertificateId), bool(host.Enabled), host.DomainNames, 0}
	})
	npmUsesOf(ctx, client, npmDeadHostsSource, runtime.PartDeadHosts, &uses, refused, func(host npmapi.DeadHostObject) npmUse {
		return npmUse{int(host.CertificateId), bool(host.Enabled), host.DomainNames, 0}
	})
	npmUsesOf(ctx, client, npmStreamsSource, runtime.PartStreams, &uses, refused, func(stream npmapi.StreamObject) npmUse {
		return npmUse{int(deref(stream.CertificateId)), bool(stream.Enabled), nil, stream.IncomingPort}
	})
	return uses, refused
}

func npmUsesOf[T any](ctx context.Context, client *npmapi.ClientWithResponses, src npmSource[T], part runtime.ReadingPartName, uses *[]npmUse, refused map[runtime.ReadingPartName]error, use func(T) npmUse) {
	items, err := src.list(ctx, client)
	if err != nil {
		refused[part] = npmFetchFailure(err, src.what, src.needs)
	}
	for _, item := range items {
		if held := use(item); held.certificate > 0 {
			*uses = append(*uses, held)
		}
	}
}

func (r *Registry) npmCertificates(ctx context.Context, ref string) ([]runtime.NPMCertificateRecord, error) {
	certs, err := npmRead(ctx, r, ref, npmCertificatesSource)
	if err != nil {
		return nil, err
	}
	uses, refused := npmUses(ctx, r.npm(ctx, ref))
	for part, err := range refused {
		refuse(ctx, part, ref, "", err)
	}
	serves, ports := map[int][]string{}, map[int][]int{}
	for _, use := range uses {
		if use.enabled {
			serves[use.certificate] = append(serves[use.certificate], use.names...)
		}
		if use.enabled && use.port > 0 {
			ports[use.certificate] = append(ports[use.certificate], use.port)
		}
	}
	return recordsOf(certs, func(cert npmapi.CertificateObject) (runtime.NPMCertificateRecord, error) {
		id, err := npmID(cert.Id, "certificate")
		return runtime.NPMCertificateRecord{
			ID:          id,
			Name:        cert.NiceName,
			Provider:    cert.Provider,
			Domains:     cert.DomainNames,
			ExpiresOn:   deref(cert.ExpiresOn),
			Serves:      distinctNames(serves[id], hostname),
			StreamPorts: ports[id],
		}, err
	})
}

func npmTarget(scheme, host string) string {
	if host == "" {
		return ""
	}
	if scheme == "http" || scheme == "https" {
		return scheme + "://" + host
	}
	return host
}

// npmHostRecords is one host list as its records. record gets each host and
// base, which resolves what every host kind shows the same way and fails on a
// malformed host.
func npmHostRecords[T, R any](ctx context.Context, r *Registry, ref string, src npmSource[T], what string, record func(host T, base npmHostBase) (R, error)) ([]R, error) {
	names := r.npmCertificateNames(ctx, ref)
	hosts, err := npmRead(ctx, r, ref, src)
	if err != nil {
		return nil, err
	}
	base := func(id *npmapi.Id, domains []string, certificate npmapi.CertificateId, sslForced, enabled npmapi.Flag) (runtime.NPMDeadHostRecord, error) {
		resolved, err := npmID(id, what)
		return runtime.NPMDeadHostRecord{
			ID:          resolved,
			Hostnames:   distinctNames(domains, hostname),
			Certificate: names[int(certificate)],
			SslForced:   bool(sslForced),
			Enabled:     bool(enabled),
		}, err
	}
	return recordsOf(hosts, func(host T) (R, error) { return record(host, base) })
}

type npmHostBase func(id *npmapi.Id, domains []string, certificate npmapi.CertificateId, sslForced, enabled npmapi.Flag) (runtime.NPMDeadHostRecord, error)

func (r *Registry) npmRedirects(ctx context.Context, ref string) ([]runtime.NPMRedirectRecord, error) {
	return npmHostRecords(ctx, r, ref, npmRedirectionHosts, "redirection host", func(host npmapi.RedirectionHostObject, base npmHostBase) (runtime.NPMRedirectRecord, error) {
		shared, err := base(host.Id, host.DomainNames, host.CertificateId, host.SslForced, host.Enabled)
		return runtime.NPMRedirectRecord{
			ID:           shared.ID,
			Hostnames:    shared.Hostnames,
			Certificate:  shared.Certificate,
			SslForced:    shared.SslForced,
			Enabled:      shared.Enabled,
			Target:       npmTarget(string(host.ForwardScheme), host.ForwardDomainName),
			TargetHost:   hostname(host.ForwardDomainName),
			StatusCode:   said(host.ForwardHttpCode),
			PreservePath: bool(host.PreservePath),
		}, err
	})
}

func (r *Registry) npmDeadHosts(ctx context.Context, ref string) ([]runtime.NPMDeadHostRecord, error) {
	return npmHostRecords(ctx, r, ref, npmDeadHostsSource, "404 host", func(host npmapi.DeadHostObject, base npmHostBase) (runtime.NPMDeadHostRecord, error) {
		return base(host.Id, host.DomainNames, host.CertificateId, host.SslForced, host.Enabled)
	})
}

func (r *Registry) npmStreams(ctx context.Context, ref string) ([]runtime.NPMStreamRecord, error) {
	streams, err := npmRead(ctx, r, ref, npmStreamsSource)
	if err != nil {
		return nil, err
	}
	return recordsOf(streams, func(stream npmapi.StreamObject) (runtime.NPMStreamRecord, error) {
		id, err := npmID(stream.Id, "stream")
		return runtime.NPMStreamRecord{
			ID:             id,
			IncomingPort:   stream.IncomingPort,
			ForwardingHost: stream.ForwardingHost,
			ForwardingPort: said(stream.ForwardingPort),
			TCP:            bool(stream.TcpForwarding),
			UDP:            bool(stream.UdpForwarding),
			Enabled:        bool(stream.Enabled),
		}, err
	})
}

func (r *Registry) npmAccessLists(ctx context.Context, ref string) ([]runtime.NPMAccessListRecord, error) {
	lists, err := npmRead(ctx, r, ref, npmAccessListsSource)
	if err != nil {
		return nil, err
	}
	protects := map[int][]string{}
	if hosts, err := npmRead(ctx, r, ref, npmProxyHosts); err != nil {
		refuse(ctx, runtime.PartProxyHosts, ref, "", err)
	} else {
		for _, host := range hosts {
			if id := int(host.AccessListId); id > 0 {
				protects[id] = append(protects[id], host.DomainNames...)
			}
		}
	}
	return recordsOf(lists, func(list npmapi.AccessListObject) (runtime.NPMAccessListRecord, error) {
		id, err := npmID(list.Id, "access list")
		logins := []string{}
		for _, login := range deref(list.Items) {
			if name := deref(login.Username); name != "" {
				logins = append(logins, name)
			}
		}
		return runtime.NPMAccessListRecord{
			ID:         id,
			Name:       list.Name,
			SatisfyAny: bool(list.SatisfyAny),
			PassAuth:   bool(list.PassAuth),
			Clients:    npmClients(list),
			Logins:     logins,
			Protects:   distinctNames(protects[id], hostname),
		}, err
	})
}
