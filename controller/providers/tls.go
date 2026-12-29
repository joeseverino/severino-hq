package providers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

func (r *Registry) admitTLS() {
	actRefusing(r, runtime.ActionTLSCertificateReconcile, r.issued(r.reconcileTLS), certificateSpecInvalid)
	actRefusing(r, runtime.ActionTLSCertificateRenew, r.issued(r.renewTLS), certificateSpecInvalid)
	r.probe(runtime.ConnectionProviderOnePassword, r.probeOnePassword)
}

const certificateSpecInvalid = "certificate spec is invalid"

// cpanelSites is each site a hosting account has, with the other names it serves.
func (r *Registry) cpanelSites(ctx context.Context, consumer runtime.TLSConsumer) (map[string][]string, error) {
	raw, err := r.Commands.SSH(ctx, consumer.ConnectionRef, "sites", nil)
	if err != nil {
		return nil, err
	}
	var answer struct {
		Sites map[string][]string `json:"sites"`
	}
	if len(raw) > 0 {
		if err := json.Unmarshal(raw, &answer); err != nil {
			return nil, &ProviderError{Message: consumer.Name + " returned an unreadable site list", Err: err}
		}
	}
	if len(answer.Sites) == 0 {
		return nil, &ProviderError{Message: consumer.Name + " reported no sites"}
	}
	return answer.Sites, nil
}

// installsOn is the sites of an account a consumer installs on, decided before anything is
// issued: the sites serving its install names, else every site serving a checked name.
func installsOn(consumer runtime.TLSConsumer, sites map[string][]string) ([]string, error) {
	namesOf := map[string][]string{}
	siteOf := map[string]string{}
	for site, aliases := range sites {
		names := append([]string{site}, aliases...)
		namesOf[site] = names
		for _, name := range names {
			siteOf[strings.ToLower(name)] = site
		}
	}
	lowered := func(values []string) []string {
		set := map[string]bool{}
		for _, value := range values {
			set[strings.ToLower(value)] = true
		}
		return sortedKeys(set)
	}
	verify, declared := lowered(consumer.VerifyDomains), lowered(consumer.InstallDomains)
	notHosted := []string{}
	for _, name := range append(append([]string{}, verify...), declared...) {
		if _, ok := siteOf[name]; !ok {
			notHosted = append(notHosted, name)
		}
	}
	slices.Sort(notHosted)
	if len(notHosted) > 0 {
		return nil, &ProviderError{Message: consumer.Name + " does not serve " + strings.Join(notHosted, ", ") + "; remove the name from the target, or add it to the hosting account"}
	}
	wanted := declared
	if len(wanted) == 0 {
		wanted = verify
	}
	chosenSet := map[string]bool{}
	for _, name := range wanted {
		chosenSet[siteOf[name]] = true
	}
	chosen := sortedKeys(chosenSet)
	served := map[string]bool{}
	for _, site := range chosen {
		for _, name := range namesOf[site] {
			served[strings.ToLower(name)] = true
		}
	}
	unserved := []string{}
	for _, name := range verify {
		if !served[name] {
			unserved = append(unserved, name)
		}
	}
	if len(unserved) > 0 {
		return nil, &ProviderError{Message: consumer.Name + " would be checked at " + strings.Join(unserved, ", ") + " but installs only on " + strings.Join(chosen, ", ") + "; add them to the target's install list, or leave it empty"}
	}
	if len(chosen) == 0 {
		return nil, &ProviderError{Message: consumer.Name + " has no site to install on"}
	}
	return chosen, nil
}

// heldPair is a certificate chain and its key.
type heldPair struct{ fullchain, privateKey []byte }

// placement is one consumer of a deploy: what it held before a certificate is
// requested or any consumer is touched, then what became of it.
type placement struct {
	runtime.TLSConsumer
	// sites is where on a cPanel account the certificate goes.
	sites []string
	// holds is the fingerprint of the certificate the consumer had, empty
	// where it had none, or more than one.
	holds string
	// previous is that certificate, what the consumer is put back to; nil
	// where HQ can read no key for it.
	previous *heldPair
	// waits is that its Caddy is not running, so it serves nothing it holds,
	// whatever answers at its names.
	waits bool
	// failed is why it does not have the certificate, and missed that its
	// server is why: it could not be asked what it holds, or is too old to be.
	failed error
	missed *runtime.TLSUnreachable
}

// unasked records that the consumer's server could not be asked, for err.
func (at *placement) unasked(err error) {
	at.failed = fmt.Errorf("%s could not be checked: %w", at.Name, err)
	at.missed = &runtime.TLSUnreachable{Consumer: at.Name, Reason: err.Error()}
}

