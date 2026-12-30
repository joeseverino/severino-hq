// Command hq-contract prints the values of deploy/contract.json that Go
// declares, as one JSON object. tools/server_contract.py runs it and adds
// Python's; it is in no image.
package main

import (
	"encoding/json"
	"log"
	"os"
	"path/filepath"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/unit"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/providers"
)

func main() {
	receiver := edge.Defaults()
	if err := json.NewEncoder(os.Stdout).Encode(map[string]any{
		"hq_uid":                   hostcore.WebUID,
		"automation_bridge":        host.AutomationBridge,
		"unit_label":               unit.Label,
		"receiver_path":            edge.Program,
		"receiver_config_dir":      filepath.Dir(receiver.Caddyfile),
		"receiver_certificate_dir": receiver.CertDir,
		"receiver_source_file":     receiver.SourceFile,
		"receiver_ssh_keys_file":   receiver.SSHKeys,
		"receiver_pgp_keys_file":   receiver.PGPKeys,
		"receiver_caddy_container": edge.CaddyContainer,
		"sites_branch_prefix":      providers.SitesBranch,
		"firewall_branch_prefix":   providers.FirewallBranch,
	}); err != nil {
		log.Fatal(err)
	}
}
