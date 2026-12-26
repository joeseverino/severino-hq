package providers

import (
	"context"
	"errors"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

func tlsUnreachable(consumer runtime.TLSConsumer, domain, endpoint string, err error) runtime.TLSUnreachable {
	return runtime.TLSUnreachable{Consumer: consumer.Name, Domain: domain, Endpoint: endpoint, Port: strconv.Itoa(tlsPort), Reason: err.Error()}
}

// readTLSConsumer reads each name to check at the consumer's own address,
// whatever the name resolves to.
func (r *Registry) readTLSConsumer(ctx context.Context, consumer runtime.TLSConsumer) ([]tlsReading, []runtime.TLSUnreachable) {
	target, err := r.Supplied.SSH(consumer.ConnectionRef)
	if err == nil && target.Host == "" {
		err = &ProviderError{Message: string(consumer.Kind) + " origin verification endpoint is missing"}
	}
	if err != nil {
		return nil, []runtime.TLSUnreachable{tlsUnreachable(consumer, "", "", err)}
	}
	observations := []tlsReading{}
	unreachable := []runtime.TLSUnreachable{}
	for _, domain := range consumer.VerifyDomains {
		observed, err := r.observeTLS(ctx, domain, target.Host)
		if err != nil {
			unreachable = append(unreachable, tlsUnreachable(consumer, domain, target.Host, err))
			continue
		}
		observed.Consumer, observed.ConsumerKind = consumer.Name, string(consumer.Kind)
		observations = append(observations, observed)
	}
	return observations, unreachable
}

func isProviderError(err error) bool {
	var provider *ProviderError
	return errors.As(err, &provider)
}

// servedTLS reads what each of consumers serves. Where none could be read, the
// status says only that.
func (r *Registry) servedTLS(ctx context.Context, consumers []runtime.TLSConsumer) *runtime.TLSCertificateStatus {
	observations := []tlsReading{}
	unreachable := []runtime.TLSUnreachable{}
	for _, consumer := range consumers {
		read, missed := r.readTLSConsumer(ctx, consumer)
		observations = append(observations, read...)
		unreachable = append(unreachable, missed...)
	}
	status := &runtime.TLSCertificateStatus{VerifiedDomains: []string{}, Consumers: []runtime.TLSObservation{}, UnreachableConsumers: unreachable}
	if len(observations) == 0 {
		return status
	}
	soonest, newest := observations[0], observations[0]
	for _, item := range observations {
		if item.NotAfter < soonest.NotAfter {
			soonest = item
		}
		if item.NotAfter > newest.NotAfter {
			newest = item
		}
		status.VerifiedDomains = append(status.VerifiedDomains, item.Domain)
		status.Consumers = append(status.Consumers, item.TLSObservation)
	}
	slices.Sort(status.VerifiedDomains)
	describe(status, newest)
	status.NotAfter = soonest.NotAfter
	return status
}

// describe says of a status which certificate it is about.
func describe(status *runtime.TLSCertificateStatus, reading tlsReading) {
	status.Issuer, status.NotBefore, status.CertificatePem = reading.Issuer, reading.notBefore, reading.pem
	status.NotAfter, status.ArtifactNotAfter = reading.NotAfter, reading.NotAfter
}

// A renewal's verification policy must fall inside the contract's bounds, in seconds.
var (
	verificationTimeoutMin  = api.MustLimit("Verification", "properties", "timeout_seconds", "minimum")
	verificationTimeoutMax  = api.MustLimit("Verification", "properties", "timeout_seconds", "maximum")
	verificationIntervalMin = api.MustLimit("Verification", "properties", "interval_seconds", "minimum")
	verificationIntervalMax = api.MustLimit("Verification", "properties", "interval_seconds", "maximum")
)

// tlsVerificationPolicy is how long to keep checking that a renewed certificate is served.
func tlsVerificationPolicy(ctx context.Context) (time.Duration, time.Duration, error) {
	policy, ok := runtime.VerificationFrom(ctx)
	if !ok {
		return 0, 0, &ProviderError{Message: "TLS renewal sets no verification policy"}
	}
	timeout, interval := policy.TimeoutSeconds, policy.IntervalSeconds
	if timeout < verificationTimeoutMin || timeout > verificationTimeoutMax || interval < verificationIntervalMin || interval > verificationIntervalMax || interval > timeout {
		return 0, 0, &ProviderError{Message: "TLS renewal verification policy is out of bounds"}
	}
	return time.Duration(timeout) * time.Second, time.Duration(interval) * time.Second, nil
}

// unserved is each of consumers not shown serving the certificate at every name
// checked, and what was found. One that serves it never vouches for the rest.
func unserved(consumers []runtime.TLSConsumer, status *runtime.TLSCertificateStatus, expected string) map[string][]string {
	found := map[string][]string{}
	stale := map[string][]string{}
	read := map[string]bool{}
	for _, item := range status.Consumers {
		read[item.Consumer] = true
		if item.FingerprintSha256 != expected {
			stale[item.Consumer] = append(stale[item.Consumer], item.Domain)
		}
	}
	for consumer, names := range stale {
		names = append([]string{}, names...)
		slices.Sort(names)
		found[consumer] = append(found[consumer], consumer+" still serves the previous certificate at "+strings.Join(names, ", "))
	}
	missed := map[string][]string{}
	for _, item := range status.UnreachableConsumers {
		if _, ok := missed[item.Consumer]; !ok {
			missed[item.Consumer] = []string{}
		}
		if item.Domain != "" {
			missed[item.Consumer] = append(missed[item.Consumer], item.Domain+" ("+item.Reason+")")
		}
	}
	for consumer, names := range missed {
		line := consumer + " could not be read"
		if len(names) > 0 {
			names = append([]string{}, names...)
			slices.Sort(names)
			line += " at " + strings.Join(names, ", ")
		}
		found[consumer] = append(found[consumer], line)
	}
	for _, consumer := range consumers {
		if _, ok := missed[consumer.Name]; !read[consumer.Name] && !ok {
			found[consumer.Name] = append(found[consumer.Name], consumer.Name+" has no verification domain")
		}
	}
	return found
}

// awaitServed reads each of consumers until it serves the certificate it was
// given, and is what is wrong with each that does not in time, with the last reading.
func (r *Registry) awaitServed(ctx context.Context, consumers []runtime.TLSConsumer, expected string, timeout, interval time.Duration) (map[string][]string, *runtime.TLSCertificateStatus, error) {
	deadline := time.Now().Add(timeout)
	for {
		status := r.servedTLS(ctx, consumers)
		failing := unserved(consumers, status, expected)
		if len(failing) == 0 || !time.Now().Before(deadline) {
			return failing, status, nil
		}
		if err := clock.Sleep(ctx, interval); err != nil {
			return nil, nil, err
		}
	}
}

// servedInstead is a reading as a failed deploy reports it.
func servedInstead(status *runtime.TLSCertificateStatus, expected string) runtime.TLSVerificationEvidence {
	evidence := runtime.TLSVerificationEvidence{ExpectedFingerprintSha256: expected, Consumers: []runtime.TLSVerificationEvidenceServedInstead{}}
	for _, item := range status.Consumers {
		evidence.Consumers = append(evidence.Consumers, runtime.TLSVerificationEvidenceServedInstead{Consumer: item.Consumer, Kind: item.ConsumerKind, Domain: item.Domain, FingerprintSha256: item.FingerprintSha256, MatchesExpected: item.FingerprintSha256 == expected})
	}
	return evidence
}

// matchEvidence states the expected fingerprint beside every observation.
func matchEvidence(status *runtime.TLSCertificateStatus, expected string) {
	status.ExpectedFingerprintSha256 = expected
	for i := range status.Consumers {
		matches := status.Consumers[i].FingerprintSha256 == expected
		status.Consumers[i].MatchesExpected = &matches
	}
}
