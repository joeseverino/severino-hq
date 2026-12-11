package sign

import (
	"crypto"
	"crypto/ecdsa"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/google/go-tpm/tpm2"
	"github.com/google/go-tpm/tpm2/transport"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
)

// suite is one JOSE ECDSA algorithm with the TPM curve and digest RFC 7518
// section 3.4 binds it to.
type suite struct {
	alg   jose.SignatureAlgorithm
	curve tpm2.TPMECCCurve
	hash  tpm2.TPMAlgID
	sum   crypto.Hash
}

// suites, strongest first. A key is made with the first the TPM implements
// whole: its curve (TPM_CAP_ECC_CURVES), its digest and ECDSA (TPM_CAP_ALGS).
var suites = []suite{
	{jose.ES512, tpm2.TPMECCNistP521, tpm2.TPMAlgSHA512, crypto.SHA512},
	{jose.ES384, tpm2.TPMECCNistP384, tpm2.TPMAlgSHA384, crypto.SHA384},
	{jose.ES256, tpm2.TPMECCNistP256, tpm2.TPMAlgSHA256, crypto.SHA256},
}

// strongest is the strongest suite tpm implements.
func strongest(tpm transport.TPM) (suite, error) {
	curves, err := tpm2.GetCapability{Capability: tpm2.TPMCapECCCurves, PropertyCount: 64}.Execute(tpm)
	if err != nil {
		return suite{}, fmt.Errorf("the TPM did not list its curves: %w", err)
	}
	listed, err := curves.CapabilityData.Data.ECCCurves()
	if err != nil {
		return suite{}, err
	}
	algs, err := tpm2.GetCapability{Capability: tpm2.TPMCapAlgs, PropertyCount: 256}.Execute(tpm)
	if err != nil {
		return suite{}, fmt.Errorf("the TPM did not list its algorithms: %w", err)
	}
	properties, err := algs.CapabilityData.Data.Algorithms()
	if err != nil {
		return suite{}, err
	}
	has := func(alg tpm2.TPMAlgID) bool {
		return slices.ContainsFunc(properties.AlgProperties, func(p tpm2.TPMSAlgProperty) bool { return p.Alg == alg })
	}
	for _, each := range suites {
		if slices.Contains(listed.ECCCurves, each.curve) && has(each.hash) && has(tpm2.TPMAlgECDSA) {
			return each, nil
		}
	}
	return suite{}, errors.New("the TPM signs with none of P-521, P-384 or P-256 ECDSA")
}

// template is a key the TPM makes and never lets out: fixed to this TPM and
// this parent, its private part generated inside, able to sign and nothing
// else, and only ECDSA over the suite's digest. It has no authorization
// value: the socket's directory is the boundary, and a PIN would sit on the
// same disk as the key.
func template(s suite) tpm2.TPMTPublic {
	return tpm2.TPMTPublic{
		Type:    tpm2.TPMAlgECC,
		NameAlg: tpm2.TPMAlgSHA256,
		ObjectAttributes: tpm2.TPMAObject{
			FixedTPM:            true,
			FixedParent:         true,
			SensitiveDataOrigin: true,
			UserWithAuth:        true,
			NoDA:                true,
			SignEncrypt:         true,
		},
		Parameters: tpm2.NewTPMUPublicParms(tpm2.TPMAlgECC, &tpm2.TPMSECCParms{
			Scheme: tpm2.TPMTECCScheme{
				Scheme:  tpm2.TPMAlgECDSA,
				Details: tpm2.NewTPMUAsymScheme(tpm2.TPMAlgECDSA, &tpm2.TPMSSigSchemeECDSA{HashAlg: s.hash}),
			},
			CurveID: s.curve,
		}),
	}
}

