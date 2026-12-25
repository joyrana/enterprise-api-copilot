# Architecture Decision Records (ADR)

| ADR | Title | Status |
|---|---|---|
| [ADR-0001](ADR-0001.md) | Core Technology Stack Selection | Accepted; Spring AI and Qdrant aspects superseded by ADR-0005 / ADR-0007 |
| [ADR-0002](ADR-0002.md) | LangGraph as Agent Orchestration Runtime | Accepted |
| [ADR-0003](ADR-0003.md) | Go CLI for Developer Interface | Accepted; Cobra/BubbleTea dropped by ADR-0009 |
| [ADR-0004](ADR-0004.md) | Spring Boot, MCP, Apigee, and Hexagonal Boundaries | Accepted; MCP role refined by ADR-0006 |
| [ADR-0005](ADR-0005.md) | Canonical Layout and Service Boundaries | Accepted |
| [ADR-0006](ADR-0006.md) | Skill Contract, Policy Enforcement and Action-Bound Approvals | Accepted |
| [ADR-0007](ADR-0007.md) | PostgreSQL + pgvector as the Single Data Foundation | Accepted |
| [ADR-0008](ADR-0008.md) | Offline-First, Deterministic-First Evaluation | Accepted |
| [ADR-0009](ADR-0009.md) | Contract-First Platform API with a Local Reference Implementation; Standard-Library CLI | Accepted |
| [ADR-0010](ADR-0010.md) | Durable Runtime State via Portable SQL (SQLite Now, PostgreSQL Twin) | Accepted |
| [ADR-0011](ADR-0011.md) | LLM-driven agent with code-enforced guardrails | Accepted |
| [ADR-0012](ADR-0012.md) | Spring Boot platform API in front of the agent service | Accepted |
| [ADR-0013](ADR-0013.md) | File-based policy engine, run visibility and second approver | Accepted |
| [ADR-0014](ADR-0014.md) | Tenants publish their own API descriptions | Accepted |
| [ADR-0015](ADR-0015.md) | The platform signs with a private key the agent does not have | Accepted |

Each ADR records context, decision, alternatives, trade-offs and consequences. To change a
decision, add a new ADR that supersedes the old one; do not rewrite history.
