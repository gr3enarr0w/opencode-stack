# Developer workflow research for the OpenCode skills catalog

The catalog is for one developer who may be acting as a product manager, researcher, designer, architect, implementer, reviewer, operator, or maintainer. Coverage spans the work from deciding whether a problem is worth solving to retiring a service. Include specialists when their inputs, platform, or deliverable give Strands a clear reason to select them. Keep the earlier skill lists as source evidence and build the coverage map independently of their selections. This research defines capabilities and routing boundaries. It does not select or install skills.

## 1. Discovery, problem solving, and research

| Capability | Typical input | Useful output |
| --- | --- | --- |
| First-principles reasoning | Proposed design, unclear constraint, entrenched assumption | Observed facts, assumptions, constraints, alternative approaches, and tests that could change the decision |
| Technical and market research | Open question with uncertain answers | Source-backed brief with comparable alternatives, recency, scope, and uncertainty |
| Problem framing and business analysis | Customer complaint, manual process, repeated request | Problem statement, people affected, existing workflow, and evidence to collect |
| Feasibility spike | Uncertain integration or design choice | Time-boxed experiment, acceptance threshold, evidence, and decision |
| Root-cause analysis | Reproducible failure or verified incident timeline | Evidence-backed Five Whys or causal tree, contributing conditions, corrective action, and verification |
| Repository and domain discovery | Unfamiliar code, ambiguous business terms | System map or agreed domain glossary tied to code and sources |

