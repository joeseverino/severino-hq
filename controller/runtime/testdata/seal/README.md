# The sealing vector

A test key and a value HQ's Python sealed to it, shared by
`controller/runtime/seal_test.go` (the controller opens it) and
`hq/platform/core/tests/test_seal.py` (what HQ seals to the key now opens as it
does). Never a real key.

- `<key id>.seed`: 32 random bytes, named for its key id as hq-host names one.
- `public.key`: the seed's public key, as hq-host writes it.
- `vector.json`: the place a value was sealed for, its info, plaintext and
  sealed value.

A change to the format in both halves needs the plaintext sealed again. From
the repository root, put what this prints in `vector.json`'s `sealed`:

```sh
SEVERINO_SEAL_PUBLIC_KEY_FILE=controller/runtime/testdata/seal/public.key mise run manage -- shell -c "from hq.platform.core import secrets; print(secrets.seal_for_controller('an example secret', resource_key='example.service', slot='env:EXAMPLE_PASSWORD'))"
```
