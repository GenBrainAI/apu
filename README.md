# APU, Agentic Processing Unit

APU declares an agent type in one `agent.yaml` (its repos, MCP servers, context, files, harness and model), validates it, caches what it names, and starts an agent from it, locally first and then in the cloud. It includes [APUQ](https://github.com/GenBrainAI/apuq), the work queue it takes goals from: APUQ is a pinned git dependency, so one install brings both (`apu` and `apuq` on PATH). APUQ keeps its own repo and can still be installed alone. Besides that, only the harness CLI it runs is needed (Claude Code by default).

```
pip install git+https://github.com/GenBrainAI/apu.git@v0.1.0   # also installs apuq
apu --version   # check the install: prints the version, e.g. 0.1.0
```

Install it from this address, not by name: an unrelated package named `apu` exists on PyPI.
On a Mac, the [Quickstart on a Mac](#quickstart-on-a-mac) goes through a first job step by step.

### Worker queues and trust

For now, a worker agent runs as your user. Anything that can write to its queue
can reach your owner token, so give only trusted writers access. The launcher
keeps the owner token and its path out of the worker's environment and command
line. Confining the harness is planned next.

### First job, step by step

Summaries of the latest release of a few libraries listed in `libs.csv`, two local workers, one row per library back.
`--harness echo` answers with the prompt, so this runs with no model login; leave it out to use Claude Code.
Every line exits 0 (`tests/test_readme_journey.py` runs this block line by line).

Without an OS keychain, as on many Linux servers and in containers, first name a private file for the owner
token. `apu server start` creates it:
`export APU_TOKEN_FILE="$HOME/.apu-owner.token"`.

<!-- journey -->
```sh
printf 'name\nhttpx\nrich\nclick\n' > libs.csv
apu init release-notes --repo https://github.com/encode/httpx --harness echo
apu run --prompt "summarize the latest release of httpx"
apu server start --detach
apu queue create notes
apu add notes --from libs.csv --template "Summarize the latest release of {name}" --acceptance checks.yaml
apu worker start --queue notes --count 2 --detach
apu watch notes --until-done
apu export notes > results.csv
apu worker stop
apu server stop
```

### Back up before upgrading

APUQ 1.1.0 performs a one-way SQLite migration on the first writable open.
From 1.0.0 it adds seven columns to `goals` (`result`, `claim_generation`,
`conversation`, `context_revision`, `instructions`, `context_refs`,
`continuation_depth`); the full list is in the `_migrate_*` methods of APUQ's
`apuq/store.py`. Older 0.1.0 and 1.0.0 builds cannot read the migrated
store. Stop APUQ and all workers/processes that open this store before upgrading;
keep them stopped until the backup finishes successfully and the upgrade is ready.

Run from the directory containing your existing `apuq.db` (replace that name
with your configured database filename). Choose a new backup filename if
`apuq-pre-1.1.0.db` already exists; the command refuses to overwrite it.

macOS / Linux (Python 3):

```sh
python3 -c "import sqlite3, sys; from pathlib import Path; source = sqlite3.connect(Path('apuq.db').resolve().as_uri() + '?mode=ro', uri=True); target = Path('apuq-pre-1.1.0.db'); target.touch(exist_ok=False); destination = None; sys.excepthook = lambda *error: (destination.close() if destination is not None else None, target.unlink(), sys.__excepthook__(*error)); destination = sqlite3.connect(target); source.backup(destination); destination.close(); source.close()"
```

Windows PowerShell (Python 3 launcher):

```powershell
py -3 -c "import sqlite3, sys; from pathlib import Path; source = sqlite3.connect(Path('apuq.db').resolve().as_uri() + '?mode=ro', uri=True); target = Path('apuq-pre-1.1.0.db'); target.touch(exist_ok=False); destination = None; sys.excepthook = lambda *error: (destination.close() if destination is not None else None, target.unlink(), sys.__excepthook__(*error)); destination = sqlite3.connect(target); source.backup(destination); destination.close(); source.close()"
```

These commands use SQLite's backup API, including committed WAL contents;
do not copy only the database file while writes may be active. A missing source
is refused without creating a new store, and a failed backup removes the backup
file it created. On Windows, a store on a UNC path (`\\server\share\...`) is
refused: map the share to a drive letter, or copy the stopped store (with any
`-wal` file) to a local folder first, and run the command there. Proceed only
after the command exits successfully; retain the backup separately from the
working store. If the command fails, do not upgrade: resolve the error and retry with a new backup filename.
To go back, stop all store users and restore the pre-upgrade backup into a fresh
directory, then configure the older version to use that restored file. Do not
open the migrated database with the older version or mix its WAL/SHM sidecars
with the restored file. Changes made after the backup are absent from it.

## Quickstart on a Mac

This path runs one goal end to end on one Mac. You start a local queue server, create a queue,
add a goal, let a worker answer it with Claude Code, and read the answer. The `server`, `queue`,
`goal` and `worker` commands print `error:`, `because:` and (when there is one) `try:` lines on
stderr when they refuse, and exit with one of these codes:

| exit | meaning |
|---|---|
| 0 | done |
| 1 | the command ran and the answer is no (a goal not answered, a check that failed) |
| 2 | the command line or an input file is invalid |
| 3 | a named thing does not exist |
| 4 | identity or rights: no token, a refused token file, or a missing right |
| 5 | the state forbids it (already running, already exists, a claim conflict) |
| 6 | a harness usage limit; retry after the time given |
| 7 | no server answers (not started, crashed, or unreachable) |
| 130 | interrupted (Ctrl-C) |

`apu help exit-codes` prints the same table, and `apu help` lists the help topics; `exit-codes`
is the only one. There is no `agent.yaml` topic: `apu help agent-yaml` exits 2 (`error: unknown
help topic`, `try: apu help`), and the reference for that file is the [agent.yaml](#agentyaml) section below.

**Trust.** For now, a worker agent runs as your user. Anything that can write to its queue can
reach your owner token, so give only trusted writers access to your queues.

### 1. Install

You need Python 3.13 or later (the worker needs `os.waitid`, which macOS Python has only from
3.13), git, and [Claude Code](https://claude.com/claude-code) installed and logged in (`claude` on PATH).

```sh
python3.13 -m venv ~/apu-venv
source ~/apu-venv/bin/activate
python -m pip install git+https://github.com/GenBrainAI/apu.git@v0.1.0
apu --version        # prints 0.1.0
```

### 2. Start the server

```sh
apu server start --detach
```

It starts the APUQ server on `127.0.0.1:8787` in the background and prints, on stdout:

```
url: http://127.0.0.1:8787
pid: <pid>
version: 1.3.0
identity: owner
```

The first start creates your owner token and keeps it in the macOS Keychain (the entry is named
`apuq local/<state dir>/owner`); the token is never printed. The server's state (its database,
log and records) is in `~/.local/share/apuq/local` (set `APUQ_HOME` to move it).

- Already running: it says `an APUQ server is already running`, prints the status on stderr and exits 0.
- Port in use: exit 5, `because: port 8787 is in use`, and a `try:` line with the next port
  (`--port N` picks another).
- Keychain refused (for example locked, over SSH): exit 4, `error: the keychain refused`,
  `try: unlock the keychain, or set APU_TOKEN_FILE to a 0600 file`. `APU_TOKEN_FILE` names a file
  that `server start` creates with mode 0600, or an existing one you own with mode 0600; set it the
  same way for every later command. Never put a token on a command line.

Check it at any time:

```sh
apu server status    # the same four lines, exit 0
```

With no server running, `status` exits 7: `error: no APUQ server answers`,
`because: no APUQ server is running`, `try: apu server start`.

### 3. Create a project and a queue

```sh
mkdir my-agent && cd my-agent
apu init --repo https://github.com/<org>/<repo>.git    # Created agent.yaml, TASK.md, checks.yaml
apu validate                                           # OK my-agent
apu queue create demo                                  # created queue demo with protocol goals
apu queue list
```

`apu init` writes the three files with the `claude-code` harness and refuses to replace any of
them (`agent.yaml: already exists`, exit 5). Without a terminal, `--repo` is required (exit 2).
The full form is `apu init [NAME] --repo URL [--harness NAME]`. `NAME` is only the agent's `name`
in `agent.yaml` (default: the current directory's name); `apu init` always writes into the
current directory and creates no directory, so `apu init stocks --repo URL` run in `my-agent/`
writes an agent named `stocks` into `my-agent/`. To get a `stocks/` directory, `mkdir stocks && cd
stocks` first, as above.
`apu validate` with no FILE reads `./agent.yaml`. The `--repo` URL is written into `agent.yaml`
as it is, so give one that carries no credential: nothing before an `@` in the host part (neither
`user:token@` nor a bare `token@`) and no token in the query;
authenticate to the repository through git's own credential helper instead.

`apu queue create` makes a queue you own; the protocol is `goals` unless you give
`--protocol conversation`. Use `goals` here: `apu add` refuses a `conversation` queue (exit 2,
`because: queue Q uses protocol conversation; add a turn with conversation say, or start a new one with conversation start Q TEXT`; see step 8). Creating a queue that already exists exits 5; add `--if-not-exists` to
get exit 0 when you already own it with the same protocol. `apu queue list` prints a table with the
columns `name`, `owner`, `protocol` and `my_rights` (`-q` prints the names only; no queues prints
`no queues` on stderr).

### 4. Add your first goal

```sh
apu add demo "Name every repository in your workspace." --acceptance checks.yaml
```

On stdout it prints the new goal's ref, a tab and its text (the ref is `<queue>:<number>`, here
`demo:1`); on stderr, `added 1 goals to demo`. `-q` prints the ref only. `apu add` is short for
`apu goal add`. `--acceptance FILE` is required: a YAML list of checks, at least one with
`known_negative: true`. The `checks.yaml` that `apu init` wrote is one. Without it the goal is
refused (`error: goal input is invalid`, `because: --acceptance FILE is required`, exit 2) and
nothing is added. `apu goal list demo` shows each goal's `ref`, `state` and `goal`.

To add many goals at once, give a CSV file with a header row (or JSON Lines, one object of string
values per line) and a template that names its columns in braces:

```sh
printf 'ticker\nAAPL\nMSFT\nGOOG\n' > tickers.csv
apu add demo --from tickers.csv --template "Run TASK.md for {ticker}" --acceptance checks.yaml
```

It adds one goal per row in one batch, all of them or none, and prints each ref, a tab and its
text (`demo:2`, `Run TASK.md for AAPL`, and so on).
Each goal keeps its row as its source columns, which `apu export` prints (step 6).
`{{` and `}}` are literal braces; `--from -` reads stdin. Every input refusal is checked before any request is sent, exits 2 with `error: goal input is invalid`, and adds nothing
(`apu goal list demo` shows the same count as before). A queue whose protocol is not `goals` is
refused after one lookup of the queue, and nothing is added either. The `because:` line says
which; for example:

- a column the file does not have: `template names {name}; the input has columns ticker`;
- a cell that is empty: `row 1 column ticker is empty or missing`;
- a malformed placeholder: `invalid template placeholder {ticker`;
- a file that is not valid CSV: `invalid CSV input`; duplicate or empty column names: `CSV needs
  non-empty unique column names`; only a header: `input has no data rows`; more than 1000 rows: `goal
  add sends at most 1000 goals in one all-or-none batch (got N)`, `try: split FILE`;
- a JSON Lines line that is not one object of string values: `JSONL line N must be an object of
  string values`;
- a row whose filled-in text is empty: `row N: goal text is empty`; a row over the source limits
  (64 columns, 16 KiB): `row N: source requires at most 64 string keys and string values` or
  `row N: source exceeds 16 KiB`;
- a file that cannot be read: `cannot read UTF-8 input FILE`;
- `--from` without `--template`, or the reverse: `--from requires --template` / `--template
  requires --from`; both TEXT and `--from`: `use TEXT or --from, not both`.

Do not name a column `ref`, `state` or `answer`: `goal add` accepts it, but `apu export`
(step 6) refuses the whole queue (exit 2, `error: source columns collide
with export fields`, `because: rename source columns ref, state or answer before export`).

### 5. Start a worker

```sh
apu worker start --queue demo --detach    # prints the worker's name: demo-w1
apu worker list                           # identity, queue, state, role, goal
```

The worker reads `./agent.yaml` (`--agent FILE` for another), gets its own queue credential (the
owner token stays out of its environment and command line), claims goals one at a time and answers
each through Claude Code. `--count N` starts N workers. On a Python older than 3.13 it refuses
before claiming anything: `error: the worker was not started`, `because: apu work on macOS needs
Python 3.13 or later (os.waitid); this is 3.12.x` (exit 2).

### 6. Watch for the answer

The APUQ that APU pins (1.3.0) has every command in this step: `apu watch`,
`apu goal logs`, `apu result` and `apu export`.

```sh
apu watch demo --until-done
```

It prints a line per goal change, `<ref> <state>` (`demo:1 in_progress demo-w1`, then
`demo:1 answered`, or `demo:1 done`), followed by the last 10 lines of each answer (`--lines N`; `--save DIR` writes
each answer to a new file, `DIR/demo-1.txt` for `demo:1`). With `--until-done` it returns once every goal is answered or
settled, or no local worker is left to take the rest:

- exit 0: every goal is answered (or done);
- exit 1: some goal is not (`error: goals are not all answered`, with the goal and its reason);
- exit 6: Claude Code hit its usage limit; the `because:` line gives `retry_after`, run the same
  command after then.

`apu goal logs demo:1` shows the goal's events (who claimed it, when, the evidence) without the
answer text.

To read answers after the fact:

```sh
apu result demo:1                   # the answer text of one goal, exit 0
apu export demo > results.csv       # one row per answered goal: ref, state, source columns, answer
```

- `apu result REF` (short for `apu goal result`) prints the answer on stdout. A goal with no
  answer yet exits 1: `error: goal has no answer`, `because: not answered yet`, `try: apu goal watch
  demo`. A REF that is not `QUEUE:ID` exits 2 (`error: goal reference is invalid`).
- `apu export Q` (short for `apu goal export`) prints every answered goal, as CSV by default
  (`--format jsonl` or `md`). The columns are `ref`, `state` (`testing` for an answer not yet
  accepted, `done`), the goal's source columns from `--from` (step 4), and `answer`. `--state
  done` keeps only accepted ones, `--state all` every goal (an unanswered one with an empty
  `answer`, and `state` then also reads `todo` or `in_progress`). Each goal it leaves out is named on stderr, one line each (`demo:4 running`, `demo:5
  todo never claimed`), and then the exit is 1 (6 if one waits on a usage limit, with
  `retry_after=`), so a partial export is never silent; exit 0 means every goal is in the file.

### 7. Stop

```sh
apu worker stop        # stops every local worker and waits for it, exit 0
apu server stop        # the APUQ server stopped, exit 0
```

`apu worker stop demo-w1` stops one worker (an unknown name is exit 3, `error: a worker was not
found`). `apu server stop` with no server running says `no APUQ server is running; nothing to stop`
and exits 0. Your queue and its goals stay in the store for the next `apu server start`.

### 8. Have a conversation

A conversation is a series of turns on a queue created with `--protocol conversation`; each turn
is a goal, and the worker answers it with the earlier turns (yours and its answers) as input.

```sh
apu queue create chat --protocol conversation      # created queue chat with protocol conversation
apu worker start --queue chat --detach             # chat-w1
apu conversation start chat "Remember this codeword for later: PERIWINKLE-4821. Reply only OK." --acceptance checks.yaml
apu watch chat --until-done
apu conversation say chat <id> "What codeword did I give you earlier? Reply with the codeword only." --acceptance checks.yaml
apu watch chat --until-done
apu conversation show chat <id>                    # one row per revision; --summary adds the summary text
```

`conversation start` prints `conversation: chat:<id>` and `goal: chat:1` on stdout (`-q` prints
`chat:<id>` only) and `started conversation chat:<id>` on stderr. The id is `c-` and 8 hex digits
unless you give `--id ID`. `--context-budget CHARS` (1 to 1000000, default 64000) is the model
input limit for the conversation; `--objective TEXT` says what it is for. `conversation say Q ID
TEXT` adds the next turn and prints its ref, a tab and the text, as `apu add` does (`-q`: the ref
only). Both need `--acceptance FILE`, like `apu add`: without it, exit 2 with
`because: --acceptance FILE is required` and nothing is created.

- Wait for each answer (`apu watch chat --until-done`) before the next turn. An early turn is
  accepted; the worker re-runs it on the newer history.
- A worker on a conversation queue gets the `write` right as well as `view` and `run`: it runs the
  rolling protocol, committing each answer to the conversation's history.
- Refusals, all before anything is written: a `goals` queue is exit 2 (`because: queue Q uses
  protocol goals; use a queue created with --protocol conversation`); an empty TEXT, an ID that is
  not 1 to 128 letters, digits, `_`, `.` or `-`, or a budget outside 1..1000000 is exit 2; an id
  that exists is exit 5; an unknown id for `say` is exit 3. The `error:` line names the step:
  `the conversation was not started` or `the turn was not added`.
- If `start` created the conversation but its first turn was refused, it says `error: the first
  turn was not added` and `try: apu conversation say Q ID TEXT --acceptance FILE`; the conversation
  is kept.
- If a turn's request was sent but its answer was lost (a timeout, a server error, or no receipt),
  `start` and `say` exit 7 with `error: the first turn may not have been added` or `error: the turn
  may not have been added` and `try: apu goal list Q`. The turn may be stored: look with
  `apu goal list Q` before you say it again, or you may add it twice.
- If `start` sent the conversation itself but its answer was lost, it exits 7 with `error: the
  conversation may not have been started` and a `try:` line that repeats `--id ID` and the flags you
  gave. Run that line: it starts the same conversation, or, if it was stored, exits 5 because the
  conversation exists; then add the first turn with `apu conversation say Q ID TEXT --acceptance FILE`.
  A retry without `--id` would start a second, empty conversation.
- `conversation show Q ID` prints the conversation's `ref`, `revision` and `context_budget_chars`,
  then one row per revision: `revision`, `goal`, `by` (the worker), `messages` (a count),
  `input_chars` (the size of the input that worker was given), `recommended` (that input reached
  70% of the budget, so the worker should ask its model to compact), `compacted` and
  `summary_chars`. It never prints message text; `--summary` adds the latest summary, control
  characters shown as `?`. It needs write or verify on Q (the owner has both). Exits: 2 for an
  invalid Q or ID (`because: conversation id ID must be 1-128 letters, digits, dot, dash or
  underscore`), 3 for an unknown conversation, 4 without the right, 7 if the server's answer is
  malformed.
- `apu add` still refuses a conversation queue (exit 2, step 3), with the reason
  `queue Q uses protocol conversation; add a turn with conversation say, or start a new one with
  conversation start Q TEXT`.

#### See a stale worker refused (a shorter lease)

A claim lasts 600 s unless the worker renews it. A claim that is not renewed goes back to the
queue, the next worker takes it, and the old worker's next heartbeat or commit is refused (409)
and recorded. To see this in minutes, start the server with a shorter lease, 60 to 3600 s (a
running server refuses the flag: exit 5, `error: the lease was not changed`, `try: apu server stop`;
outside the range: exit 2, `because: --lease-seconds must be 60 to 3600`):

```sh
apu server start --detach --lease-seconds 60
apu queue refusals chat        # seq, at, op, identity, code, reason; -q prints seq only
```

`queue refusals Q` lists the refused requests on a queue you own, oldest first (`no refusals` on
stderr when there are none); a stale worker shows as op `heartbeat` or `commit`, code 409.
Pausing one worker to make it stale (`apu worker pause NAME` / `apu worker resume NAME`) is not a
command yet, so no `apu` command makes a worker stale on purpose: until it is, this listing
shows a stale worker only when one really stopped renewing its claim.

## agent.yaml

One file declares an agent type. Unknown keys are refused at every level.

| field | required | shape |
|---|---|---|
| `name` | yes | string; one directory name (no `/` or `\`, no leading dot, no control characters) |
| `description` | no | string |
| `model` | yes | `{provider, id}`, both strings |
| `harness` | no | `{name, ref?, manifest?, target?}`; `name` is `claude-code` (default), `codex`, `cursor` or `echo`, or the optional `ritma` harness (see [Related projects](#related-projects-optional)); any other name is refused by `apu validate` (and by every command that reads the yaml) as `harness.name: harness <name>: not supported in v1 (...)`, exit 1; `manifest` and `target` are only for `ritma`, and elsewhere are refused as `harness.manifest: only for name ritma (a Ritma manifest path); remove it or set harness.name: ritma` (and `harness.target: only for name ritma ...`) |
| `repos` | yes, at least 1 | list of `{url, ref?, path?}`; `url` must be a git URL (`https://host/org/repo[.git]`, `ssh://...`, `git://...`, `git@host:org/repo.git`, `file:///path/to/repo[.git]`); `path` is the repo's directory in the work dir (default: the repo name): a relative path with no `..` component; an absolute path, one with `..` or `.` is refused by `apu validate` as `repos[i].path: must be a relative path inside the work dir (...)`, and an empty one as `repos[i].path: must not be empty` |
| `mcp` | no | list of `{name, url}` or `{name, command}` (exactly one of `url`/`command`; `command` is a string or list of strings) |
| `context` | no | list of file paths or URLs loaded into the agent |
| `files` | no | list of `{src, dest}`; `src` is a bucket or pod-cache location; `dest` is a path in the work dir (see below) |
| `secrets` | no | list of `{name, ref}`; `ref` must be `secret://<store>/<key>` |

**Secrets are references only.** Any key under a `secrets` entry other than `name`/`ref`, or a
`ref` that is not `secret://<store>/<key>`, is refused. Any string anywhere in the file that has
the shape of a credential (`sk-ant-`, `sk-`, `ghp_`, `github_pat_`, `AIza`, `xoxb-`/`xoxp-`,
`-----BEGIN ... PRIVATE KEY-----`) is refused, naming the field; the value is never printed.
A string under a field whose name says it holds a credential (`api_key`, `token`, `secret`,
`password`, `passwd`, `pwd`, `auth`, `access_key`, `client_secret`, matched case-insensitively as a
word of the name) is refused unless it is a `secret://` reference. A repo or MCP URL is refused if
it carries a password in its userinfo (`https://user:PASSWORD@host/...`; a bare user such as
`git@host:...` or `ssh://git@host/...` is fine) or a credential-named query parameter
(`?api_key=...`) whose value is not a `secret://` reference. A mapping key shaped like a credential
is printed as `<redacted key>` in the error path. Error output never contains a value.
A repo URL over `http://` or `https://` must carry no userinfo at all, not even a bare user or token
(`https://TOKEN@host/...`): it is refused by `apu validate` (exit 1) and `apu init --repo` (exit 2) as
`repos[i].url: must not carry a user or token before @ in an http(s) URL; ...`. Use
`https://host/org/repo` with git's credential helper, or an ssh URL. The same rule covers an MCP
`mcp[i].url` (http, https, ws or wss) and an http(s) `files[i].src` (`mcp[i].url: must not carry a
user or token ...`, exit 1); put an MCP server's credentials in its own config or an env var, not in
the url. The URL is refused if either Node and browsers or git and curl would find a user in it, so
`https:/\TOKEN@host/...`, `https:\\TOKEN@host/...`, `https:TOKEN@host/...` and `https://host\TOKEN@x/...`
are refused too, in `repos[i].url` as well. Such a URL that does not parse
(`https://[::1/x`) is refused as `<field>: is not a valid URL`, exit 1.

**`file://` repos** must point at an existing local directory that is a git repository (bare or
with a `.git`), checked when `apu validate` runs; anything else (`file:///etc/passwd`, a missing
path) is refused with `repos[i].url: file:// must point at a git repository`.

Example: [`examples/maintainer.yaml`](examples/maintainer.yaml).

## CLI

```
pip install -e '.[test]'
apu --version
apu validate examples/maintainer.yaml
```

`apu --version` prints the installed version and exits 0 (from a checkout that is not installed, the
version in its `pyproject.toml`).
`apu examples` prints the directory of the example Ritma manifests shipped with apu (`editor.yaml`,
`no-edit.yaml`; see the Ritma harness section) and exits 0.

- Valid: prints `OK <name>`, exit 0.
- Invalid: one line per error on stderr, `<dotted.path[index]>: <reason>` (e.g. `repos[1].url: required`), exit 1.
- Unreadable file or invalid YAML: exit 2.

### apu run

```
apu run agent.yaml --prompt "<text>" [--harness claude-code|codex|cursor|ritma|echo] [--workdir DIR] [--refresh]
```

1. Validates the file (same errors as `apu validate`), even with `--harness`: an invalid yaml, such as an
   unsupported `harness.name`, is refused before `--harness` is read.
2. Runs `git ls-remote` on every repo not yet in the cache (`$APU_CACHE`, else `~/.cache/apu`),
   before any model call; a failure is `repos[i].url: not reachable`, exit 1.
3. Puts each repo's bare mirror in the cache (the `apu fetch` cache): a miss clones it, a hit makes
   no network call. `--refresh` runs `git fetch` on cached mirrors; a failed fetch is
   `repos[i].url: cannot fetch ...`, exit 1, before the work dir or the harness.
4. Prepares a work dir (default: a new temp dir, removed when the run ends, also on an error or Ctrl-C;
   a `--workdir` you name is kept, and a relative one is taken from the current directory): each repo as a detached `git worktree` of its
   mirror at `ref` (`materialize_repos`; no clone; a `path` that is absolute or has `..` is already refused in
   step 1, as by `apu validate`; a repo directory that resolves outside the work dir through a symlink or is a
   reserved place listed below can only be seen here and is refused as `repos[i].path: ...` (`repos[i].url: ...`
   when the directory name comes from the url), exit 1, before any checkout), then each `files[i]` (`materialize_files`),
   `CLAUDE.md` importing each `context` entry, and `.mcp.json` (Claude Code format) from `mcp`.
   Each `files[i]` is stored in the cache (`blobs/<sha256>`, the source read once) and copied from
   there to `<workdir>/<dest>`. A relative `src` resolves against the yaml's folder (for a registered
   agent run by name: the folder it was registered from if it still exists, else the cwd):
   - a relative `dest` is taken under the work dir; an absolute one (`/agent-data/memory/`) is
     placed under the work dir with the leading `/` stripped, with one stderr note naming `files[i].dest`;
   - a `dest` ending in `/` is a directory: the source keeps its basename inside it (a directory
     source keeps its tree, like `cp -r src dest/`);
   - a `dest` that resolves outside the work dir (`..`, or a symlink in the work dir pointing out)
     is refused as `files[i].dest: ... resolves outside the work dir`, exit 1. Every dest is checked
     before the first file is written and before any harness call, so a refusal writes no file.
   A `dest` reserved for the harness's own config or context is refused the same way: anything under
   `.cursor/`, `.codex/` or `.claude/`, or the work dir's `AGENTS.md`, `CLAUDE.md` or `.mcp.json`
   (case-insensitively, also in a cloud `files` bundle).
5. Answers the prompt with the harness (`--harness`, else `harness.name`, else `claude-code`):
   (the `claude-code`, `codex`, `cursor` and `ritma` harnesses supervise their CLI in a POSIX process group,
   so on Windows `apu run` refuses them as `harness <name>: ... requires POSIX`, exit 1, before any repo or
   work dir; the `echo` harness runs there)
   - `claude-code`: `claude -p --output-format json --mcp-config .mcp.json [--model <id>]`
     in the work dir, with the prompt on stdin; `--model` only for a Claude model.
   - `codex`: `codex exec --sandbox read-only --skip-git-repo-check --color never --output-last-message <tmp> [-c mcp_servers...]
     [--model <id>] -- -` in the work dir, with the prompt on stdin. `--model` is passed only for an `openai` model.
     The `.mcp.json` servers become `-c mcp_servers.<name>.*` overrides (stdio `command`/`args`/`env`,
     HTTP `url`); a server codex cannot take as-is (headers, another type) is refused by name before codex
     starts. The yaml `context` is listed in `AGENTS.md`, which codex reads (an existing one is kept).
     Codex uses its own login (`codex login`); APU resolves no OpenAI key, on
     purpose. The answer is the last message; an empty answer or a non-zero exit is an error.
   - `cursor`: `cursor-agent -p --output-format stream-json --trust --sandbox enabled [--model <id>]
     [--approve-mcps] --` with the prompt on stdin in the work dir, with `--model` only for a `cursor` model. Each run gets a
     fresh `CURSOR_CONFIG_DIR` (outside the work dir, removed afterwards), so the host's own allowlist stays out.
     Its `cli-config.json` sets a read-only posture (a policy, not a file mode: the file is written with the
     default mode, such as 644): `approvalMode: allowlist`, allowing `Read(**)` and `Mcp(<server>:*)`,
     and denying `Write(**)`, `Shell(*)` and `WebFetch(*)`. The deny is explicit because headless cursor-agent
     runs edits that are merely absent from the allowlist. MCP servers go to `.cursor/mcp.json` (an existing one
     is refused, never merged), and the yaml context to the always-applied rule `.cursor/rules/apu-context.mdc`.
     MCP refusals match codex. The answer is the last stream-json `result` event; a missing or `is_error`
     result, an empty answer or a non-zero exit is an error. cursor-agent uses its own login.
     Both CLI transports, including their Ritma targets, are pinned in [CLI prompt transport](docs/cli-prompt-transport.md).
   - `ritma` (optional): Claude Code run as a Ritma manifest says (see [Related projects](#related-projects-optional)).
   - `echo`: test adapter; answers with the repo directories it sees.
6. Prints the answer, `CACHE HIT|MISS <url>` per repo, `TIMING create->first-token <s>s`
   (claude-code: first stdout byte; echo: the answer) and `TIMING create->answer <s>s`.

`apu run ... --repeat N` (spec Done 4) runs N times, each from a fresh work dir and timed from just
before its own run. It prints each answer and `RUN i/N ok create->first-token <s>s create->answer <s>s`,
the first run's `CACHE` lines, then `TIMING create->first-token p50 <s>s p95 <s>s (n=N, nearest-rank)`
and the same for `create->answer`. Every run is attempted, and if any fails the summary is
`TIMING FAILED k/N runs failed (runs ...); no percentiles`, exit 1. `--repeat` below 1 is refused
naming the flag, and `--workdir` cannot be combined with `--repeat` > 1.

Done 4 evidence, codex (2026-11-05): the coordinating session agentceo-e7 ran `apu run --harness codex
--repeat 3` on the apu-next code against a file:// APUQ repo, with model gpt-5.6-luna and the user's
approval. All 3 runs succeeded: create->first-token p50 15.34 s, p95 17.56 s; create->answer p50 15.67 s,
p95 18.06 s (n=3, nearest-rank). The first attempt exposed a hang: `codex exec` reads a piped stdin to EOF
even with a positional prompt, and that run sat for more than 10 minutes on an open pipe. That run's
caller closed stdin. Since then every CLI harness gets `/dev/null` as stdin, and
`tests/test_harness_stdin.py` covers it.

For both `claude-code` and `ritma`, the Claude child environment omits `CLAUDECODE`
and every variable whose name starts with `CLAUDE_CODE_`, except
`CLAUDE_CODE_OAUTH_TOKEN`. This removes the parent Claude session's markers when
starting a new session. All other variables, including `PATH`, `HOME`,
`ANTHROPIC_*` and `APU_*`, are preserved; the parent environment is unchanged.

Model credentials: the API key if one is available, otherwise the subscription. With only a
Claude subscription, run `claude setup-token` and export the token it prints as
`CLAUDE_CODE_OAUTH_TOKEN`; it reaches the claude child. If `ANTHROPIC_API_KEY` is also set,
both are passed and claude uses the API key. apu never prints or writes either value.
The `git`, `gcloud`, `ritma build`, `codex` and `cursor` children (including Codex and Cursor
as Ritma targets) get the parent environment without `ANTHROPIC_*`, `CLAUDE_*`
(including `CLAUDE_CONFIG_DIR`), `CLAUDECODE`, and `AWS_BEARER_TOKEN_BEDROCK`.
Their own login variables (`OPENAI_*`, `CODEX_HOME`, `CURSOR_*`, and Google credentials)
still pass. The Claude model child keeps the credentials described above.

Secrets are not resolved in v1: if the harness needs one (claude-code: a secret named
`ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`), the run is refused naming the `secrets[i]` entry.

### apu fetch

```
apu fetch agent.yaml [--refresh]
```

Validates first and fetches nothing from an invalid file. Then puts the declared repos and
files in the cache at `$APU_CACHE`, else `~/.cache/apu`:

- `repos/<sha256(normalized url)[:16]>.git`: one bare mirror per repo (`git clone --mirror`;
  `git fetch` only with `--refresh`).
- `work/<name>/<path or repo-name>`: a checkout of `ref` (default: the mirror's HEAD), cloned
  from the mirror.
- `blobs/<sha256>`: `files` contents by hash, each content stored once; the mapping from
  `files[i]` to `dest` and hashes is `work/<name>/.apu-files.json`, and each file is placed at
  `work/<name>/<dest>` by the same rules as `apu run` (a dest outside it is refused).
  Sources: a local path (relative to the yaml) or `file://`, or `gs://bucket/object` (a trailing `/` is a prefix: every object
  under it); `bucket://` is a stub that refuses.
  **gs://** reads the GCS JSON API with the ambient identity only: Application Default Credentials
  via google-auth if installed (`GOOGLE_APPLICATION_CREDENTIALS`, gcloud ADC, the metadata server),
  else `gcloud auth print-access-token`, else anonymous (public objects; `APU_GCS_ANONYMOUS=1`
  forces it). No credential is ever read from agent.yaml; a `?` query in a gs:// src is refused.
  The cache key is `(gs://bucket/object, generation)` (`keys/<sha256>` -> blob), so a second fetch
  of the same generation makes one metadata GET and no download (`HIT gs://... (generation N)`).
  A missing object fails as `files[i].src: gs://... not found (HTTP 404)`; a 401/403 with no
  ambient identity names the credential source to set up, never a value.

Every entry is built in a temporary directory and renamed in; a failure leaves no partial entry.
Output: `HIT <url>` or `MISS <url> (cloned)` per repo, then one timing line. A second fetch with
nothing new makes no git call. A failure prints `error: <field>: <reason>` (e.g.
`repos[1].url: cannot clone ...`), exit 1.

### Owners and grants

An APU agent belongs to an owner. The registry is SQLite at `$APU_HOME/registry.db`, else
`~/.local/share/apu/registry.db`.

```
apu register agent.yaml --as <me>              # you become the owner of agent <name>
apu list --as <me>                             # agents you own or hold view on
apu list <agent> --as <me>                     # one agent; refused without view
apu grant  <agent> <principal> <right> --as <owner>
apu revoke <agent> <principal> <right> --as <owner>
apu run <agent.yaml | agent> --as <me> --prompt "<text>"
apu enqueue <agent> --as <me> --prompt "<text>"  # records a queued item (local table)
```

- Rights: `view` (listed), `run` (`apu run`), `write` (enqueue to the agent's queue). Each is
  its own grant; the owner holds all three. A grant names one identity exactly, not a prefix.
- Only the owner registers over an existing name, grants or revokes; every grant and revoke is
  logged (`log` table: actor, principal, right). A revoke takes effect on the next call.
- Every refused registry call (register over another owner's name, grant, revoke, and a missing
  `view`, `run` or `write` grant) is one row of the append-only `refusals` table: agent, actor,
  action, a fixed `code` (`not-owner`, `missing-grant`, `invalid-right` or `not-registered`),
  principal and right (NULL unless it is `view`, `run` or `write`). A refused call writes no
  `log` row. If the refusal cannot be recorded, the call is still refused and the text ends
  `; registry.db: refusal not recorded` (for `apu list <agent>` after the missing-grant text, also for a
  name that is not registered). A store that cannot be written (read-only, full or locked) still opens for
  reading. A stored agent, actor or principal keeps its first 128 characters: a longer one is cut to
  128 in all, ending `...[truncated]`. apu never prunes the table (it is append-only, one bounded row per
  refused call); to start it afresh, move `registry.db` aside, which also drops its agents and grants.
- `apu list <agent>` without `view` exits 1 with `missing grant: view on <agent> for <me>`; a
  name that is not registered gets the same text, so the refusal does not reveal whether it
  exists. Plain `apu list` shows only what you own or hold `view` on, and when it hides any it
  prints one stderr note with the count only: `(<n> agents hidden: no view grant)`.
- A registered agent runs only with `--as`; an unregistered `agent.yaml` runs as before.
- Refusals (stderr, exit 1): `missing grant: <right> on <agent> for <principal>`,
  `refused: <action> on <agent> needs owner; <actor> is not owner`, and from `grant`, `revoke`
  and `enqueue`, `agent <name>: not registered`. `apu run <target>` (and `apu send`) with a target
  that is neither a file nor a registered name refuses as
  `<target>: not a file and not a registered agent` (exit 2), like a missing yaml file.

Tests: `pip install -e '.[test]' setuptools wheel`, then `pytest`. `setuptools` and `wheel` are needed in the venv
because `tests/test_seat_wheel.py` builds a wheel with `--no-build-isolation`, and a venv on Python 3.12 or later has
neither. The integration scripts under `tests/integration/` are run by hand with `--apuq-source <an apuq checkout>`;
`g032_fanout_race.py` tests the checkout it is run from unless `--apu-head` names another commit.

## Related projects (optional)

### Ritma harness (optional)

Ritma is a separate harness builder; APU does not need it. To use it, install the separate
`ritma` CLI and put it on PATH (or set `$APU_RITMA`); without it the `ritma` harness is refused
naming the missing command, and every other harness works as before.

With `harness: {name: ritma, manifest: harness.yaml}`, `apu run` first runs
`ritma build <manifest> --base claude-code` (the command is `$APU_RITMA`, else `ritma` on PATH),
right after validation and before the repo check, the work dir or any model call. apu never reads
the manifest itself; Ritma refuses code in it. A refused manifest stops the run, exit 1, with
Ritma's errors prefixed by the field, e.g.
`harness.manifest: tools[2].id: not in the vetted registry; known tools: ...`.
The JSON run config Ritma prints becomes the `claude` flags: `--tools` (the only built-in tools
the model sees), `--allowedTools`, `--disallowedTools`, `--system-prompt`, `--max-turns`,
`--max-budget-usd`, and `limits.max_seconds` kills `claude` after that long. Its `mcp_servers` are
added to `.mcp.json` (a yaml `mcp` entry of the same name wins), with `--strict-mcp-config`. It
also passes `--setting-sources project`, so the host's user settings (permission allow lists,
hooks) do not change what the manifest allows; the work dir's `CLAUDE.md` still loads. `--model`
is the yaml `model.id` when it is a Claude model, else the manifest's `model.route`.
Its `effort` becomes `--effort`, `permission_mode: plan` `--permission-mode plan`, and a non-empty
`agents` mapping `--agents '<json>'`; absent or null adds no flag, and a value of the wrong type
(or any permission mode but `plan`, or an agent field other than description/prompt/tools) stops
the run naming the key.
Examples: apu ships two Ritma manifests, `editor.yaml` (may edit files) and `no-edit.yaml` (the same
manifest without the edit tools), inside the installed package, so a `pip install` is enough; no repo
clone is needed. `apu examples` prints their directory. To let an agent edit, copy one next to your
agent.yaml and point the harness at it (a relative `manifest` resolves against the yaml's directory):

```
cp "$(apu examples)/editor.yaml" .
# agent.yaml:  harness: {name: ritma, manifest: editor.yaml}
```

In the repo they live in [`apu/examples/harness/`](apu/examples/harness). To run the main example on
Ritma, set its harness to `{name: ritma, manifest: harness/maintainer.yaml}`
([`examples/harness/`](examples/harness), repo only). Its tests (`tests/test_ritma.py`) use a
fake `ritma` for the plumbing; those that need the real builder skip when it is not installed.

**Other targets.** `harness: {name: ritma, manifest: ..., target: codex|cursor}` (default
`claude-code`) runs `ritma build <manifest> --base <target>` and checks the printed config before the
repos or any CLI. It then runs it through the codex or cursor harness. The shapes are checked against
real builds from Ritma 0990609 (cursor-target branch), which reports every sandbox field it does not compile
into a flag (codex `full` and `read_only` report their network; `workspace_write` compiles it). Codex
`read_only` with `network: none` is refused until Ritma verifies Codex's read-only network behaviour.
- `codex`: `codex exec --ephemeral --ignore-user-config --ignore-rules --strict-config` with the config's
  `--model`, `--sandbox <sandbox_mode>`, `-c approval_policy`, `-c developer_instructions` (the system
  prompt), the allowlisted `config` keys (`web_search`, `model_reasoning_effort`,
  `sandbox_workspace_write.network_access`, each with checked values; any other key is refused by name),
  its `mcp_servers` as `-c mcp_servers.*`, and `--disable` per
  `disabled_features`. Only `approval_policy: never` runs, because nobody answers in a headless run.
  The system prompt stays visible on argv to preserve its developer tier. NUL bytes or a serialized
  instruction argument above 16,384 bytes are refused before launch. Existing root `AGENTS.md` or
  `AGENTS.override.md` is refused without replacement.
- `cursor`: `cursor-agent -p --output-format stream-json --trust --sandbox <sandbox> --model <model>`
  `[--mode plan] [--approve-mcps]`. The config's `permissions` and `approval_mode: allowlist` go into
  the per-run `cli-config.json` unchanged. Every gate (`Read(**)`, `Write(**)`, `Shell(*)`, `WebFetch(*)`)
  must be either allowed or denied, or the config is refused, because headless cursor runs edits that are
  merely absent from the allowlist. The system prompt is written to `.cursor/rules/ritma.mdc`.

On these targets the manifest owns the MCP tools. A yaml `mcp` entry the Ritma config does not declare, or a
same-name entry with other settings, is refused (an identical one is a no-op). On claude-code the yaml entry
still wins on a name, as before.

The sandbox gate stays as strict for these targets. Each `sandbox.*` field reported under `not_compiled` must
hold its no-restriction value, and an unrecognised one is refused. `sandbox.tier` and `sandbox.network`
must each be either reported there or compiled into a flag APU passes with a recognised value (codex:
`--sandbox`, and on `workspace-write` the `sandbox_workspace_write.network_access` flag; cursor: `--sandbox`
for the tier only). Otherwise the config is refused. Tests: `tests/test_ritma_targets.py`.

What this does not cover:

- APU checks the built config, not the manifest. It relies on Ritma to translate the tier correctly and to report
  every other sandbox field it does not compile; only a missing tier or network is noticed.
- The sandbox flags cover what the CLI runs itself. MCP servers and the vendor's web search run outside them.
  Ritma refuses MCP servers in a `read_only` session or one without open network; APU does not check that again.
- Cursor's `enabled` stands for both `workspace_write` and `read_only`. For `read_only` the denied Write and Shell
  permissions do the work; `/tmp` stays writable and the network open.
- APU passes the flags; Codex or Cursor enforces them. Ritma checked this with Codex 0.160.0 and cursor-agent
  2026.09.26. APU does not check the installed version.
- Whether `.codex/` or `.cursor/` settings already in a `--workdir` can widen permissions is not checked, except
  for the files APU refuses by name.


### Queue worker preview

`apu work agent.yaml --queue http://127.0.0.1:8080/queues/work --token-file /protected/worker-token --legacy-goals`

Read [worker queues and trust](#worker-queues-and-trust) before granting queue write access.
Start one process per APU core, each with a distinct queue-issued identity/token.
Each core claims one goal at a time, runs the goal, brief, constraints and acceptance
through its configured harness, heartbeats the lease, and submits the answer and
timing as evidence into `testing`. A separate verifier accepts the result. Tokens
are read from a file; remote queues require HTTPS and redirects are refused.
Standalone `apu run` remains available without APUQ.

`apu work` needs `os.waitid`: on macOS that means Python 3.13 or later. On an older Python it refuses at
start, before claiming anything ("apu work on macOS needs Python 3.13 or later (os.waitid); this is 3.12.x").

Use `--max-tasks N` to bound work, `--idle-timeout SECONDS` to stop after no claims,
`--task-timeout SECONDS` to bound an execution and `--heartbeat-interval SECONDS`
to renew the lease. Ctrl-C (SIGINT) and SIGTERM (systemd, `docker stop`, `kill`) each stop the
active goal's processes, remove its work dirs and attempt to release its claim; the worker exits
130. A second SIGINT or SIGTERM during that cleanup is ignored, so it cannot be cut short. It takes
up to about 13 s: up to 3 s to stop the goal's processes, then the release request, which times
out after 10 s. A supervisor that sends SIGKILL sooner cuts the cleanup off, so allow at least 15 s
(`docker stop -t 15` or `--stop-timeout 15`; systemd `TimeoutStopSec=15`). Docker's default is
10 s. SIGKILL cannot be handled: the harness process may then go on running, and its temporary folder stays.
A transport failure stops the worker rather than appearing as an empty queue. An uncertain
evidence write is read back before it can be considered successful; an unconfirmed outcome
requires inspection before restarting.

This explicit `--legacy-goals` mode is the first integration milestone. It does
not provide conversation history, follow-up commits, compaction or fenced,
idempotent completion. Conversation tasks are refused in this mode. The rolling
protocol is under development; a basic queue result is not full-cycle completion.
Tests use isolated synthetic credentials and a deterministic harness, not a
real-model acceptance claim. Use a unique identity per live core; recovery and
stale-generation protection require the upcoming queue protocol.

For a queue implementing the rolling protocol, omit `--legacy-goals`. The worker
fetches the generation-bound conversation input and asks the harness for a JSON
object containing `response`, `followups` and `compaction`. It verifies the queue's
commit receipt against the complete request fingerprint and core identity.
Only a specifically identified revision conflict allows bounded re-execution
from fresh input; other refusals stop. Ambiguous publication is read back and may
retry the identical commit once, never rerun the model blindly. The queue's
compaction recommendation is passed to the model. A null compaction when recommended
gets one repair call per revision attempt; at most three revision attempts allow
at most six model calls per claim. Confirmed heartbeat renewals carry into repair
calls. Character limits do not certify model token fit. Current integration fixtures use a fake Claude executable; real
model, security review and full crash/recovery acceptance remain open.

A mixed fleet is the same command with a different `--harness` per seat. `tests/test_mixed_fleet.py`
serves the pinned APUQ and runs claude-code, codex and cursor seats (fake executables) as concurrent
`apu work` processes on one queue. It reads every answer back through its commit receipt, attributed
to the seat that produced it. Known-negatives: a seat with no grant changes nothing, and a malformed
codex answer is released without a commit, then taken by the claude seat.

## About the comments

Numbers such as `#34`, `G032` or `task-3d6acbfd`, short commit ids, paths under `seeds/` and review marks such
as `CSO B1` or `HLD §8` in comments refer to the history before this first public version.
Names such as `ceo`, `CSO`, `secrev` or `team-apuq` are the reviewers of that time.

## License

APU is developed by Moshe Beeri. The code is licensed under the [Apache License 2.0](LICENSE); see [NOTICE](NOTICE)
for the copyright. The license does not cover the APU name, logos or other branding.
