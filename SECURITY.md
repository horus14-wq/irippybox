# Security policy

## Report a vulnerability

Please report vulnerabilities privately. Do not open a public issue.

1. Open [Report a vulnerability](https://github.com/horus14-wq/irippybox/security/advisories/new).
2. Describe what an attacker can do and how to reproduce it. Add the output of
   `irippybox --version`, your operating system and its version, and any `IRIPPYBOX_` settings that matter.
3. Leave out real tokens, private logs and other people's data.

The report and the discussion stay private until a fix is available.

## Supported versions

Only the latest release and the `main` branch get security fixes.

## What counts as a vulnerability

irippybox runs all language kernels and shell commands with your user permissions. That is its purpose,
so code that you or your agent choose to run is trusted. The following would be
vulnerabilities:

- Another user of the computer can read, control or impersonate a session.
- Code escapes the restricted profile, or a restriction silently does not apply.
- Data such as job output, an MCP reply or a chat line runs as code.
- A private receipt, grant or stored job is readable by someone it was not shared with.
- Setup changes or exposes files that it should not touch.

Optional languages require developer mode. Use trusted executables, compiler packages,
Jupyter kernelspecs and package sources. Language setup only installs dependencies with
`--apply`. Direct downloads are checked against the digests embedded in the CLI. Python,
Julia and Cargo package installation can run third-party code as your user.
Only build Go workers from trusted modules and dependencies. A linked package's
`init` functions run when that folder's worker starts, before the first cell.
Go diagnostics read the installed metadata without starting the worker.

Other processes of the same user can reach that user's sessions. This is a known limit and
not a vulnerability. The [guide](GUIDE.md#execution-profiles) describes the restricted
profile and its limits. Use a separate account or a virtual machine for hostile code.
