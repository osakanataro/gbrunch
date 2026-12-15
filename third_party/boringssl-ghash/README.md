# BoringSSL GHASH (CLMUL/AVX) for tools/sha_less_libcrypto.py

`ghash-x86_64-linux.S` is BoringSSL's generated assembly, unchanged:

- source: https://github.com/google/boringssl/blob/572a4c68475d284b34675f45ddbb9c158ef3c2ae/gen/bcm/ghash-x86_64-linux.S
  (generated from `crypto/fipsmodule/aes/asm/ghash-x86_64.pl`)
- copyright: 2010-2016 The OpenSSL Project Authors (written by Andy Polyakov), Apache License 2.0;
  see `LICENSE` (BoringSSL's licence file from the same commit)

The Googlebook libcrypto only links the VAES/VPCLMULQDQ GCM code, so the linker dropped these functions.
`sha_less_libcrypto.py` assembles this file and puts `gcm_init_avx`, `gcm_gmult_avx` and `gcm_ghash_avx`
(with the CLMUL functions they use) in the space of the GCM code that CPUs without VAES cannot run, so that
AES-GCM uses BoringSSL's AES-NI path (`aesni_gcm_encrypt`/`aesni_gcm_decrypt`, already in the library).
