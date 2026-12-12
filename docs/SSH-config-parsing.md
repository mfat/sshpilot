SSH Config Parsing: A Definitive Guide
This document outlines the various scenarios and complexities involved in parsing OpenSSH configuration files (.ssh/config). The primary goal is to reliably differentiate between Connectable Hosts, which should be displayed in a user interface, and Configuration Rules, which apply settings in the background.

## 1. Core Concepts
### Connectable Hosts
These are specific, named entries that a user can directly connect to. A `Host`
block may contain one or more concrete labels. sshPilot materializes each label
as a connection while retaining the shared block as its source.

### Configuration Rules
These are patterns or conditional blocks that apply settings to a class of connections. They are not directly connectable and should be hidden from a primary server list.

## 2. Scenarios for Connectable Hosts
These entries should be parsed and presented to the user as valid connection
targets. A block containing only concrete labels produces one connection per
label:

```ssh-config
Host webapp webapp-backup
  User deploy
```

Both `webapp` and `webapp-backup` appear in the connection list. Editing one
label splits it into its own block so the other label keeps the original shared
settings.

**Example: Single Host Label**

Host webapp
  HostName 192.168.1.50
  User admin
  Port 2222
Classification: Connectable

Key Info: The label `webapp` identifies the connection. Additional concrete
labels may share the same block.

**Example: Implicit Hostname**

Host prod-server.example.com
  User ubuntu
  IdentityFile ~/.ssh/prod.key
Classification: Connectable

Key Info: The label and hostname are both prod-server.example.com. A parser that requires HostName to be present will incorrectly classify this as a rule.

**Example: Host with a Proxy or Bastion**

Host private-db
  HostName 10.0.50.15
  ProxyJump bastion-host
Classification: Connectable

Key Info: The user wants to connect to private-db. The SSH client handles the jump through bastion-host automatically.

## 3. Scenarios for Configuration Rules
These entries should be parsed to apply their settings but hidden from the main UI list.

### Scenario: Wildcard Patterns
A Host entry containing * or ? is a pattern, not a specific host.

Code snippet

Host *.internal.network
  User internal_user
  ForwardAgent yes
Classification: Rule

Reason: It applies to an infinite number of potential hosts (e.g., server1.internal.network, db.internal.network).

### Scenario: Multi-Pattern Declaration
A single Host line can contain multiple patterns, separated by spaces.

Code snippet

Host server* *.dev *.staging !prod
  User devuser
  StrictHostKeyChecking no
Classification: Rule

Reason: It defines a set of conditions for applying settings, not a fixed set of
destinations. Any `Host` line containing a wildcard or negated token is treated
as a rule; a line containing only plain labels is materialized as connections.

### Scenario: Negated Patterns
A pattern starting with ! is an exception. It matches everything except the pattern.

Code snippet

Host !bastion-host
  ProxyCommand /usr/bin/corp_proxy %h %p
Classification: Rule

Reason: This is a conditional rule for all connections that are not to bastion-host.

### Scenario: The Match Directive
The Match keyword introduces a conditional block that is more powerful than Host. It is always a rule.

Code snippet

# Applies settings to any connection by the 'root' user to any host
Match user root
  IdentityFile ~/.ssh/id_rsa_root
Classification: Rule

Reason: Match blocks are purely for applying settings based on criteria like user, host, or even the execution of a command.

### Scenario: The Include Directive
This directive tells the SSH client to load and parse another configuration file.

Code snippet

