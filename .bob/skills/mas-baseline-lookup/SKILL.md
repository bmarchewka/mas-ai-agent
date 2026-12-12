---
name: mas-baseline-lookup
description: Investigate IBM Maximo Manage and MAS Graphite/MAF behaviour across extracted versions — find IBM's implementation or an example of a component or API, compare it between versions, and explain why a customization behaves differently on one version. Read-only; uses the folders the mas-workflow extracted into MANAGE/. Use when a question depends on what IBM shipped in a specific Manage or MAS core version.
user-invocable: true
---

# Version baseline lookup

Answers questions about IBM's shipped code from local extractions, per version, with the exact
version and file behind every statement. All commands are read-only: they never extract, download,
connect to a database or change `MANAGE/`.

```bash
bash scripts/mas-manage-baseline.sh inventory [--details] [--json]
bash scripts/mas-manage-baseline.sh find PATTERN [--unit SEL]... [--app APP | --package PKG] [--area apps|framework|smp]... [--glob GLOB] [--regex] [-i] [--max N] [--json]
bash scripts/mas-manage-baseline.sh compare PATH --from SEL --to SEL [--app APP | --package PKG | --area AREA] [--json]
```

`--manage-dir` (or `MAS_MANAGE_DIR`) points at another extraction folder. Selectors (`SEL`): a unit
id from the inventory (`v9-261105-amd64/manage-9.2.6`), `manage@<version>`, `core@<version>`,
`addon-<key>@<version>` (an add-on as that Manage version pins it), `manageadmin@<build>`,
`graphite@<build>`, `extension-<key>@<build>` or `<APP>@<app version>`. Areas: `apps` (Graphite app
definitions of a Manage version), `framework` (`@maximo` packages of a MAS core version) and `smp`
(the whole SMP tree; large, search it only when needed). `compare` exits 1 when the two sides differ;
its path is relative to `--app`, `--package` or `--area`, or else starts with `SMP/` or `GRAPHITE/`.

## How to investigate

1. **Pin the versions.** Run `inventory` first. Name the versions the question is about (for example
   the oldest and newest supported releases). Manage and MAS core versions are separate units: never
   assume a core version belongs to a Manage version because the numbers match. Add-ons (Health,
   HSE, Service Provider, ...) are units of their own (`addon-<key>-<version>`, kind `addon`): a
   Manage unit holds only the `manageadmin` SMP. When the question involves an add-on, search its
   unit too (`--area smp` or its apps) and say which unit a finding comes from; a server with the
   add-on runs the Manage files with the add-on's files over them.
2. **Report gaps, do not substitute.** If a required version is not extracted, or its unit is
   `incomplete` or of `unknown` provenance, say so and stop or ask. Never answer for a missing
   version from a neighbouring one. Extracting it is the user's decision (`/mas-workflow`): it needs
   an IBM entitlement key and rewrites the target folders.
3. **Find.** Search narrowly: an app (`--app`), a package (`--package`), a file pattern (`--glob`),
   then widen. Use the same query on every pinned version, so absence in one version is evidence,
   not an omission (`--max` limits matches per version; raise it when a version is truncated).
4. **Compare.** Diff the relevant file or folder between the pinned versions. For a folder, compare
   the changed files that matter.
5. **Explain.** Report per version what the source shows, citing `unit:path:line`. Keep three things
   apart: what the source shows, what you infer from it, and what only a test on a running server
   can confirm. Compiled `.class` files are not source; say when a conclusion rests on them.

## Typical questions

- *How does IBM implement X, and did it change?* Find X in the app or framework of each pinned
  version, then compare the files that define it.
- *Which property, event or API can I use?* Find IBM's own uses in its apps, for each pinned version;
  a usage present only in newer versions is not available in older ones.
- *Why does my customization break on version V?* Compare the elements, ids, controllers or framework
  modules it depends on between a working version and V.

## Rules

- Never copy IBM files or large excerpts into another repository or a shared document: cite versions
  and paths, and quote only the lines needed to explain a finding.
- Do not treat a source comparison as proof that a product works: it tells you where to look and
  what to test.
