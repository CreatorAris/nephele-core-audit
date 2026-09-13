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
[![Tracks](https://img.shields.io/badge/tracks-v0.8.1--beta-purple.svg)](https://nephele.arisfusion.com/changelog)
[![GitHub stars](https://img.shields.io/github/stars/CreatorAris/nephele-core-audit.svg)](https://github.com/CreatorAris/nephele-core-audit/stargazers)
[![GitHub last commit](https://img.shields.io/github/last-commit/CreatorAris/nephele-core-audit.svg)](https://github.com/CreatorAris/nephele-core-audit/commits)

[中文文档](README_ZH.md) · [Audit document](https://nephele.arisfusion.com/docs/security/audit)

</div>

## Current snapshot

Target release: **0.8.1-beta (unreleased)**. This snapshot contains copyright-protection changes planned for that release; it does not claim these changes are already present in the 0.8.0-beta.1 installer.

Source revision: `a8f54c25ccb55625735187b7a8ccff340df0ed05`. File mappings and SHA-256 digests are recorded in [SNAPSHOT.json](SNAPSHOT.json). Release status and tags will be updated when the client ships.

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

Out of scope (each has its own threat model, not published here):

- Authentication, JWT, CAPTCHA (`core/auth/`)
- Licensing and payment (`core/license_manager.py`, `core/payment.py`)
- AI agent loop and cloud inference (`core/agent_loop.py`, server side)
- Updater and SSL pinning (`core/updater.py`, `core/ssl_pinning.py`)

## Security boundaries in this snapshot

- New watermarks carry a random marker ID, a short label, and an HMAC. Legacy text remains readable but is reported as unauthenticated. Key backups are encrypted; restoration merges existing keys.
- New certifications timestamp the complete manifest digest, binding author declarations, file hashes, and available marker records together. Legacy packages retain their original file protection; author declarations cannot be retroactively bound to the old timestamp.
- TSA verification checks the CMS signature and chains it to locally trusted roots. Public certificates are included in `resources/tsa_trust.pem`.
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
```

## How to read this code

This is not a runnable Python package. Files keep their original imports (e.g. `from .utils import ...`); they will not import standalone outside the full client without rewriting paths. The intent is reading, not running.

For an annotated walkthrough — what each function is, what threat model it operates under, what the known limitations are — see the [Technical Audit Document](https://nephele.arisfusion.com/docs/security/audit). It quotes from this repository, section by section, with safety analysis.

## What this repository is not

- Not a guarantee of bit-for-bit identity with the shipped binary. Reproducible builds for Nuitka-packed Windows binaries is a separate, hard problem and is not solved here.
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
