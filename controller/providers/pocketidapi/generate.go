// Package pocketidapi holds Pocket ID API types generated from the vendored
// slice of Pocket ID's OpenAPI spec (api/vendor/pocket-id), filtered to the
// operations HQ calls; edit the slice, never the generated file.
package pocketidapi

//go:generate go tool oapi-codegen -config ../../api/vendor/pocket-id/oapi-codegen.yaml ../../api/vendor/pocket-id/openapi.slice.json
