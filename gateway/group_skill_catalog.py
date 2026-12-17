#!/usr/bin/env python3
"""Generate one review category per proposed skill."""

import csv
import re
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
TITLES = """
Engineering|Oracle-to-PostgreSQL migration|oracle to postgres|oracle to postgresql
Engineering|Rust workflows|rust|cargo|tokio
Engineering|Git and GitHub|git|github|gh cli|gitflow|worktree|conventional commit|commit message|pull request
Engineering|Editors and IDEs|vs code|vscode|neovim|vim|intellij|jetbrains|editorconfig|language server|lsp
Engineering|Monorepos and build tools|monorepo|turborepo|nx workspace|bazel|cmake|gradle|maven|nuget|npm|pnpm|esbuild|vite|webpack
Engineering|Python and Java|python|pytest|java|junit|javafx|quarkus|spring
Engineering|JavaScript, TypeScript and web frameworks|javascript|typescript|react|vue|angular|svelte|nextjs|nestjs|nodejs
Engineering|Other language and SDK specialists|golang|kotlin|dotnet|csharp|fp ts|django|fastapi|elixir|haskell|zig|cpp|ruby|rails|php|laravel
Design and UX|Apple HIG and native UI|hig|ios|swiftui|swift|android|react native|flutter|expo|mobile ux
Design and UX|Accessibility|wcag|screen reader|accessibility|accessible|a11y|vpat
Design and UX|Translation and localization|translation|localization|internationalization|i18n|l10n|locale|multilingual
Design and UX|UI styles and design systems|design system|design tokens|style guide|brutalist|glassmorphism|neumorphism|flat design|ui kit|radix ui
Design and UX|Diagrams and modeling tools|drawio|draw io|excalidraw|plantuml|mermaid|diagram|graphviz|bpmn
Work and documents|Archives and document formats|bagit|ocfl|docx|epub|pandoc|latex|typst|pdf|asciidoc
Work and documents|Google Workspace|google docs|google sheets|google slides|google drive|google workspace|gmail|google calendar
Work and documents|Work tracking and team tools|jira|confluence|slack|linear|notion
Work and documents|Personal knowledge tools|obsidian|notebooklm|zettelkasten|logseq|evernote|readwise
Work and documents|Legal and contracts|legal|lawyer|attorney|advogado|master agreement|nda
Work and documents|Learning and teaching|teach|learn|lesson|tutor|tutorial engineer|course upskilling
Work and documents|Sales, promotion and publishing remainder|advertising|press release|sales enablement|lead generation|marketing|social media|copywriting|positioning|pitch|launch communication|newsletter|media outreach
Work and documents|Business records and administration remainder|invoice|billing register|debtor|creditor|expenses|expense|balance sheet|petty cash|ledger|asset registry|fixed assets|asset it management|hiring|employee|recruit|probation|team compensation|directory listing|payments received
Platform and operations|OpenShift, Kubernetes, and service mesh|openshift|kubernetes|k8s|kubectl|helm|istio|linkerd|envoy|service mesh|operator sdk
Platform and operations|AWS and other hosting|aws|cloudflare|vercel|firebase|netlify|serverless|uncloud|container registry|container registries
Platform and operations|Infrastructure as code|terraform|opentofu|pulumi|ansible
Platform and operations|App configuration and feature flags|appconfiguration|app config|openfeature|feature flags|remote config
Platform and operations|CI, delivery and GitOps|github actions|gitlab|jenkins|argocd|argo cd|gitops|ci cd|ci pipeline|build pipeline
Platform and operations|Shell, OS and developer environments|bash|zsh|powershell|devcontainer|systemd|launchd|nix|shell|linux|macos|windows|tmux|terminal
Platform and operations|HTTP behavior and protocol tests|http|http2|http3
Platform and operations|Networking, DNS and TLS|cisco|wireguard|tls|mtls|dns|network|nginx|caddy|firewall|traefik|vpn|geofeed
Platform and operations|Service reliability, incidents and telemetry|opentelemetry|observability|grafana|prometheus|datadog|sentry|incident|postmortem|slo|runbook
Security and privacy|Dependency security and provenance|slsa|sigstore|spdx|cyclonedx|sbom|dependency audit|supply chain|provenance
Security and privacy|Identity, vaults and secrets|hashicorp vault|sops|identity|oauth|openid|saml|jwt|secrets manager|key vault
Architecture and data|API contracts and generation|openapi|asyncapi|typespec|postman|graphql|grpc|protobuf|sdk generator|api contract
Architecture and data|Databases, SQL and ORMs|postgres|postgresql|mysql|sqlite|dynamodb|sql|redis|mariadb|prisma|mongodb|drizzle|clickhouse|duckdb|sqlalchemy|alembic|neo4j
Architecture and data|Data pipelines and schema validation|airflow|dbt|kafka|spark|databricks|snowflake|bigquery|data pipeline|geopackage|avro|schema builder|schema validator|schema validation|schema evolution|data lineage
Testing and quality|Browser testing and test runners|playwright|selenium|cypress|jest|vitest|testcontainers|hyperexecute|testmu|lambdatest|appium
Work and documents|Payments and checkout|stripe|paypal|checkout|payment processor|payment integration|payment processing|paddle
AI and automation|Hugging Face and Ollama|hugging face|huggingface|hf cli|ollama
AI and automation|OpenCode and OpenClaw|opencode|openclaw
AI and automation|MCP and service connectors|mcp|composio|rube|apify
AI and automation|Workflow engines and job automation|temporal|celery|zapier|workflow orchestration|cron|sidekiq
AI and automation|AI media and voice tooling|voice agent|speech synthesis|text to speech|fal workflow|media api|film studio|subtitle generator|speak summary
AI and automation|Models, retrieval and evaluation|fine tuning|sentence transformers|benchmark model|eval|evaluation|llm|embeddings|rag|model inference
Other domains|Game and interactive entertainment remainder|npc|roguelike|visual novel|platformer|game|gamedev
Other domains|Trading and blockchain remainder|trading|blockchain|solidity|crypto|smart contract|cross chain|yield intelligence|wallet|equibles|x402|soroban
Other domains|Health and personal services remainder|weightloss|personal finance|fitness|medical|patient|health analyzer|footval|travel planner|recipe planner
""".strip()

