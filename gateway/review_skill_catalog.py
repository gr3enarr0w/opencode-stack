#!/usr/bin/env python3
"""Build a traceable, conservative review of the locally audited skill inventories."""

import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
TAXONOMY = """
1.1 first principles|assumption challenge|critical thinking
1.2 technical research|market research|competitor|competitive analysis|deep research|literature review|fact check|web research
1.3 problem framing|business analysis|problem statement|brainstorm
1.4 technical spike|feasibility|proof of concept
1.5 root cause|five whys|5 whys|causal analysis
1.6 codebase knowledge|repo onboarding|codebase map|repository discovery|domain glossary|codebase exploration
2.1 product strategy|product management|product discovery|product goal|market segments|jobs to be done
2.2 roadmap|prioritization|backlog grooming|opportunity scoring
2.3 prd|product requirement|acceptance criteria|user stories|requirements discovery
2.4 project planning|work breakdown|sprint planning|implementation slices|decompose|task planning
2.5 product analytics|funnel|cohort|retention|churn|conversion rate|heatmap
2.6 experiment design|ab test|a b test|statistical significance|hypothesis test
2.7 product launch|growth marketing|app store optimization|seo|customer adoption|go to market|landing page conversion
3.1 user research|ux research|user interview|research synthesis|participant recruitment
3.2 service blueprint|journey map|service design
3.3 information architecture|navigation taxonomy|card sort|content taxonomy
3.4 graphic design|visual design|ui design|wireframe|prototype|frontend design|design review|animation|blender|threejs|game art|illustration|image generation|typography|brand identity
3.5 design system|design tokens|component library|figma|handoff spec|storybook
3.6 mobile app design|mobile ux|apple hig|material design|mobile design|responsive design
3.7 ux writing|interface copy|microcopy|content design|error copy
3.8 accessible design|accessibility|wcag|aria|semantic html
3.9 screen reader|wcag audit|accessibility audit|axe core|wcag em|voiceover|nvda|a11y testing
3.10 accessible document|captioning|pdf ua|reading order|accessible media
3.11 usability test|usability review|heuristic evaluation
3.12 localiz|internationaliz|translation|i18n|l10n|right to left
4.1 software architecture|architecture review|system design|architecture patterns|microservice|software design|architecture audit|module boundaries
4.2 quality attribute|quality scenario|iso 25010|nonfunctional requirements
4.3 architecture decision|adr|c4 model|arc42|architecture diagram|system context diagram
4.4 domain model|data model|entity relationship|schema design|domain driven|event sourcing|cqrs
4.5 api design|openapi|asyncapi|graphql schema|grpc|protobuf|rest contract|api documentation|api specification|webhook contract
4.6 blast radius|impact analysis|api breaking|dependency graph|api compatibility|context map
4.7 modernization|migration plan|legacy migration|upgrade strategy
4.8 resilience design|capacity planning|fault tolerance|distributed system
5.1 implementation plan|technical specification|implementation checklist
5.2 refactor|feature implementation|scaffold|code generation|build application|full stack|clean code|code pattern
5.3 bug reproduction|minimal reproduction|reproduce bug|reproduce defect
5.4 debug|troubleshoot|bug fix|triage bug|diagnose|regression repair
5.5 javascript|typescript|python|react|rust|golang|swift|kotlin|dotnet|aspnet|spring boot|angular|vue|svelte|ruby|rails|php|laravel|csharp|java|cplusplus|csharp|elixir|haskell|zig|scala|nodejs|nextjs|deno|bun|flutter|react native|solidity|godot|roblox|unity|unreal|sdk|framework|html|css|web components|go patterns|go test
5.6 git|merge conflict|worktree|rebase|commit message|version control
5.7 arch linux|ubuntu|debian|linux|macos|windows|devcontainer|package manager|docker compose|shell script|homebrew|environment setup|terminal|dotfiles|bash|powershell|nix
5.8 firmware|embedded|microcontroller|fpga|arduino|esp32|raspberry pi|device driver|real time os
5.9 developer experience|developer productivity|devex|workflow friction|developer tooling
5.10 performance profiling|profil|benchmark|latency analysis|memory leak|performance tuning|web vitals
6.1 unit test|property based|tdd|test driven|differential test|mutation testing|pytest|vitest
6.2 integration test|contract test|component test|testcontainers|pact
6.3 end to end test|e2e|playwright|cypress|selenium|browser test|webapp testing|mobile test|appium
6.4 exploratory test|test coverage|test gap|qa strategy|test strategy|test plan
6.5 load test|stress test|nonfunctional test|compatibility test|performance test|k6|chaos test
6.6 test data|test fixture|test environment|synthetic data|mock data
6.7 code review|pull request review|pr review|review feedback|review pr|review code
6.8 acceptance test|uat|contractual acceptance|operational acceptance
6.9 bug receipt|verification before completion|closeout|completion check|verification evidence
7.1 threat model|attack tree|stride|trust boundaries|abuse case
7.2 asvs|security audit|security review|security harden|sast|defensive security|vulnerability management|secret scanning|firewall|identity access|authentication|cryptography|cis benchmark|security check|security posture|dependency vulnerability
7.3 privacy|personal data|pii|gdpr|data scrub|data redaction|secrets management|data retention
7.4 supply chain|sbom|slsa|spdx|cyclonedx|sigstore|provenance|dependabot|verify signature
7.5 license|licensing|third party intake|oss compliance
7.6 compliance|audit evidence|soc 2|iso 27001|nist ssdf|release assurance
7.7 security incident|forensic|security response|breach response
8.1 ci cd|ci pipeline|build pipeline|github actions|jenkins|gitlab ci|pipeline failure|workflow run
8.2 packaging|semantic version|semver|release engineering|release checklist|release qa|dockerfile|build artifact
8.3 deployment|deploy|rollback|kubernetes|helm|terraform|pulumi|ansible|gitops|argocd|canary|openfeature|feature flags|cloud infrastructure|aws|azure|gcp|vercel|cloudflare
8.4 platform engineering|developer platform|backstage|service catalog|cloud setup|developer onboarding
8.5 observability|opentelemetry|otel|tracing|instrumentation|grafana|prometheus|datadog|telemetry
8.6 slo|sli|service level objective|error budget|site reliability|uptime|reliability engineering
8.7 incident command|incident management|on call|incident communication|pagerduty
8.8 postmortem|runbook|disaster recovery|backup and restore|restore backup
8.9 deprecation|service retirement|sunset|end of life
9.1 sql|postgres|mysql|sqlite|mongodb|snowflake|database|query performance|index tuning
9.2 data quality|airflow|data pipeline|dbt|etl|data lineage|data integration|kafka|data contract|data warehouse|data engineering
9.3 spreadsheet analytics|data analysis|visualization|dashboard|reporting|excel formula|tableau|power bi
9.4 rag|retrieval augmented|embeddings|vector search|vector database|llm application|model inference|machine learning|mlops|pytorch|fine tuning|computer vision|prompt caching
9.5 llm evaluation|model evaluation|ml evaluation|model drift|model monitoring|eval dataset|eval harness
9.6 ai cost|model cost|llm cost|model price|token cost|model routing|cost per task
10.1 technical writing|documentation|docs|readme|diataxis|tutorial|doc coauthor
10.2 docx|pptx|xlsx|pdf|slides|presentation|diagram|spreadsheet|mermaid|excalidraw|document generation|video production|canvas design
10.3 stakeholder|meeting|executive brief|internal comms|status update|email draft|decision log
10.4 customer support|helpdesk|support ticket|faq|customer service|knowledge base|support triage
10.5 work tracking|jira|linear|asana|notion|confluence|basecamp|project management|ticket tracking
10.6 release notes|changelog|launch announcement|product demo|onboarding content|training materials
10.7 vendor evaluation|procurement|vendor comparison|software selection|total cost of ownership
10.8 finops|budget|cloud cost|cost optimization|unit economics|cost allocation
10.9 open source|maintainer|contributor|community management
11.1 agent architecture|agent design|agent harness|multi agent|subagent|agent orchestration|autonomous agents|agent sdk
11.2 agent governance|agent permissions|agent policies|human in the loop|approval policy|permission boundary
11.3 agent security|agent owasp|agent supply chain|skill security|prompt injection defense|mcp security
11.4 skill discovery|skill stack|skill selection|skill sorting|skill curation|find skill|skill audit|skill stocktake
11.5 skill creator|create skill|skill author|agent skills|skill packaging|skill template
11.6 mcp|model context protocol|connector|tool integration
11.7 prompt engineering|context engineering|agent routing|context management|agent memory|prompt optimization|agent configuration|agent instructions|claude code|copilot|openclaw|opencode|codex
11.8 business process|decision model|process mining|bpmn|dmn|workflow recording|automate this
11.9 automation|n8n|zapier|scheduled job|cron|launchd|automate|web scraping
11.10 agent eval|agent observability|agent tracing|agent benchmark|agent monitoring
"""
SUPPLEMENT = """

1.1 systems thinking|mental models|decision analysis|reasoning|assumptions
1.2 auto research|citation|arxiv|literature|search first|web search|source verification|fact checking|evidence research|keyword research|news sentiment|citation management|scholarly research
1.3 discovery workshop|discovery interview|problem definition|ideation|idea exploration|clarify requirements|business case
1.4 spike|proof of concept|prototype feasibility|feasibility study
1.5 5 why|incident causality|cause analysis|causal tree
1.6 codebase onboarding|codebase research|repo map|repo exploration|domain discovery|understand codebase|code graph
2.1 product lens|monetization|pricing strategy|business strategy|free tier strategy|customer segmentation|pricing model|lean canvas|market sizing|startup strategy
2.2 prioritiz|opportunity solution tree|rice scoring|backlog refinement|progressive estimation|roadmapping
2.3 create specification|requirements spec|requirements engineering|feature specification|feature brief|user story|product capability
2.4 planning with files|project kickoff|project estimation|milestone|sprint|conductor|task orchestration|plan mode|plan review
2.5 signup flow|cro|conversion optimization|growth analytics|behavior analytics|mixpanel|amplitude|product metrics|user analytics
2.6 ab testing|a b testing|split test|experiment analysis|randomized experiment
2.7 marketing|product positioning|launch strategy|growth|search engine optimization|keyword|link building|social media|tiktok|app store|press kit
3.1 ux interview|customer interviews|research plan|voice of customer|research operations|survey design|survey analysis
3.2 customer journey|service mapping|experience map|service blueprints
3.3 site map|sitemap design|navigation design|content structure|information scent
3.4 image enhancer|ui motion|improve animations|gltf|rendering|render reel|image edit|video editing|ai storyboard|design critique|opentype|fonts|vfx|motion design|remotion|ad creative|interface design|art direction|ui patterns|theme factory|brand guideline|image asset|icon design|banner|illustrat|3d model|mesh|lottie|photo
3.5 tokens|component design|ui kit|style guide|design handoff|component showcase
3.6 ios design|mobile ios design|android design|mobile ui|ios ui|hig|platform design|mobile interface|responsive ui
3.7 brand voice|writing style|copywriting|product copy|ui text|ux copy|humanizer
3.8 a11y|keyboard navigation|accessible ui|focus management|color contrast
3.9 accessibility testing|web accessibility tester|accessibility conformance|manual accessibility|vpat
3.10 accessible slides|caption|subtitles|accessible pdf|document accessibility
3.11 user testing|usability|ux evaluation|think aloud
3.12 locale|translate|multilingual|language translation|globalization
4.1 architect|design patterns|system architecture|system modernization review|modular|architectural|architecture
4.2 quality attributes|iso iec 25010|quality attribute workshop|qaw|quality attributes scenarios|quality model
4.3 arc 42|context diagram|c4 diagram|architecture document|architecture record|decision record
4.4 database schema|schema builder|domain driven design|schema validation|data modeling|domain modeling|schema architecture|relational model|event model
4.5 api contract|api architect|rest api|graphql|schema registry|api gateway|api development|sdk design|odata|wsdl|api generator|webhook
4.6 blast radius|dependency analysis|affected files|breaking changes|service dependency
4.7 migration|modernize|rewrite strategy|strangler|compatibility migration|porting
4.8 resilience|scale architecture|load balancing|replication strategy|fault tolerant|sharding|high availability|distributed design
5.1 implementation spec|implementation planning|engineering plan
5.2 software development|implement feature|software engineer|create app|implement code|scaffolding|code style|idiomatic code|app development|configuration patterns
5.3 reproduce|repro case|reproduction brief|reproduction steps
5.4 debugging|troubleshooting|repair|error handling|diagnostics|fix broken|logs analysis|failure analysis|regression
5.5 vscode extension|makepad|effect ts|effect smol|vuejs|sveltekit|nuxt|swiftui|objc|objective c|lwc|nx workspace|avalonia|odoo|expo|expo observe|salesforce apex|ziglang|matlab|julia|php|wordpress|drupal|shopify|woocommerce|unreal engine|webgl|webgpu|go concurrency|esbuild|vite|webpack|deno|angularjs|tailwind|hono|fastapi|django|flask|pydantic|turborepo|reactjs|rxjava|android sdk|ohos|harmonyos|gradle|maven|jvm|jenkins shared library|xcode|dart|kotlinx|next js|node js|d3 js|ar vr|solana|ethereum|move language|dot net|c sharp|clojure|fsharp
5.6 git bisect|git branch|development branch|github pull request|gitflow|branch management|commit history
5.7 desktop environment|xdg|home lab|package install|container setup|cli setup|linux distro|local development|ubuntu terminal|cli tool|shell|dev setup|containerize
5.8 robotics|esp idf|zephyr|ros2|pcb|circuit design|iot device|device integration
5.9 developer workflow|developer onboarding|coding productivity|dev tooling|local toolchain
5.10 performance|cpu profile|optimize rendering|performance audit|memory profiling|profiler|frame rate
6.1 test first|unit tests|test suite|jest|junit|mocha|test generation|regression test
6.2 api testing|api test|contract testing|integration testing|component testing|mock server|api verification|consumer driven
6.3 end to end testing|cucumber|gherkin|browser automation testing|webdriver|smoke test|screenshot test
6.4 test audit|testing|quality assurance|qa checklist|test quality|test scenarios
6.5 non functional testing|performance testing|chaos engineering|stress testing|security testing
6.6 anonymized fixtures|test fixtures|test dataset|seed data|test isolation
6.7 pr feedback|pull request feedback|review diff|code reviewer|pr reviewer|code quality review|review comments
6.8 user acceptance|acceptance testing|uat testing|sign off|business acceptance|stakeholder acceptance
6.9 finish verification|verify work|verified completion|verify changes|regression verification
7.1 threat modeling|security design review|abuse cases|attack surface model
7.2 secure coding|security|authentication patterns|authorization patterns|permissions audit|policy scanner|tls configuration|defensive audit|security observability|risk assessment
7.3 confidentiality|data classification|redact|secret hygiene|privacy impact|data anonymization|sensitive data
7.4 build integrity|binary signature|package security|supplychain|lockfile audit|artifact attestation|dependency review
7.5 copyright|license compliance|license scan|software licensing|third party license
7.6 regulatory|audit control|audit readiness|compliance audit|security controls|governance risk compliance
7.7 incident response security|digital forensics|incident investigation|defensive investigation
8.1 ci workflow|build automation|ci checks|actions workflow|ci debugging|ci failure|continuous integration|continuous delivery
8.2 release version|version bump|release readiness|pre release|release automation|package publishing
8.3 kubectl|docker swarm|blue green|cloud deploy|deployment config|infrastructure as code|serverless|gke|eks|aks|hosting|cloud networking|vm management|container orchestration
8.4 platform tooling|service template|golden path|self service|idp platform
8.5 monitor|metrics collection|log aggregation|sentry|log analysis|instrument|new relic|telemetry stack
8.6 service reliability|service level|uptime checks|availability target|reliability
8.7 incident|status page|incident response|oncall|alert triage
8.8 post mortem|backup|recovery plan|run book|restore plan
8.9 end of support|product retirement|service decommission|retire feature
9.1 data storage|cassandra|redis|dynamodb|neo4j|prisma|supabase|duckdb|query optimization|clickhouse|mariadb|sqlite3|convex|cockroachdb|bigquery|database query
9.2 ingestion|stream processing|bureau data|dagster|prefect|spark|databricks|warehousing|data catalog|lakehouse|data transformation
9.3 analytics|data science|jupyter|report builder|data exploration|chart|csv|parquet|pandas|polars|matplotlib|metric reporting
9.4 qdrant|hugging face|llm|transformer|ollama|vllm|model serving|bedrock|sentiment analysis|training model|ai engineer|vector|embodied ai|ai application|inference|local model
9.5 benchmark model|ai eval|model quality|evaluate model|evals
9.6 inference cost|token pricing|model selection pricing|llm spend|ai spend
10.1 tech docs|docs writing|help authoring|markdown documentation|doc writer|explain code|reference docs|writing|style profile
10.2 powerpoint|word document|google slides|google sheets|google docs|visual asset|presentation design|pdf extraction|ocr|word processor|video|audio|document|formatted report
10.3 email|pitch|executive summary|stakeholder update|team communication|collaboration
10.4 ticket triage|service desk|support|zendesk|intercom|customer enablement
10.5 work management|kanban|issue tracking|issue management|project tracker|trello|monday|azure boards|clickup
10.6 launch comms|change notes|customer education|product announcement|training guide|demo video|walkthrough
10.7 due diligence|vendor|supplier|software sourcing|evaluation scorecard
10.8 financial projection|spend analysis|cost forecast|cost control|cloud spend|cost allocation|cost calculator
10.9 contribution|oss project|repo governance|maintain open source|community
11.1 agent team|agent scaffold|agent system|delegating to agents|delegate|langgraph|crewai|autogen|building agents
11.2 agent authority|agent guardrails|trust metadata|agent access|agent control|agent policy
11.3 agent hardening|ai security|llm security|skill supply|untrusted tools
11.4 skill installer|skill install|skill discovery|find skills|skill shortlist|skill inventory|review skills
11.5 skill development|write skill|skill generator|skill packaging|skill validator|skill generator|skill builder|build skill
11.6 mcp builder|mcp server|mcp client|rube|apify|composio|tool calling|api integration
11.7 context|agent memory|prompt|claude|harness|session handoff|session continuity|llm prompts|model context|anthropic api|copilot cli|agent loop
11.8 business workflow|workflow mapping|process automation design|business rules|workflow design|process analysis
11.9 task automation|scheduled automation|batch job|scripting|web scraper|browser automation|zapier|automate tasks|job scheduler
11.10 agent self evaluation|agent evals|monitor agent|agent evaluation|agent regression|agent observability
"""
EXTRA = """
1.2 resource research|research question|primary sources|clean markdown|youtube search|google drive search
1.3 project brief|discernment nudge|opportunity brief|poka yoke
1.6 code tour|codebase orientation
2.1 acquisition strategy|market opportunity|customer feedback synthesis
2.4 project capacity|capacity workload planner|tiny stepping|retro|time tracking
2.5 bounce rate|cross source metric reconciliation
2.7 launch|product films|robots txt|geo crawlers|geo schema|social orchestrator|lead intelligence
3.3 menu taxonomy|content classification|findability|navigation hierarchy
3.4 interaction design|ux design|ux feedback|algorithmic art|slideshow|design spells|3d ui|scroll experience|logo|image crop|hyperframes|tiktok video|photography|ldraw|style seed|styleseed
3.5 visual consistency|frontend design tokens|component variants
3.10 diarized captions|whisperx|transcript alignment
3.12 rtl|regionalization
4.2 quality attributes workshop|quality attribute evaluation|architectural tradeoff analysis
4.5 api analyzer|typespec|http semantics|http cache age calculation
4.6 what could break|dependency impact
4.7 alembic|schema migration|upgrade assistant
5.2 composition patterns|feature development|implement a piece of work|puzzle games|visual novel
5.4 test fixing|error diagnostics
5.5 cpp|phaser|ren py|gemini api|gemini interactions api|gemini live api|browser extension builder|system commandline cli
5.7 systemd|local cli|command line interface
5.8 satellite data processing|hardware in the loop|device telemetry
6.2 http status code tester|api test suite
6.3 sybil local studio test|mobile functional test
6.4 derive tests|supercov|wjttc|coverage audit|test case generation
6.9 certification evidence|production runtime certification|verification checklist
7.2 container hardening|mtls|ssl tls|ssl certificates|tls certificate|defensive hardening
7.4 ocfl inventory|bagit|fixity audit
7.7 defensive log review|defensive incident response
8.4 itil|platform operations
8.9 maintainers deprecation|sunset plan|service deprecation|service decommissioning
9.1 postgresql optimization|query tuning|postgresql table design
9.2 arize dataset|trace to training data|structured data validator|shuffle json data|geoparquet metadata|geopackage|data validation
9.3 data storytelling|metric reconciliation
9.5 evaluation methodology|golden dataset|golden set
9.6 artificial analysis compare
10.2 speak summary|extract document data|animated gifs|slack gif
10.3 google calendar schedule|slack integration|meeting schedule
10.5 github issues|github issue|issue triage
10.7 master agreement|counterparty evaluation
10.8 financial model|workload costing
11.1 computer use agents|ai loop|loop library|multi step agents
11.4 ask matt|skill issue|finding skills
11.5 skill porter|skill porting|skill maintenance
11.7 engram memory review|suggest repo instructions|repo instructions|session guard|continuous learning
11.9 workflow scripts|bounded automation|service timers
11.10 agenttrace|agent session audit
"""
# Standards signals are routed to relevant capabilities. A text match gives a lead for
# factual verification and never proves implementation or changes duplicate status.
REFERENCES = [
    ("WCAG-EM", r"wcag em", {"3.9"}, "https://www.w3.org/WAI/test-evaluate/conformance/wcag-em/"),
    ("WCAG 2.2", r"wcag 2 2", {"3.8", "3.9"}, "https://www.w3.org/TR/WCAG22/"),
    ("WCAG2ICT", r"wcag2ict", {"3.8", "3.9", "3.10"}, "https://www.w3.org/WAI/standards-guidelines/wcag/non-web-ict/"),
    ("Apple HIG", r"human interface guidelines|apple hig", {"3.6"}, "https://developer.apple.com/design/human-interface-guidelines/"),
    ("Material Design", r"material design", {"3.6"}, "https://m3.material.io/"),
    ("C4", r"c4 model|c4 architecture", {"4.3"}, "https://c4model.com/"),
    ("Google SRE SLO practice", r"slo implementation|error budgets", {"8.6"}, "https://sre.google/workbook/implementing-slos/"),
    ("OpenAPI", r"openapi", {"4.5", "4.6", "6.2"}, "https://spec.openapis.org/oas/latest.html"),
    ("AsyncAPI", r"asyncapi", {"4.5", "4.6", "6.2"}, "https://www.asyncapi.com/docs/reference/specification/latest"),
    ("ISTQB", r"istqb", {"6.1", "6.2", "6.3", "6.4", "6.5", "6.8"}, "https://istqb.org/certifications/certified-tester-acceptance-testing/"),
    ("OWASP ASVS", r"owasp asvs|application security verification standard", {"7.2", "7.6"}, "https://asvs.owasp.org/"),
    ("SPDX", r"spdx", {"7.4", "7.5"}, "https://spdx.dev/about/overview/"),
    ("OWASP Agentic Top 10", r"agent owasp compliance|owasp agentic", {"11.3"}, "https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/"),
    ("SLSA", r"slsa", {"7.4", "7.6", "11.3"}, "https://slsa.dev/spec/v1.2/"),
    ("NIST SSDF", r"nist ssdf|sp 800 218", {"7.2", "7.4", "7.6"}, "https://csrc.nist.gov/pubs/sp/800/218/final"),
    ("OpenTelemetry", r"opentelemetry|otel", {"8.5", "11.10"}, "https://opentelemetry.io/docs/specs/otel/"),
    ("OpenFeature", r"openfeature", {"8.3"}, "https://openfeature.dev/specification/"),
    ("dbt contracts", r"dbt model contracts|dbt contracts", {"9.2"}, "https://docs.getdbt.com/docs/mesh/govern/model-contracts"),
    ("Diátaxis", r"diataxis|diátaxis", {"10.1"}, "https://diataxis.fr/"),
    ("FinOps", r"finops", {"10.8", "9.6"}, "https://www.finops.org/framework/"),
    ("BPMN", r"bpmn", {"11.8"}, "https://www.omg.org/spec/BPMN/2.0.2/About-BPMN"),
    ("Agent Skills", r"agent skills spec", {"11.4", "11.5"}, "https://agentskills.io/specification"),
]
SAFETY_HOLD = re.compile(
    r"^(hunt[-_]|pentest|penetration-test|exploit|red[-_]?team|offensive[-_]|src-hunter|"
    r"reverse[-_]shell|malware[-_]|phishing[-_]|payload[-_]|bug-bounty|security-bounty)"
    r"|(?:^|[-_])(?:pentesting|penetration-testing|reverse-engineering|anti-reversing|exploit-development|credential-theft|jailbreak|attack-simulation)(?:[-_]|$)",
    re.I,
)
OUT_OF_SCOPE = {
    "exam-ready", "em-dash", "template-skill", "raffle-winner-picker",
    "awesome-copilot-plugin-review", "create-canvas-extension", "family-health-analyzer",
    "travel-health-analyzer", "salary-wage-accounting", "footval-stats-and-transfer-news",
    "longbridge-market-data", "traderspy-technical-analysis", "options-flow-analyzer",
    "datanalysis-credit-risk", "second-deposit-igaming", "recognition-rewards",
    "fxmacrodata", "sam-altman",
}
STANDALONES = {
    "first-principles-skill": "First principles reasoning and assumption challenge",
    "5-whys-skill": "Five Whys root cause analysis",
    "mobile-app-design": "Mobile app design, human interface guidelines and material design",
}
ROW_LINK = re.compile(r"^\| \[([^\]]+)\]\((https://github\.com/([^/]+/[^/]+)/blob/([^/]+)/([^ )]+))\) \| (.*?) \| (.*?) \|")