// srk is the TCG's standard ECC P-256 storage root key, derived again from
// the owner hierarchy's seed on each use, so the TPM keeps nothing of ours:
// the same seed derives the same key, and a cleared TPM a different one.
func srk(tpm transport.TPM) (tpm2.AuthHandle, func(), error) {
	made, err := tpm2.CreatePrimary{PrimaryHandle: tpm2.TPMRHOwner, InPublic: tpm2.New2B(tpm2.ECCSRKTemplate)}.Execute(tpm)
	if err != nil {
		return tpm2.AuthHandle{}, nil, fmt.Errorf("the TPM did not derive its storage root key: %w", err)
	}
	flush := func() { _, _ = tpm2.FlushContext{FlushHandle: made.ObjectHandle}.Execute(tpm) }
	return tpm2.AuthHandle{Handle: made.ObjectHandle, Name: made.Name, Auth: tpm2.PasswordAuth(nil)}, flush, nil
}

// key is one client's key as the TPM wrapped it: its public area and its
// private area, encrypted under the SRK, which only this TPM can load.
type key struct {
	public  tpm2.TPM2BPublic
	private tpm2.TPM2BPrivate
}

// create makes a new key in tpm with the strongest suite it implements.
func create(tpm transport.TPM) (key, error) {
	s, err := strongest(tpm)
	if err != nil {
		return key{}, err
	}
	parent, flush, err := srk(tpm)
	if err != nil {
		return key{}, err
	}
	defer flush()
	made, err := tpm2.Create{ParentHandle: parent, InPublic: tpm2.New2B(template(s))}.Execute(tpm)
	if err != nil {
		return key{}, fmt.Errorf("the TPM did not make a key: %w", err)
	}
	return key{public: made.OutPublic, private: made.OutPrivate}, nil
}

// bytes is the key as its file holds it: TPM2B_PUBLIC then TPM2B_PRIVATE,
// each its own size first, as tpm2_create writes them.
func (k key) bytes() []byte {
	return append(tpm2.Marshal(k.public), tpm2.Marshal(k.private)...)
}

func parse(data []byte) (key, error) {
	if len(data) < 2 || len(data) < 2+int(binary.BigEndian.Uint16(data)) {
		return key{}, errors.New("the key file is not a key the TPM wrapped")
	}
	split := 2 + int(binary.BigEndian.Uint16(data))
	public, err := tpm2.Unmarshal[tpm2.TPM2BPublic](data[:split])
	if err != nil {
		return key{}, errors.New("the key file is not a key the TPM wrapped")
	}
	private, err := tpm2.Unmarshal[tpm2.TPM2BPrivate](data[split:])
	if err != nil || 2+len(private.Buffer) != len(data)-split {
		return key{}, errors.New("the key file is not a key the TPM wrapped")
	}
	return key{public: *public, private: *private}, nil
}

// suite is the suite the key was made with, read from its public area.
func (k key) suite() (suite, *ecdsa.PublicKey, error) {
	public, err := k.public.Contents()
	if err != nil {
		return suite{}, nil, err
	}
	parameters, err := public.Parameters.ECCDetail()
	if err != nil {
		return suite{}, nil, err
	}
	point, err := public.Unique.ECC()
	if err != nil {
		return suite{}, nil, err
	}
	pub, err := tpm2.ECDSAPub(parameters, point)
	if err != nil {
		return suite{}, nil, err
	}
	for _, each := range suites {
		if each.curve == parameters.CurveID {
			return each, pub, nil
		}
	}
	return suite{}, nil, errors.New("the key is on no curve a JOSE algorithm names")
}

// jwk is the key's public half as Pocket ID pins it: named by its RFC 7638
// thumbprint, for signing, with its algorithm.
func (k key) jwk() (jose.JSONWebKey, error) {
	s, pub, err := k.suite()
	if err != nil {
		return jose.JSONWebKey{}, err
	}
	public := jose.JSONWebKey{Key: pub, Algorithm: string(s.alg), Use: "sig"}
	thumbprint, err := public.Thumbprint(crypto.SHA256)
	if err != nil {
		return jose.JSONWebKey{}, err
	}
	public.KeyID = base64.RawURLEncoding.EncodeToString(thumbprint)
	return public, nil
}

// errUnloadable is a key file this TPM no longer loads: a cleared TPM, or a
// rebuilt VM's.
var errUnloadable = errors.New("unloadable")

