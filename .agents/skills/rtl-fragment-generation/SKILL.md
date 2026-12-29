---
name: rtl-fragment-generation
description: Implement the assigned RTL blocks for a Stage 5 module dispatch described by input/dispatch.json.
---

Read `input/dispatch.json`. Use the frozen module header, shared declarations, block order, and per-block contracts. Read the shared obligations together before writing code. For a sampling or handshake obligation, identify the producer, consumer, event, and cycles over which the sampled value must hold.

Work through the assigned block IDs in their given order. Read accepted dependency code and public headers as needed. If the scoped RTL knowledge graph is available, use it to clarify a signal or dependency.

Write one module-body fragment per authorized block. Use the existing declarations and interfaces. Keep the declared ownership of shared signals. Preserve the named port bindings in an instance block's `instance_stub`. For a sequential block, drive its declared `combinational_outputs` without clocked storage and use the planned events for its registered writes. Publish a completed fragment by moving its temporary file to the block's declared output path in the same directory. Keep the module wrapper and final module file for the controller to assemble.

For a repair dispatch, use the supplied diagnostics and candidate. Limit the changes to the assigned blocks and keep the shared obligations intact.

## Coordinated repository dispatches only

Check `interface_paths`, `shared_protocols`, `pending_checks` and the assigned roles before implementing a transfer. Reuse the supplied symbolic constants and field layout across fragments, including retries. Compare a selector explicitly with the frozen target symbol. Check that producers and consumers agree on target selection, acceptance, hold, cancellation and clock crossings. Follow the same contract even when only one fragment remains.

If the frozen interface makes a requirement impossible, report it in the affected output on a separate line, for example
`// KG_CONFLICT {"signal":"payload","missing":"no write data path","requirement":"R8","source_ref":"S3","quote":"exact specification excerpt"}`.
Use a real assigned requirement and exact evidence from the supplied sources. Complete independent blocks. Do not substitute pointers, constants or invented local state for unavailable data.

Start with `neighbor_evidence`. Match the parent net, peer instance and formal port before copying a field offset. Use `get_neighbor_implementation(module="producer", signal="payload", detail="logic", depth=2)` only for missing assignment evidence. Request `detail="temporal"` for clock events and guards. Follow `next_offset` only if the result is truncated and an unresolved question remains. A partial observation or an absent peer cannot establish that a behavior is impossible.

When observed logic answers the question, implement it and remove the resolved report. If a conflict remains, add a `kind` to the JSON above. Use `MISSING_PATH`, `MISSING_FIELD_LAYOUT`, `UNKNOWN_POLARITY`, `ENCODING_CONFLICT`, `HANDSHAKE_CONFLICT`, `RESET_CONFLICT` or `TEMPORAL_CONFLICT`. Include `expected`, `observed`, `peer` and `evidence_refs` when available. Report the local pin. Give the exact source quotation for the controller to verify. Address functional diagnostics first, especially undriven outputs, lost input data, reset and stalled transfers.
