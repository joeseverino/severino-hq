package runtime

// Bridge message types are generated from the OpenAPI contract; edit the
// contract, never bridge.gen.go.
//go:generate go tool oapi-codegen -config ../api/oapi-codegen.yaml ../api/hq-controller.openapi.json
//go:generate yq --input-format json --output-format yaml --split-exp "\"steps.gen.go\"" --from-file steps.yq ../api/hq-controller.openapi.json
