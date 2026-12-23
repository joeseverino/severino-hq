package providers

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

const (
	r2KeyID     = "example-access-key-id"
	r2SecretKey = "example-secret-access-key"
	r2Name      = "example-backups"
)

// The archive root lent is copied once, byte for byte, to a bucket that lacks
// it, only through a connection that manages, and never over a copy; what is
// read is the bucket's own listing after, across its pages.
func TestTheLentArchiveIsCopiedOnce(t *testing.T) {
	const (
		newest = "severino-hq-20291231T031500Z.tar.gz.age"
		list   = "GET r2.example.com/example-backups"
		put    = "PUT r2.example.com/example-backups/"
	)
	listing := func(after string, days ...string) []byte {
		for _, day := range days {
			after = strings.Join([]string{after, `<Contents><Key>severino-hq-`, day, `T031500Z.tar.gz.age</Key><Size>10</Size></Contents>`}, "")
		}
		return []byte(`"<ListBucketResult>` + after + `</ListBucketResult>"`)
	}
	whole := listing(`<Contents><Key>severino-hq.log</Key></Contents>`, "20291230", "20291231")
	paged := replies{
		list: listing(`<IsTruncated>true</IsTruncated><NextContinuationToken>next</NextContinuationToken>`, "20291230"),
		list + "?continuation-token=next&list-type=2&prefix=severino-hq-": listing("", "20291229"),
	}
	taken := []byte(`{"$status":412,"$then":{"` + list + `":` + string(whole) + `}}`)
	for name, test := range map[string]struct {
		lent    string
		manages bool
		with    replies
		put     []byte // what a write is answered; nil where there is none
		newest  string // the newest archive read, or "" for a refusal
		copies  int
	}{
		"a bucket without it":           {newest, true, paged, []byte(`{"$then":{"` + list + `":` + string(whole) + `}}`), newest, 2},
		"a copy that arrived meanwhile": {newest, true, paged, taken, newest, 2},
		"a bucket that holds it":        {newest, true, replies{list: whole}, nil, newest, 2},
		"a connection that only reads":  {newest, false, paged, nil, "severino-hq-20291230T031500Z.tar.gz.age", 2},
		"a file that is no archive":     {"severino-hq.sqlite3", true, paged, nil, "", 0},
		"a lock that refuses it":        {newest, true, paged, []byte(`{"$status":409,"$body":"<Error><Code>ObjectLockedByBucketPolicy</Code></Error>"}`), "", 0},
	} {
		t.Run(name, func(t *testing.T) {
			e := newEstate(t, test.with)
			if test.put != nil {
				e.answers[put+newest] = test.put
			}
			bucket, _ := e.held.For(runtime.ConnectionProviderR2, "r2")
			e.held = supplied(connections.Connection{Ref: "r2", Provider: bucket.Provider, Manages: test.manages, S3Bucket: bucket.S3Bucket})
			e.env.Backup = filepath.Join(t.TempDir(), test.lent)
			if err := os.WriteFile(e.env.Backup, []byte("ciphertext"), 0o600); err != nil {
				t.Fatal(err)
			}
			report := e.read(runtime.ResourceKindR2Backup)
			if report.OK != (test.newest != "") {
				t.Fatalf("%+v", report)
			}
			if report.OK {
				if record := report.Records[0].(runtime.R2BackupRecord); record.Key != test.newest || record.Copies != test.copies {
					t.Errorf("read %+v", record)
				}
			}
			wrote := e.wrote(0)
			if len(wrote) != 0 && test.put == nil || test.put != nil && (len(wrote) != 1 || wrote[0].sent != "ciphertext" || wrote[0].holds != "*") {
				t.Errorf("wrote %+v", wrote)
			}
			if slices.ContainsFunc(e.asked, func(a asked) bool {
				return !strings.HasPrefix(a.credential, "AWS4-HMAC-SHA256 Credential="+r2KeyID+"/") || !strings.Contains(a.credential, "/auto/s3/aws4_request")
			}) {
				t.Errorf("asked unsigned: %+v", e.asked)
			}
		})
	}
}
