package providers

import (
	"context"
	"errors"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

func TestIsIPAddress(t *testing.T) {
	for value, want := range map[string]bool{"192.0.2.1": true, "[::1]:8000": true, "192.0.2.1:9001": true, "::1": true, "example.invalid": false, "": false} {
		if isIPAddress(value) != want {
			t.Errorf("isIPAddress(%q) = %v", value, !want)
		}
	}
}

func TestUnixStamp(t *testing.T) {
	for seconds, want := range map[int64]string{1767355200: "2026-01-02T12:00:00Z", 0: "", -5: ""} {
		if got := unixStamp(seconds); got != want {
			t.Errorf("unixStamp(%d) = %q, want %q", seconds, got, want)
		}
	}
}

func TestAnAddressResolvesNamesAndKeepsAddresses(t *testing.T) {
	r := New(runtime.Environment{}, supplied(), &fakeHTTP{routes: map[string]any{}, fail: map[string]error{}})
	r.Resolve = func(_ context.Context, host string) (string, error) {
		if host == "named.example" {
			return "192.0.2.7", nil
		}
		return "", errors.New("does not resolve")
	}
	for host, want := range map[string]string{"named.example": "192.0.2.7", "other.example": "other.example", "192.0.2.1": "192.0.2.1"} {
		if got := r.anAddress(t.Context(), host); got != want {
			t.Errorf("anAddress(%q) = %q, want %q", host, got, want)
		}
	}
}

func TestPortainerCoverage(t *testing.T) {
	r := New(runtime.Environment{}, supplied(), &fakeHTTP{})
	for _, action := range []string{"restart", "start", "stop"} {
		if r.actions[actionKey{runtime.ResourceKindPortainerContainer, action}] == nil {
			t.Errorf("no portainer.container:%s action", action)
		}
	}
	for _, kind := range []string{"portainer.compose_project", "portainer.container", "portainer.environment", "portainer.image", "portainer.network", "portainer.runtime", "portainer.volume"} {
		if r.readers[kind] == nil {
			t.Errorf("no %s reader", kind)
		}
	}
	if r.probes[runtime.ConnectionProviderPortainer] == nil {
		t.Error("no portainer probe")
	}
}
