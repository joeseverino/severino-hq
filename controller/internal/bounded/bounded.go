// Package bounded reads what may be more than its reader will hold.
package bounded

import "io"

// Read is all that r holds, or refusal when that is more than limit bytes.
func Read[N int | int64](r io.Reader, limit N, refusal error) ([]byte, error) {
	data, err := io.ReadAll(io.LimitReader(r, int64(limit)+1))
	if err == nil && int64(len(data)) > int64(limit) {
		return nil, refusal
	}
	return data, err
}