WORKFLOWS = """
Discovery and product|Research and discovery|1.2 1.6
Discovery and product|Reasoning, feasibility and root cause|1.1 1.3 1.4 1.5
Discovery and product|Product strategy and prioritization|2.1 2.2
Discovery and product|Requirements and delivery planning|2.3 2.4 5.1
Discovery and product|Product metrics and experiments|2.5 2.6
Discovery and product|Launch and adoption remainder|2.7 10.6
Design and UX|User research, usability and service design|3.1 3.2 3.3 3.11
Design and UX|Interaction, prototyping and visual design|3.4
Design and UX|Design systems and UX writing|3.5 3.7
Design and UX|General mobile and web UX|3.6
Design and UX|Accessibility|3.8 3.9 3.10
Design and UX|Translation and localization|3.12
Architecture and data|Architecture design, documentation and quality attributes|4.1 4.2 4.3 4.8
Architecture and data|Domain models and data design|4.4
Architecture and data|API and event design|4.5
Architecture and data|Dependency impact and migrations|4.6 4.7
Engineering|Feature delivery and refactoring|5.2
Engineering|Bug reproduction, triage and repair|5.3 5.4
Engineering|General language and platform patterns|5.5
Engineering|Git and GitHub|5.6
Engineering|Developer environments, devices and tooling|5.7 5.8 5.9
Engineering|Performance profiling|5.10
Testing and quality|Unit and integration testing|6.1 6.2
Testing and quality|End-to-end tests and test environments|6.3 6.6
Testing and quality|Exploratory, risk and non-functional tests|6.4 6.5
Testing and quality|Code review and PR feedback|6.7
Testing and quality|Acceptance and verification|6.8 6.9
Security and privacy|Defensive review and threat modeling|7.1 7.2 7.7
Security and privacy|Privacy, compliance and release assurance|7.3 7.6
Security and privacy|Dependency, licensing and provenance|7.4 7.5
Platform and operations|Build pipelines, packaging and releases|8.1 8.2
Platform and operations|Deployment, rollback and platform work|8.3 8.4 8.9
Platform and operations|Service reliability, incidents and telemetry|8.5 8.6 8.7 8.8
Architecture and data|SQL, data quality and modeling|9.1 9.2
Architecture and data|Analysis, reporting and dashboards|9.3
AI and automation|AI application workflows|9.4
AI and automation|Model evaluation and economics|9.5 9.6
Work and documents|Technical writing and docs|10.1
Work and documents|Document generation and artifact quality|10.2
Work and documents|Meetings and communication|10.3
Work and documents|Support and work tracking|10.4 10.5
Work and documents|Vendor evaluation and budgeting|10.7 10.8
Work and documents|Open-source and program maintenance|10.9
AI and automation|Agent architecture and governance|11.1 11.2 11.3
AI and automation|Skill discovery and authoring|11.4 11.5
AI and automation|Tool and connector integration|11.6
AI and automation|Prompt, context, memory and routing|11.7
AI and automation|Process design and automation|11.8 11.9
AI and automation|Agent observability and evaluation|11.10
""".strip()

