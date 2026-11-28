# Credential rotation during cleanup recovery

Status: preparation only, verified 2026-11-27. No credentials have been rotated.
This document contains identifiers and counts, never credential values.

## Verified production dependency inventory

The PostgreSQL password, JWT signing secret, configured encryption key, and S3
secret in Argo Helm values match the corresponding active `troshka-secrets` keys.
Checking whether values match must happen inside the inspection process; print
only booleans. Never print an Application's full `spec`, `status.sync`, or
`status.sync.comparedTo`, because these can embed Helm secret values.

| Secret key | Consumers |
| --- | --- |
| `database-url` | backend, lifecycle workers, collection workers, readiness workers, publisher, tunnel |
| `postgres-password` | PostgreSQL StatefulSet; password embedded in `database-url` |
| `jwt-secret` | backend, lifecycle workers, tunnel; also derives application Fernet encryption |
| `encryption-key` | backend, lifecycle workers, collection workers, readiness workers, publisher, tunnel environment |
| `s3-access-key`, `s3-secret-key` | backend, lifecycle workers, S4 service |

`app/core/encryption.py` currently derives its Fernet key from `auth.jwt_secret`.
It does not consume `auth.encryption_key`. Changing the latter is not encryption
key rotation. Changing JWT alone invalidates both sessions and access to stored
encrypted data. Provider credentials are a separate JSON storage path and must
not be included in an indiscriminate Fernet rewrite.

The read-only decryptability audit found 91 nonempty ciphertexts, all valid:

| Storage | Count |
| --- | ---: |
| `users.ocp_pull_secret` | 10 |
| `users.pull_through_registry_password` | 1 |
| `native_deployment_origin_launches.encrypted_payload` | 40 |
| `native_origin_checkpoint_keys.encrypted_private_key` | 40 |
| `users.rh_offline_token`, `registry_credentials.password`, `project_mesh_peers.wg_private_key`, `system_config` workload secrets, `native_origin_ops_operations.encrypted_body` | 0 |

Refresh these counts immediately before migration. Never log decrypted content.
Origin launch and checkpoint rows have database and ORM immutability protections.
Their ciphertext cannot be safely migrated by an ordinary bulk UPDATE.

## Ordered rotation procedure

1. Preserve private backups of the active Secret, Application, affected workload
   specs, and a restorable database snapshot. Test restore into an isolated
   database. Store the source epoch and hashes without publishing secret values.
2. Remove credential values from Argo desired-state Helm inputs only after a
   rendered-chart check proves the existing Kubernetes Secret remains authoritative.
   Helm's `lookup` reuse is not by itself proof that the Argo rendering path will
   preserve it. Prefer an explicitly supported existing-Secret chart path.
3. Implement and rehearse an encryption migration that separates signing from
   encryption and handles the immutable private ciphertext columns explicitly.
   Its contract must preserve public origin facts, row identities, plaintext
   digests and checkpoint public keys. A dedicated, reviewed migration must
   authorize only those ciphertext replacements; do not disable immutable-fact
   triggers or introduce a general application-side bypass.
4. During the encryption cutover, stop admission of new encrypted writes and
   drain existing jobs. Verify the complete ciphertext inventory under the old
   key, migrate it atomically, then independently verify every plaintext digest
   and checkpoint key pair under the new key before switching consumers. Roll
   back the database and key configuration together if any check fails. Do not
   retain the exposed key as a permanent fallback.
5. Rotate JWT signing after encryption is independent. Roll backend, lifecycle
   workers and tunnel consistently. Verify old JWT rejection, new login, stored
   credential reads, and checkpoint signing. Expect existing sessions to expire.
6. Rotate the database role password with coordinated `database-url` and
   `postgres-password` updates. Changing the Kubernetes Secret alone does not
   prove the running database role password changed. Verify new connections from
   every consumer and rejection of the old password; preserve existing work.
7. Rotate S3 credentials through the actual S4 identity mechanism, update all
   consumers, and verify list, temporary-object write/read/delete, and old-key
   rejection. Inventory any outstanding presigned URLs before retiring the old
   key. Do not restart S4 merely assuming environment changes update its identity.
8. Recheck GitOps rendering, ready replicas, RQ registration, active job tracking,
   retained cleanup proofs, and storage access. Remove old keys from active
   configuration only after their complete consumer verification.

The current hotfix overlays remain in place throughout this work. Image builds
and pushes are deferred until the code and migration are complete.
