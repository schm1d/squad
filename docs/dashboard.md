# Squad operations dashboard

Use [Paperclip](https://github.com/paperclipai/paperclip) to manage a local Squad project.
Squad starts the published Paperclip server and web UI, links each company to its own
organization and provisions the roster as process agents. The process adapter calls
Squad's existing workers. The command keeps the two stores in sync while it runs.

## Use with Squad Floor

Open Squad Floor for the same project. **Team** in Floor and the **Squad Floor** card in Paperclip show live calls and open tasks. Select an issue to open it. A mirrored CLI task stays under its original worker even when the Paperclip board holds the review.

Choose **Skills → Sync skills** in Floor to publish the shared guides. For a company linked to this project, workers can consult `.squad/floor-skills/<company-id>/INDEX.tsv`. A worker with prompt space gets the index and up to three matching guide paths. Mention a skill such as `$frontend-design` to prioritize it. File access still depends on the selected engine and its permissions. Missing catalogs leave the normal worker prompt unchanged.

## Start

Install Squad from this checkout. The optional dashboard installer also needs npm
and a few GB of free space. On a trusted macOS or Linux machine with x64 or arm64,
run the following in your project.

```sh
squad dashboard --install
```

On subsequent launches use `squad dashboard`. The browser opens the project URL
on [port 3100](http://127.0.0.1:3100). Use `--no-open` for a terminal-only launch,
`--port 3101` for a different port, or `--root /path/to/project` for an explicit
workspace. The first launch can take a minute for database migrations.

Keep that terminal open. Ctrl+C stops the supervisor and Paperclip. To check the
process IDs and open the same board from another terminal, run the following.

```sh
squad dashboard --status
squad dashboard
```

The first launch creates a private, git-ignored `.squad/` directory when missing.
For existing workspaces, check that `.squad/` is already excluded from version
control. Squad preserves existing rosters. An empty single-company workspace
uses the installed engines for the roles in `.squad/config.json` unless you
specify `--no-discover`. The default team has Claude as lead, Codex on
implementation, Grok on research and Agy on verification. Availability checks
detect installed commands. Sign into each CLI in your normal user account.

## Operate the team

- Open **Agents** for the reporting tree and individual run histories. Change
  title, reporting lines, budgets and scheduling in Paperclip. New agents
  registered through `squad agent` appear on the next sync. New Paperclip-native
  hires run with their own adapters. Their configuration stays in Paperclip.
- **Chat** opens a direct conversation. Each human message has its own
  deduplicated Squad turn with up to six prior messages. Only text is forwarded.
  Existing Squad Floor chats and other terminal histories stay separate.
- Choose **New task**, select the linked project and an agent, then set **Todo**.
  Assignment triggers a worker. The linked issue supplies the project, goal
  and discussion context. Dependencies must be ready before a claim. The
  adapter runs a fresh read-only Squad call. File edits still require the
  existing explicit Squad write workflow. Use only trusted local engine configs.
- Inspect the handoff and artifact before moving **In Review** to **Done**.
  Squad accepts the result only after verifying a human status change. All
  child tasks must be accepted first. A webhook or agent marking its own work
  done cannot supply the human review. Check `squad tasks` if states disagree.
- Use **Routines** for recurring assignments. Human-created routines can
  generate work. Idle heartbeats have no issue to claim and make no model call.
  No schedules are created automatically. Agent-authored issues cannot open
  new spending envelopes. Existing Squad delegation still uses parent missions.
- The dashboard also shows existing CLI tasks. These cards use board ownership
  to avoid scheduling the same work twice. Run the existing CLI workers for
  those tasks. Unassigned work stays local when the workspace has several
  companies and no clear owner. Private Squad chats are excluded from this sync.

A retry of the same dashboard assignment returns its existing handoff. After a
failure inspect the local artifact and any side effects first. For a bounded
retry use `squad review TASK_ID --retry --note "reason"` and return the issue to
Todo with its original agent. For a different scope or agent, create a new task.
Stopping an external process can leave an outstanding lease until expiry.

## Usage and spending

Squad reserves tokens before work starts. The defaults in `.squad/config.json`
are 12,000 tokens per step, 60,000 per mission and 2,000 for output. A CLI may
only expose estimates from visible text. Squad charges the reservation for
unknown usage. Paperclip receives available input and output counts and marks
unpriced usage accordingly. A zero spend display does not establish zero cost.

For cost estimates, merge your actual rates into the relevant engine settings.
The following example uses illustrative integer cents per million tokens.

```json
{
  "engines": {
    "codex": {
      "dashboard_cents_per_million": { "input": 100, "output": 300 }
    }
  }
}
```

These estimates exclude hidden provider tokens, cache discounts and subscriptions.
Set company, project and agent budget policies in Paperclip. Unpriced usage cannot
consume a dollar budget reliably. Keep the independent Squad token limits in place.

## Storage and scope

The installer uses Paperclip 2026.1214.0 and Node 24.24.0 in
`~/.local/share/squad/dashboard/`. It disables general npm lifecycle scripts and
runs the embedded PostgreSQL library link setup. Each project path maps to a
separate `workspaces/<hash>/` containing the Paperclip database, secrets,
backups, logs and instance settings. Preserve both that directory and the
project's `.squad/` before moving or restoring a workspace.

The app runs on loopback in trusted local mode. Local programs can access the
board and start processes. Keep the port private. Agent requests use scoped
run credentials, and the bridge removes Paperclip environment variables
before launching a model. CLI sessions use the local account. The supervisor
does not inherit arbitrary shell secrets. Configure extra credentials through
the relevant provider's local login or Paperclip secret bindings.

This integrates the upstream application. Features specific to a native
Paperclip harness, cloud services, separate credentials or plugins still need
their own setup. Squad's process agents use Squad's engine selection, execution
policy, tools and quality checks. The adapter does not import arbitrary
Paperclip runtime settings or remote files into the project.

## Verify

Run the ordinary Python suite with `python -m unittest discover -s tests`.
After installing the runtime, the optional integration test starts a disposable
loopback instance and runs a local fixture with no model account.

```sh
SQUAD_TEST_PAPERCLIP=1 python -m unittest discover -s tests -p test_dashboard.py
```
