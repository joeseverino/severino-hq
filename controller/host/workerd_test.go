package host

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha512"
	"encoding/base64"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

// workerdPackage is an npm package holding program where Cloudflare's does,
// and its integrity as a lock records it.
func workerdPackage(t *testing.T, program []byte) ([]byte, string) {
	t.Helper()
	var packed bytes.Buffer
	zipped := gzip.NewWriter(&packed)
	archive := tar.NewWriter(zipped)
	for name, body := range map[string][]byte{"package/package.json": []byte("{}"), workerdMember: program} {
		if err := archive.WriteHeader(&tar.Header{Name: name, Mode: 0o755, Size: int64(len(body)), Typeflag: tar.TypeReg}); err != nil {
			t.Fatal(err)
		}
		if _, err := archive.Write(body); err != nil {
			t.Fatal(err)
		}
	}
	if err := archive.Close(); err != nil {
		t.Fatal(err)
	}
	if err := zipped.Close(); err != nil {
		t.Fatal(err)
	}
	sum := sha512.Sum512(packed.Bytes())
	return packed.Bytes(), "sha512-" + base64.StdEncoding.EncodeToString(sum[:])
}

func TestWorkerdIsThePackageTheLockPinsOrNothing(t *testing.T) {
	pinned, integrity := workerdPackage(t, []byte("the pinned workerd"))
	other, _ := workerdPackage(t, []byte("another workerd"))
	served, fetched := pinned, 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fetched++
		_, _ = w.Write(served)
	}))
	defer server.Close()
	target := filepath.Join(t.TempDir(), "workerd", "workerd")

	if err := installWorkerd(context.Background(), server.Client(), server.URL, target, integrity); err != nil {
		t.Fatalf("the pinned package: %v", err)
	}
	if body, err := os.ReadFile(target); err != nil || string(body) != "the pinned workerd" {
		t.Fatalf("installed %q, %v", body, err)
	}
	if info, _ := os.Stat(target); info.Mode().Perm() != 0o755 {
		t.Errorf("installed %v", info.Mode())
	}
	if err := installWorkerd(context.Background(), server.Client(), server.URL, target, integrity); err != nil || fetched != 1 {
		t.Errorf("an installed workerd was fetched again (%d fetches, %v)", fetched, err)
	}

	served = other
	if err := os.WriteFile(target, []byte("changed in place"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := installWorkerd(context.Background(), server.Client(), server.URL, target, integrity); err == nil {
		t.Fatal("a package whose integrity is not the pinned one was installed")
	}
	if body, _ := os.ReadFile(target); string(body) != "changed in place" {
		t.Errorf("a refused package replaced the program: %q", body)
	}
	if entries, _ := os.ReadDir(filepath.Dir(target)); len(entries) != 2 {
		t.Errorf("left beside it: %v", entries)
	}
}
