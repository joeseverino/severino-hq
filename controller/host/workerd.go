package host

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"crypto/sha512"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
)

// The runtime the host's events Worker runs in (severino-hq-workerd.service):
// Cloudflare's workerd, at the release worker/package-lock.json locks, which
// Renovate moves. It lives beside the tree, as the verifier does, so the image
// carries only the Worker's bundle.
//go:generate yq --input-format json --output-format yaml --split-exp "\"workerd.gen.go\"" --from-file workerd.yq ../../worker/package-lock.json

// workerdMember is the program in the npm package.
const workerdMember = "package/bin/workerd"

// WorkerdInstalled is what an install records beside the program it put in
// place (WorkerdProgram + ".release"): the package it came from, checked
// against the lock's integrity, and the program's own digest, which a check
// reads it against.
type WorkerdInstalled struct {
	Integrity string `json:"integrity"`
	SHA256    string `json:"sha256"`
}

// InstallWorkerd puts the pinned workerd at path, unless it is there already.
func InstallWorkerd(ctx context.Context, client *http.Client, path string) error {
	return installWorkerd(ctx, client, WorkerdURL, path, WorkerdIntegrity)
}

// installWorkerd downloads the package, refuses it unless its sha512 is the
// pinned integrity, and only then puts its program in place, root's and
// executable, and records what it installed.
func installWorkerd(ctx context.Context, client *http.Client, from, path, pinned string) error {
	if installed, err := readWorkerdInstalled(path); err == nil && installed.Integrity == pinned {
		if digest, err := fileDigest(path); err == nil && digest == installed.SHA256 {
			return nil
		}
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	// The package is staged beside the program and never put in place.
	pack, err := atomicfile.Create(path+".tgz", 0o600)
	if err != nil {
		return err
	}
	defer pack.Discard()
	if err := download(ctx, client, from, pack.File); err != nil {
		return fmt.Errorf("could not download workerd %s: %w", WorkerdVersion, err)
	}
	if got, err := integrity(pack.Temporary()); err != nil || got != pinned {
		return fmt.Errorf("refusing workerd %s: the package's integrity is not the one worker/package-lock.json pins", WorkerdVersion)
	}
	program, err := atomicfile.Create(path, 0o755)
	if err != nil {
		return err
	}
	defer program.Discard()
	if err := unpack(pack.Temporary(), program.File); err != nil {
		return fmt.Errorf("workerd %s: %w", WorkerdVersion, err)
	}
	digest, err := fileDigest(program.Temporary())
	if err != nil {
		return err
	}
	if err := program.Replace(); err != nil {
		return err
	}
	record, err := json.Marshal(WorkerdInstalled{Integrity: pinned, SHA256: digest})
	if err != nil {
		return err
	}
	return atomicfile.WriteFile(path+".release", record, 0o644)
}

// integrity is the file's digest in the form a lock records it (Subresource
// Integrity's sha512).
func integrity(path string) (string, error) {
	file, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer file.Close()
	hash := sha512.New()
	if _, err := io.Copy(hash, file); err != nil {
		return "", err
	}
	return "sha512-" + base64.StdEncoding.EncodeToString(hash.Sum(nil)), nil
}

// unpack copies the package's program into to.
func unpack(pack string, to *os.File) error {
	file, err := os.Open(pack)
	if err != nil {
		return err
	}
	defer file.Close()
	unzipped, err := gzip.NewReader(file)
	if err != nil {
		return err
	}
	archive := tar.NewReader(unzipped)
	for {
		header, err := archive.Next()
		if errors.Is(err, io.EOF) {
			return fmt.Errorf("the package holds no %s", workerdMember)
		}
		if err != nil {
			return err
		}
		if header.Name == workerdMember && header.Typeflag == tar.TypeReg {
			_, err := io.Copy(to, io.LimitReader(archive, 512<<20))
			return err
		}
	}
}

// readWorkerdInstalled is what the install beside path recorded.
func readWorkerdInstalled(path string) (WorkerdInstalled, error) {
	var installed WorkerdInstalled
	data, err := os.ReadFile(path + ".release")
	if err != nil {
		return installed, err
	}
	err = json.Unmarshal(data, &installed)
	return installed, err
}