// placements reads each consumer as it stands, one that cannot be read never
// keeping the certificate from another. A Caddy server is put back to the pair
// it held itself. A cPanel account gives no key back, so it is put back only
// to a pair one of the servers held and it was serving.
func (r *Registry) placements(ctx context.Context, consumers []runtime.TLSConsumer) []placement {
	placed := make([]placement, 0, len(consumers))
	pairs := map[string]*heldPair{}
	for _, consumer := range consumers {
		at := placement{TLSConsumer: consumer}
		switch consumer.Kind {
		case runtime.TLSConsumerKindCaddy:
			r.askCaddy(ctx, &at)
			pairs[at.holds] = at.previous
		case runtime.TLSConsumerKindCPanel:
			sites, err := r.cpanelSites(ctx, consumer)
			if err != nil {
				at.unasked(err)
			} else if at.sites, at.failed = installsOn(consumer, sites); at.failed == nil {
				at.holds = r.servedAlike(ctx, consumer)
			}
		}
		placed = append(placed, at)
	}
	for i := range placed {
		placed[i].previous = pairs[placed[i].holds]
	}
	return placed
}

// askCaddy asks a Caddy server of itself, once, for all a deploy goes by:
// whether its receiver is new enough to be given a certificate, whether its
// Caddy runs, and the pair it holds.
func (r *Registry) askCaddy(ctx context.Context, at *placement) {
	raw, err := r.Commands.SSH(ctx, at.ConnectionRef, edge.OperationPreflight, nil)
	if err == nil {
		// A receiver too old to answer prints nothing, which names no version.
		var caddy edge.Caddy
		_ = json.Unmarshal(raw, &caddy)
		if update := outdated(caddy.Version, edge.Needed); update != "" {
			at.unasked(&ProviderError{Message: "the receiver is older than HQ needs: " + update})
			return
		}
		at.waits = !caddy.Running
		at.previous, at.holds, err = r.caddySnapshot(ctx, at.TLSConsumer)
	}
	if err == nil {
		return
	}
	at.unasked(err)
	if target, err := r.Supplied.SSH(at.ConnectionRef); err == nil {
		at.missed.Endpoint, at.missed.Port = target.Host, strconv.Itoa(target.Port)
	}
}

// caddySnapshot is the pair a Caddy server holds and its fingerprint. A chain
// and key that are no pair, as a power loss between their two renames leaves
// them, are none: a delivery repairs them.
func (r *Registry) caddySnapshot(ctx context.Context, caddy runtime.TLSConsumer) (*heldPair, string, error) {
	payload, err := r.Commands.SSH(ctx, caddy.ConnectionRef, edge.OperationSnapshot, nil)
	if err != nil || len(payload) == 0 {
		return nil, "", err
	}
	fullchain, privateKey, err := readBundle(payload)
	if err != nil {
		return nil, "", err
	}
	fingerprint, err := validateCertificate(fullchain, privateKey, nil)
	if err != nil {
		return nil, "", nil
	}
	return &heldPair{fullchain, privateKey}, fingerprint, nil
}

// lags is whether a running Caddy that holds the certificate serves another,
// which installing it again reloads.
func (r *Registry) lags(ctx context.Context, at placement, expected string) bool {
	if at.Kind != runtime.TLSConsumerKindCaddy || at.waits {
		return false
	}
	readings, _ := r.readTLSConsumer(ctx, at.TLSConsumer)
	return slices.ContainsFunc(readings, func(item tlsReading) bool { return item.FingerprintSha256 != expected })
}

// servedAlike is the fingerprint of the one certificate a consumer serves at
// every name checked, or empty.
func (r *Registry) servedAlike(ctx context.Context, consumer runtime.TLSConsumer) string {
	readings, missed := r.readTLSConsumer(ctx, consumer)
	if len(readings) == 0 || len(missed) > 0 {
		return ""
	}
	for _, reading := range readings {
		if reading.FingerprintSha256 != readings[0].FingerprintSha256 {
			return ""
		}
	}
	return readings[0].FingerprintSha256
}

// cpanelDeploy is the cPanel deploy command's input.
type cpanelDeploy struct {
	Sites    []string `json:"sites"`
	Cert     string   `json:"cert"`
	Key      string   `json:"key"`
	CABundle string   `json:"cabundle"`
}

