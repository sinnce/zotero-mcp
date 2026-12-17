// Emits canonical() bytes (base64) for fixed records, from the Mac worktree source (read-only).
const src = process.argv[2]
const { canonical } = await import(`${src}/packages/opencode-deep-research/lib/bridge-transfer-owner.ts`)
const { createHash } = await import("node:crypto")
const common = {
  version: 1,
  profile_id: "pkb-mac",
  owner_store_id: "linux-owner",
  request_id: "3f2a8c1e-9b4d-4e6f-a1b2-c3d4e5f60718",
  transfer_id: "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  sha256: "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
  size_bytes: 851092,
}
const intent = { ...common, kind: "adoption_intent", admitted_at: "2026-12-17T05:31:02.123Z", expires_at: "2026-12-17T05:44:59.999Z" }
const intentBytes = canonical(intent)
const receipt = { ...common, kind: "owned_pdf", intent_sha256: createHash("sha256").update(intentBytes).digest("hex") }
const edge = { b: 0, a: "x", B: true, _: null, z9: -1, Z: 10485760 }
const nonascii = { kind: "probe", title: "Café   \u0001 \"q\" \\ /" }
const out = [intent, receipt, edge, nonascii].map((record) => ({ record, canonical_b64: canonical(record).toString("base64") }))
console.log(JSON.stringify({ generator: "bridge-transfer-owner.ts canonical()", vectors: out }, null, 1))
