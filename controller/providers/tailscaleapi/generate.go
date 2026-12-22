// Package tailscaleapi holds Tailscale API types generated from the vendored
// slice of its published description (api/vendor/tailscale), filtered to the
// operations HQ calls; edit the slice, never the generated file.
package tailscaleapi

//go:generate go tool oapi-codegen -config ../../api/vendor/tailscale/oapi-codegen.yaml ../../api/vendor/tailscale/openapi.slice.json