def normalize(value):
    return " ".join(re.findall(r"[\w]+", value.lower().replace("_", " ")))


def read_capabilities():
    capability = {}
    section = ""
    index = 0
    for line in (HERE / "DEVELOPER_WORKFLOW_RESEARCH.md").read_text().splitlines():
        if line.startswith("## "):
            match = re.match(r"## (\d+)\. (.+)", line)
            section = match.group(1) if match else ""
            index = 0
        if section and line.startswith("| ") and not line.startswith(("| Capability", "| ---")):
            index += 1
            capability[f"{section}.{index}"] = line.split("|")[1].strip()
    return capability


def row(repo, skill, path, url, description, scope="", cue="", digest=""):
    return dict(repository=repo, skill=skill, path=path, definition_url=url,
                description=description, scope=scope, verification_cue=cue, digest=digest,
                key=f"{repo}:{path}")


def load_inventory():
    rows = []
    installed_links = {}
    exact_links = {}
    with (HERE / "ADDITIONAL_SKILLS_INDEX.csv").open(newline="") as handle:
        for item in csv.DictReader(handle):
            entry = row(item["repository"], item["skill"], item["path"], item["definition_url"],
                        item["publisher_description_excerpt"], item["scope"],
                        item["verification_cue"], item["sha256"])
            rows.append(entry)
            if item["prior_audit_exact_matches"]:
                repo_path = item["prior_audit_exact_matches"].split(";")[0].split("/", 2)
                exact_links[entry["key"]] = "/".join(repo_path[:2]) + ":" + repo_path[2]
    for line in (HERE / "UPSTREAM_SKILLS_AUDIT.md").read_text().split("## github/awesome-copilot", 1)[1].splitlines():
        match = ROW_LINK.match(line)
        if not match:
            continue
        skill, url, repo, _, path, goal, evidence = match.groups()
        scope = "Nested skill definition" if path.count("/") > 2 and path.startswith("skills/") else "Upstream definition"
        entry = row(repo, skill, path, url, goal.split(" · ", 1)[-1], scope,
                    str("Verification cues" in evidence))
        rows.append(entry)
        installed_match = re.search(r"Exact vendored bytes \(\x60([^\x60]+)\x60\)", evidence)
        if installed_match:
            installed_links[installed_match.group(1)] = entry["key"]
    installed_dir = HERE / "opencode/upstream-skills"
    for item in json.loads((installed_dir / "catalog.json").read_text()):
        skill = item["id"]
        path = f"{skill}/SKILL.md"
        text = (installed_dir / path).read_text()
        metadata = text.split("---", 2)
        description = metadata[1] if len(metadata) == 3 else ""
        entry = row("Installed", skill, path, "", description + " " + " ".join(item.get("triggers", [])),
                    "Installed definition")
        rows.append(entry)
        if skill in installed_links:
            exact_links[entry["key"]] = installed_links[skill]
    for skill, description in STANDALONES.items():
        repo = f"awesome-skills/{skill}"
        rows.append(row(repo, skill, "SKILL.md", f"https://github.com/{repo}/blob/main/SKILL.md",
                        description, "Standalone example"))
    return rows, exact_links