PURPOSES = """
Design and UX|Interaction, prototyping and visual design|layout|design|ui|interface|typography|prototype|illustration|animation|3d scene|web app screens
Discovery and product|Requirements and delivery planning|definition of done|backlog|requirements|product lifecycle|scope|specification|sprint|feature plan
Discovery and product|Research and discovery|research|competitor|competitive landscape|hypothesis|compare products|assumption|customer interviews
Work and documents|Technical writing and docs|proofread|writing|document|citation|summarize|knowledge base|wiki|markdown|content author|reading order
Work and documents|Meetings and communication|handover|handoff|meeting|decision log|speaker|status update|communications|transcript
Work and documents|Business records and administration remainder|register|invoice|pricing|employee|supplier|creditor|debtor|expense|payroll|inventory|accounting|balance sheet|asset management
Work and documents|Sales, promotion and publishing remainder|customer acquisition|market positioning|growth|brand|marketing|social post|publishing|storefront|sales|audience
AI and automation|Skill discovery and authoring|skills|skill package|skill router|skill selection|skill routing|skill metadata|skill guide|skill improve
AI and automation|Agent architecture and governance|agent|orchestrator|subagent|harness|session|authorization|tool call|context|prompt
AI and automation|Workflow engines and job automation|automate|automation|scheduling|workflow|repeatable workflow|orchestration|job runner
AI and automation|AI application workflows|ai model|inference|machine learning|generated image|text to speech|large language model|generation|vector
Architecture and data|API contracts and generation|http api|api|sdk|schema|rest|endpoint|contract|service interface
Architecture and data|Data pipelines and schema validation|data model|csv|dataset|analytics|data quality|ingestion|json|yaml|database|structured data
Testing and quality|Unit and integration testing|test|regression|validate|verification|fixture|lint|checker|audit|benchmark
Engineering|Feature delivery and refactoring|code|implement|scaffold|developer|programming|library|typescript|cli|framework|integrate|source tree|repository
Platform and operations|Deployment, rollback and platform work|deploy|hosting|cluster|server|runtime|network|platform|health check|container|setup
Security and privacy|Defensive review and threat modeling|security|hardening|risk assessment|data protection|secure|encryption|compliance
Other domains|Game and interactive entertainment remainder|game|levels|players|puzzle|interactive fiction
Other domains|Trading and blockchain remainder|trading|stock market|financial trading|crypto|wallet|investment|blockchain|token sale
Other domains|Health and personal services remainder|health|medical|fitness|travel|sports|nutrition|personal finance|consumer|real estate
""".strip()



