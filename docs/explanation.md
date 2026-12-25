# How the OpenCode stack works

OpenCode manages the session, Strands classifies complexity, LiteLLM places requests and enforces access, and Engram keeps selected evidence and explicit feedback. These explanations describe the design choices and the limits of what the current evidence supports.

- [Architecture and trust boundaries](explanation/architecture-and-boundaries.md) traces responsibilities, tool permissions, and the separation between Git and the running installation.
- [Routing and spending decisions](explanation/routing-and-spending.md) explains tier selection, paid admission, quality escalation, outage recovery, and image eligibility.
- [Context, memory, and review feedback](explanation/context-and-feedback.md) explains compaction, durable memory, and the distinction between observed usage and training labels.
- [Benchmark evidence, caches, and cost](explanation/evidence-and-cost.md) explains model discovery, exact-variant comparisons, cache uncertainty, and measured spending.

For design-only protocols and optional experiment harnesses, use the [experiments and design proposals](experiments.md) index.