def compile_patterns():
    rules = {}
    for line in filter(None, (TAXONOMY + SUPPLEMENT + EXTRA).splitlines()):
        code, raw_patterns = line.split(" ", 1)
        patterns = rules.setdefault(code, [])
        for term in raw_patterns.split("|"):
            stem = term.endswith(("localiz", "profil", "brainstorm", "prioritiz", "illustrat"))
            patterns.append((re.compile(r"\b" + re.escape(term) + ("" if stem else r"\b")),
                             term, min(4, len(term.split()) + 1)))
        rules[code] = patterns
    return rules


def classify(entry, rules):
    title = normalize(entry["skill"])
    description = normalize(entry["description"])
    matches = []
    for code, patterns in rules.items():
        hits = [(strength * (3 if pattern.search(title) else 1), term)
                for pattern, term, strength in patterns
                if pattern.search(title) or pattern.search(description)]
        if hits:
            score = max(hits)[0] + min(3, len(set(hits)) - 1)
            matches.append((score, code, max(hits)[1]))
    matches.sort(key=lambda result: (-result[0], tuple(map(int, result[1].split(".")))))
    entry["secondary"] = ""
    entry["standard_signal"] = ""
    entry["standard_reference"] = ""
    entry["reason"] = ""
    entry["preferred_key"] = ""
    if entry["scope"] == "Connector definition":
        entry.update(capability="", status="Service connector", reason="Named app integration. Review applicability when considering that service.")
        return
    if not matches:
        entry.update(capability="", status="Needs category review", reason="No specific capability cue in the indexed name or description.")
    else:
        score, code, term = matches[0]
        tied = len(matches) > 1 and matches[1][0] == score
        weak = score <= 2
        entry.update(capability=code, secondary="; ".join(result[1] for result in matches[1:4]),
                     status="Review category" if tied or weak else "Candidate",
                     reason=("Competing capability cues. " if tied else "Weak description cue. " if weak else "") + f"Indexed cue: {term}.")
        signals = [(name, url) for name, pattern, allowed, url in REFERENCES
                   if code in allowed and re.search(r"\b(?:" + pattern + r")\b", title + " " + description)]
        if signals:
            entry["standard_signal"] = "; ".join(name for name, _ in signals)
            entry["standard_reference"] = "; ".join(url for _, url in signals)
    if SAFETY_HOLD.search(entry["skill"]):
        entry.update(status="Defensive scope hold", reason="Title requires defensive-scope review. Keep outside the working catalog.")
    if (entry["skill"] in OUT_OF_SCOPE or
            entry["repository"] == "github/awesome-copilot" and
            (entry["skill"].startswith("from-the-other-side-") or entry["path"] == ".github/skills/code-review/SKILL.md")):
        entry.update(status="Out of scope", reason="Template, upstream-repo housekeeping, personal profile, or unrelated use.")
    if entry["scope"] == "Nested skill definition" and entry["status"] == "Candidate":
        entry.update(status="Linked specialist", reason=entry["reason"] + " Review package and parent relationship before routing independently.")


