# Architecture and trust boundaries

The stack uses one OpenCode model name, `local-gateway/auto`, for several execution paths. OpenCode manages the coding session. Strands gives the text request a complexity tier. LiteLLM chooses an eligible deployment, applies budget checks, and records the attempt. Engram preserves selected project knowledge and explicit feedback. This lets the deployment change without changing how you start a session.

```mermaid
flowchart LR
    OpenCode -->|auto| LiteLLM
    LiteLLM -->|classification| Strands
    LiteLLM -->|eligible inference| Upstream[Configured inference provider]
    OpenCode -->|scoped tools| MCP[LiteLLM MCP]
    OpenCode -->|reviewed memory and feedback| Engram
```

A client alias gives the developer a stable name while the gateway maps it to an eligible concrete deployment. The mapping records which provider, model variant, inference mode, and policy apply. A stable alias does not imply that every provider offers the same API mode, modalities, limits, or tools. The OpenCode process authenticates to LiteLLM with a scoped inference key. The gateway resolves upstream credentials separately, so tool access, inference, and catalog reads can each have their own permission scope. EnMaaS is the inference upstream configured on this Mac.

## Tools and upstream permissions

The scoped MCP connection is another capability boundary. OpenCode talks to LiteLLM's shared endpoint for tool discovery and execution, and its MCP key has no inference access. Each connector still relies on its own upstream authorization. For example, a successful Confluence write confirms the tested permission in that space. OpenCode's tool policy and the upstream account's permission both shape which calls can succeed. [MCP tool discovery](../../gateway/README.md#opencode-mcp-tool-discovery)

A tool result reenters the coding session as evidence. The connector's permission to read or write does not establish whether the retrieved content is accurate, current, or appropriate for a particular task. That judgment remains with the developer and their verification workflow.

## Running installation and checkout

The Git checkout holds source, templates, documentation, and verification fixtures. The installation at `~/.config/rex/gateway` owns its running state, and OpenCode reads its active configuration under `~/.config/opencode`. The LaunchAgents still point to the installed paths. Separate locations let you test a code or policy change before applying it to the running stack. Credentials, usage logs, feedback stores, and private exports remain local. This also gives each diagnostic its proper context. A passing loopback fixture verifies the modeled behavior, while a live provider smoke check verifies that one route against its actual upstream at that time. [Repository and deployment overview](../../README.md)

Related reading [Routing and spending decisions](routing-and-spending.md) and [Context, memory, and review feedback](context-and-feedback.md).
