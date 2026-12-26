package edge

// Deployed is what a deploy answers: the receiver's version, and whether Caddy
// took the installed pair up. Reloaded is false where Caddy was not running,
// so the pair waits on disk for it to start.
type Deployed struct {
	Version  string `json:"version"`
	Reloaded bool   `json:"reloaded"`
}