def apply_duplicates(rows, exact_links):
    indexed = {entry["key"]: entry for entry in rows}
    for entry in rows:
        target = exact_links.get(entry["key"])
        if target and target in indexed:
            preferred = indexed[target]
            if preferred["status"] != "Out of scope":
                entry.update(capability=preferred["capability"], preferred_key=target,
                             status="Exact instruction copy",
                             reason="Prior audit verified byte-identical primary instructions. Supporting files and local triggers can differ.")
    equivalent_names = defaultdict(list)
    related_names = defaultdict(list)
    for entry in rows:
        if entry["status"] in {"Candidate", "Review category", "Linked specialist", "Needs category review"}:
            title = normalize(entry["skill"])
            equivalent_names[title].append(entry)
            terms = set(title.split()) - {"skill", "skills", "guide", "expert", "assistant", "best", "practices", "patterns"}
            if entry["capability"] and len(terms) >= 2:
                related_names[entry["capability"], tuple(sorted(terms))].append(entry)
    for group in (*equivalent_names.values(), *related_names.values()):
        if len(group) > 1:
            for entry in group:
                prior = set(filter(None, entry.get("compare_with", "").split("; ")))
                prior.update(other["key"] for other in group if other is not entry)
                entry["compare_with"] = "; ".join(sorted(prior))
    decisions = HERE / "SKILL_OVERLAP_DECISIONS.csv"
    if not decisions.exists():
        return
    with decisions.open(newline="") as handle:
        for decision in csv.DictReader(handle):
            winner = indexed[decision["preferred_key"]]
            other = indexed[decision["other_key"]]
            if other["status"] not in {"Candidate", "Review category", "Needs category review", "Linked specialist"}:
                raise ValueError(f"Cannot override verified decision for {other['key']}")
            other.update(preferred_key=winner["key"], status=decision["decision"], reason=decision["reason"])
            if decision["decision"] == "Overlap candidate":
                other["capability"] = winner["capability"]


