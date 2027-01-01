# Delegate a scoped development task

## Default orchestrator

Fresh sessions open in Orchestrator unless you or the project selected another default.
The same lead handles intake, review and the final answer. General and Explore
use `local-gateway/auto` for delegated work unless you override their models.
Their native permissions still apply. Build and Plan remain available.

Ask a question for a brief answer, or request a plan to stop before implementation.
For changes, Orchestrator delegates coding and testing by default. It can run independent
assignments in parallel, review results, request corrections and check completed work
before resuming. Ask it to edit directly when you want it to handle a change itself.

Normal permissions and approvals apply either way. The Auto plugin withholds delegation
if it cannot confirm that Orchestrator and the native `general` worker have matching
permissions apart from questions. For file-level restrictions, use the optional
`stack-orchestrator` project roles below.

### Present material choices as native questions

The generated default Orchestrator uses the native `question` tool for unresolved material
choices with short distinct options plus free entry. It asks once, remembers answers across
resume, skips answers available from context and keeps routine choices direct without
converting arbitrary text into cards. Invocation depends on the model and this is system
guidance. Privileged operations keep native authorization. If the client cannot show a form,
ask briefly in plain text. Dismissal or denial leaves dependent actions pending. Native
questions pause the requesting turn and independent workers can continue. In verified OpenCode
TUI v2.6.7, use the down arrow then Enter for a listed option, or navigate to Type your own
answer, Enter, type, Enter. Generated profiles include this guidance, and upgrades preserve
explicit Orchestrator or project overrides.

### Configure and recover the lead

Check the running gateway's model roster with the scoped OpenCode inference
keys. In your private [provider profile](provider-profiles.md), list the
verified aliases in the top-level policy. `scoped_models` is the union for the
profile. For example, if the two existing deployments use their model names as
aliases, add this field.

```json
{
  "lead_policy": {
    "scoped_models": ["auto", "work", "gpt-6.2-sol", "gpt-6.3-astra"],
    "lead": "gpt-6.2-sol",
    "adviser": "gpt-6.3-astra",
    "separate_provider": true
  }
}
```

The roster is an offline declaration. It grants no access. Check the actual
account, allowance, tools, limits and fallback chain for each route. Use
GPT-6.2 Sol with medium effort for the lead and GPT-6.3 Astra for advice.
For a subscription profile, use existing `chatgpt/gpt-6.2-sol` and
`chatgpt/gpt-6.3-astra` deployments. Set `"effort": "medium"` on the
direct Sol route, declare its tools capability and supply verified limits
for each deployment. Leave the Auto tier aliases and global model unchanged.
When `lead` and `adviser` are omitted, the generator looks for unique
eligible destinations in the scoped roster. Without a lead policy, the
lead keeps the configured model.

With `"separate_provider": true`, one existing LiteLLM gateway still serves
both client providers at `http://127.0.0.1:4412/v1`, but the client splits
aliases and credentials:

- `local-gateway` keeps `auto` and `work` with `OPENCODE_GATEWAY_KEY` for Auto
  execution and delegated workers.
- `local-orchestrator` exposes only the selected lead and adviser aliases
  (Sol and Astra, or Sol alone without an eligible adviser) with
  `OPENCODE_ORCHESTRATOR_KEY`. Its gateway roster must expose exactly those
  aliases.

Create two independent scoped LiteLLM keys on that gateway. Scope
`OPENCODE_GATEWAY_KEY` to Auto execution (`auto` and `work`, plus any selected
gateway alias), and `OPENCODE_ORCHESTRATOR_KEY` to exactly the selected
lead/adviser aliases. Keep them in the environment or a private file, never in
JSON, profiles or logs. The generated client uses only
`{env:OPENCODE_GATEWAY_KEY}` and `{env:OPENCODE_ORCHESTRATOR_KEY}` references;
never substitute a master key or raw secret.

The generated client adds
`{"action": "provider.use", "resource": "local-orchestrator", "effect": "allow"}`
beside the existing `local-gateway` allow and wildcard deny. For an existing
policy list, migration appends that allow unless `local-orchestrator` is
explicitly denied or excluded by provider lists; those conflicts stop
preview/apply instead of widening access. Existing explicit model, agent,
plugin and native permission overrides remain intact. Review the preview and
resulting policies rather than removing a deny.