// install puts a pair on one consumer, and is whether the consumer took it
// up: a Caddy that is not running serves it once it starts.
func (r *Registry) install(ctx context.Context, at placement, pair heldPair) (bool, error) {
	if at.Kind == runtime.TLSConsumerKindCaddy {
		raw, err := r.Commands.SSH(ctx, at.ConnectionRef, edge.OperationDeploy, edge.Bundle(pair.fullchain, pair.privateKey))
		if err != nil {
			return false, err
		}
		var deployed edge.Deployed
		if err := json.Unmarshal(raw, &deployed); err != nil {
			return false, &ProviderError{Message: "the receiver's answer was unreadable", Err: err}
		}
		return deployed.Reloaded, nil
	}
	leaf, chain, err := splitChain(pair.fullchain)
	if err != nil {
		return false, err
	}
	payload, err := json.Marshal(cpanelDeploy{Sites: at.sites, Cert: string(leaf), Key: string(pair.privateKey), CABundle: string(chain)})
	if err != nil {
		return false, err
	}
	_, err = r.Commands.SSH(ctx, at.ConnectionRef, edge.OperationDeploy, payload)
	return true, err
}

// putBack returns a consumer to the pair it held, and is why it does not have
// the certificate.
func (r *Registry) putBack(ctx context.Context, at placement, cause error) *ProviderError {
	said := "the certificate it held was put back"
	if at.previous == nil {
		said = "HQ held no earlier certificate to put back"
	} else if _, err := r.install(ctx, at, *at.previous); err != nil {
		said = fmt.Sprintf("the certificate it held could not be put back (%v)", err)
	}
	return &ProviderError{Message: "not installed on " + at.Name + ", " + said, Err: cause}
}

const servedEverywhere = "Every site is serving this certificate."

// deliver installs a certificate on each consumer that lacks it and proves
// each one that is running serves it. A consumer that fails is put back to
// what it held and named in the status, and the others keep the certificate.
// Where none has it, the deploy failed.
func (r *Registry) deliver(ctx context.Context, spec runtime.TLSCertificateSpec, pair heldPair, placed []placement, source, reason, message string) (Result, error) {
	timeout, interval, err := tlsVerificationPolicy(ctx)
	if err != nil {
		return Result{}, err
	}
	expected, err := validateCertificate(pair.fullchain, pair.privateKey, spec.Domains)
	if err != nil {
		return Result{}, err
	}
	changed, given := false, []runtime.TLSConsumer{}
	for i := range placed {
		at := &placed[i]
		if at.failed != nil || at.holds == expected && !r.lags(ctx, *at, expected) {
			continue
		}
		took, err := r.install(ctx, *at, pair)
		if err != nil {
			at.failed = r.putBack(ctx, *at, err)
			continue
		}
		if at.waits = !took; took {
			given = append(given, at.TLSConsumer)
		}
		changed = true
	}
	failing, seen, err := r.awaitServed(ctx, given, expected, timeout, interval)
	if err != nil {
		return Result{}, err
	}
	standing, waiting, missed := []runtime.TLSConsumer{}, []string{}, []runtime.TLSUnreachable{}
	lacking, sites := []string{}, map[string][]string{}
	// The servers that could not be asked, by why, so one reason is said once.
	reasons, unasked := []string{}, map[string][]string{}
	for i := range placed {
		at := &placed[i]
		if said := failing[at.Name]; said != nil {
			failed := r.putBack(ctx, *at, &ProviderError{Message: fmt.Sprintf("not served within %ds: %s", int(timeout.Seconds()), strings.Join(said, "; "))})
			failed.Status = servedInstead(seen, expected)
			at.failed = failed
		}
		switch {
		case at.missed != nil:
			if reason := at.missed.Reason; !slices.Contains(reasons, reason) {
				reasons = append(reasons, reason)
			}
			unasked[at.missed.Reason] = append(unasked[at.missed.Reason], at.Name)
		case at.failed != nil:
			lacking = append(lacking, at.failed.Error())
		case at.waits:
			waiting = append(waiting, at.Name)
		case at.sites != nil:
			sites[at.Name] = at.sites
		}
		if at.missed != nil {
			missed = append(missed, *at.missed)
		}
		if !at.waits {
			standing = append(standing, at.TLSConsumer)
		}
	}
	for _, reason := range reasons {
		lacking = append(lacking, strings.Join(unasked[reason], ", ")+" could not be checked: "+reason)
	}
	if err := nowhere(placed); err != nil {
		return Result{}, err
	}
	status := r.servedTLS(ctx, standing)
	if len(status.Consumers) == 0 {
		leaf, err := edge.FirstCertificate(pair.fullchain)
		if err != nil {
			return Result{}, err
		}
		describe(status, readingOf("", leaf))
	}
	kept := unserved(standing, status, expected)
	for _, at := range placed {
		if at.failed == nil {
			lacking = append(lacking, kept[at.Name]...)
		}
	}
	matchEvidence(status, expected)
	status.UnreachableConsumers = append(status.UnreachableConsumers, missed...)
	status.CpanelSites, status.NotRunning, status.ArtifactSource = sites, waiting, source
	if changed {
		status.RenewedFingerprintSha256 = expected
	}
	switch {
	case len(lacking) > 0:
		detail := "Not in place everywhere: " + strings.Join(lacking, "; ")
		return Result{Changed: changed, Status: status, Conditions: []Condition{condition(runtime.ConditionDegraded, "NotEverywhere", detail)}, Message: detail}, nil
	case len(waiting) > 0:
		detail := "Installed. Caddy is not running on " + strings.Join(waiting, ", ") + ", which serves it once it starts."
		return result(changed, status, reason, detail, detail), nil
	case !changed:
		return result(false, status, "Verified", servedEverywhere, "Every site already serves this certificate."), nil
	}
	return result(true, status, reason, servedEverywhere, message), nil
}

