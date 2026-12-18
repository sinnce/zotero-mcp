# Verify a single institutional PDF

The opt-in `acquire_paper` mode below uses the v2 local bridge ownership protocol. It can save a verified PDF outside Zotero. Its first supported route is a publisher's HTTPS PDF URL rewritten by the configured EZproxy hostname suffix, where the response returns that exact resource. A named session requires manual institutional access. The owner must independently identify the expected DOI, title, rights, permitted session and private retention before enrollment.

The producer and consumer require the previously qualified v2 transfer policy, a shared local producer journal/stage, and distinct private owner storage. This protocol does not transport a Mac pathname to a different Linux host. The operator must qualify network limits and the named browser context on the producer, including all browser traffic. The consumer issues at most one download per enrolled job and requests a 60-second timeout. Server-side request counts, redirects, third-party traffic and the institution's legal entitlement cannot be independently measured by this consumer. Keep operational use disabled until those conditions are established for the target.

Install the consumer with the `pdf` extra. Configure the existing institutional access settings (`enabled: true`, `provider: ezproxy`, `ezproxy_prefix`), bridge transport, and `ZOTERO_BRIDGE_TRANSFER_{PRODUCER_ROOT,OWNER_ROOT,PROFILE_ID,OWNER_STORE_ID,POLICY_SHA256}` as in the v2 qualification. Set `ZOTERO_VERIFIED_INSTITUTIONAL_PROFILE` to an absolute private JSON file (mode 0600, owner-only parent directory 0700, no symlink components). The illustrative operator profile uses a fictional paper and non-routable example domains. Use an independently reviewed title, a canonical lowercase DOI, a dedicated job UUID, and the actual policy digest.

```json
{
  "version": 1,
  "doi": "10.5555/fictional",
  "title": "An independently identified fictional paper",
  "job_id": "11111111-1111-4111-8111-111111111111",
  "session_name": "institution",
  "rights_reference": "permission-record-1",
  "expires_at": "2027-01-01T00:00:00Z",
  "publisher_pdf_url": "https://journal.example/doi/pdf/10.5555/fictional",
  "proxy_suffix": "library.example",
  "transfer_policy_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
```

Call the registered tool with the same DOI, job and session.

```json
{
  "identifier": "10.5555/fictional",
  "session_name": "institution",
  "bridge_job_id": "11111111-1111-4111-8111-111111111111",
  "verified_institutional": true,
  "auto_ingest": false
}
```

Success returns the private owner file in `file_path`, `ack_boundary: verified_owner_pdf`, and provenance with job, request, transfer, rights reference, route, verified DOI/title, metadata sources, the owner receipt digest, byte count, and SHA-256. Verify the returned bytes against that receipt. The institutional classification records the enrolled proxy route. An article title, DOI or citation merely printed in the PDF body does not establish identity. Missing or conflicting document-level metadata returns failure. The 10 MiB limit, parser preflight and exact response URL apply even with an authenticated session.

### Older PDFs with a structured publication citation

For a PDF whose Info Subject contains the publisher's five-field journal citation, independently register the journal name, year, volume and issue before acquisition. Use a bibliographic source separate from the returned PDF. For example, a fictional profile can add the following field.

```json
{"subject_citation":{"journal":"Fictional Instrument Letters","year":1998,"volume":12,"issue":4}}
```

With this option the reader requires the entire Subject to equal `Fictional Instrument Letters;1998;12;4;<registered bare DOI>`, with a single DOI and four literal semicolons. The separate Info Title must match the registered title, including letter case after Unicode and whitespace normalization. Other recognized document DOI/title fields must agree. A receipt identifies this DOI source as `pdf.info.subject.citation` when it supplies the first accepted DOI. A citation in the body, keyword list or free-text Subject cannot satisfy this requirement. Omitting the option preserves the existing document-metadata rules. The enrollment digest binds the publication fields before dispatch.

An exact replay reopens and rechecks stored bytes. An interrupted ACK can repeat against the original transfer. If the process loses the download response before saving it, `BRIDGE_DISPATCH_UNCERTAIN` preserves the one-attempt limit. Reconcile the original transfer with the operator. Giving the same action a fresh UUID would spend a new authorization. On the local bridge a staged PDF may be retained for diagnosis when its identity fails; the tool withholds a success result and ACK (the SSH route acknowledges and quarantines instead, below). Do not use those stage or object names as a document-identity or Zotero receipt.

## Target library and library receipt