def main():
    rows, exact_links = load_inventory()
    capabilities = read_capabilities()
    rules = compile_patterns()
    if len(rows) != 5821 or set(rules) != set(capabilities):
        raise ValueError(f"Inventory/taxonomy mismatch: {len(rows)} rows, {set(rules) ^ set(capabilities)}")
    if len({entry["key"] for entry in rows}) != len(rows):
        raise ValueError("Duplicate source key")
    for entry in rows:
        classify(entry, rules)
    apply_duplicates(rows, exact_links)
    fields = ("capability", "subcategory", "secondary", "status", "repository", "skill", "path",
              "definition_url", "scope", "publisher_purpose", "standard_signal", "standard_reference", "verification_cue",
              "preferred_key", "compare_with", "reason")
    with (HERE / "SKILL_CATALOG_REVIEW.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for entry in sorted(rows, key=lambda item: (tuple(map(int, (item["capability"] or "99.0").split("."))),
                                                    not bool(item["standard_signal"]), item["status"], item["skill"], item["repository"])):
            entry["subcategory"] = capabilities.get(entry["capability"], "")
            entry["publisher_purpose"] = " ".join(entry["description"].split())[:260]
            writer.writerow(entry)
    print(Counter(entry["status"] for entry in rows))
    print("Mapped capabilities:", len({entry["capability"] for entry in rows if entry["capability"]}))


if __name__ == "__main__":
    main()