Install the entire `gateway/opencode/plugins/local-routing` directory,
including `adviser.ts`, under `plugins/` beside the generated client.
Upgrade the directory as a unit. If the client uses an absolute plugin
path, update that copy instead. The plugin sends advice only through
`http://127.0.0.1:4412/v1` using the captured lead credential (the scoped
gateway key in single-provider mode, `OPENCODE_ORCHESTRATOR_KEY` for
`local-orchestrator`). The gateway needs the module containing
`work_routing.task_meter` on its Python path.

Review the migration before applying it, keeping the prior working files:

```sh
python3 gateway/migrate_profile.py preview --profile "$generated/opencode.json"
python3 gateway/migrate_profile.py apply --profile "$generated/opencode.json"
```

With both scoped keys set, check the generated client against the running
service before activation:

```sh
python3 gateway/check_install.py --client "$generated/opencode.json"
```

This reads both scoped rosters without inference. It verifies the loopback
endpoint and key references, `provider.use`, worker `local-gateway/auto`
models, plugin lead/adviser options, gateway aliases, and the exact
`local-orchestrator` aliases. A missing alias, including a reachable
fallback, needs review before use. Check the plugin options after migration.
An existing plugin list or project override may retain different settings.

A parser failure with a known expected value goes back to the worker.
For conflicting evidence about double charging, the lead can send one
focused decision, constraints and verified facts to the adviser. Leave out
credentials, transcripts and unrelated project details. The adviser receives
no tools. The lead checks the cited facts and decides what to do under
existing permissions. Reuse the answer on resume unless the evidence changes.
If advice fails or lacks evidence, report the open decision. Stop on denial.