// sign has the TPM sign digest with the key, as JWS's fixed-width r||s.
func (k key) sign(tpm transport.TPM, digest []byte) ([]byte, error) {
	s, pub, err := k.suite()
	if err != nil {
		return nil, err
	}
	parent, flush, err := srk(tpm)
	if err != nil {
		return nil, err
	}
	defer flush()
	loaded, err := tpm2.Load{ParentHandle: parent, InPrivate: k.private, InPublic: k.public}.Execute(tpm)
	if err != nil {
		return nil, fmt.Errorf("%w: %w", errUnloadable, err)
	}
	defer func() { _, _ = tpm2.FlushContext{FlushHandle: loaded.ObjectHandle}.Execute(tpm) }()
	signed, err := tpm2.Sign{
		KeyHandle: tpm2.AuthHandle{Handle: loaded.ObjectHandle, Name: loaded.Name, Auth: tpm2.PasswordAuth(nil)},
		Digest:    tpm2.TPM2BDigest{Buffer: digest},
		InScheme: tpm2.TPMTSigScheme{
			Scheme:  tpm2.TPMAlgECDSA,
			Details: tpm2.NewTPMUSigScheme(tpm2.TPMAlgECDSA, &tpm2.TPMSSchemeHash{HashAlg: s.hash}),
		},
		Validation: tpm2.TPMTTKHashCheck{Tag: tpm2.TPMSTHashCheck, Hierarchy: tpm2.TPMRHNull},
	}.Execute(tpm)
	if err != nil {
		return nil, fmt.Errorf("the TPM did not sign: %w", err)
	}
	ecc, err := signed.Signature.Signature.ECDSA()
	if err != nil {
		return nil, err
	}
	width := (pub.Curve.Params().BitSize + 7) / 8
	out := make([]byte, 2*width)
	r, sig := ecc.SignatureR.Buffer, ecc.SignatureS.Buffer
	if len(r) > width || len(sig) > width {
		return nil, errors.New("the TPM's signature is wider than its curve")
	}
	copy(out[width-len(r):width], r)
	copy(out[2*width-len(sig):], sig)
	return out, nil
}

// heldBy names the TPM, by its manufacturer and vendor strings, which is
// what a page says holds the key.
func heldBy(tpm transport.TPM) string {
	read, err := tpm2.GetCapability{Capability: tpm2.TPMCapTPMProperties, Property: uint32(tpm2.TPMPTManufacturer), PropertyCount: 5}.Execute(tpm)
	if err != nil {
		return "TPM 2.0"
	}
	properties, err := read.CapabilityData.Data.TPMProperties()
	if err != nil {
		return "TPM 2.0"
	}
	var manufacturer, vendor string
	for _, each := range properties.TPMProperty {
		text := strings.TrimRight(string(binary.BigEndian.AppendUint32(nil, each.Value)), "\x00 ")
		switch {
		case each.Property == tpm2.TPMPTManufacturer:
			manufacturer = text
		case each.Property >= tpm2.TPMPTVendorString1 && each.Property <= tpm2.TPMPTVendorString1+3:
			vendor += string(binary.BigEndian.AppendUint32(nil, each.Value))
		}
	}
	vendor = strings.TrimSpace(strings.Trim(vendor, "\x00"))
	return strings.TrimSpace(strings.Join([]string{"TPM 2.0", manufacturer, vendor}, " "))
}

// readKey is the key in path; written is false when there is none yet.
func readKey(path string) (key, bool, error) {
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return key{}, false, nil
	}
	if err != nil {
		return key{}, false, err
	}
	k, err := parse(data)
	return k, true, err
}

// keep writes k at path unless a key is there already, and returns the key
// that is: two first requests at once keep the one that landed first.
func keep(path string, k key) (key, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return key{}, err
	}
	staged, err := atomicfile.Create(path, 0o600)
	if err != nil {
		return key{}, err
	}
	defer staged.Discard()
	if _, err := staged.Write(k.bytes()); err != nil {
		return key{}, err
	}
	if err := staged.Link(); err != nil && !errors.Is(err, os.ErrExist) {
		return key{}, err
	}
	kept, _, err := readKey(path)
	return kept, err
}
