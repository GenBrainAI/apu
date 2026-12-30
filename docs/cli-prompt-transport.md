# CLI prompt transport

APU passes the run prompt as UTF-8 on the child's private stdin, including
Ritma's Codex and Cursor targets. No prompt is appended to the command line.
The existing supervisor supplies an anonymous seekable file, positioned at its
start, with a finite EOF; it does not inherit APU's stdin or block filling a pipe.

Transport contracts checked on 2026-11-23:

- Codex CLI **0.167.0**, `codex exec --help`, describes `-` as the explicit stdin
  prompt. APU ends the command with `-- -`.
  [Official stdin documentation](https://learn.chatgpt.com/docs/non-interactive-mode).
- Cursor CLI **2026.11.22-e9042b2** reads non-TTY stdin when the positional prompt
  is absent. APU supplies no positional prompt and no `-` sentinel. The
  [official output reference](https://cursor.com/docs/cli/reference/output-format)
  documents piped stdin. The exact prompt-selection behavior was additionally
  checked in the vendor's versioned
  [Linux x64 release](https://downloads.cursor.com/lab/2026.11.22-e9042b2/linux/x64/agent-cli-package.tar.gz),
  module `src/commands/build-prompt.ts` in `dist-package/7000.index.js`.
  Archive SHA-256: `7663b1c5d1b56e095ef8e23bef38d66df6cfd665c4873470214e0e411f0f97b3`.
  Module bundle SHA-256: `d39a3a738feacd8dd984126022c66ec4b216f6b91f5106a897056ade3b61818f`.
  Cursor trims surrounding whitespace after reading; APU itself sends every byte.

`tests/test_cli_prompt_transport.py` launches stub executables through each of
the four harness paths with 140,000 characters and with UTF-8, a newline, and a
NUL. It reads back stdin, argv, and (on Linux) `/proc/self/cmdline`. The existing
`tests/test_harness_stdin.py` checks completion while the parent keeps stdin open.
These are transport checks, not authenticated vendor/model acceptance.

## Ritma manifest system prompts

The Claude target uses `--system-prompt-file` with an exclusively created 0600
UTF-8 file inside a private temporary directory. This retains replacement
semantics. Contract: Claude Code **2.1.321**, checked 2026-11-23;
[official CLI reference](https://code.claude.com/docs/en/cli-reference#system-prompt-flags).
No fallback places text on argv if an older CLI rejects the flag.

The Codex target keeps the manifest system prompt and YAML context references in
`-c developer_instructions=<text>`. This preserves the developer instruction tier;
`AGENTS.override.md` would load these rules as user instructions instead. The
system prompt remains visible on argv (including `ps`). It must contain no secrets.
APU refuses NUL bytes and serialized arguments above 16,384 bytes (including the
setting name, JSON escapes and terminating NUL) with a named
`harness ritma system_prompt: NUL` or `oversize` error before launching Codex.
This conservative per-argument bound does not guarantee space for an arbitrarily
large environment or unrelated command arguments.

Existing root `AGENTS.md` or `AGENTS.override.md`, including symlinks, is refused
without deletion. APU cannot safely infer that an existing file is its own stale
artifact. Codex's `--ignore-user-config` isolation remains enabled.

The Claude file is removed in `finally` after supervision, including nonzero exit,
spawn error, timeout and interruption. SIGKILL cannot run cleanup. Mode 0600 limits
access to the owner UID, not other processes of that UID or privileged readers.
Automatic removal of old temporary directories is not implemented.

`tests/test_system_prompt_transport.py` checks Claude file contents, mode and
cleanup, plus Codex existing-file refusals. `tests/test_codex_developer_transport.py`
checks developer configuration on a real stub child's argv and verifies that
invalid system prompts never launch it. Vendor model acceptance remains separate.
