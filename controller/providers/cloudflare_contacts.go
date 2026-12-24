package providers

import (
	"context"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/cfapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A site's contact form writes each message to a D1 table. The cloudflare_api
// connection reads the table (cloudflare.contact_submission) and applies the
// changes HQ declares to it (cloudflare.contact_inbox), so HQ itself holds no
// credential for the database.

const (
	contactTable = "contact_submissions"
	// The newest messages read; HQ lists and searches these.
	contactReadLimit = 500
)

type d1Statement struct {
	SQL    string `json:"sql"`
	Params []any  `json:"params"`
}

type d1QueryResult struct {
	Results []map[string]d1Column `json:"results"`
	Success bool                  `json:"success"`
	Meta    struct {
		Changes int `json:"changes"`
	} `json:"meta"`
}

// d1Query runs one statement against one database and returns its result. A
// SELECT only reads, so it is marked as a read; D1 answers a failure of its own
// 5xx, and a statement it refuses 4xx.
func (r *Registry) d1Query(ctx context.Context, ref, account, database, sql string, params ...any) (d1QueryResult, error) {
	if params == nil {
		params = []any{}
	}
	statement := d1Statement{SQL: sql, Params: params}
	marks := []cfapi.RequestEditorFn{}
	if strings.HasPrefix(sql, "SELECT ") {
		marks = append(marks, onlyReads)
	}
	raw, err := cloudflareResult(r.cloudflare(runtime.ConnectionProviderCloudflareAPI, ref).D1QueryDatabaseWithResponse(ctx, account, database, statement, marks...))
	if err != nil {
		return d1QueryResult{}, err
	}
	results, err := cloudflareDecode[[]d1QueryResult](raw, "D1 query result")
	if err != nil {
		return d1QueryResult{}, err
	}
	if len(results) == 0 {
		return d1QueryResult{}, nil
	}
	if !results[0].Success {
		return d1QueryResult{}, &ProviderError{Message: "D1 did not run the statement"}
	}
	return results[0], nil
}

// cloudflareContactSubmissions reads the newest messages of every database
// that holds the contact table. A database without it is not an inbox.
func (r *Registry) cloudflareContactSubmissions(ctx context.Context) ([]runtime.CloudflareContactSubmissionRecord, error) {
	return eachAccount(ctx, r, r.refs(runtime.ConnectionProviderCloudflareAPI), func(at cloudflareAt) ([]runtime.CloudflareContactSubmissionRecord, error) {
		found := []runtime.CloudflareContactSubmissionRecord{}
		databases, err := cloudflareD1List(ctx, at)
		if err != nil {
			return nil, err
		}
		for _, database := range databases {
			rows, err := r.contactRows(ctx, at.ref, at.account, database.UUID)
			if err != nil {
				return nil, err
			}
			records, err := recordsOf(rows, func(row map[string]d1Column) (runtime.CloudflareContactSubmissionRecord, error) {
				return contactRecord(at.ref, at.account, database, row)
			})
			if err != nil {
				return nil, err
			}
			found = append(found, records...)
		}
		return found, nil
	})
}

func (r *Registry) contactRows(ctx context.Context, ref, account, database string) ([]map[string]d1Column, error) {
	tables, err := r.d1Query(ctx, ref, account, database, "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", contactTable)
	if err != nil || len(tables.Results) == 0 {
		return nil, err
	}
	// SELECT * rather than a column list: a form that adds or lacks a column
	// still reads, and the record keeps only the fields it names.
	read, err := r.d1Query(ctx, ref, account, database, "SELECT * FROM "+contactTable+" ORDER BY id DESC LIMIT ?", contactReadLimit)
	return read.Results, err
}

func contactRecord(ref, account string, database cfapi.D1DatabaseResponse, row map[string]d1Column) (runtime.CloudflareContactSubmissionRecord, error) {
	id, err := strconv.Atoi(string(row["id"]))
	if err != nil {
		return runtime.CloudflareContactSubmissionRecord{}, &ProviderError{Message: "a contact message has no id", Err: err}
	}
	return runtime.CloudflareContactSubmissionRecord{
		ConnectionRef: ref, AccountID: account, DatabaseID: database.UUID, Database: database.Name, ID: id,
		CreatedAt: string(row["created_at"]), UpdatedAt: string(row["updated_at"]),
		Name: string(row["name"]), Email: string(row["email"]), Message: string(row["message"]),
		Status: string(row["status"]), AssignedTo: string(row["assigned_to"]), AdminNotes: string(row["admin_notes"]),
		Country: string(row["country"]), IPAddress: string(row["ip_address"]), Browser: string(row["browser"]),
		Device: string(row["device"]), UserAgent: string(row["user_agent"]), SourceURL: string(row["source_url"]),
		Turnstile: string(row["turnstile"]),
	}, nil
}

// d1Column is a column's value as text: D1 answers numbers as JSON numbers and
// an empty column as null. A column holds nothing else.
type d1Column string

func (c *d1Column) UnmarshalJSON(raw []byte) error {
	switch raw[0] {
	case 'n':
		return nil
	case '"', '{', '[':
		return json.Unmarshal(raw, (*string)(c))
	}
	*c = d1Column(raw)
	return nil
}

// contactInboxReconcile applies each declared change. Each statement only
// touches a row that differs from what is declared, so applying the same
// declaration again changes nothing and leaves updated_at alone.
func (r *Registry) contactInboxReconcile(ctx context.Context, spec runtime.CloudflareContactInboxSpec, _ struct{}) (Result, error) {
	given := len(spec.Reviews) + len(spec.Deletions)
	if spec.ConnectionRef == "" || spec.AccountID == "" || spec.DatabaseID == "" {
		return Result{}, &ProviderError{Message: "no database is set for the contact inbox"}
	}
	changed := 0
	for _, review := range spec.Reviews {
		done, err := r.d1Query(ctx, spec.ConnectionRef, spec.AccountID, spec.DatabaseID,
			"UPDATE "+contactTable+" SET status = ?, assigned_to = ?, admin_notes = ?, updated_at = datetime('now') "+
				"WHERE id = ? AND (status IS NOT ? OR assigned_to IS NOT ? OR admin_notes IS NOT ?)",
			review.Status, review.AssignedTo, review.AdminNotes, review.ID, review.Status, review.AssignedTo, review.AdminNotes)
		if err != nil {
			return Result{}, err
		}
		changed += done.Meta.Changes
	}
	for _, id := range spec.Deletions {
		done, err := r.d1Query(ctx, spec.ConnectionRef, spec.AccountID, spec.DatabaseID, "DELETE FROM "+contactTable+" WHERE id = ?", id)
		if err != nil {
			return Result{}, err
		}
		changed += done.Meta.Changes
	}
	status := runtime.CloudflareContactInboxStatus{Given: given, Changed: changed}
	detail := fmt.Sprintf("Changed %d messages; %d were already as declared.", changed, given-changed)
	message := "Contact messages unchanged."
	if changed > 0 {
		message = "Contact messages updated."
	}
	return result(changed > 0, status, "Applied", detail, message), nil
}