Every job, including an acquisition-only one, needs a readable target library: the library `auto_ingest` writes to (in local-only mode, an acquisition-only job checks the local library). Before any operation that can start browser work, the tool takes a per-DOI lock and checks that library. The lock is held until every worker thread the call started (preflight, dispatch, fetch, ACK or ingest) has returned, even when the call is cancelled or its event loop shuts down. A stored PDF that passes the same verifier as a new download (bounded structural validation, then the enrolled article identity) returns `status: duplicate` with no SSH call or publisher request. A stored PDF that cannot be verified (linked, missing file, several PDFs, or bytes the verifier refuses) returns `EXISTING_PDF_UNVERIFIED`, again with no request and no write. No readable library returns `ZOTERO_LIBRARY_UNAVAILABLE` (`ZOTERO_WRITE_UNAVAILABLE` when ingesting). An omitted `auto_ingest` follows `config.auto_ingest`.

The job binds its library (endpoint, library type, library ID) durably after its first successful read of that library, a `duplicate` result included, and before any dispatch. A failed read binds nothing, so a corrected library can still be used. A replay against another library returns `ZOTERO_DESTINATION_CHANGED` and writes nothing. A job that has dispatch, claim, response, ownership or ACK records but no binding (written before bindings existed, by either transport) returns `ZOTERO_DESTINATION_UNKNOWN` and is never ingested. After ingest the verified `library_receipt` (parent, attachment and provenance-note keys, size, SHA-256 and library) is stored and returned unchanged by replays. A profile may name the destination as `{"library":{"endpoint":"https://api.zotero.org","library_type":"users","library_id":"<id>"}}`; any other value, including the older local-instance block (`collection_key`, `zotero_port`, `zotero_server_id`, `storage_root`), returns `ZOTERO_DESTINATION_MISMATCH` before any request. That older block is not migrated: it names a separate local instance, not a Web API library.

## Limits of the SSH route

SSH transfer serves only this enrolled verified-institutional path, and only its `publisher_direct` (version 2) route: an EZproxy (version 1) profile in SSH mode returns `SSH_ROUTE_PUBLISHER_DIRECT_ONLY` before any SSH call and keeps working over the local HTTP bridge in local mode. A job is bound to the transfer mode of its first dispatch (`ssh` or `local`, a create-once record next to the destination); a replay in the other mode, or any job with dispatch evidence of the other mode (an SSH claim or answer seen in local mode, a local dispatch claim seen in SSH mode), returns `BRIDGE_TRANSPORT_CHANGED` with no dispatch on either transport. With `ZOTERO_BRIDGE_TRANSFER_MODE=ssh`, a generic durable job (`bridge_job_id` without `verified_institutional`) returns `SSH_ROUTE_INSTITUTIONAL_ONLY` before any bridge, owner-store or SSH work, whatever HTTP-bridge variables are set. With that mode, one Linux host serializes each request with a local lock, so two callers on that host never both send `download`. The lock is local. Several Linux hosts sharing one Mac, or a `download` that reaches the Mac only after this host gave up on it and a retry found the row absent with the session free, can still spend a second browser run within the producer's budget. Closing that needs a producer-side create-only download. A Mac failure before any browser launch (for example a cold `CAPABILITY_UNAVAILABLE`, `AUTH_MISSING` or `DESTINATION_UNRESOLVED`) is not recorded as the job's answer: after the error the client asks `lookup`, and when the row is absent or shows no charged dispatch (`dispatches` is 0; the producer charges it just before launching the browser and refunds it only when the launch did not happen) the next call re-dispatches after a fresh DOI preflight. A failure after a launch, or with an unknown dispatch count, stays final; deterministic refusals (`DOMAIN_BLOCKED`, `URL_SCHEME_BLOCKED`, `ADDRESS_BLOCKED`, `INVALID_REQUEST`, `SESSION_UNKNOWN`) are final without a lookup. The producer refuses any replay of a row past its `expires_at` (15 minutes), so such a retry must come before then; afterwards the job ends with `TRANSFER_EXPIRED`, which a lookup error also records as final. When identity verification fails, the job records a terminal verdict, quarantines the owned PDF under the owner root (never ingested) and still acknowledges durable ownership to the Mac; replays return the same failure and send only a still-pending ACK, and once the ACK is recorded a replay at or after `expires_at` cleans the Mac stage, as for a completed job. Expired stages are cleaned only when a later replay of the job runs; there is no background reconciliation yet.
