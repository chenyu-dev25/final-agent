# Attribution

Final Agent Demo is an independent product. Its Python headless adapter and SQLite state layer are newly implemented, inspired by the fixed reference-dsh snapshot's transaction-before-effect queue (src/app/effects.ts), distinct task/assignment/input model (src/core/model.ts).

Final Agent has its own orchestration engine. DSH is a separate runtime.

Upstream reference: Copyright (c) 2026 DeepSeek Harness Team, MIT License (included as LICENSE.upstream). The installed DSH executable remains external and subject to its own license/dependencies.

## Headless image and session protocols

FA's Python adapters follow the native attachment and session handling patterns in [CC Connect](https://github.com/chenhg5/cc-connect/tree/4122a5075274cf2d81b9e5530f9cdaa2b3d87bce/agent). The [adapter notes](docs/image-sessions.md) identify the corresponding clients and the ACP differences. FA does not bundle the Go implementation.

## Offline browser Markdown dependencies

Official package browser bundles copied unchanged from parent-provided read-only `ui-reference`; no install, CDN, or runtime networking. Parent verified published tarball SHA512 integrity. The values below are recorded from `ui-reference/*-metadata.json` (tarball integrity, not an individual bundle digest).

- **marked 18.2.0**, MIT. Source: https://registry.npmjs.org/marked/-/marked-18.2.0.tgz
  - Integrity: `sha512-KaeL+tAbtvI930q7HE2PN5lYXYdT8EiSmxHlN6F3rsfb57wd5mp5W5TLazpdj4inTQBJdgjYwbs40W/0VUGU+Q==`
  - Vendored: `prototype/openwork-preview/assets/marked.min.js`, `app/vendor/marked/LICENSE`.
- **DOMPurify 3.4.17**, MPL-2.0 OR Apache-2.0. Source: https://registry.npmjs.org/dompurify/-/dompurify-3.4.17.tgz
  - Integrity: `sha512-B/pSlYVHQ58kqISD/yDjuJ1yfzI34m1gF4lAod2bwSRhiN4K5Cl3H8Af7hqB2PmTL911tdEudnnXn5FnhRoz0w==`
  - Vendored: `prototype/openwork-preview/assets/purify.min.js`, `app/vendor/dompurify/LICENSE`, `app/vendor/dompurify/LICENSE-MPL`.

## Bundled wordmark typeface

- **Poppins** (latin, weight 600), Copyright Google Inc., SIL Open Font License 1.1.
  Source: https://fonts.google.com/specimen/Poppins (bundled via `@fontsource/poppins` 5.2.6).
  Vendored: `app/assets/poppins-latin-600.woff2`, `app/assets/POPPINS-OFL.txt`.


## dsh-superagent prompt text

The prompt sections in `prototype/openwork-preview` (团队约定 / 内置段落 / 执行环境 / 策略 / 飞书 / GitHub 技能 / 完整提示词) are adapted from the local dsh-superagent prototype's `prompts/` and built-in skill files (MIT; Copyright (c) 2026 DeepSeek Harness Team). The desktop preview saves template edits in its local SQLite store. Final Agent supplies its own engine and orchestrator tools, resolves installation placeholders at request time and appends its own host capabilities. It does not bundle the DSH runtime.

## Icons

FA uses [Lucide](https://lucide.dev) for interface controls. The original set follows OpenWork's
`lucide-react` ^0.577.0. The workspace adds symbols from `lucide-static` 0.468.0
([license](prototype/openwork-preview/assets/LUCIDE-LICENSE.txt)).
The SVGs are inlined as a `<symbol>` sprite at the top of `prototype/openwork-preview/index.html`
(24×24 grid, `stroke-width="2"`, round caps/joins) so the packed `.app` needs no CDN.
Paired states swap icons (`panel-left-close` ↔ `panel-left-open`) rather than flipping one with CSS —
same idiom as `openwork-dev/apps/app/src/react-app/domains/session/artifacts/artifact-panel.tsx`.

Rule: new icons come from that same set. `tests/test_chat_prototype.py::IconFamily` fails the build
if any visible `<svg>` is not a `<use href="#i-…">` reference (brand marks excepted).

## About Me / 关于我

FA adapts selected topic and subtopic names from [Memobase user_profile_topics.py](https://github.com/memodb-io/memobase/blob/358c16bbc6d687937d79bc2f984a11c3be8da901/src/server/api/memobase_server/prompts/user_profile_topics.py) (Apache-2.0, [bundled license](prototype/openwork-preview/assets/MEMOBASE-LICENSE.txt)). FA groups them into six Chinese facets, adds collaboration and relationships, and extracts explicit local statements. The Memobase server and model pipeline are not bundled. The separation of long-term and recent context and the use of dated evidence are design references from [Supermemory](https://github.com/supermemoryai/supermemory/blob/main/skills/supermemory/references/architecture.md) and [Graphiti](https://github.com/getzep/graphiti). No profile data is submitted to these projects.

## CC Switch

The Python bridge in `backend/cc_switch.py` adapts [CC Switch at f89bd58](https://github.com/farion1231/cc-switch/tree/f89bd58e65d6d42c701d3aba29a3ffb59cd4ac61) (Copyright (c) 2025 Jason Young, MIT). The [license](prototype/openwork-preview/assets/CC-SWITCH-LICENSE.txt) ships with Preview.

- Ported the Pi directory resolution and provider URL fallback from `src-tauri/src/pi_config/mod.rs`.
- Ported the OpenCode JSONC path preference and flat / nested MCP configuration merge from `src-tauri/src/opencode_config.rs`.
- Adapted the SiliconFlow settings in `src/config/opencodeProviderPresets.ts` for task-scoped OpenAI-compatible profiles.

FA reads live CLI configuration and does not bundle the CC Switch desktop app, its database or its proxy. The dispatch policy and task history belong to FA.

## OpenWork settings and source controls

The desktop shell ports the settings list item, inset, notice and busy refresh
button from [OpenWork](https://github.com/different-ai/openwork) to plain HTML,
CSS and the existing Lucide sprite. The local openwork-dev snapshot uses
`apps/app/src/react-app/domains/settings/{settings-list,settings-section}.tsx`.
FA adapts the spacing to the centre pane and lets Chinese descriptions wrap.
[MIT license, Different AI](prototype/openwork-preview/assets/OpenWork-LICENSE.txt).