EXTRA_PURPOSES = """
Scope checks|Defensive scope to verify|bug bounty|red team exercises|identify and exploit|jailbreak resistance
Other domains|Personal health and wellness remainder|health goal|personal wellness|rehabilitation|weight loss|weightloss|nutrition|sleep analyzer|tcm constitution|exercise analyzer|fitness tracker|health analyzer
Other domains|Sports and entertainment remainder|footballer|footval|match preview|sports analytics|rugby|stadium
Other domains|Persona and creative roleplay|persona ficticia|simula|inspirada|inspired persona|creative dialogue|roleplay|story bible|fiction writing
Other domains|Trading and blockchain remainder|token is safe|cashback|buy sell|stock market|wealth management|portfolio|nft|defi|paywall settlement|erc 721|blockchain|on chain
Work and documents|SEO and outreach remainder|anchor text|canonical url|featured snippet|hreflang|page title|url slug|search ranking|semrush|linkedin comment|twitter thread|social preview|word count|content length comparator
Work and documents|Media production remainder|after effects|lower thirds|talking head|media asset|motion piece|video editing|image studio|audio|soundtrack|yt dlp|youtube transcript
Work and documents|Business records and administration remainder|reconciliation|petty cash|accounting|retail prices|price sync|tax savings|salary|probation|purchase|negotiation|investment|legal research
Work and documents|Hiring and interview remainder|job search|interview coach|candidate shortlist|resume|job description|hiring plans|interview me
Work and documents|Professional development and training|mentoring|socratic mentoring|workshop|learning|training|knowledge transfer|training materials
Work and documents|Personal knowledge tools|notebook|wiki|book notes|reading notes|archive excerpts|bidirectional reading|study guide
Work and documents|Technical writing and docs|proofreading|proofreader|writing style|non programmers|edit text|draft reply|content detector|rewrite|explain a specific project change
Work and documents|Operations procedures and change control|change management|change request|cab approval|service request|itil|asset register|operational procedure
Discovery and product|Research and discovery|due diligence|primary datasets|alternatives|market signals|decision criteria|demand|switching costs|questionnaire|project discovery
Discovery and product|Requirements and delivery planning|acceptance criteria|agreed scope|grill me|work plan|scope change|testable increments|backlog|spec driven|before you build|plan session|accept session
Discovery and product|Reasoning, feasibility and root cause|continuous improvement|critical thinking|clarifying questions|ambiguity|calibration|deliberation|mental models|kaizen|anti deception
Design and UX|Interaction, prototyping and visual design|user facing|color palette|ui variant|user experience|3d scene|drag drop|screen flow|animate transitions|hover press|micro interaction|visual design|website design
Engineering|Git and GitHub|git branch|pull request|bot review|pr until|commit history|babysit pr
Engineering|Feature delivery and refactoring|clean code|code change|component rules|path rules|layer guard|implement spec|code generator|codebase implementation|code refactor
Engineering|Developer environments, devices and tooling|desktop artifact|appstream|flatpak|shell commands|flags|package management|version manager|local tool|cli install
Platform and operations|Networking, DNS and TLS|wireguard|dns records|private network|http server|ssh servers|network peer|tls handshake|ip geolocation|network diagnostics|http request
Platform and operations|Deployment, rollback and platform work|publish a website|publish a finished static site|live url|deploying services|hosting|container registries|remote container|infrastructure deployment
Platform and operations|Service reliability, incidents and telemetry|alert|monitoring|capacity|diagnosis|incident response|runtime evidence|service health|availability
Security and privacy|Privacy, compliance and release assurance|sanctions screening|adverse media|restricted data|privacy impact|data residency|security requirements|privacy controls|digital exposure
Testing and quality|Exploratory, risk and non-functional tests|lint and validate|machine verdict|verify agreed project checks|acceptance gate|quality gate|staged release|artifact audit|coverage audit
Architecture and data|Architecture design, documentation and quality attributes|architectural|domain driven design|bounded context|saga patterns|distributed transactions|service architecture|system integration
Architecture and data|Data pipelines and schema validation|functional patterns|numeric data|metadata|scientific data|mathematical problem|aggregate|rclone|storage backends|data source
AI and automation|Skill discovery and authoring|skills spec|redacta skill|skill smith|skill setup|create or improve a skill|skill md|pinned skill|skills audit
AI and automation|Agent architecture and governance|parallel agents|agent coordination|dispatching|agent kit|agent squad|team orchestrator|speaker assignment|agent pipeline
AI and automation|Models, retrieval and evaluation|sentence transformers|crossencoder|multimodal|qiskit|score eval|computed evaluation|model registry|ai credits|gpu credits|llm provider
AI and automation|AI media and voice tooling|ai talking head|voice ai|speaker voice|voice sample|voice first|ai interpretation|generative motion|fal ai
AI and automation|Workflow engines and job automation|process chain|workflow pattern|automation tool|scheduler|durable workflows|repeatable jobs|browser session|browser task
""".strip()


def normalize(text):
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


