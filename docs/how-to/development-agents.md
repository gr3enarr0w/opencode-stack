# Delegate a scoped development task

Use a fresh, trusted Git checkout with the OpenCode V2 client configured for
`local-gateway/auto` through LiteLLM. Start a new standalone session in the
checkout root. Existing sessions may retain their selected agent. A trial
launcher that disables project config will not load these project roles.

## Work in a user-directed OpenCode session

For ordinary project work, open OpenCode in the intended checkout and select
`local-gateway/auto` through LiteLLM. Tell OpenCode what outcome you want,
which source and test paths it may change, and which checks it may run. Keep
other files out of scope. Review proposed changes and give corrections in the
same session. If the task needs more files or checks, approve the new scope
first; for the scoped roles below, replace the settings and start a new session.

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
(cd "$project" && opencode mini --standalone --agent stack-orchestrator)
```

Describe the desired behavior in the session. For example, ask to fix negative
inputs and add a regression. Inspect each proposed edit before choosing
**Allow once** or **Reject**. Avoid `--auto` and **Always allow** when you want
a decision on every change. Read access to the listed files is preapproved.
Other files remain out of scope. You can repeat `--edit`, `--test` and
`--check` for additional exact paths and approved commands. A test path
alone does not enable execution. The approved check types are described below.

Close the session and remove the project settings with the same flags before
changing the list of eligible files.

```sh
python3 gateway/install_development_agents.py remove --project "$project" --edit src/calculator.py --test tests/test_calculator.py
```

## Choose a project gateway alias

All four roles default to `local-gateway/auto`. To use another existing
LiteLLM alias for this project, add `--gateway-alias team-1` to preview,
installation and removal. Use the same value each time. The installer
accepts a single alias and preserves the gateway provider and permissions.
It does not provision a model or grant access. Confirm that the client lists
the alias, the scoped gateway key permits it and its policy suits the project.
A fixed alias can skip Auto tier selection. Leave the flag out for Auto.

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
project settings. Existing global definitions stay in place. Check global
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

After preview and installation, open `opencode` in the project and choose
`stack-orchestrator`. Ask it to delegate the change, have the tester run the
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
and untracked test. Snapshots check both turns for any other file changes.
Scripted upstream replies test the workflow. Hosted model behavior requires
separate evidence. Choosing additional eligible files still requires a
new session.

The reviewer can run the listed diff for that exact assigned file. Git needs
a commit for this comparison. Read untracked files directly and report any
missing baseline. The tester can run a listed Python script only when it is
an existing assigned test file. The generated permissions exclude that script
from edits. Other test files remain editable. The optional Git commands
`git diff --check` and `git diff --cached --check` cover whitespace across the
working tree and index respectively.

**Executing tests runs project code with your operating system permissions.**
Python isolated mode does not sandbox file, network or process access. Use a
disposable environment without credentials or sensitive files. Recheck scripts
before execution and after checkout changes. Leave Python commands out of
`checks` when you cannot trust the code. No role receives unrestricted shell,
MCP or merge permissions.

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
