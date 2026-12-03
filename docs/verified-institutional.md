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

An exact replay reopens and rechecks stored bytes. An interrupted ACK can repeat against the original transfer. If the process loses the download response before saving it, `BRIDGE_DISPATCH_UNCERTAIN` preserves the one-attempt limit. Reconcile the original transfer with the operator. Giving the same action a fresh UUID would spend a new authorization. A staged PDF may be retained for diagnosis when its identity fails; the tool withholds a success result and ACK. Do not use those stage or object names as a document-identity or Zotero receipt.

## Optional local library receipt

Only `auto_ingest: true` on this mode requests library operations. An authorized operator must also enroll the exact dedicated, unsynced local instance, its designated collection and a supported writable local API. Include the `library` object at initial job enrollment if later storage is authorized. The scope digest binds these fields. Use the local instance key in `ZOTERO_INSTITUTIONAL_LOCAL_API_KEY`; keep credentials out of the profile and tool arguments.

```json
{"library":{"collection_key":"ABCD2345","zotero_port":23120,"zotero_server_id":"Abcde1234567","storage_root":"/absolute/private/isolated-library/storage"}}
```

The opt-in local writer uses instance-pinned loopback library APIs and independently reopens the stored file under the configured Zotero storage root. Its result must contain `library_receipt` with the verified collection, parent, attachment keys, size and SHA-256. An owner-file ACK alone says nothing about library storage. Local write capability was checked against the Zotero 10.0.8 local API source. Older installations need explicit qualification.

The first library qualification is limited to a small single-writer `users/0` library with at most 100 top-level records and 100 children of the selected parent. An existing DOI must already match the title and designated collection. Duplicate or ambiguous records, multiple PDFs, incomplete inventory, inconsistent storage, or a changed instance ID prevent success.
