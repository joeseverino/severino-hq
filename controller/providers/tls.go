package providers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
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

// cpanelSites is the cPanel sites a consumer installs on, decided before anything is
// issued: the sites serving its install names, else every site serving a checked name.
func (r *Registry) cpanelSitesFor(ctx context.Context, consumer runtime.TLSConsumer) ([]string, error) {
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
	namesOf := map[string][]string{}
	siteOf := map[string]string{}
	for site, aliases := range answer.Sites {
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

// placement is what one consumer needs of a deploy, read before a certificate
// is requested or any consumer is touched.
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
}

// placements reads each consumer as it stands. A Caddy server is put back to
// the pair it held itself. A cPanel account gives no key back, so it is put
// back only to a pair one of the servers held and it was serving.
func (r *Registry) placements(ctx context.Context, consumers []runtime.TLSConsumer) ([]placement, error) {
	placed := make([]placement, 0, len(consumers))
	pairs := map[string]*heldPair{}
	for _, consumer := range consumers {
		at := placement{TLSConsumer: consumer}
		var err error
		switch consumer.Kind {
		case runtime.TLSConsumerKindCaddy:
			if at.previous, at.holds, err = r.caddySnapshot(ctx, consumer); at.previous != nil {
				pairs[at.holds] = at.previous
			}
		case runtime.TLSConsumerKindCPanel:
			if at.sites, err = r.cpanelSitesFor(ctx, consumer); err == nil {
				at.holds = r.servedAlike(ctx, consumer)
			}
		}
		if err != nil {
			return nil, err
		}
		placed = append(placed, at)
	}
	for i := range placed {
		placed[i].previous = pairs[placed[i].holds]
	}
	return placed, nil
}

// caddySnapshot is the pair a Caddy server holds and its fingerprint, or nil
// where it holds none.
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
	return &heldPair{fullchain, privateKey}, fingerprint, err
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
		if err := json.Unmarshal(raw, &deployed); err != nil || deployed.Version == "" {
			return false, &ProviderError{Message: "the receiver's answer was unreadable; update the receiver there", Err: err}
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

// putBack returns each consumer to the pair it held, whatever the others
// answer, and is what became of them.
func (r *Registry) putBack(ctx context.Context, placed []placement) string {
	failed, kept := []string{}, []string{}
	for _, at := range placed {
		if at.previous == nil {
			kept = append(kept, at.Name)
		} else if _, err := r.install(ctx, at, *at.previous); err != nil {
			failed = append(failed, fmt.Sprintf("%s: %v", at.Name, err))
		}
	}
	said := "rollback succeeded"
	if len(failed) > 0 {
		said = "rollback also failed (" + strings.Join(failed, "; ") + ")"
	}
	if len(kept) > 0 {
		said += "; HQ held no earlier certificate to put back on " + strings.Join(kept, ", ")
	}
	return said
}

// deployTransaction installs a certificate on each consumer, proves each one
// that is running serves it, and puts back what they held if either fails.
func (r *Registry) deployTransaction(ctx context.Context, spec runtime.TLSCertificateSpec, pair heldPair, placed []placement, source, reason, message string) (Result, error) {
	expected, err := validateCertificate(pair.fullchain, pair.privateKey, spec.Domains)
	if err != nil {
		return Result{}, err
	}
	waiting := []string{}
	sites := map[string][]string{}
	for i, at := range placed {
		running, err := r.install(ctx, at, pair)
		if err != nil {
			failure := fmt.Errorf("deploy to %s (%s): %w", at.Name, at.Kind, err)
			return Result{}, &ProviderError{Message: "certificate deployment failed, " + r.putBack(ctx, placed[:i+1]), Err: failure}
		}
		if !running {
			waiting = append(waiting, at.Name)
		}
		if at.sites != nil {
			sites[at.Name] = at.sites
		}
	}
	status, err := r.verifyTLSDeployment(ctx, spec, pair.fullchain, expected, waiting)
	if err != nil {
		failure, ok := errors.AsType[*ProviderError](err)
		if !ok {
			return Result{}, err
		}
		return Result{}, &ProviderError{Message: "certificate deployment failed, " + r.putBack(ctx, placed), Err: err, Status: failure.Status}
	}
	matchEvidence(status, expected)
	status.CpanelSites, status.NotRunning = sites, waiting
	status.ArtifactSource = source
	status.RenewedFingerprintSha256 = expected
	detail := servedEverywhere
	if len(waiting) > 0 {
		detail = "Installed. Caddy is not running on " + strings.Join(waiting, ", ") + ", so nothing is served there yet."
		message = detail
	}
	return result(true, status, reason, detail, message), nil
}

const servedEverywhere = "Every site is serving this certificate."

// reconcileTLS installs the saved certificate again wherever it is not served.
func (r *Registry) reconcileTLS(ctx context.Context, spec runtime.TLSCertificateSpec) (Result, error) {
	fullchain, privateKey, err := r.lineage(spec)
	if err != nil {
		return Result{}, err
	}
	expected, err := validateCertificate(fullchain, privateKey, spec.Domains)
	if err != nil {
		return Result{}, err
	}
	observed, err := r.servedTLS(ctx, spec.Consumers)
	if err != nil {
		return Result{}, err
	}
	failing := unserved(spec.Consumers, observed, expected)
	if len(failing) == 0 {
		matchEvidence(observed, expected)
		observed.ArtifactSource = "existing_lineage"
		return result(false, observed, "Verified", servedEverywhere, "Every site already serves this certificate."), nil
	}
	placed, err := r.placements(ctx, slices.DeleteFunc(slices.Clone(spec.Consumers), func(consumer runtime.TLSConsumer) bool {
		return failing[consumer.Name] == nil
	}))
	if err != nil {
		return Result{}, err
	}
	return r.deployTransaction(ctx, spec, heldPair{fullchain, privateKey}, placed, "existing_lineage", "Reconciled", "Installed again where it was not served, and checked. No new certificate was needed.")
}

func (r *Registry) renewTLS(ctx context.Context, spec runtime.TLSCertificateSpec) (Result, error) {
	// Before the CA is asked for anything: a target that cannot be satisfied costs nothing.
	placed, err := r.placements(ctx, spec.Consumers)
	if err != nil {
		return Result{}, err
	}
	pair, err := r.resumableLineage(spec, placed)
	if err != nil {
		return Result{}, err
	}
	source := "existing_lineage"
	if pair == nil {
		if pair, err = r.issueCertificate(ctx, spec); err != nil {
			return Result{}, err
		}
		source = "new_issuance"
	}
	return r.deployTransaction(ctx, spec, *pair, placed, source, "Renewed", "Certificate renewed, deployed, and verified.")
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
// what it left is recorded where the certificate says to.
func (r *Registry) issued(act func(context.Context, runtime.TLSCertificateSpec) (Result, error)) func(context.Context, runtime.TLSCertificateSpec, runtime.TLSCertificateStatus) (Result, error) {
	return func(ctx context.Context, spec runtime.TLSCertificateSpec, _ runtime.TLSCertificateStatus) (Result, error) {
		result, err := act(ctx, spec)
		if err != nil {
			return Result{}, err
		}
		return r.publishTLSFacts(ctx, spec, result), nil
	}
}
