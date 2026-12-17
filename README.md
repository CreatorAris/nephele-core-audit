<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/CreatorAris/CreatorAris/dist/github-snake-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/CreatorAris/CreatorAris/dist/github-snake.svg" />
  <img alt="github contribution snake animation" src="https://raw.githubusercontent.com/CreatorAris/CreatorAris/dist/github-snake.svg" />
</picture>

# Nephele Core Audit

Auditable subset of the [Nephele Workshop](https://nephele.arisfusion.com) client — digital evidence, watermarking, AI-metadata detection.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python](https://img.shields.io/badge/Python-3.10-blue.svg)](https://www.python.org)
[![Tracks](https://img.shields.io/badge/tracks-v0.9.4--beta.1-purple.svg)](https://nephele.arisfusion.com/changelog)
[![GitHub stars](https://img.shields.io/github/stars/CreatorAris/nephele-core-audit.svg)](https://github.com/CreatorAris/nephele-core-audit/stargazers)
[![GitHub last commit](https://img.shields.io/github/last-commit/CreatorAris/nephele-core-audit.svg)](https://github.com/CreatorAris/nephele-core-audit/commits)

[中文文档](README_ZH.md) · [Audit document](https://nephele.arisfusion.com/docs/security/audit)

</div>

## Current snapshot

Client release: **0.9.4-beta.1**, released 2026-12-17. This snapshot contains the evidence, watermark, AI-metadata and process-archive sealing code shipped in that release.

Every file is read from the client repository's `v0.9.4-beta.1` tag, not a working tree. The last commit that touched a mirrored file is `8f625b162847991956996e53322ce00f22e192ff`. File mappings and SHA-256 digests are in [SNAPSHOT.json](SNAPSHOT.json); the `v0.9.4-beta.1` tag in this repository marks this snapshot.

Since the previous snapshot (0.8.1-beta): changed `packer/watermark_protection.py`, `tests/unit/test_watermark_authenticated.py`, `validator/c2pa_verifier.py`; added `process_recorder/archive.py`, `process_recorder/credential.py`, `process_recorder/fingerprint.py`, `process_recorder/stats.py`, `process_recorder/verify.py`, `tests/unit/test_process_credential.py`, `tests/unit/test_process_fingerprint.py`, `tests/unit/test_recorder_verify.py`.

## What this is

This repository mirrors the security-critical Python modules of the [Nephele Workshop](https://nephele.arisfusion.com) desktop client. It exists so that anyone — security researchers, lawyers, fellow artists — can read and reproduce the exact code that runs inside the evidence and rights pipeline, without having to disassemble the packed Windows build.

The public [Technical Audit Document](https://nephele.arisfusion.com/docs/security/audit) renders code from this repository at build time, pinned to a specific commit. Every snippet in the doc has a "GitHub" link that points back to the exact line range, at the exact revision, in this tree.

## Scope

The mirror includes audit-referenced modules, their security-critical helpers, and corresponding regression tests.

| Module | Files | Purpose |
|:---|:---|:---|
| Digital evidence | `rights/logic.py`, `rights/utils.py`, `rights/tsa_client.py`, `rights/rights_packer.py`, `rights/url_evidence.py`, `rights/certification_manifest.py`, `rights/tsa_verify.py`, `rights/pdf_generator.py` | SHA-256 hashing, Merkle Tree, RFC 3161 TSA client, `.nep` container, URL evidence capture |
| Browser capture | `browser/session.py` | Playwright session + screenshot helpers used by URL evidence |
| Watermark | `packer/watermark_protection.py`, `packer/logic.py`, `packer/agent_api.py`, `packer/watermark_keys.py`, `workers/watermark_worker.py`, `workers/packer_worker.py` | Authenticated markers, legacy extraction, encrypted key backup/restore, final-file readback |
| AI metadata detection | `validator/logic.py`, `validator/c2pa_verifier.py`, `workers/ai_detector_worker.py` | EXIF / XMP / C2PA parsing, rule matching, evidence grading |
| Process archive sealing | `process_recorder/archive.py`, `process_recorder/verify.py`, `process_recorder/credential.py`, `process_recorder/fingerprint.py`, `process_recorder/stats.py` | Per-sitting `session.json` freeze, cross-sitting hash chain, per-sitting RFC 3161 timestamp, final-frame fingerprint, local chain verification, C2PA process assertion |

Out of scope (each has its own threat model, not published here):

- Authentication, JWT, CAPTCHA (`core/auth/`)
- Licensing and payment (`core/license_manager.py`, `core/payment.py`)
- AI agent loop and cloud inference (`core/agent_loop.py`, server side)
- Updater and SSL pinning (`core/updater.py`, `core/ssl_pinning.py`)
- Screen / canvas capture backends of the process recorder (window capture, Clip Studio Paint / SAI / Photoshop adapters). They decide which frames get recorded; the evidence is what the sealing layer above freezes and timestamps, and it is verified the same way whichever backend produced it.

## Security boundaries in this snapshot

- New watermarks carry a random marker ID, a short label, and an HMAC. Legacy text remains readable but is reported as unauthenticated. Key backups are encrypted; restoration merges existing keys.
- New certifications timestamp the complete manifest digest, binding author declarations, file hashes, and available marker records together. Legacy packages retain their original file protection; author declarations cannot be retroactively bound to the old timestamp.
- TSA verification checks the CMS signature and chains it to locally trusted roots. Public certificates are included in `resources/tsa_trust.pem`.
- Process archives: when a sitting stops, its facts are frozen into `session.json` — the SHA-256 of each recording track, a perceptual fingerprint of the final frame, and `prev_sitting_sha256`, the SHA-256 of the previous sitting's `session.json`. The RFC 3161 token in `archive.tsr` is requested over `SHA-256(session.json)` itself, so `openssl ts -verify -data session.json -in archive.tsr -token_in` checks it directly. Editing, inserting or removing a sitting breaks either a token or the chain.
- Clip Studio Paint operation history (since 0.9.4-beta.1): while recording, the History palette is sampled about every 0.25 s into `history.jsonl` (`baseline`, `append`, `undo`, `redo`, `replace`, `gap`, `end` events; `ms` is time since the sitting started, as observed by the sampler, not CSP's own event time). At stop, its SHA-256 is sealed into `session.json` as `history_sha256`, so it is covered by that sitting's timestamp. `history_gaps` is true when sampling was interrupted or the file lacks a clean baseline/end, and verification then reports the sitting as partial. The sampler itself reads CSP process memory and is out of scope; the format, sealing (`archive.py`) and verification (`verify.py`) are here.
- Timestamping a sitting is fail-open: offline sittings have no token and are reported as partial; a later retry receives the later time, never a back-dated one.
- A process archive shows that a recording existed at the stamped time and has not been altered since. It does not show how the picture was made — a recording of someone painting over an imported image passes every check — and it makes no human-versus-AI claim. Recording and sampling run on the artist's own machine, so the seal proves the archive is unchanged since the sitting ended, not that its content could not have been fabricated before then.
- Marker authentication does not prove originality or author identity, or guarantee extraction after resizing or cropping.
- `tests/unit/` and `tests/fixtures/tsa/` retain the upstream test paths, with synthetic data and public TSA tokens. They are audit references, not a standalone test package.

## Versioning

Each tag in this repository corresponds to a Nephele Workshop client release. The audit document on the website pins to a specific commit / tag and renders the source from this repository at build time.

Mapping back to the upstream tree is preserved by directory name:

```
rights/      <-  tools/rights/      in the client tree
packer/      <-  tools/packer/      in the client tree
validator/   <-  tools/validator/   in the client tree
browser/     <-  core/browser/      in the client tree
workers/     <-  core/workers/      in the client tree
process_recorder/  <-  tools/process_recorder/  in the client tree
```

## How to read this code

This is not a runnable Python package. Files keep their original imports (e.g. `from .utils import ...`); they will not import standalone outside the full client without rewriting paths. The intent is reading, not running.

For an annotated walkthrough — what each function is, what threat model it operates under, what the known limitations are — see the [Technical Audit Document](https://nephele.arisfusion.com/docs/security/audit). It quotes from this repository, section by section, with safety analysis.

## What this repository is not

- Not a guarantee of bit-for-bit identity with the shipped binary. Reproducible builds for Nuitka-packed Windows binaries is a separate, hard problem and is not solved here. What does not depend on trusting the binary is the output: a `.nep` or process archive carries a TSA-signed token over a digest anyone can recompute, and [nephele-verify](https://github.com/CreatorAris/nephele-verify) or plain OpenSSL checks it without Nephele. A client that produced something different from this code would fail that check.
- Not the entire client. Only the audit-targeted subset is mirrored.
- Not the upstream development tree. Patches land in the client repository first; this mirror is updated on each tagged client release.

## Reporting issues

Audit findings, cryptographic concerns, or implementation bugs:

- Open an issue on this repository, or
- Email the security address listed on the [website](https://nephele.arisfusion.com)

**This repository does not accept pull requests.** It is a one-way mirror — the desktop client tree is closed-source, and any change merged here would be overwritten on the next sync. Please describe the proposed fix in an issue instead. If I act on it I'll do so in the closed-source client and the change will appear in the next tagged mirror.

## License

MIT, see [LICENSE](LICENSE). Free to copy, modify, redistribute. Attribution preserved is appreciated but not required.

## Related repositories

- [nephele-verify](https://github.com/CreatorAris/nephele-verify) — independent verification page for `.nep` evidence files
- [nephele-wisp](https://github.com/CreatorAris/nephele-wisp) — browser-side companion (Chrome / Edge extension)

- [nephele-remote](https://github.com/CreatorAris/nephele-remote) — mobile companion (Expo / React Native app)