A first-principles review questions the assumptions behind a proposed solution. A root-cause analysis starts from observed failure evidence. One task can justify both when they answer different questions. [GOV.UK discovery guidance](https://www.gov.uk/service-manual/agile-delivery/how-the-discovery-phase-works) · [Google SRE postmortem analysis](https://sre.google/workbook/postmortem-analysis/) · [First Principles skill example](https://github.com/awesome-skills/first-principles-skill) · [Five Whys skill example](https://github.com/awesome-skills/5-whys-skill)

## 2. Product management and delivery planning

| Capability | Typical input | Useful output |
| --- | --- | --- |
| Product strategy and outcome definition | Opportunity, competing goals, user or business evidence | Product goal, success measures, constraints, and outcome risks |
| Prioritization and roadmapping | Opportunities, confidence, effort, deadlines, dependencies | Ranked options, trade-offs, sequencing, and decisions the owner needs to make |
| Requirements and acceptance criteria | Defined outcome and user journeys | PRD or requirements, non-goals, acceptance criteria, open questions |
| Work decomposition and coordination | Approved direction, backlog, capacity and dependencies | Stories, milestones, implementation slices, dependency and owner map |
| Quantitative product analytics | Event data, user feedback, scope, timeframe | Metric definitions, funnel or cohort analysis, confidence limits, and questions for follow-up |
| Experiment design and interpretation | Hypothesis, traffic or data, metrics | Design with guardrails, instrumentation checks, and interpretation grounded in the study |
| Launch and adoption planning | Upcoming change, affected user segments and channels | Rollout audience, enablement, communication, and adoption measures |

A feature spec, a prioritized backlog, and a technical implementation plan answer different questions. A metric or prioritization score informs judgment and carries its own assumptions. [Scrum Guide](https://scrumguides.org/scrum-guide.html) · [Scrum.org Evidence-Based Management](https://www.scrum.org/resources/evidence-based-management-guide) · [Service benefits](https://www.gov.uk/service-manual/measuring-success/measuring-service-benefits) · [Google HEART research](https://research.google/pubs/measuring-the-user-experience-on-a-large-scale-user-centered-metrics-for-web-applications/) · [Microsoft Research experimentation guidance](https://www.microsoft.com/en-us/research/articles/patterns-of-trustworthy-experimentation-post-experiment-stage/)

## 3. User research, design, UX, accessibility, and localization

| Capability | Typical input | Useful output |
| --- | --- | --- |
| User research planning and interviewing | Open research questions and target audience | Recruiting criteria, consent plan, interview guide, synthesis, and evidence limits |
| Service design | User journey spanning channels, teams or systems | Journey map or service blueprint with support processes and handoffs |
| Information architecture | Navigation, labels, content grouping, discoverability issue | Proposed taxonomy or navigation with a findability test |
| Interaction and visual design | Requirements or an existing interface | Alternatives, wireframes or prototype, all interaction states, and design rationale |
| Design systems and handoff | Component library, design files and implementation constraints | Reusable components, tokens, variants, handoff notes, and accessibility requirements |
| Web and native mobile UX | Target platform, device constraints and user flows | Platform-specific UI design and checks for touch, input, loading, offline, small screens, and assistive technology |
| Content design and UX writing | UI flows, copy, error conditions | Labels, hints, recovery messages, and content ready for testing |
| Accessible design and implementation | Interface or document requirements | Accessible interaction, semantic markup, keyboard/focus behavior and readable presentation |
| Accessibility evaluation | Rendered product and representative tasks | Keyboard, assistive-technology, and conformance evidence with explicit scope |
| Accessible artifacts and media | Documents, PDFs, slides, emails, video or meeting material | Structured content, reading order, accessible tables, captions or transcripts, and manual checks |
| Usability testing | Prototype or deployed UI, realistic tasks and representative participants | Observations, usability findings, and proposed iterations |
| Internationalization and localization | New languages or markets | Locale, script/direction, formatting, translation keys, and locale-specific QA |

A diagnostic browser run can reveal a broken flow. A usability session can reveal why people struggle even when the flow works. Use the right evidence for the decision. [Design Council Double Diamond](https://www.designcouncil.org.uk/resources/the-double-diamond/) · [GOV.UK usability testing](https://www.gov.uk/service-manual/user-research/using-moderated-usability-testing) · [Writing for interfaces](https://www.gov.uk/service-manual/design/writing-for-user-interfaces) · [Apple HIG](https://developer.apple.com/design/human-interface-guidelines/) · [Android design](https://developer.android.com/design) · [Design Tokens Format](https://www.designtokens.org/tr/2025.10/format/) · [WCAG 2.2](https://www.w3.org/TR/WCAG22/) · [WCAG-EM](https://www.w3.org/TR/WCAG-EM/) · [W3C internationalization](https://www.w3.org/International/questions/qa-i18n) · [W3C WCAG2ICT](https://www.w3.org/WAI/standards-guidelines/wcag/non-web-ict/) · [Accessible document authoring](https://www.section508.gov/create/)

## 4. Architecture, interfaces, and system evolution

| Capability | Typical input | Useful output |
| --- | --- | --- |
| Architecture design and review | Goals, constraints, existing topology | Proposed system boundaries, alternatives, and evidence-backed trade-offs |
| Quality attribute analysis | Latency, reliability, security, scale, interoperability or maintainability targets | Testable scenarios, constraints, failure modes, and acceptance evidence |
| Architecture documentation | A system or a significant technical decision | Context/container/component diagrams, a decision record, or an architecture description |
| Domain and data design | Business concepts and invariants | Domain model, schema and ownership, rules that downstream consumers can verify |
| API and event design | Consumer and provider needs | Versioned HTTP, RPC or event contract, compatibility expectations and error behavior |
| Dependency and blast-radius analysis | Change to a shared contract, module, SQL object or infrastructure resource | Consumers, likely failures, uncertainty and targeted verification |
| Modernization and migrations | Legacy behavior and desired replacement | Staged migration, coexistence, data/backfill plan, compatibility tests, and rollback |
| Capacity and resilience design | Expected load, dependencies and fault assumptions | Resource model and reliability trade-offs, with evidence to validate them |

Drawing a system, deciding how to change it, and verifying that consumers tolerate the change can each deserve a separate route. [C4 model](https://c4model.com/) · [arc42](https://arc42.org/overview/) · [SEI Quality Attribute Workshop](https://www.sei.cmu.edu/library/the-sei-quality-attribute-workshop/) · [ISO product quality model](https://www.iso.org/standard/78176.html) · [OpenAPI](https://spec.openapis.org/oas/latest.html) · [AsyncAPI](https://www.asyncapi.com/docs/reference/specification/latest)

## 5. Implementation, debugging, and development environments

| Capability | Typical input | Useful output |
| --- | --- | --- |
| Implementation planning | Accepted scope and repository context | File-level plan, dependencies, checkpoints, and verification |
| Feature work and refactoring | Measurable behavior or maintainability goal | Reviewable implementation slices, tests, and compatibility evidence |
| Bug reproduction | Symptoms, user observations, logs or a failing test | Minimum reproducible case, expected versus actual behavior, and a safe fixture |
| Diagnostic debugging and repair | Persistent regression or ambiguous symptoms | Hypothesis-driven investigation, focused fix, regression test, and cleanup |
| Language, framework and SDK work | Identified stack, version, and intended behavior | Stack-specific implementation or migration with the project's tooling |
| Git, merge conflicts and recovery | Branch history, conflicting changes or failed operation | Resolved changes and verification, preserving unrelated edits |
| Dev environment, package, container or OS issues | Version, platform, local commands, diagnostics | Reproducible environment setup or scoped repair and checks |
| Firmware, device and hardware integration | Target board, toolchain, drivers, power and connectivity constraints | Reproducible build, safe device integration, emulator or hardware-in-loop evidence, and recovery procedure |
| Developer experience and workflow friction | Repeated setup, slow feedback, manual handoffs or confusing interfaces | Actual friction, measured baseline, options, and a test of improvement |
| Performance profiling | Slow page, service, build, query or memory growth | Reproducible baseline, attribution, targeted change, and comparable remeasurement |

Platform-specific work can branch to Arch, other Linux distributions, Windows, macOS, browser, mobile, cloud, embedded or other relevant environments. Identify the actual host and version before selecting a specialist. [DORA capability catalog](https://dora.dev/capabilities/) · [GOV.UK digital team capabilities](https://www.gov.uk/guidance/digital-outcomes-team-capabilities) · [SPACE of Developer Productivity](https://www.microsoft.com/en-us/research/publication/the-space-of-developer-productivity-theres-more-to-it-than-you-think/)

## 6. Test strategy, quality, code review, and acceptance

| Capability | Typical input | Useful output |
| --- | --- | --- |
| Unit, property, and differential tests | Module contracts, invariants, tricky edge cases | Assertions and reproducible fixtures with meaningful failure evidence |
| Component, integration and contract tests | Services, databases, queues, protocols or SDK boundaries | Verification with realistic or isolated dependencies and teardown |
| Browser, mobile and end-to-end testing | User journeys and environments | Repeatable scenarios, screenshots/traces when useful, and source of failure |
| Exploratory testing and test-gap analysis | Existing system and risk targets | Risk-based charters and prioritized missing coverage |
| Non-functional QA | Performance, resilience, compatibility, access or security requirements | Scoped tests and observed results with limits |
| Test data and environment lifecycle | Realistic workflows, sensitive data, fixtures and cleanup | Sanitized or synthetic data, environment ownership, reset and cleanup plan |
| Code review and PR feedback | Relevant diff and tests, or existing review threads | Prioritized findings with code evidence, or scoped patch and response drafts |
| User, operational and contractual acceptance | Criteria, actors and representative workflows | Independent scenarios and evidence plus an explicit human accept/reject decision |
| Verification and closeout | Claimed fix or requested proof | Evidence from the actual checks, residual limitations, and any outcome requiring approval |

A passing browser test is evidence for acceptance. It does not establish that intended users or an accountable reviewer accepted the change. [ISTQB acceptance testing](https://istqb.org/certifications/certified-tester-acceptance-testing/) · [ISO product quality model](https://www.iso.org/standard/78176.html)

## 7. Security, privacy, compliance, and supply chain

| Capability | Typical input | Useful output |
| --- | --- | --- |
| Threat modeling and security design | Data flows, privileges, users and trust boundaries | Threats, owners, mitigations and verification plan |
| Defensive application and infrastructure review | Source, deployment config, identity and access boundaries | Evidence, impact, priorities and remediation checks |
| Privacy and sensitive-data handling | Data categories, purpose and retention | Data-flow and access assessment, minimization, deletion, and review questions |
| Dependency and build provenance | Packages, artifacts, signers, builder and registry | Version/pin review, SBOM, attestation verification and exception record |
| Licensing and third-party intake | Source, artifacts, notices and distribution intent | Provenance and license inventory, gaps for an authorized reviewer |
| Compliance evidence and release assurance | Control requirements and observed system behavior | Traceable controls, checks, gaps, and ownership |
| Incident security coordination | Verified signs of impact and scoped authorization | Timeline, affected data or systems, response and recovery evidence |

These workflows can collect and organize evidence. Accountable approval, regulated interpretation, and privileges to act stay separate from skill selection. [NIST SSDF](https://csrc.nist.gov/pubs/sp/800/218/final) · [OWASP ASVS](https://asvs.owasp.org/) · [NIST Privacy Framework](https://www.nist.gov/privacy-framework) · [SLSA](https://slsa.dev/spec/v1.2/) · [SPDX](https://spdx.dev/about/overview/) · [NIST incident response](https://csrc.nist.gov/pubs/sp/800/61/r3/final)

## 8. Delivery, release, platform, and service reliability

| Capability | Typical input | Useful output |
| --- | --- | --- |
| CI/CD design and maintenance | Current pipeline, delivery constraints, metrics | Pipeline designs, failed-check diagnosis, scoped security or efficiency review |
| Packaging, release and versioning | Build outputs, prior version, changes and compatibility | Version recommendation, reproducible artifact, changelog and release checks |
| Deployment and rollback | Environment, approved change, validation baseline | Staged rollout, canary thresholds, flag policy, stop and rollback steps |
| Platform and developer enablement | Friction, environments, ownership and support needs | Self-service workflow, scaffold, service catalog, or onboarding |
| Instrumentation and observability | Service topology, workflows and questions | Traces, metrics, logs, dashboards, and validation |
| Reliability and capacity | Critical journeys, service baseline and acceptable failure | SLI/SLO, error budget, workload forecast, and operating thresholds |
| Incident command and communications | Alert and verified impact | Roles, timeline, status drafts, response actions and evidence |
| Postmortems, runbooks and recovery | Incident history or failure scenario | Recurrence analysis, owned actions, tested runbook, restore or game-day plan |
| Maintenance, deprecation and retirement | Usage, consumers, obligations, alternatives | Upgrade or sunset plan, user and support comms, data retention and exit criteria |

Product acceptance, deployment readiness, and recovery readiness can use different evidence and involve different owners. [DORA delivery metrics](https://dora.dev/guides/dora-metrics/) · [Google SRE canarying](https://sre.google/workbook/canarying-releases/) · [SLO implementation](https://sre.google/workbook/implementing-slos/) · [Incident management](https://sre.google/resources/practices-and-processes/incident-management-guide/) · [CNCF platforms](https://tag-app-delivery.cncf.io/whitepapers/platforms/) · [Backstage software catalog](https://backstage.io/docs/features/software-catalog/) · [OpenTelemetry signals](https://opentelemetry.io/docs/concepts/signals/) · [OpenFeature](https://openfeature.dev/specification/) · [Service retirement](https://www.gov.uk/service-manual/agile-delivery/retiring-your-service)

## 9. Data engineering, analytics, and AI features

| Capability | Typical input | Useful output |
| --- | --- | --- |
| SQL, data modeling and performance | Queries, schema, plans, workload and access | Correct models or queries, performance checks, and migration impact |
| Data integration and quality | Ingestion sources, event formats, ownership and SLAs | Data contracts, pipeline design, validation, lineage and backfill plan |
| Analysis and reporting | Dataset, business question and definitions | Reproducible analysis, reconciled metrics, chart or dashboard, limitations |
| AI application design | Use case, data sources and failure conditions | Retrieval or inference architecture, model/tool contracts, evaluation plan |
| AI evaluation and monitoring | Benchmark, user outcomes, policy or prompts | Task-quality and failure analysis, drift checks, and monitored deployment gates |
| AI delivery economics | Account rates, retries, measured outcomes and quality | Cost per verified result, trade-offs and budget-aware routing evidence |

Keep output quality, outcome acceptance, and spend measurements explicit. [dbt model contracts](https://docs.getdbt.com/docs/mesh/govern/model-contracts) · [NIST AI RMF](https://www.nist.gov/itl/ai-risk-management-framework) · [FinOps unit economics](https://www.finops.org/framework/capabilities/unit-economics/)

## 10. Documentation, communication, support, and business work

| Capability | Typical input | Useful output |
| --- | --- | --- |
| Technical writing and docs QA | Audience, source behavior, examples and product goal | Tutorial, how-to, reference or explanation, with tested examples and checked claims |
| Diagrams, spreadsheets, slides and document QA | Audience, source data and target format | Shareable artifact with formula, schema, visual, or accessibility checks as appropriate |
| Stakeholder communication and meetings | Decisions, project evidence and audiences | Agenda, decision log, update, executive brief, or approval-ready draft |
| Triage, customer support and enablement | Ticket, logs and user context | Severity, reproduction, workaround, escalation note, FAQ or knowledge base update |
| Work tracking and collaboration | Milestones, issues, dependencies, owners and changes | Backlog updates, risk register, handoff, status and follow-up drafts |
| Product launch communications and adoption | Release evidence, audience and affected workflows | Release notes, demo, migration guide, training materials and support handoff |
| Vendor evaluation and procurement support | Requirements, alternatives, rates, service limits and contract evidence | Comparison, proof-of-concept plan, evidence gaps, total cost and exit assumptions |
| FinOps and budgeting | Usage, prices, invoices, commitments and approved limits | Cost allocation, forecast, anomaly triage, and cost per unit of value |
| Open-source and program maintenance | Issues, contributions, roadmap and project governance | Contribution guidelines, triage decisions, maintainer handoff, and review policy |

Chat, email, Jira, Confluence, source control, documents, calendars, and ticket queues are tool or artifact choices. Drafting and publishing remain distinct actions even if both use the same skill. [Diátaxis](https://diataxis.fr/) · [Atlassian ITSM](https://www.atlassian.com/collections/service/guides/it-service-management) · [GitHub maintainer guide](https://opensource.guide/best-practices/) · [GOV.UK technology procurement playbook](https://www.gov.uk/government/publications/the-digital-data-and-technology-playbook/the-digital-data-and-technology-playbook) · [FinOps Framework](https://www.finops.org/framework/) · [FinOps for SaaS](https://www.finops.org/wg/applying-the-finops-framework-to-saas/)

## 11. Agent, skill, tooling, and automation work

| Capability | Typical input | Useful output |
| --- | --- | --- |
| Agent architecture and harness design | Desired outcome, tool boundaries, model and context constraints | Roles, orchestration, tool contracts, failure recovery, and traceable design |
| Agent governance and permissions | Sensitive actions, capability needs and trust boundaries | Read/write policies, approval and audit controls, and fail-closed tests |
| Agent security and supply-chain review | Agent, model, MCP or skill package | Defensive findings, provenance, dependencies, scope and validation plan |
| Skill discovery, selection and curation | User workflow and candidate catalogs | Coverage map, comparable skills, triggers, exclusions, dependencies and evidence |
| Skill authoring, distribution and testing | Missing workflow, known inputs and acceptance criteria | Portable skill, references, trigger tests and package/discovery validation |
| MCP and connector lifecycle | Tool need, server code/configuration, provider access | Designed or reviewed interface, dependency check, protocol verification, scoped auth |
| Prompt/context, memory and routing maintenance | Repeated agent errors, routing traces, saved decisions or evals | Reproducible diagnosis, scoped changes and regression checks |
| Business process and decision modeling | Repeated work, recording, handoffs or recurring decision | Process map, actors and exceptions, candidate automation, and decisions that remain human-owned |
| Local and service automation | Defined workflow, OS, scheduler and connector scopes | Reversible script or scheduled job with retries, idempotency, audit, and dry-run evidence |
| Agent observability and evaluation | Traces, fixtures, costs, skills or tool decisions | Evidence about selection accuracy, abstention, tool outcomes, and recovery |

Agent architecture, runtime governance, OWASP evidence mapping, supply-chain intake, and skill selection are distinct jobs. A video-to-automation workflow also differs from inspecting a schedule or safely operating an existing automation. [NIST AI RMF](https://www.nist.gov/itl/ai-risk-management-framework) · [OWASP Agentic Applications](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/) · [Agent Skills specification](https://agentskills.io/specification) · [OpenCode skills documentation](https://opencode.ai/docs/skills/) · [OMG BPMN](https://www.omg.org/spec/BPMN/2.0.2/About-BPMN) · [macOS launchd](https://support.apple.com/en-euro/guide/terminal/apdc6c1077b-5d5d-4d35-9c19-60f2397b2369/mac) · [Anthropic agent evaluation research](https://www.anthropic.com/research/demystifying-evals-for-ai-agents)

## Routing tests the rebuilt catalog needs

| Request | Routes to distinguish |
| --- | --- |
| “Should we build offline sync? Interview users, then test a mobile prototype.” | Product discovery, research planning, first-principles reasoning, platform-specific UX, usability testing. Implementation requires its own decision. |
| “Make checkout accessible and run UAT.” | Accessible implementation, assistive-technology evaluation, UAT scenarios and evidence collection. Record sign-off from the designated user or owner. |
| “This job flakes only after a dependency update.” | CI failure diagnosis, reproducible debugging, dependency review, targeted regression. Separate fix, push and release actions. |
| “Review the proposed agent and the package that supplies its tools.” | Agent architecture review, runtime permissions, defensive security and supply-chain verification. |
| “Automate the workflow in this recording.” | Process analysis, redaction/sensitive input handling, script design and local dry run, then scheduling only within granted scope. |
| “Which integration is worth renewing?” | Product needs, vendor comparison, unit economics, dependency/portability and exit plan. |
| “The API is changing and customers have a migration deadline.” | Contract compatibility, migration plan, release notes, support and adoption tracking. |

Evaluate Strands with positive, negative, adjacent, multi-skill, unavailable-tool, and no-skill requests. Every capability should have at least one representative case, including specialist platforms. Compare selection accuracy, missed needed skills, extra invocations, authorization mistakes, and measured response latency. Use the requested outcome to select the workflow, with platform and tool availability as additional evidence. Keep permission enforcement at the tool boundary.

## How to use the research

Use this coverage map to search the full pinned inventories and seek additional primary skill sources where a capability has no concrete match. Keep overlapping candidates in the review until their deliverables are compared. Preserve narrowly useful specialists when their trigger has a clear boundary. Record unsupported or unverified cases as gaps with a concrete expected deliverable. Validate routing with representative tasks before changing what the live catalog loads.