REVIEWED_TAGS = {
    "UI style presets": (r"/design-it/", "path"),
    "Rust-specific workflows": (r"^rust ", "skill"),
    "Git and GitHub operations": (r"\b(git|github|gh cli|pull request|pr review|commit message|gitflow|worktree)\b", "skill"),
    "API contracts and SDK tooling": (r"openapi|asyncapi|typespec|postman|graphql|grpc|protobuf", "skill"),
    "Monorepos and build tooling": (r"monorepo|turborepo|^nx\b|^bazel|^buck|^cmake|^gradle|^maven|^nuget|^npm\b|^pnpm\b|^cargo\b", "skill"),
    "Accessibility": (r"accessibility|a11y|screen reader|vpat|wcag", "skill"),
    "Service mesh": (r"istio|linkerd|envoy|service mesh", "skill"),
    "Workflow engines and job scheduling": (r"temporal|celery|sidekiq|cron|launchd|systemd|workflow orchestration", "skill"),
    "Diagram tools": (r"mermaid|plantuml|excalidraw|uml|c4 model|bpmn|diagram|graphviz", "skill"),
    "Oracle-to-PostgreSQL migration": (r"oracle.*postgres|postgres.*oracle", "skill"),
    "HTTP protocol checks": (r"^http\b", "skill"),
    "Legal and contract work": (r"\b(legal|attorney|lawyer|advogado|contract review|master agreement|nda)\b", "skill"),
    "Translation and localization": (r"\b(i18n|l10n|localization|internationalization|translation|translate|locale|multilingual)\b", "skill"),
    "Personal knowledge tools": (r"\b(obsidian|roam|logseq|onenote|evernote|notebooklm|second brain|zettelkasten|personal knowledge|readwise)\b", "skill"),
}


def prior_tags(row):
    return [label for label, (pattern, field) in REVIEWED_TAGS.items()
            if re.search(pattern, row["path"] if field == "path" else normalize(row["skill"]))]


def compile_rules(text):
    compiled = []
    for line in text.splitlines():
        family, group, *terms = line.split("|")
        pattern = re.compile(r"\b(?:" + "|".join(re.escape(word) for word in terms) + r")\b")
        compiled.append((family, group, pattern))
    return compiled


def workflow_mapping():
    out = {}
    for line in WORKFLOWS.splitlines():
        family, group, codes = line.split("|")
        for code in codes.split():
            out[code] = (family, group)
    return out


def locate(row, titles, workflows, purposes, extra_purposes):
    title = normalize(row["skill"])
    purpose = normalize(row["publisher_purpose"])
    if re.search(r"\b(?:identify and exploit|exploit [a-z ]+ vulnerabilities|bug bounty hunting|offensive penetration)\b", purpose) or re.search(r"\b(?:pentest|penetration test|bug bounty|red team)\b", title):
        return "Scope checks", "Defensive scope to verify", "Source description or title indicates scope review"
    if "/design-it/" in row["path"] and row["skill"] != "design-it":
        return "Design and UX", "UI style presets within design-it", "Package path"
    # Distinct tool-specific refinements before broader language or repo labels.
    if row["skill"] == "go":
        return "Engineering", "Other language and SDK specialists", "Exact Go skill name"
    for family, group, pattern in titles:
        match = pattern.search(title)
        if match:
            return family, group, f"Name matches {match[0]}"
    if row["capability"] in workflows:
        family, group = workflows[row["capability"]]
        return family, group, "Existing workflow tag"
    if row["skill"] == "quality-playbook":
        return "Testing and quality", "Exploratory, risk and non-functional tests", "Reviewed description"
    scored = []
    for i, (family, group, pattern) in enumerate(purposes):
        matches = set(pattern.findall(purpose))
        if matches:
            scored.append((-sum(len(m.split()) for m in matches), i, family, group))
    if scored:
        _, _, family, group = min(scored)
        return family, group, "Publisher description, provisional"
    extra_hits = []
    combined = title + " " + purpose
    for order, (family, group, pattern) in enumerate(extra_purposes):
        matches = set(pattern.findall(combined))
        if matches:
            extra_hits.append((-sum(len(match.split()) for match in matches), order, family, group))
    if extra_hits:
        _, _, family, group = min(extra_hits)
        return family, group, "Publisher description, provisional"
    if not row["publisher_purpose"].strip():
        return "Scope checks", "Missing a useful publisher description", "Inspect source first"
    return "Scope checks", "Purpose still needs source review", "Inspect source first"


