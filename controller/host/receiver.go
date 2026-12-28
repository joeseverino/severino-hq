package host

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"time"

	"github.com/joeseverino/severino-hq/controller/edge"
)

const (
	// receiverRelease is where the receiver's release of one version keeps its
	// files, and receiverProof GitHub's attestation of one by its digest. Both
	// answer anyone.
	receiverRelease = "https://github.com/%s/releases/download/hq-edge-v%s/"
	receiverProof   = "https://api.github.com/repos/%s/attestations/sha256:%s?predicate_type=provenance"
	// receiverWorkflow builds and attests them (.github/workflows/hq-edge.yml).
	receiverWorkflow = "/.github/workflows/hq-edge.yml@"
	// ReceiverVersion is the receiver this release was built with.
	ReceiverVersion = edge.Version
)

// receiverFiles are those a server is given (docs/Deployment.md, Installing the
// receiver).
var receiverFiles = []string{"hq-edge-linux-amd64", "hq-edge-dispatch", "hq-edge-sudoers"}

// Receiver puts the receiver of version (ReceiverVersion) in folder, for a
// server whose Caddy HQ manages. The folder is made once root's own cosign
// finds that the source's workflow built each file on main, so nothing
// unproven is ever at the path a person copies from.
func (d *Deployer) Receiver(ctx context.Context, version, folder string) error {
	if !sourceNamed.MatchString(string(d.Source)) {
		return errors.New("this build names no source repository, so no receiver is known to be its own")
	}
	if _, err := os.Lstat(folder); !errors.Is(err, fs.ErrNotExist) {
		return fmt.Errorf("%s is there already; name a folder to make", folder)
	}
	if err := d.Programs(ctx); err != nil {
		return err
	}
	staged, err := os.MkdirTemp(filepath.Dir(folder), ".hq-edge.")
	if err != nil {
		return err
	}
	defer os.RemoveAll(staged)
	client := *d.GitHub
	client.Timeout = 3 * time.Minute
	for _, name := range receiverFiles {
		if err := fetched(ctx, &client, fmt.Sprintf(receiverRelease, d.Source, version)+name, filepath.Join(staged, name)); err != nil {
			return fmt.Errorf("%s of hq-edge-v%s was not downloaded: %w", name, version, err)
		}
	}
	if err := d.proven(ctx, staged); err != nil {
		return err
	}
	if err := errors.Join(os.Chmod(staged, 0o755), os.Rename(staged, folder)); err != nil { //nolint:gosec // G302: public files, for whoever copies them to read
		return err
	}
	fmt.Fprintf(d.Out, "%s holds the receiver, hq-edge-v%s, each file proven to be built by %s.\n", folder, version, d.Source)
	return nil
}

// proven refuses the files in folder unless the source's workflow attested each,
// in a run of its main. One run attests them all in one statement.
func (d *Deployer) proven(ctx context.Context, folder string) error {
	digest, err := fileDigest(filepath.Join(folder, receiverFiles[0]))
	if err != nil {
		return err
	}
	var answer struct {
		Attestations []struct {
			Bundle json.RawMessage `json:"bundle"`
		} `json:"attestations"`
	}
	if err := d.githubSays(ctx, fmt.Sprintf(receiverProof, d.Source, digest), &answer); err != nil {
		return fmt.Errorf("GitHub's proof of the receiver was not read: %w", err)
	}
	if len(answer.Attestations) == 0 {
		return errors.New("GitHub attests nothing of the receiver downloaded")
	}
	proof := filepath.Join(folder, "proof.json")
	if err := os.WriteFile(proof, answer.Attestations[0].Bundle, 0o600); err != nil {
		return err
	}
	for _, name := range receiverFiles {
		if err := d.run(ctx, d.Cosign, "verify-blob-attestation", "--bundle", proof, "--type", "slsaprovenance1",
			"--certificate-oidc-issuer", signerIssuer,
			"--certificate-identity", "https://github.com/"+string(d.Source)+receiverWorkflow+signerRef,
			"--certificate-github-workflow-repository", string(d.Source),
			"--certificate-github-workflow-ref", signerRef, filepath.Join(folder, name)); err != nil {
			return fmt.Errorf("refusing %s: %s's own workflow did not build it: %w", name, d.Source, err)
		}
	}
	return os.Remove(proof)
}

// fetched puts what from answers at path, for anyone to read.
func fetched(ctx context.Context, client *http.Client, from, path string) error {
	file, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644) //nolint:gosec // G302, G304: a public file, in a folder this made
	if err != nil {
		return err
	}
	return errors.Join(download(ctx, client, from, file), file.Close())
}
