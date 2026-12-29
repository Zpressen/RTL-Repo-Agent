---
name: rtl-skeleton-planning
description: Plan or revise the ANSI boundary or functional skeleton of a repository RTL module for a Stage 3 input/task.json request.
---

Read the assigned module, responsibilities, requirements, shared definitions, and accepted child headers in `input/task.json`. Honor the requested output schema and keep a boundary-only task header-only.

For each critical payload, event or shared control, work back from its consumer. Consider two legal histories requiring different results. Identify the input, retained state or equivalent path that distinguishes them. For example, a write strobe alone cannot distinguish different payloads. Check how the producer carries the fields, when they are sampled, how long they remain stable under backpressure, and what happens on reset, cancellation or a clock crossing. Query the scoped graph only for missing evidence.

Record this in `evidence.paths` with the requirement ID and individual source IDs. Use actual local port names for direct delivery. Explain serialized, forwarded or reconstructed alternatives as equivalent paths. Mark missing or unknown information explicitly. Avoid guessing register names or requiring a particular microarchitecture.

Reuse the supplied shared protocols. For controls and packed values shared between blocks or modules, supply `evidence.protocols` with the common signal, width, named symbols, field ranges, polarity and handshake where relevant. Use stable, signal-specific Verilog identifiers and exact binary strings or sized literals. The host supplies these localparams. Do not redeclare them. Preserve required encodings and mark unknown properties as unknown.

For an interface revision, use the previous skeleton and related endpoints in the request. Fix the cited gap across the affected boundary. Preserve the public interface, unrelated logic, state owners and stable block IDs. Include evidence for the repaired path. Return only the requested JSON.

Before freezing a shared bus, name every field with its exact inclusive range, from MSB to LSB. Record the actual producer and consumer pins and the parent wire. State active level, reset event, acceptance expression, retention interval and cancellation rule separately. Reconcile a joint behavioral conflict using the cited specification and observed evidence. Confirm the revised producer, consumer and adapter implement the same rule. A declared port alone cannot establish the timing or encoding. Preserve unknowns when the sources are ambiguous.
