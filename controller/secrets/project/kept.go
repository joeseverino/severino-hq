package project

import (
	jsonv2 "encoding/json/v2"
	"strings"

	"golang.org/x/crypto/ssh"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/secrets/connectapi"
)

// KeptDir holds the connections of a host with no 1Password: one file for
// each, named for its ref, which systemd encrypted (package host's connect.go
// states what that is worth). The renderer's unit loads the directory as
// KeptLoad (LoadCredentialEncrypted=), so a file arrives as one credential,
// KeptName of its ref.
const (
	KeptDir  = "/etc/severino-hq/secrets"
	KeptLoad = keptID + ":" + KeptDir
	keptID   = "secret"
)

// KeptName is the credential the file of ref is encrypted as and loaded as.
func KeptName(ref string) string { return keptID + "_" + ref }

// KeptRef is the ref a credential of the renderer's unit carries, and whether
// it carries one.
func KeptRef(credential string) (string, bool) { return strings.CutPrefix(credential, keptID+"_") }

// Kept is one connection as its file holds it, decrypted.
type Kept struct {
	Provider string `json:"provider"`
	Manages  bool   `json:"manages,omitzero"`
	// Settings are the shape's, by the registry's names. One that names a key
	// (Entry.Key) holds the private key itself.
	Settings map[string]string `json:"settings"`
}

// ReadKept reads the kept connection ref names. A refusal carries none of it.
func ReadKept(ref string, data []byte) (Kept, error) {
	var kept Kept
	if err := jsonv2.Unmarshal(data, &kept, jsonv2.RejectUnknownMembers(true)); err != nil {
		return Kept{}, refuseConnection(ref, " is kept in a form this release does not read.")
	}
	return kept, nil
}

// Items are the vault items kept would be, so Project reads it as it reads any
// other: the connection's, and that of the key it names.
func (k Kept) Items(registry Registry, ref string) ([]connectapi.FullItem, error) {
	if !connections.ValidRef(ref) {
		return nil, refuse("A kept connection has an invalid name.")
	}
	provider, known := registry.Providers[k.Provider]
	if !known {
		return nil, refuseConnection(ref, " is for a provider this release does not have.")
	}
	projection := registry.Projections[provider.Projection]
	for name := range k.Settings {
		if _, declared := projection[name]; !declared || envelope(name) {
			return nil, refuseConnection(ref, " holds a setting its provider does not have.")
		}
	}
	manages := "false"
	if k.Manages {
		manages = "true"
	}
	fields := []connectapi.Field{labeled("connection_ref", ref), labeled("provider", k.Provider), labeled("manages", manages)}
	item := connectapi.FullItem{Id: &ref}
	items := []connectapi.FullItem{}
	for _, name := range variables(projection) {
		entry, value := projection[name], k.Settings[name]
		if envelope(name) || value == "" && entry.Optional {
			continue
		}
		if value == "" {
			return nil, refuseConnection(ref, " has no ", name, ".")
		}
		if entry.Key {
			key, err := keyItem(ref, value)
			if err != nil {
				return nil, err
			}
			items, value = append(items, key), Text(key.Title)
		}
		if entry.Source == SourceURL {
			urls := make([]struct {
				Href    string  `json:"href"`
				Label   *string `json:"label,omitempty"`
				Primary *bool   `json:"primary,omitempty"`
			}, *entry.Index+1)
			urls[*entry.Index].Href = value
			item.Urls = &urls
			continue
		}
		field := labeled(entry.Label, value)
		field.Id = entry.ID
		if entry.Secret {
			field.Type = connectapi.CONCEALED
		}
		fields = append(fields, field)
	}
	item.Fields = &fields
	return append(items, item), nil
}

func labeled(label, value string) connectapi.Field {
	return connectapi.Field{Label: &label, Value: &value, Type: connectapi.STRING}
}

// keyItem is the key item of the connection ref: its private key, and the
// public half worked out from it.
func keyItem(ref, private string) (connectapi.FullItem, error) {
	signer, err := ssh.ParsePrivateKey([]byte(private))
	if err != nil {
		return connectapi.FullItem{}, refuseConnection(ref, " holds a private key that cannot be read; one with a passphrase cannot be used.")
	}
	title := "key of " + ref
	secret, public := labeled("private key", private), labeled("public key", string(ssh.MarshalAuthorizedKey(signer.PublicKey())))
	secret.Type = connectapi.CONCEALED
	return connectapi.FullItem{Id: &title, Title: &title, Fields: &[]connectapi.Field{secret, public}}, nil
}