def main():
    with (HERE / "SKILL_PROPOSED_CATALOG.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    titles = compile_rules(TITLES)
    specific = {
        "Oracle-to-PostgreSQL migration", "Apple HIG and native UI", "Translation and localization",
        "Google Workspace", "CI, delivery and GitOps", "App configuration and feature flags",
        "API contracts and generation", "Browser testing and test runners",
        "Hugging Face and Ollama", "OpenCode and OpenClaw",
    }
    titles.sort(key=lambda rule: rule[1] not in specific)
    workflows, purposes = workflow_mapping(), compile_rules(PURPOSES)
    extra_purposes = compile_rules(EXTRA_PURPOSES)
    overrides = {}
    source_review = HERE / "SKILL_GROUP_SOURCE_REVIEW.csv"
    if source_review.exists():
        with source_review.open(newline="") as handle:
            overrides = {row["catalog_key"]: row for row in csv.DictReader(handle)}
    buckets = defaultdict(list)
    review_labels = Counter()
    keys = set()
    for row in rows:
        key = row["catalog_key"]
        assert key not in keys
        keys.add(key)
        family, group, evidence = locate(row, titles, workflows, purposes, extra_purposes)
        if family == "Scope checks" and group == "Purpose still needs source review" and key in overrides:
            override = overrides[key]
            family, group, evidence = (override[field] for field in ("review_family", "review_group", "grouping_evidence"))
        tags = prior_tags(row)
        review_labels.update(tags)
        buckets[family, group].append(dict(
            review_family=family, review_group=group, grouping_evidence=evidence,
            skill=row["skill"], catalog_key=key, repository=row["repository"],
            existing_workflow=row["subcategory"], earlier_review_groups="; ".join(tags),
            publisher_purpose=row["publisher_purpose"],
            definition_url=row["definition_url"],
        ))
    result = [r for k in sorted(buckets) for r in sorted(buckets[k], key=lambda row: (row["skill"], row["catalog_key"]))]
    assert len(result) == len(rows)
    with (HERE / "SKILL_CATALOG_REVIEW_GROUPS.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(result[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(result)
    families = Counter(row["review_family"] for row in result)
    ordered = sorted(families.items(), key=lambda item: (-item[1], item[0]))
    markdown = [
        "# Proposed catalog review groups", "",
        f"Each of the **{len(result):,}** proposed entries has exactly one primary group for scope review.",
        "The [per-skill table](SKILL_CATALOG_REVIEW_GROUPS.csv) retains source links and the original workflow labels.",
        "Name and package matches take priority. Publisher-description assignments are provisional.", "",
        "| Review family | Entries |", "| --- | ---: |",
    ]
    markdown.extend(f"| {family} | {count:,} |" for family, count in ordered)
    markdown.append(f"| **Total** | **{len(result):,}** |")
    quote = chr(96)
    for family, _ in ordered:
        markdown.extend(["", f"## {family}", "", "| Review group | Entries | Examples |", "| --- | ---: | --- |"])
        groups = [(group, members) for (area, group), members in buckets.items() if area == family]
        for group, members in sorted(groups, key=lambda item: (-len(item[1]), item[0])):
            examples = ("—" if family == "Scope checks" else
                        ", ".join(f"{quote}{name}{quote}" for name in sorted({r["skill"] for r in members})[:3]))
            markdown.append(f"| {group} | {len(members):,} | {examples} |")
    markdown.extend(["", "## Earlier review groups", "",
                     "These overlapping labels preserve the narrower review list independently of the primary group.",
                     "", "| Saved review group | Entries |", "| --- | ---: |"])
    markdown.extend(f"| {group} | {count:,} |" for group, count in review_labels.items())
    (HERE / "SKILL_CATALOG_REVIEW_GROUPS.md").write_text("\n".join(markdown) + "\n")
    print(f"{len(result)} entries in {len(buckets)} groups")
    print(dict(families))
    print({group: len(members) for (family, group), members in buckets.items() if family == "Scope checks"})


if __name__ == "__main__":
    main()
