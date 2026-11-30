# Backup and restore runbook

Scope: PostgreSQL (system of record), Qdrant (`nexus_chunks` vectors), object
storage (original documents and report artifacts), and the configuration needed
to boot the API. Redis is deliberately excluded: it holds Celery broker state
and the rate-limit counters, both of which are safe to lose.

Targets (adjust to your contract):

| Component | RPO | RTO | Mechanism |
| --- | --- | --- | --- |
| PostgreSQL | 15 min | 1 h | Supabase PITR + nightly logical dump off-site |
| Qdrant | 24 h | 2 h | Daily snapshot, or full re-index from PostgreSQL |
| Object storage | 24 h | 2 h | Provider versioning + bucket replication |
| Configuration | per change | 15 min | Secrets manager / documented env table |

## Why Qdrant is disposable

`document_chunks` in PostgreSQL is authoritative: it stores chunk text, offsets,
metadata and version. Qdrant only stores vectors keyed by the same chunk IDs.
The documented recovery path is therefore "restore PostgreSQL, then rebuild the
index"; a Qdrant snapshot is a shortcut, not a second source of truth.

```bash
# Full re-index after a PostgreSQL restore, one document at a time.
# $TOKEN is an admin access token; ids come from GET /api/v1/documents.
ids=$(curl -fsS -H "Authorization: Bearer $TOKEN" "$API_URL/api/v1/documents" | jq -r '.items[].id')
for id in $ids; do
  curl -fsS -X POST -H "Authorization: Bearer $TOKEN" \
    "$API_URL/api/v1/rag/documents/$id/reindex"
done
```

Reindexing runs through the normal ingestion pipeline (Celery worker, or the
in-process fallback when no worker is reachable); watch the returned job at
`/api/v1/rag/ingestions/{job_id}` until it reports `succeeded`.

## PostgreSQL

1. Enable PITR in Supabase (Database → Backups) and note the retention window.
2. Nightly logical dump, stored outside the database provider:

```bash
pg_dump "$DATABASE_URL" --format=custom --no-owner --no-privileges \
  --file="nexus-$(date -u +%Y%m%dT%H%MZ).dump"
```

3. Encrypt the dump (`age` or `gpg`) before uploading to object storage.
4. Keep 7 daily, 4 weekly and 12 monthly copies; verify one weekly.

Restore into a fresh database (never over the live one):

```bash
createdb nexus_restore
pg_restore --dbname=nexus_restore --no-owner --no-privileges nexus-20260101T0200Z.dump
# Point DATABASE_URL at nexus_restore, run migrations, then smoke-test:
alembic upgrade head
```

Then check row counts against the last known good snapshot:

```sql
SELECT count(*) FROM documents;
SELECT count(*) FROM document_chunks;
SELECT count(*) FROM users;
```

## Qdrant

Snapshot through the API (works for Qdrant Cloud and self-hosted):

```bash
curl -X POST "$QDRANT_URL/snapshots/nexus_chunks" \
  -H "api-key: $QDRANT_API_KEY"
# Download the returned snapshot name, then store it off-site:
curl -H "api-key: $QDRANT_API_KEY" \
  "$QDRANT_URL/snapshots/nexus_chunks/<snapshot-name>" -o nexus_chunks.snapshot
```

Restore:

```bash
curl -X POST "$QDRANT_URL/collections/nexus_chunks/snapshots/upload" \
  -H "api-key: $QDRANT_API_KEY" -F "snapshot=@nexus_chunks.snapshot"
```

If the snapshot is unusable, delete the collection and re-index. Chunk IDs are
deterministic, so a rebuild reproduces the same point IDs.

## Object storage

- Supabase Storage: enable versioning/replication in the project settings and
  mirror the `nexus-documents` bucket to a second region.
- MinIO/S3: enable bucket versioning and a lifecycle rule keeping noncurrent
  versions for 30 days.
- Report artifacts under `orgs/<org>/reports/` can be regenerated from the
  underlying execution record, but originals cannot: back up the whole bucket.

## Restore order

1. Restore secrets/configuration (SECRET_KEY must match, or encrypted connector
   credentials become unreadable).
2. Restore PostgreSQL and run `alembic upgrade head`.
3. Restore the object-storage bucket.
4. Restore the Qdrant snapshot, or re-index from PostgreSQL.
5. Start the API, then the worker, then confirm:

```bash
curl -fsS "$API_URL/api/v1/health" | jq .services
curl -fsS "$API_URL/api/v1/health/ready" | jq .
```

6. Run one retrieval query and one ingestion against a scratch document.

## Drill cadence

- Quarterly: restore the latest dump into a staging database and re-index one
  document end to end.
- After any migration that rewrites chunk rows, take an on-demand dump before
  deploying and record it in the change ticket.
- Record the drill outcome (date, restore point, time to recover) in the
  operations log; an untested backup is treated as missing.
