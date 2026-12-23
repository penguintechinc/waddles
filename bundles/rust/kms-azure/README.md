# Azure Key Vault KMS Service Bundle (Rust) (`penguintechinc.waddles.kms-azure`)

Reusable, cross-product `kind: service` bundle (`world stage-tools`, **Enterprise** tier) implementing `bundles/contracts/kms-tools.v1.json` (#1565).

- **Algorithms:** `ML-DSA` (primary PQC on supporting providers) -> `ECDSA P-521` (classical fallback) -> `RSA-4096` (backward compatibility).
- **Use cases:** Database envelope encryption (`TenantEnvelopeService`), object storage SSE-KMS, document e-signing (#1563), and contract/wallet signing (#1564).