If a route is unavailable, keep the last working profile. Check key scope
and service availability before trying a new session. Never substitute a
master key or enable paid fallback. After a profile migration, use
`python3 gateway/migrate_profile.py rollback` to restore the saved client,
including its prior effective model choices, providers and policies. If the
file has since changed, review the differences before restoring it. Keep the
saved backup private. Restore the matching gateway configuration separately
if that changed. In a disposable project, confirm the effective lead and
worker models and
[check the actual deployments](../reference/verification.md#check-which-deployment-answered)
before resuming work. Hosted inference requires separate authorization.

## Native Build workflow

In a trusted checkout, choose `local-gateway/auto` and use OpenCode's built-in
`build` agent with `routingSignals` enabled in the `local-routing` plugin
options. No project role installation or agent flags are required. Routine
work stays direct. Requests such as "Fix addition and add a regression" make
the parent read-only for delegation when edit and subagent are available, and
native `general` workers carry out the work.

For coordinated Build sessions, give each worker a single path and describe
the expected final contents. After delivery, the coordinator requests a
fresh read-only review for each file. A declared dependency can proceed only
after the reviewer reads the assigned file and reports verification. Auto
checks that the file still matches that read when it binds dependent work.
A failed review can return a specific gap to the original worker for one
repair and a new review. Missing evidence or a second failure stops that
handoff. Inspect the result yourself before accepting it.

This check covers regular files up to 2 MiB. It rejects symlinks, hard links
and explicit partial reads. It cannot prove test execution, the absence of
other changes, or that a reviewer interpreted the file correctly. Treat
missing reviews and truncated output as unverified. Direct edits and
sessions with adaptive delivery disabled do not use this workflow.

Worker instructions guide scope. Native agent permissions apply independently.
For enforced file-level assignments, use the scoped roles below. To opt out,
set `"adaptiveDelivery": false` within the existing `local-routing` plugin
options. The plugin leaves native behavior unchanged if Build and General have
different permissions apart from questions, or if edit or delegation is
disabled. Existing sessions may retain their selected agent. Trial launchers
may disable project config. This does not remove installed roles.

## Inspect ordinary Auto permission scope without starting a session

From the OpenCode-stack checkout, run the read-only preflight against the
project directory:

```sh
python3 gateway/opencode/auto_scope.py --project "$project"
```

The JSON report checks whether inspected settings identify the ordinary Auto
target (`build` or `Orchestrator` with `local-gateway/auto`) and lists only
explicit configured permission rules. Resource paths and patterns are
redacted. Configured `deny` rules are identified as configuration denials, not
runtime user denials; `ask` rules require a runtime user decision and may be
allowed or denied. Runtime user denials remain `unknown` before launch.

The command reads configuration only. It does not prompt, open a form, write
profiles, change permissions, or start OpenCode. It does not resolve native
wildcard matching, source merge order or built-in defaults, and does not infer
grants from visible tools. Unreadable, JSONC, symlinked, conflicting or
otherwise unsupported configuration produces `unknown` rather than guessed
scope. When `OPENCODE_DISABLE_PROJECT_CONFIG` disables project configuration,
the report says so and does not read project configuration files.

Ordinary interactive OpenCode sessions for the `build` or `Orchestrator` agent
with `local-gateway/auto` are offered this scope by the stack CLI entrypoint
(`gateway/opencode/opencode_stack.py`) in the terminal before it executes
OpenCode. The entrypoint runs the read-only resolver and only offers when the
report is verified ordinary Auto with complete configured rules and enabled
project configuration. The offer lists only the pending or saved permission
rules reported by OpenCode, with redacted resources or patterns, effects, and
explicit unknowns. It states that it does not grant, change, or widen
permissions. Choose `use` to keep the scoped Auto workflow, or `keep-native` to
leave native behavior active for that session; neither choice changes settings
or permissions, and `keep-native` only disables Auto scoped delivery for that
session. The entrypoint marks an attached standalone session with the
non-secret `OPENCODE_STACK_INTERACTIVE_SCOPE` process flag and adds
`--standalone` when absent so the session does not share an OpenCode service
daemon. The plugin honors the explicit `keep-native` flag only in the isolated
standalone stdio serve process. Absent or unknown flags preserve prior
behavior. Run the entrypoint from the intended project directory, or set
`OPENCODE_STACK_OPENCODE_BINARY` to the real executable when it is not found in
the managed runtime or on `PATH`:

```sh
python3 -B /path/to/opencode-stack/gateway/opencode/opencode_stack.py
```

The default stack TUI uses the managed sandbox. For native TUI behavior with
trusted global commands, use `opencode-stack --native`. The Auto scope offer
applies to native project configuration after it has been explicitly trusted
for that launch. See [the terminal extension trust
workflow](../extension_trust.md#open-a-repository-with-trusted-profile-commands).

Headless commands such as `run`, `mini`, `serve`, `attach`, `web`, and `acp`,
non-terminal sessions, explicit `--agent` or `--model` choices, disabled or
unverifiable project configuration, unknown or incomplete configured
permissions, `adaptiveDelivery: false`, and non-ordinary Auto models or agents
skip the terminal offer. The offer never prints prompt content or raw
configuration. If the terminal reaches EOF before a valid choice, OpenCode
starts with existing behavior unchanged. Use the read-only preflight when you
want a JSON report before launch without a terminal offer.

## Work in a user-directed OpenCode session

For ordinary project work, open OpenCode in the intended checkout and select
`local-gateway/auto` through LiteLLM. Tell OpenCode what outcome you want,
which source and test paths it may change, and which checks it may run. Keep
other files out of scope. Review proposed changes and give corrections in the
same session. If the task needs more files or checks, approve the new scope
first. With the scoped roles below, you can add an installed source offer in the
same session. Anything outside the installed scope needs new settings and a new
session.

OpenCode through LiteLLM Auto makes the source and test changes. External
tools may coordinate, review, verify, or publish only when you direct them.
They do not make or finish the source or test edits in place of OpenCode.
Review and verification do not authorize publishing.

Before accepting the result, ask the session to return what changed, the
checks it ran and their outcomes, and anything it could not verify. Compare
that report with the checkout: inspect the Git status and diff, including
staged changes, and read any new untracked files. Confirm that the changes
match the report and stay within the approved scope. Only report a hosted
OpenCode task as complete when the hosted session returns results and the
actual files match them. A successful CLI exit, a model selection, or a
scripted regression is not evidence of hosted completion. If the results or
matching files are missing, report the work as unverified.

## Ask before edits in OpenCode Mini

Set `project` to the absolute path of a trusted disposable checkout.
From the OpenCode-stack repository, list the files the roles may read.
This example needs no assignment file.

```sh
python3 gateway/install_development_agents.py preview --project "$project" --edit src/calculator.py --test tests/test_calculator.py
python3 gateway/install_development_agents.py install --project "$project" --edit src/calculator.py --test tests/test_calculator.py
python3 gateway/install_development_agents.py start --project "$project" --edit src/calculator.py --test tests/test_calculator.py
```

Describe the desired behavior in the session. For example, ask to fix negative
inputs and add a regression. Inspect each proposed edit before choosing
**Allow once** or **Reject**. Avoid `--auto` and **Always allow** when you want
a decision on every change. Read access to files listed with `--edit` or
`--test` is preapproved. You can repeat `--edit`, `--test` and `--check` for
additional exact paths and approved commands. A test path alone does not enable
execution. The approved check types are described below.

To let the roles ask for access to source files without listing each path,
use `--offer-source-dir src` with `preview` and `install`. Repeat the option
for additional, non-overlapping project-relative directories. This is an
interactive option and cannot be combined with `--assignment`. Preview shows
which exact paths are offered; it does not grant access to the whole directory.

Each directory must contain at least one eligible file. An offered file must
be in the Git index and present as a regular file, without symlinks in its
path or hard links to the file. Eligible extensions are `.py`, `.js`, `.jsx`,
`.mjs`, `.cjs`, `.ts`, `.tsx`, `.mts`, and `.cts`. Paths with test, spec,
config, settings, conftest, setup, fixture (`fixtures`), or mock (`mocks`)
name markers are excluded. Untracked files and unresolved index entries are
not offered.

Launch Mini with `start` using the same flags as `install`. For example:

```sh
python3 gateway/install_development_agents.py start --project "$project" --offer-source-dir src
```

`start` checks the installed settings and offered file identities before
launching Mini in the checkout root. If the orchestrator needs an offered file,
it should ask you to add the exact path and wait. Reply in the same session with
the path you want to add. This updates the task, not the tool permissions:
Mini still prompts separately for reads and edits. Inspect the action and path,
then choose **Allow once** or **Reject**. On rejection, the role should stop and
report it. Offering a directory does not grant shell access to its files.
Files outside the installed scope remain unavailable: to add them, close the
session, remove the old settings, preview and install the new scope, then start
a fresh session.

For removal, reuse the installation flags, including every `--offer-source-dir`
and any `--gateway-alias`. For example, if you installed with only
`--offer-source-dir src`:

```sh
python3 gateway/install_development_agents.py remove --project "$project" --offer-source-dir src
```

Removal rechecks the offered set and removes the generated
`.opencode/opencode.json` and its `.opencode/development-source-offers.json`
snapshot only if they match. An edit to a pending file can invalidate its
snapshot, even when the path is still eligible. If a checked launch or
removal refuses changed offers, review the settings and snapshot before
manually removing and reinstalling them.

## Check installed scope in an existing project

To verify the installed project roles without writing settings or starting a
session, run the read-only check against the project directory:

```sh
python3 gateway/install_development_agents.py check --project "$project"
```

It reads `.opencode/opencode.json` and, when present,
`.opencode/development-source-offers.json`, and prints a JSON report. Exit status
0 means the settings are regular files, each role has the leading wildcard deny
with only its allowed exact paths, commands and delegated roles, reviewer and
orchestrator edits, shell workarounds, unapproved child launches and MCP grants
are denied, assigned path components are still single regular non-linked files,
and any source-offer snapshot still matches the current offered file identities.
Exit status 1 reports scope failures in the JSON report; exit status 2 reports
an invalid project argument or unsupported invocation. The check does not
change permissions, inspect global or ancestor configuration, run commands,
prompt for approval, or establish hosted model behavior. A changed assigned
developer file can be a legitimate edit; the check verifies its path identity
rather than comparing its content.

### Acceptance evidence and limits

Local fixtures verify per-role MCP denial with an enabled loopback MCP server
and a merged configuration that allows the MCP tool, broad permissions and
actions outside the project roles. A separate control session using the same
merged configuration reaches that tool, while the scoped roles and their native
children do not expose or call it. Native fixtures also cover reviewer and
orchestrator write denial, developer shell and delegation denial, tester command
restrictions, sibling and external path denial, and denied child launches.
Installation and the read-only check detect post-install symlink and hard-link
substitution of assigned files, their parent directories and pending source
offer files; the source-offer snapshot also detects content changes.

The check is a declaration and filesystem preflight. It does not inspect global
or ancestor settings, merge order, plugins or MCP server definitions, and it
cannot predict arbitrary future runtime behavior. New paths outside the
installed scope still require updated settings and a new session.

Hosted Auto controls completed four checks twice on disposable copies of the
main branch with an added calculator fixture. A final read-only check on a copy
of an existing checkout accepted the installed roles, rejected a substituted
symlink, and allowed clean removal after the original path was restored. This
used disposable copies, not a live user checkout. Scripted checks and a zero CLI
exit status do not establish hosted task completion; inspect the actual files
and Git diff, including untracked files.

## Choose a project gateway alias

All four roles default to `local-gateway/auto`. To use another existing
LiteLLM alias for this project, add `--gateway-alias team-1` to preview,
installation and removal. Use the same value each time. The installer
accepts a single alias and preserves the gateway provider and permissions.
It does not provision a model or grant access. Confirm that the client lists
the alias, the scoped gateway key permits it and its policy suits the project.
A fixed alias can skip Auto tier selection. Leave the flag out for Auto.
With `--direct`, `--gateway-alias` applies to the four delegation roles;
`stack-delivery` keeps inheriting the session's chosen model.

## Preapprove files and checks using JSON

Keep an assignment file outside the checkout. Use exact relative paths.
Each role reads only the assigned paths through the file tools. Choose only
files you are comfortable sharing with the selected model.

```json
{
  "developer_files": ["src/calculator.py"],
  "test_files": ["tests/test_calculator.py"],
  "checks": ["git diff --check"]
}
```

From the OpenCode-stack repository, set `project` and `assignment` to absolute
paths, then inspect the generated permissions before installing.

```sh
python3 gateway/install_development_agents.py preview --project "$project" --assignment "$assignment"
python3 gateway/install_development_agents.py install --project "$project" --assignment "$assignment"
(cd "$project" && opencode run --standalone --agent stack-orchestrator --model local-gateway/auto "Delegate the assigned change, request review and report any work left unverified.")
```

The installer writes only `.opencode/opencode.json` and refuses conflicting
project settings. The generated settings add `stack-orchestrator` as a primary
agent with `stack-developer`, `stack-tester` and `stack-reviewer` as scoped
subagents, and set `default_agent` to `stack-orchestrator`. The regular
OpenCode 2.6.7 TUI may ignore `default_agent`: press Shift+Tab to select
`Stack-Orchestrator` before starting work, and do not assume a new TUI session
selects it automatically. `--direct` and `--adaptive` configure their own
defaults as described below. Earlier regular installations without
`default_agent` whose settings otherwise match remain valid: repeated install
and `start` leave the file byte-exact, and `remove` accepts it. Any other drift
or an explicit different `default_agent` is refused and left untouched.
Existing global definitions stay in place. Check global
and ancestor settings, plugins and project trust before use. Use an isolated
home if settings conflict. Inspect the effective tools and the actual Git
changes, including untracked files. A successful CLI exit alone cannot prove
an assignment succeeded.

| Agent | Intended access |
| --- | --- |
| stack-orchestrator | Read assigned files and launch only the other three roles |
| stack-developer | Edit the developer files |
| stack-reviewer | Read assigned files and inspect approved tracked diffs |
| stack-tester | Edit assigned tests and run approved checks |

## Run a direct scoped primary

Add `--direct` to `preview`, `install` and `remove` to make `stack-delivery`
the project `default_agent` instead of `stack-orchestrator`. The other
installed roles remain in the generated settings and stay explicitly
selectable; only the default changes.
`stack-delivery` inherits the chosen client model (it has no fixed model) and
has no delegation permissions. It can read assigned developer and test files,
edits only assigned developer files, cannot edit tests, and cannot run
commands or checks. Use either an approved `--assignment` file or interactive
`--edit`, `--test` and `--check` flags, not both.

```sh
python3 gateway/install_development_agents.py preview --project "$project" --direct --assignment "$assignment"
python3 gateway/install_development_agents.py install --project "$project" --direct --assignment "$assignment"
(cd "$project" && opencode)
```

With `--assignment`, reads of assigned developer and test files and edits of
assigned developer files are preapproved. With interactive flags, reads listed
with `--edit` or `--test` are preapproved; each edit of an `--edit` file prompts
for approval before it is applied (choose **Allow once**, not **Always allow**,
and stop after a rejection). Files listed with `--test` stay read-only, and a
`--check` command is not executable by `stack-delivery`.

Installation reports the effective scope, including editable developer paths
(preapproved or prompt before each edit per mode), read-only test paths,
commands not permitted and no delegation. Preview prints the exact permissions;
after installation, inspect `.opencode/opencode.json` for `default_agent` and
`agents["stack-delivery"].permissions`. The generated settings set
`default_agent` to `stack-delivery`; if the TUI ignores that setting, press
Shift+Tab to select `Stack-Delivery`, or pass `--agent stack-delivery` to CLI
runs. The installer refuses conflicting
project settings or changed generated bytes, preserving foreign config and
drift. To disable it, remove the generated settings with the same flags:

```sh
python3 gateway/install_development_agents.py remove --project "$project" --direct --assignment "$assignment"
```

For interactive scope, replace `--assignment "$assignment"` with flags such as
`--edit src/calculator.py --test tests/test_calculator.py` on preview, install
and remove.

## Run checks and review inside OpenCode

The default Git checks cover whitespace only. For a trusted disposable project
with an existing standalone Python regression script, use this assignment to
enable additional commands. Inspect the script and the code it executes first.

```json
{
  "developer_files": ["src/calculator.py"],
  "test_files": ["tests/test_calculator.py", "tests/check.py"],
  "checks": [
    "git diff --no-ext-diff --no-textconv HEAD -- src/calculator.py",
    "python3 -I -B tests/check.py"
  ]
}
```

After preview and installation, open `opencode` in the project. In the regular
OpenCode 2.6.7 TUI, press Shift+Tab to select `Stack-Orchestrator` (the TUI may
ignore `default_agent`, and existing sessions may keep another agent). Ask it to delegate the change, have the tester run the
approved check, request independent review, and show the results before
continuing. Give corrections in the same session. For a test-first change, ask the tester
to add a failing case and stop before editing production code. Inspect the
failure, then ask for a fix, a rerun and a review. In the CLI, use
`opencode run --standalone --continue --agent stack-orchestrator` with the
follow-up prompt in the same isolated checkout and home. Continue only if
the intended conversation is the most recent session there.

The regression uses a disposable calculator project. The tester creates
a JSON test vector and runs an approved script. The script parses the
calculator without executing generated code. The first turn must report
failure and leave the source untouched. The second must keep the same
session ID, fix the source, pass the test and inspect the tracked diff
and untracked test. Both runs verify that the runner sees neither the disposable
fixture gateway key nor an unrelated dummy secret. Snapshots check both turns
for any other file changes. Scripted upstream replies test the workflow.
The separate Mini regression checks that the session asks for the exact
source path, accepts a scope update in the same conversation, and still
prompts for a read and an edit. It exercises both **Allow once** and
**Reject** and checks the target and decoy files on disk. These scripted
checks do not establish hosted model behavior.

The reviewer can run the listed diff for that exact assigned file. Git needs
a commit for this comparison. Read untracked files directly and report any
missing baseline. The tester can run a listed Python script only when it is
an existing assigned test file. The generated permissions exclude that script
from edits. Other test files remain editable. The optional Git commands
`git diff --check` and `git diff --cached --check` cover whitespace across the
working tree and index respectively.

Keep using the short check strings above in `checks` or `--check`. For Python
checks and reviewer diffs, preview shows the exact command the role may run:
`/usr/bin/env -i` clears the inherited environment, sets a fixed `PATH` and
locale, and invokes `/usr/bin/python3` or `/usr/bin/git`. Reviewer diffs also
skip system and global Git config. The short Python and reviewer commands are
not shell permissions. The two whitespace checks are unchanged. If you
installed roles with the old command permissions, close the session and
review and remove the old generated settings before reinstalling. The updated
installer will not overwrite them or remove a file that differs from its preview.

**Executing tests runs project code with your operating system permissions.**
Clearing the command's environment and using Python isolated mode do not
sandbox file, network or process access. Use a disposable environment without
credentials or sensitive files. Recheck scripts before execution and after
checkout changes. Leave Python commands out of `checks` when you cannot trust
the code. No role receives unrestricted shell, MCP or merge permissions.

To change scope, remove the generated settings using the original assignment,
then preview the replacement. Removal stops if the generated bytes differ.
Review manual changes before recovery. The command leaves other files and the
directory in place.

```sh
python3 gateway/install_development_agents.py remove --project "$project" --assignment "$assignment"
```

Run `./test.sh --cli` from OpenCode-stack to exercise the four roles in fresh
repositories with a disposable gateway. The regression uses scripted upstream
responses. Live worker capability must be verified separately.

### Reassess a scoped Auto assignment

Run the dispatcher from the repository root against an approved checkout.

```sh
python3 gateway/opencode/dispatch.py 'Update the limit in limit.py to 7' --project /path/to/checkout --approved limit.py
```

The command uses the configured Auto gateway unless you explicitly supply a gateway alias. It asks for an operator verdict before releasing dependent work. The ordinary chat plugin has its own native worker lifecycle.

Planner and assignment prompts serialize their response schema, sorted paths and other stable fields in a fixed order, with the changing objective last for planning. Assignment prompts keep `reads` and `writes` first and sort the remaining keys, so equivalent assignment data produces the same prompt bytes. This keeps the reusable prefix stable without assuming a provider cache hit; reported cache reads and writes still depend on the deployment.

When a worker reports a structured interaction, competing requirement, scope change, resolved dependency, worker blocker or contradiction with evidence, the dispatcher asks a read-only planner about that assignment. The planner receives the original objective and approved paths. The event kind and reason determine a provider-neutral planning hint: a resolved dependency asks for `SIMPLE` prerequisite checking, a scope change or worker blocker asks for `MEDIUM` routine local planning, a new interaction asks for `COMPLEX` investigation and competing requirements ask for `REASONING` design review; a contradiction reassesses without a new tier hint. The reassess action retains its trigger, reason and evidence so the tier change is auditable. Actual tier and model selection remains with the gateway. A decision and its evidence return to a fresh delivery turn for the same assignment after the dependency check, stepping planning back down to ordinary Auto routing; a later event can escalate again. Repeated evidence for a question, missing evidence, a second reopening of the same question or more than three blocker rounds stop dispatch. Ordinary reports and tool activity do not trigger planning.

### Verify the final files

The scoped dispatcher separates the planner's prior observations in `evidence` from required final outcomes in `criteria`. The expected result is always checked. Each assignment gets an independent, read-only verification turn through the selected gateway alias. It must read every assigned file and return one observation for every outcome. The operator sees those observations before deciding whether to type `accepted`.

The dispatcher binds review to the approved file list and worktree contents, including untracked files and permissions. It recomputes the revision after review and again after operator input. A failed outcome on an editable assignment allows one scoped repair and a new review. A denial, stale revision, incomplete review, operator rejection or repeated failure stops dependent work. The worker gets no additional file or command permissions. No approval publishes changes.

This path verifies file evidence only. A reviewer cannot infer that a command passed from a test file. If a required outcome cannot be verified by reading the assigned files, the reviewer must withhold approval. An operator still needs to evaluate the observations for correctness.
