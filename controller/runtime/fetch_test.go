package runtime

import (
	"crypto/x509"
	"net/http"
	"net/http/httptest"
	"strings"
	"syscall"
	"testing"
)

// A document is read from https alone, within its limit and its redirects, and
// from no address its rule refuses, the ones a redirect leads to included. A
// refusal keeps when to ask again, and none says the address.
func TestADocumentIsReadOnlyWhereItsRulesAllow(t *testing.T) {
	inward := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Error("an address the rule refuses was read")
	}))
	defer inward.Close()
	routes := http.NewServeMux()
	routes.HandleFunc("/document", func(w http.ResponseWriter, r *http.Request) {
		if from := r.Header.Get("Referer"); from != "" {
			t.Errorf("a redirect told the next address %s", from)
		}
		_, _ = w.Write([]byte("whole"))
	})
	routes.HandleFunc("/busy", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Retry-After", "60")
		w.WriteHeader(http.StatusTooManyRequests)
	})
	routes.Handle("/moved", http.RedirectHandler("/document", http.StatusFound))
	routes.Handle("/twice", http.RedirectHandler("/moved", http.StatusFound))
	routes.Handle("/plain", http.RedirectHandler("http://example.com/document", http.StatusFound))
	routes.Handle("/inward", http.RedirectHandler(inward.URL, http.StatusFound))
	server := httptest.NewTLSServer(routes)
	defer server.Close()
	roots := x509.NewCertPool()
	roots.AddCert(server.Certificate())

	for path, says := range map[string]string{
		"/document?token=example": "", "/moved?token=example": "",
		"/twice?token=example": "too often", "/plain?token=example": "not https", "/inward?token=example": "refused by its rule",
		"/busy?token=example": "slow down", "/document?token=example&limit=4": "too large",
	} {
		document := Document{Name: "the document", Over: "too large", Address: server.URL + path, Limit: 5, Redirects: 1,
			Dial: func(_, address string, _ syscall.RawConn) error {
				if "https://"+address == inward.URL {
					return &ProviderError{Message: "refused by its rule", Failure: FailureClassAddress}
				}
				return nil
			}}
		if strings.HasSuffix(path, "limit=4") {
			document.Limit = 4
		}
		data, err := NewHTTPClient(roots).Fetch(t.Context(), document)
		switch {
		case says == "" && (err != nil || string(data) != "whole"):
			t.Errorf("%s read %q: %v", path, data, err)
		case says != "" && (err == nil || !strings.Contains(err.Error(), says) || strings.Contains(err.Error(), "token")):
			t.Errorf("%s: %v", path, err)
		case says == "slow down" && RetryAt(err).IsZero():
			t.Errorf("%s lost when to ask again", path)
		}
	}
	if _, err := NewHTTPClient(roots).Fetch(t.Context(), Document{Name: "the document", Address: strings.Replace(server.URL, "https:", "http:", 1), Limit: 5}); err == nil || !strings.Contains(err.Error(), "not an https address") {
		t.Errorf("a plain address: %v", err)
	}
}
