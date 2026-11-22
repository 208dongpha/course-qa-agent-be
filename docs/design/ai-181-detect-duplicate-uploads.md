# AI-181 — Duplicate Document Uploads (Backend Design)

## Purpose

Avoid processing a document again when a trainer uploads a file with an existing name in the same class. The upload response identifies the latest version so the trainer can open it.

## API contract

`POST /api/documents/` returns HTTP 201 with one entry in `uploaded` per file, in multipart order. The `replace` and `force` query parameters are independent. Set `replace=true` to request a new version of an existing document.

| Outcome | `duplicate` | `document` | `error` |
|---|---|---|---|
| New file or successful replacement | `false` | New version in `pending` status | `null` |
| Standard upload with a matching name in the same class | `true` | Highest version, regardless of status | `null` |
| Invalid file or upload destination | `false` | `null` | Validation message |

## Lookup and persistence

1. Verify class access and validate any syllabus or unit specified in the upload before returning document details.
2. Lock the class row in PostgreSQL with `SELECT ... FOR UPDATE`. Within the same transaction, find the latest version in that class by trimming surrounding whitespace and comparing filenames case-insensitively. Hold the lock until batch validation and unit linking finish. A concurrent request sees the committed result after the first transaction commits or rolls back.
3. For a duplicate, return the existing document ID and metadata. Skip file storage, parsing, syllabus selection, unit linking, and ingestion for that file.
4. For a new file or explicit replacement, validate the extension of the trimmed filename, file size, and content format. Store the file and create a `pending` record. Replacement increments the version. Under AI-39, the previously indexed version continues serving until the replacement is approved and indexed successfully.

Matching is scoped to one class. Identical content under different filenames can be uploaded as separate documents. The design uses the existing database schema.
