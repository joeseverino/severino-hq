package providers

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/npmapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// npmCertificateName is the display name HQ gives the NPM certificate it installs for a consumer.
func npmCertificateName(consumer runtime.TLSConsumer) string {
	return "Severino HQ - " + consumer.Name
}

// npmCertificateIDsOf is the NPM certificate id HQ installed for each NPM
// consumer, as last reported: by consumer, else the single id for a resource
// with one such consumer.
func npmCertificateIDsOf(spec runtime.TLSCertificateSpec, observed runtime.TLSCertificateStatus) map[string]int {
	consumers := npmConsumers(spec)
	if single := observed.NpmCertificateID; len(observed.NpmCertificateIds) == 0 && len(consumers) == 1 && single != nil {
		return map[string]int{consumers[0]: *single}
	}
	known := map[string]int{}
	for _, name := range consumers {
		if id, ok := observed.NpmCertificateIds[name]; ok {
			known[name] = id
		}
	}
	return known
}

// installedByHQ is npmCertificateIDsOf an uploaded certificate, whose report
// names what it installed as an issued one's does.
func installedByHQ(spec runtime.TLSCertificateSpec, observed runtime.TLSUploadedCertificateStatus) map[string]int {
	return npmCertificateIDsOf(spec, runtime.TLSCertificateStatus{NpmCertificateID: observed.NpmCertificateID, NpmCertificateIds: observed.NpmCertificateIds})
}

func npmConsumers(spec runtime.TLSCertificateSpec) []string {
	names := []string{}
	for _, consumer := range spec.Consumers {
		if consumer.Kind == runtime.TLSConsumerKindNPM {
			names = append(names, consumer.Name)
		}
	}
	return names
}

// withNPMCertificateIDs carries the installed ids into a report that did not
// install one; the last consumer's is also the report's single id.
func withNPMCertificateIDs(spec runtime.TLSCertificateSpec, result Result, known map[string]int) Result {
	status, ok := result.Status.(*runtime.TLSCertificateStatus)
	if len(known) == 0 || !ok || status.NpmCertificateIds != nil {
		return result
	}
	status.NpmCertificateIds = known
	for _, name := range npmConsumers(spec) {
		if id, ok := known[name]; ok {
			status.NpmCertificateID = &id
		}
	}
	return result
}

// npmCertificateSummary is the part of an NPM certificate HQ reads.
type npmCertificateSummary struct {
	ID       int
	NiceName string
	Provider string
}

// npmCustomProvider is NPM's provider for a certificate uploaded rather than issued.
const npmCustomProvider = "other"

// npmCertificateList reads NPM's certificates through a write's fresh client.
func npmCertificateList(ctx context.Context, client *npmapi.ClientWithResponses) ([]npmCertificateSummary, error) {
	certificates, err := npmCertificatesSource.list(ctx, client)
	if session, ok := errors.AsType[npmSessionFailed](err); ok {
		return nil, session.error
	}
	if err != nil {
		return nil, fmt.Errorf("npm %s: %w", npmCertificatesSource.what, err)
	}
	return recordsOf(certificates, func(certificate npmapi.CertificateObject) (npmCertificateSummary, error) {
		id, err := npmID(certificate.Id, "certificate")
		return npmCertificateSummary{ID: id, NiceName: certificate.NiceName, Provider: certificate.Provider}, err
	})
}