# Load all work-related configurations
Include ~/.ssh/config.d/work/*
Classification: Meta-Rule

Reason: This is a command for the parser itself. It is not a host or a rule, but it's essential for discovering all other hosts and rules.

## 4. Parser Requirements & Recommended Strategy
### Minimum Parser Requirements
A custom parser must be able to:

Differentiate Top-Level Keywords: Recognize Host, Match, and Include as distinct block starters.

Handle Multi-Patterns: Split Host lines into multiple patterns.

Detect Rules: Identify wildcards (*, ?) and negation (!).

Handle Quotes: Correctly parse quoted arguments.

Be Case-Insensitive: Treat keywords like Host, User, HostName as case-insensitive.

Process Include: Recursively read and parse included files.

### The Gold Standard: Offload to `ssh -G`
The most robust and accurate method is to avoid writing a complex custom parser.

Discover Hosts: sshPilot recursively resolves `Include` directives, tokenizes
`Host` lines with shell-style quoting, and materializes every concrete label.
Wildcard or negated declarations and `Match` blocks are retained as rules
instead of appearing as connections. Repeated concrete `Host` declarations are
merged using OpenSSH's first-value-wins behavior, except for directives such as
identity files, certificates, and forwarding rules that accumulate.

Evaluate Configuration: For a selected label (e.g., webapp), run the command ssh -G webapp.

Parse the Output: The command produces a simple, definitive key value list of the final, effective configuration for that host. This output accounts for all Host blocks, Match blocks, Include files, and precedence rules.

`ssh -G` remains the authority for the effective configuration used by a
connection. The custom parser is for discovery, display, and safe editing; it
does not attempt to reproduce every OpenSSH evaluation rule.

## 5. Launching: the same as `ssh <alias>`

The SSH configuration is the source of truth. With nothing set in Settings ▸
SSH Options, opening a saved host resolves to the same configuration as
typing `ssh <alias>` in a terminal. `tests/daemon/test_openssh_parity.py`
pins this by comparing `ssh -G` of the launched command with `ssh -G` of the
plain one.

- **Nothing from the Host block is repeated on the command line.** A
  command-line option beats every configuration file, so repeating the
  block's `User` or `Port` would change OpenSSH's own precedence. OpenSSH
  keeps the *first* value it obtains: a `Host *` (or `Match`) block placed
  before a host's own block decides every option it sets. The connection
  editor marks a field that loses this way and names the value that is used
  and the line it comes from (`EffectiveConfigComparison.earlier`). A host
  may have several blocks: a `Host *` between two of them decides what the
  later one sets, unless an earlier block of the host set it first. A new
  connection is checked the same way against the alias being typed
  (`get_earlier_directives`): its block is appended to the end of the file,
  so every applicable block precedes it. The editor never reorders the file.
- **Which file is read.** For the user's own `~/.ssh/config` the launch
  passes no `-F`, so OpenSSH also reads `/etc/ssh/ssh_config` as it does in a
  terminal. Any other root (`SSHPILOT_SSH_DIR`, Isolated Mode) is passed
  whole with `-F`, which makes OpenSSH skip the system-wide file. A host
  declared in an included file is resolved through the root too, so the
  root's `Host *` blocks apply to it. One exception: an Isolated Mode host
  reached through a `ProxyJump` is launched with a generated file in the
  runtime directory (`$XDG_RUNTIME_DIR/sshpilot/isolated-launch/`) that
  includes the root and then sets the isolated `UserKnownHostsFile` in a
  final `Host *` block. OpenSSH starts the jump step's `ssh` with the `-F`
  file only, none of the `-o` options, so without it the jump host's key was
  checked against and saved in `~/.ssh/known_hosts`. A `UserKnownHostsFile`
  the configuration sets still wins, and when the root could not be included
  (OpenSSH checks the owner and mode of included files) the root is passed
  as before.
- **Relative `Include` paths.** OpenSSH resolves them in `~/.ssh`, whichever
  file holds the line, and so does the app for `~/.ssh/config`. Under any
  other root the app resolves them next to the including file. `ssh -F
  <root>` cannot reach such a file; a host declared there is resolved from
  its own file alone (logged), and the root's blocks do not apply to it. Use
  absolute `Include` paths under a custom root. The import fragment the app
  adds is written with an absolute path there.
- **What the app still adds.** Options set in Settings ▸ SSH Options
  (deliberate overrides); a keepalive, only for a host whose configuration
  sets no `ServerAliveInterval` (an explicit `ServerAliveInterval 0` counts
  as set: `ssh -G` cannot tell it from an unset one, so the configuration
  lines are read; when only a `Match` block the app cannot judge -- `exec`,
  `host`, `user` -- sets it, OpenSSH is asked through a wrapper that includes
  the configuration and then sets a sentinel value); in Isolated Mode its own `UserKnownHostsFile`, unless
  the configuration names one; and what an operation itself needs (a debug
  log to a private file for session state, one password prompt and no
  forwards for file transfers, the sftp subsystem, a forced command for
  Host Info). Launches that are no login -- Host Info and dashboard probes,
  the file manager, dedicated forwards, scp, ssh-copy-id -- send
  `PermitLocalCommand=no`, so a host's `LocalCommand` runs for terminals
  only -- including a terminal opened with a command (`sshpilot ssh host
  uptime`, a plugin's command tab), which is `ssh host uptime` and keeps the
  Settings overrides except `RemoteCommand` and `SessionType`.
- **Dedicated forwards** pass a temporary copy of the configuration with
  `LocalForward`/`RemoteForward`/`DynamicForward` removed. For the user's
  own `~/.ssh/config` the copy ends with the system-wide file under
  `Match all`, since `-F` would otherwise skip it.
- **Before connecting.** Port knocking, Wake-on-LAN and the `%h`/`%p`/`%u`
  tokens of a pre-connection command use the host, port and user OpenSSH
  resolves, and a `ProxyJump`/`ProxyCommand` from any block marks the host
  as not directly reachable. The host is resolved only when one of them is
  configured: `ssh -G` also runs `Match exec` commands.
- `tests/daemon/test_openssh_parity.py` also covers scp, ssh-copy-id and
  dedicated forwards, allowing only the differences listed there.

## 6. Reloading and Persistence

- The root configuration file is monitored for external changes. Reloads are
  debounced and preserve existing `Connection` objects when nicknames remain
  present, avoiding unnecessary sidebar and selection churn.
- Included files are parsed, but their directories are not currently monitored.
  An external edit to an included fragment becomes visible after the root file
  changes or another explicit reload.
- In-app writes use an atomic replacement and synchronize the parent directory.
  The manager updates live connection objects only after persistence succeeds.
- An unexpected reload/read failure or failed write retains the last known-good
  in-memory state. Monitoring a deleted root file does not recreate it; normal
  startup may still create a missing root configuration.
- Non-SSH plugin connections are stored in the application configuration rather
  than in `ssh_config`, with the same apply-after-success rollback behavior.