// nowhere is the failure of a certificate no consumer can have: that of its
// one consumer, or of all of them, and nil where one can.
func nowhere(placed []placement) error {
	failures := []error{}
	for _, at := range placed {
		if at.failed == nil {
			return nil
		}
		failures = append(failures, at.failed)
	}
	if len(failures) == 1 {
		return failures[0]
	}
	return &ProviderError{Message: "no server has the certificate", Err: errors.Join(failures...)}
}

// savedCertificate is the source of a certificate that was not issued again.
const savedCertificate = "existing_lineage"

// reconcileTLS installs the saved certificate wherever it is missing.
func (r *Registry) reconcileTLS(ctx context.Context, spec runtime.TLSCertificateSpec, _ *runtime.CertificateRenewal) (Result, error) {
	fullchain, privateKey, err := r.lineage(spec)
	if err != nil {
		return Result{}, err
	}
	return r.deliver(ctx, spec, heldPair{fullchain, privateKey}, r.placements(ctx, spec.Consumers), savedCertificate, "Reconciled", "Installed where it was missing, and checked. No new certificate was needed.")
}

func (r *Registry) renewTLS(ctx context.Context, spec runtime.TLSCertificateSpec, held *runtime.CertificateRenewal) (Result, error) {
	// Before the CA is asked for anything: a certificate nothing can take costs nothing.
	placed := r.placements(ctx, spec.Consumers)
	if err := nowhere(placed); err != nil {
		return Result{}, err
	}
	pair, err := r.resumableLineage(ctx, spec, held, placed)
	if err != nil {
		return Result{}, err
	}
	source := savedCertificate
	if pair == nil {
		if pair, err = r.issueCertificate(ctx, spec); err != nil {
			return Result{}, err
		}
		source = "new_issuance"
	}
	return r.deliver(ctx, spec, *pair, placed, source, "Renewed", "Certificate renewed, deployed, and verified.")
}

// publishTLSFacts records the reading wherever the certificate says to. It can
// only add to the report: a failure here is noted, never raised.
func (r *Registry) publishTLSFacts(ctx context.Context, spec runtime.TLSCertificateSpec, result Result) Result {
	status, ok := result.Status.(*runtime.TLSCertificateStatus)
	if len(spec.PublishTo) == 0 || !ok {
		return result
	}
	desired := certificateFacts(spec, status)
	published := []runtime.PublishedFact{}
	for _, publication := range spec.PublishTo {
		if desired == nil {
			published = append(published, runtime.PublishedFact{Target: publication.Name, Written: false, Detail: "HQ has no single fingerprint for this certificate yet."})
			continue
		}
		fact, err := r.publishFacts(ctx, publication, desired, r.lineageMaterial(spec))
		if err != nil {
			fact = runtime.PublishedFact{Target: publication.Name, Written: false, Detail: err.Error()}
		}
		published = append(published, fact)
	}
	status.PublishedFacts = published
	unfiled := []string{}
	for _, item := range published {
		if item.Detail != "" {
			unfiled = append(unfiled, item.Target)
		}
	}
	if len(unfiled) > 0 {
		result.Message += " Facts were not recorded on: " + strings.Join(unfiled, ", ") + "."
	}
	return result
}

// issued acts on a certificate HQ issues: act leaves each site serving it, and
// what it left is recorded where the certificate says to, with when it is due.
func (r *Registry) issued(act func(context.Context, runtime.TLSCertificateSpec, *runtime.CertificateRenewal) (Result, error)) func(context.Context, runtime.TLSCertificateSpec, runtime.TLSCertificateStatus) (Result, error) {
	return func(ctx context.Context, spec runtime.TLSCertificateSpec, seen runtime.TLSCertificateStatus) (Result, error) {
		result, err := act(ctx, spec, seen.Renewal)
		if err != nil {
			return Result{}, err
		}
		r.sayRenewal(ctx, spec, seen.Renewal, result)
		return r.publishTLSFacts(ctx, spec, result), nil
	}
}
