package runtime

import (
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
)

// A redirect is followed for a read, on the host asked, without the headers
// the request carried: one to another host is refused, and so is any write's.
func TestOnlyAReadIsRedirectedAndOnlyOnItsOwnHostWithNoCredential(t *testing.T) {
	for _, method := range []string{"GET", "POST", "PUT", "DELETE"} {
		for _, elsewhere := range []bool{false, true} {
			var landed http.Header
			last := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				landed = r.Header.Clone()
				_, _ = w.Write([]byte(`{"ok":true}`))
			})
			other := httptest.NewServer(last)
			to := "/last"
			if elsewhere {
				to = other.URL + to
			}
			routes := http.NewServeMux()
			routes.Handle("/first", http.RedirectHandler(to, http.StatusTemporaryRedirect))
			routes.Handle("/last", last)
			asked := httptest.NewServer(routes)
			_, err := (&HTTPClient{}).Request(t.Context(), asked.URL+"/first", method, map[string]string{"Authorization": "Bearer example", "X-Api-Key": "example"}, nil)
			asked.Close()
			other.Close()
			if method == "GET" && !elsewhere {
				if err != nil || landed == nil || landed.Get("Authorization") != "" || landed.Get("X-Api-Key") != "" {
					t.Errorf("a read redirected on its own host arrived with %v: %v", landed, err)
				}
				continue
			}
			if refused, ok := errors.AsType[*ProviderError](err); landed != nil || !ok || refused.Failure != FailureClassAddress {
				t.Errorf("%s redirected, to another host %t: landed %t, %v", method, elsewhere, landed != nil, err)
			}
		}
	}
}

// An answer is its JSON body whole or a refusal saying why, and both keep the
// headers: the version read, and what a rate limit has left.
func TestAnAnswerIsItsBodyOrARefusal(t *testing.T) {
	for name, tc := range map[string]struct {
		status     int
		body, says string
		failure    FailureClass
	}{
		"read":              {200, `{"read": true}`, "", ""},
		"empty":             {204, "", "", ""},
		"a web page":        {200, "<html>login</html>", "a web page", FailureClassAddress},
		"cut short":         {200, "{", "invalid JSON", ""},
		"a second document": {200, `{"a": 1} trailing`, "invalid JSON", ""},
		"over the limit":    {200, strings.Repeat("1", MaxResponseBytes+1), "over 32 MB", ""},
		"refused":           {400, `{"errors":[{"message":"must be a valid IPv4 address"}]}`, "answered 400", ""},
	} {
		t.Run(name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("ETag", `"v1"`)
				w.WriteHeader(tc.status)
				_, _ = io.WriteString(w, tc.body)
			}))
			defer server.Close()
			answer, err := (&HTTPClient{}).Exchange(t.Context(), server.URL, "GET", nil, nil)
			if tc.says == "" {
				if err != nil || answer.Status != tc.status || string(answer.Body) != tc.body || answer.Header.Get("ETag") != `"v1"` {
					t.Errorf("%+v %v", answer, err)
				}
				return
			}
			refused, ok := errors.AsType[*ProviderError](err)
			if !ok || refused.Failure != tc.failure || !strings.Contains(err.Error(), tc.says) || len(answer.Body) > 0 {
				t.Fatalf("%+v %v", answer, err)
			}
			if tc.status != 200 && (refused.HTTPStatus != tc.status || string(refused.Body) != tc.body) {
				t.Errorf("the refusal is %+v", refused)
			}
			if len(tc.body) < 1<<10 && answer.Header.Get("ETag") != `"v1"` {
				t.Errorf("the refusal lost its headers: %v", answer.Header)
			}
		})
	}
}

func TestMissingCABundleFailsClosed(t *testing.T) {
	if _, err := NewHTTPClient(t.TempDir() + "/missing.pem"); err == nil {
		t.Fatal("missing CA accepted")
	}
}

// An upload is read back as the parts that were given, in order, each a PEM
// file. A name that holds a quote, a backslash or a line break stays inside
// its own header, so there is no part the caller did not send.
func TestAnUploadIsReadBackAsItsParts(t *testing.T) {
	sent := Multipart{
		{Field: "certificate", Filename: "certificate.pem", Content: []byte("leaf\n")},
		{Field: `cert"; filename="other.pem`, Filename: `a"b\c.pem`, Content: []byte("one")},
		{Field: "key", Filename: "x.pem\"\r\nX-Injected: yes\r\n\r\ninjected", Content: []byte("two")},
	}
	var received Multipart
	var types, injected []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		reader, err := r.MultipartReader()
		if err != nil {
			t.Error(err)
			return
		}
		for {
			part, err := reader.NextPart()
			if err == io.EOF {
				break
			}
			if err != nil {
				t.Error(err)
				return
			}
			content, _ := io.ReadAll(part)
			received = append(received, MultipartFile{Field: part.FormName(), Filename: part.FileName(), Content: content})
			types = append(types, part.Header.Get("Content-Type"))
			injected = append(injected, part.Header.Get("X-Injected"))
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()
	client := &HTTPClient{}
	if _, err := client.Request(t.Context(), server.URL, "POST", nil, sent); err != nil {
		t.Fatal(err)
	}
	if len(received) != len(sent) {
		t.Fatalf("received %d parts, sent %d", len(received), len(sent))
	}
	// A line break cannot be carried in a header: it arrives percent-encoded.
	sent[2].Filename = `x.pem"%0D%0AX-Injected: yes%0D%0A%0D%0Ainjected`
	if !reflect.DeepEqual(received, sent) {
		t.Errorf("received %q, sent %q", received, sent)
	}
	for i := range sent {
		if types[i] != partContentType || injected[i] != "" {
			t.Errorf("part %d: content type %q, injected header %q", i, types[i], injected[i])
		}
	}
}

// The host serving a download link gets only the User-Agent, even on the
// asking host's own name, where Go's client would send its Authorization,
// and the answer is the asking host's, whose headers say what a rate limit
// has left. A link that is not https is refused before anything is read.
func TestADownloadLinkGetsNoHeaderButTheUserAgent(t *testing.T) {
	var got http.Header
	signed := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got = r.Header.Clone()
		_, _ = w.Write([]byte("log"))
	}))
	defer signed.Close()
	asking := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Ratelimit-Remaining", "41")
		link := signed.URL + "/signed"
		if r.URL.Path == "/plain" {
			link = strings.Replace(link, "https:", "http:", 1)
		}
		http.Redirect(w, r, link, http.StatusFound)
	}))
	defer asking.Close()
	h := &HTTPClient{Transport: signed.Client().Transport}
	var read string
	answer, err := h.Download(t.Context(), asking.URL+"/logs", map[string]string{"Authorization": "Bearer example", "User-Agent": "example-agent", "X-Example": "kept"}, 1<<10, func(body io.Reader) error {
		data, err := io.ReadAll(body)
		read = string(data)
		return err
	})
	if err != nil || read != "log" || answer.Header.Get("X-Ratelimit-Remaining") != "41" {
		t.Fatalf("read %q, answer %+v, err %v", read, answer, err)
	}
	for name := range got {
		if name != "User-Agent" && name != "Accept-Encoding" {
			t.Errorf("the link's host got %s", name)
		}
	}
	_, err = h.Download(t.Context(), asking.URL+"/plain", nil, 1<<10, func(io.Reader) error {
		t.Error("an http link was read")
		return nil
	})
	if provider, ok := errors.AsType[*ProviderError](err); !ok || provider.Failure != FailureClassAddress {
		t.Errorf("an http link: %v", err)
	}
}