// npmManagedCertificate uploads into the certificate HQ installed for this
// consumer, found by its recorded id, else by its display name, else created.
func (r *Registry) npmManagedCertificate(ctx context.Context, consumer runtime.TLSConsumer, certificateDomains []string, fullchain, privateKey []byte, knownID *int) (int, runtime.NPMCertificateIdentity, error) {
	client := r.npm(ctx, "")
	niceName := npmCertificateName(consumer)
	certificates, err := npmCertificateList(ctx, client)
	if err != nil {
		return 0, runtime.NPMCertificateIdentity{}, err
	}
	matches := []npmCertificateSummary{}
	if knownID != nil {
		for _, item := range certificates {
			if item.ID == *knownID {
				matches = append(matches, item)
			}
		}
	}
	if len(matches) == 0 {
		for _, item := range certificates {
			if item.NiceName == niceName {
				matches = append(matches, item)
			}
		}
	}
	if len(matches) > 1 {
		return 0, runtime.NPMCertificateIdentity{}, &ProviderError{Message: "npm holds more than one HQ-managed certificate for " + niceName}
	}
	var certificateID int
	if len(matches) == 1 {
		if matches[0].Provider != npmCustomProvider {
			return 0, runtime.NPMCertificateIdentity{}, &ProviderError{Message: "the HQ-managed npm certificate is not a custom certificate"}
		}
		certificateID = matches[0].ID
	} else {
		answer, err := json201(client.CreateCertificateWithResponse(ctx, npmapi.CreateCertificateJSONRequestBody{Provider: npmCustomProvider, NiceName: &niceName}))
		if err != nil {
			return 0, runtime.NPMCertificateIdentity{}, fmt.Errorf("npm create certificate: %w", err)
		}
		if certificateID, err = npmID(answer.Id, "created certificate"); err != nil {
			return 0, runtime.NPMCertificateIdentity{}, err
		}
	}
	leaf, chain, err := splitChain(fullchain)
	if err != nil {
		return 0, runtime.NPMCertificateIdentity{}, err
	}
	files, contentType, err := runtime.Multipart{
		{Field: "certificate", Filename: "certificate.pem", Content: leaf},
		{Field: "certificate_key", Filename: "certificate_key.pem", Content: privateKey},
		{Field: "intermediate_certificate", Filename: "intermediate_certificate.pem", Content: chain},
	}.Encode()
	if err != nil {
		return 0, runtime.NPMCertificateIdentity{}, &ProviderError{Message: "the request could not be encoded"}
	}
	if _, err := client.ValidateCertificatesWithBodyWithResponse(ctx, contentType, bytes.NewReader(files)); err != nil {
		return 0, runtime.NPMCertificateIdentity{}, fmt.Errorf("npm validate certificate: %w", err)
	}
	if _, err := client.UploadCertificateWithBodyWithResponse(ctx, certificateID, contentType, bytes.NewReader(files)); err != nil {
		return 0, runtime.NPMCertificateIdentity{}, fmt.Errorf("npm upload certificate: %w", err)
	}
	hosts, err := npmProxyHostList(ctx, client)
	if err != nil {
		return 0, runtime.NPMCertificateIdentity{}, err
	}
	verify := nameSet(consumer.VerifyDomains)
	certificateNames := nameSet(certificateDomains)
	matching := []npmapi.ProxyHostObject{}
	for _, host := range hosts {
		selected, discovered := false, false
		for _, domain := range host.DomainNames {
			if verify[domain] {
				selected = true
			}
			if consumer.DiscoverCoveredHosts && certificateCovers(domain, certificateNames) {
				discovered = true
			}
		}
		if bool(host.Enabled) && (selected || discovered) {
			matching = append(matching, host)
		}
	}
	covered := map[string]bool{}
	for _, host := range matching {
		for _, domain := range host.DomainNames {
			if verify[domain] {
				covered[domain] = true
			}
		}
	}
	missing := []string{}
	for _, domain := range sortedKeys(verify) {
		if !covered[domain] {
			missing = append(missing, domain)
		}
	}
	if len(missing) > 0 {
		return 0, runtime.NPMCertificateIdentity{}, &ProviderError{Message: "npm has no enabled proxy host for verification names " + strings.Join(missing, ", ")}
	}
	for _, host := range matching {
		id, err := npmID(host.Id, "proxy host")
		if err != nil {
			return 0, runtime.NPMCertificateIdentity{}, err
		}
		// Uploading replaces NPM's files but does not reload nginx; re-applying each host does.
		if _, err := client.UpdateProxyHostWithResponse(ctx, id, npmapi.UpdateProxyHostJSONRequestBody{CertificateId: new(npmapi.CertificateId(certificateID))}); err != nil {
			return 0, runtime.NPMCertificateIdentity{}, fmt.Errorf("npm attach certificate to proxy host %d: %w", id, err)
		}
	}
	return certificateID, runtime.NPMCertificateIdentity{NiceName: niceName}, nil
}
