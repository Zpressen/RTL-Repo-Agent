---
name: rtl-module-generation
description: Implement and repair one complete RTL module in a persistent module workspace.
---

Read `input/dispatch.json` before editing RTL. The frozen module context, authority
interface, selected source excerpts, temporal rules and verification targets are
host-owned inputs. Preserve their context fingerprint and never invent a public
port, clock, reset, child interface or protocol encoding that is absent from them.

The dispatch contains a compact model view. If a needed detail is missing from an
excerpt, use `input/source_catalog.json` to locate the corresponding
`input/sources/<ref>.md` section, or search `input/specification.md`. This is the
supported on-demand exploration path. Do not copy the whole specification into
the response or into the RTL file.

For a top module, read `input/verification_interface_manifest.json` when
the dispatch provides it. Its `required_port_names` are a frozen union of the
specification, reference boundary and verification-harness named connections.
Preserve every listed port in the module header. `ifdef` and `ifndef` may select
behavior, but they must not remove a public port that is present in this union.

Edit only `output/<module>.v`. The file must contain exactly one complete
synthesizable module and must preserve the supplied authority header. The workspace
is persistent across repair turns. Start from the existing candidate when it exists,
keep working behavior that is not implicated by the diagnostics, and repair the
reported compiler or verification issue in the same file.

The host owns compilation and verification. Do not create fragments, markdown,
additional RTL files, replacement headers or alternate module wrappers. Do not treat
an advisory AST observation as a reason to rewrite valid code. When a required fact
is absent from the context, leave the implementation unchanged and report the exact
missing fact in the turn response so the host can route a KG query or revise the
plan.
