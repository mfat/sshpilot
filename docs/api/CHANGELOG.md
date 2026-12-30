# SSH Pilot API Changelog

All public frontend-neutral API changes are recorded here. Application release
notes remain separate.

## Unreleased

- New `SecretTransferMessageCode` `mirrored_logins_failed` (`count`): a
  Bitwarden backup was saved, but this many credentials could not be copied as
  login items. It was only logged. The API implementation version is 0.144;
  Protocol remains 1.0.
- New `HostCommandFailureCode`: the codes a failed command of a broadcast
  carries. `pre_connect_failed` is new: the host's pre-connect step failed and
  the connection is set to stop then; it was `session_startup_failed`. The API
  implementation version is 0.143; Protocol remains 1.0.
- `EvaluateSshConfigDraftRequest` gains `test_settings` (`DraftTestSettings`),
  read by `open_draft_test_connection` only: the saved connection a form
  edits, the pre-connect step to run instead of the saved one, and the login
  profile whose password is used. The pre-connect step of a draft test is
  aimed where the draft goes. The profile's password is used only when the test
  logs in to the profile's account, and `user` is now the account of the login
  too. Optional on the wire and sent only when set. The
  API implementation version is 0.142; Protocol remains 1.0.
- `check_terminal_forwards` also reports the forwards that closed terminals of
  the connection left on a shared OpenSSH connection, until that ends. The API
  implementation version is 0.141; Protocol remains 1.0.
- `TerminalForward.configured` is null when `ssh` cannot say what the connection
  is configured to open; it was true. The API implementation version is 0.140;
  Protocol remains 1.0.
- `TerminalForward` gains `connections`: how many connections go through a
  local or dynamic forward now; null when that cannot be told. The API
  implementation version is 0.139; Protocol remains 1.0.
- New `get_shared_login` (`sessions.shared_login`, `sessions.read`): who is on
  the shared OpenSSH connection of a connection's terminals: terminals, file
  managers, running commands, `ssh` started outside the app, which terminal
  carries it, how long it stays open after the last one leaves, and whether
  the Dashboard, the status bar and the Docker Console use it too. The API
  implementation version is 0.138; Protocol remains 1.0.
- `TerminalForwardFailure` gains `listen`: the address `ssh` did not find, or
  the socket file it could not create, for failures that name no port (`port`
  is then 0). They were not reported before. A failure of another terminal on a
  shared connection is no longer reported for the one that carries it. The API
  implementation version is 0.137; Protocol remains 1.0.
- New event `session.ssh_warnings` (payload `TerminalSshWarnings`): what
  OpenSSH warned about for a terminal that works, in its own words: a key it
  did not use, X11 forwarding that failed, a changed host identity, a server
  that tried forwarding on its own, a shared connection it did not join.
  Additive. The API implementation version is 0.136; Protocol remains 1.0.
- New event `session.forwards_failed` (payload `TerminalForwardsFailed`, with
  `TerminalForwardFailure`): the port forwards a running terminal has to do
  without, read from its OpenSSH log: each port, `ssh`'s reason, and the lines
  it wrote. A forward another terminal of the connection has open is left out.
  Additive. The API implementation version is 0.135; Protocol remains 1.0.
- New `check_terminal_forwards` (`sessions.check_forwards`, `sessions.read`):
  the port forwards the given terminals asked for when they opened, each with
  its state (`on`, `off`, `unknown`) and whether the connection is still
  configured to open it. It only looks: nothing connects through a forward.
  The API implementation version is 0.134; Protocol remains 1.0.
- `BroadcastExecutionPolicy` gains `slow` (false by default): the command may
  take long. With `require_master` where no multiplex master can be held,
  commands take turns on the one login the daemon keeps open; a slow one logs
  in by itself, so the others never wait for it. Optional on the wire and sent
  only when set. The API implementation version is 0.133; Protocol remains 1.0.
- `BroadcastExecutionPolicy` gains `login_check` (`LoginCheck`: `login` or
  `methods`; none by default): the command only tries the login. It opens a
  connection of its own, never a shared one, sets up no port forwards, and
  `HostCommandResult.login_log` (new, sent only when not empty) carries the
  log of the `ssh` that reached the target: the method that worked, or the
  ones the server accepts. `stderr` cannot tell, because a banner and a jump
  host's own login show there too. A server that sends nothing is given up on
  after 15 seconds, unless the configuration sets `ConnectTimeout` or a jump
  host or proxy is used. `methods` offers no credentials. It cannot
  be combined with `require_master`. `use_saved_password` (true by default)
  set to false makes the command ask for the login password instead of using
  a saved one; saved key passphrases still apply. A target of `open_draft_test_connection`
  for a saved host now runs that host's pre-connect step. Both are optional
  on the wire and sent only when set. The API implementation version is 0.132;
  Protocol remains 1.0.
- `HostInfoRequest` gains `interactive` (default true): with false, a `full`
  probe never raises a password, passphrase, host-key or MFA prompt; it rides
  the multiplex master or stored credentials, or fails. The host status bar
  under the tabs uses it so a summary nobody asked for can never prompt.
  Where no multiplex master can be held (Windows, an unusable socket
  directory) the daemon keeps one login per connection open for probes of
  every kind instead, so repeated samples no longer log in each time. Probes that never prompt no longer
  offer security keys (`sk-` types), which would wait for a touch.
  They also read saved secrets only when OpenSSH asks for one, and not at all
  when the store could prompt (`pass`, a locked keyring), and they do not use
  keyboard-interactive login, which carries one-time codes and push approvals.
- `HostInfoFailureCode` gains `login_failed`: OpenSSH could not log in
  (credentials, a one-time code, the host key). Clients must not repeat such a
  probe unchanged, because each try is a failed login on the server. It was
  `remote_command_failed` with exit status 255 before.
  `live` and `network_counters` probes were and stay non-prompting. Optional
  on the wire and sent only when false. The API implementation version is
  0.131; Protocol remains 1.0.
- `ConnectionProfileLink` gains `applied`: false while the connection's
  effective login profile, as it is now, could not be written into its Host
  block. Saving, deleting or setting a group's profile succeeds even when a
  host could not be updated; this tells which. `assign_login_profile` fails
  instead and leaves the links of the hosts it could not write. Required on
  the wire. `set_group_login_profile` refuses `link_members` and
  `unlink_members` the group's profile does not reach, and
  `delete_login_profile` a replacement for a host that shares its `Host` line
  (`shared_host`). The API implementation
  version is 0.130; Protocol remains 1.0.
- Login profiles: `LoginProfileErrorReason` gains `option_rejected` (OpenSSH
  refuses a line of the profile, by itself or where it would be written;
  details `keyword`), returned by `create_login_profile`,
  `update_login_profile`, `delete_login_profile` (for a replacement),
  `assign_login_profile` and `set_group_login_profile`, and `shared_host` (the hosts named in details
  `connections` share a `Host` line or are declared more than once), returned
  by the last two. A refused request changes nothing. `SetGroupLoginProfileRequest`
  gains `unlink_members`: direct members that inherit and should stop. Optional on
  the wire. The API implementation version is 0.129; Protocol remains 1.0.
- `StoreConnectionPasswordRequest` and `DeleteConnectionPasswordRequest` gain
  `previous_port` (0 reads as 22): passwords are saved per host, user and
  port, so the daemon needs the port a connection moved away from to delete
  what was saved for it. Optional on the wire. The API implementation version
  is 0.128; Protocol remains 1.0.
- A single change that touches more than 128 connections (an import, a login
  profile used by many hosts) is announced by its `connection_store.changed`
  event alone, without one `connection.created` / `updated` / `deleted` event
  each: those overflowed a client's event queue, which disconnects it. The
  snapshot event was and is complete. `connections.import_asbru` creates its
  groups and connections in one change each, so it no longer reports
  `group_no_id` or `assign_failed`. No DTO or wire-protocol changes.
- `RemoteFileEntry` gains `target_type`: in a directory listing, the type of
  what a symbolic link leads to (`directory` for a link to a folder). It is
  null for other entries, for a link whose target is missing or unreadable,
  and in `sftp.stat` / `sftp.lstat` results. `file_type` stays `symlink`.
  Required on the wire. The API implementation version is 0.127; Protocol
  remains 1.0.
- `connections.store_plugin_secret` carries the secret value in the protected
  secret frame, like `connections.store_password`, not in the JSON `value`
  parameter. A request with a JSON `value` is refused with
  `invalid_request`. `DaemonClient.store_plugin_secret()` keeps its
  signature and raises `ValueError` for a value over 16 KiB or containing
  NUL (a value the frame cannot carry, and which could not be read back).
  The API implementation version is 0.126; Protocol remains 1.0.
- Added `identity.agent.key.pin` (client method `pin_agent_key`,
  `PinAgentKeyRequest` → `PinnedAgentKey`, `Capability.IDENTITY_OPERATE`).
  Given an `AgentKey.fingerprint`, the daemon reads the selected agent's
  public keys (`ssh-add -L`), writes the matching one to
  `<config dir>/agent_keys/<comment>-<hash>.pub` and returns that path for use
  as an `IdentityFile`, so a key held only in an agent can be pinned to a
  host. A key no longer in the agent fails with `key_not_found` and details
  code `agent_key_not_loaded`; an unreachable agent with `agent_unavailable`.
  The API implementation version is 0.125; Protocol remains 1.0.
- `SshConfigDraftEvaluation` gains `command_line`: the keywords the command
  line sets (`user` for the `user` of an evaluation request, the
  "user@host" Advanced Configuration checks; `port` for `port`). Such a
  value has no entry in `sources` and is not in `defaults`, and a `User` /
  `Port` line that would have supplied it is `shadowed` with `decided_line`
  0 (it used to be reported as the source, and `applied`, although `ssh -l`
  beats every line). A keyword Settings force stays `forced`. Required on
  the wire. The API implementation version is 0.124; Protocol remains 1.0.
- Fixed persistence of `ForwardingRule.enabled=False` through connection updates
  and editor reloads. Disabled Host-config forwards use SSH-ignored
  `# sshpilot:DisabledForward` comments. Enabling or deleting a rule removes its
  disabled marker. No DTO or wire-protocol changes.

- `SftpFailureCode.CONNECTION_TIMED_OUT` (`connection_timed_out`, no
  parameters): the server sent nothing for the SFTP client's inactivity
  timeout (30 s) while requests were waiting, so the daemon closed the
  connection. A transfer whose connection drops now fails with
  `connection_lost` instead of the generic `transfer_failed`, and a transfer
  cancelled while stalled ends `cancelled` rather than `failed`. The API
  implementation version is 0.123; Protocol remains 1.0.
- `SftpCopyRequest` gains `overwrite`: the copy (or move) replaces what is
  already at the destination instead of failing with
  `destination_already_exists`. A file is swapped in whole by one rename once
  its copy is complete and keeps the replaced file's permission bits; a folder
  is merged. A file never replaces a folder or the reverse, nor itself, and a
  merge never lands inside the folder being copied (also between two
  connections that reach one machine). The file manager asks Skip Existing or
  Replace All before a copy between two server panes, as for a download. The
  field is sent only when set. The API implementation version is 0.122;
  Protocol remains 1.0.
- New event `connection.sharing` (payload `ConnectionSharingNotice`, with
  `ConnectionSharingOutcome` and `ConnectionSharingScope`): what each
  terminal session and SFTP service did with its host's shared OpenSSH
  connection (`opened`, `joined`, `refused`, `unavailable`, `failed`), read
  from the launch's own OpenSSH log and broadcast to every client. A host
  that does not share publishes nothing. Additive. The API implementation
  version is 0.121; Protocol remains 1.0.
- `connections.evaluate_connection_edit(EvaluateConnectionEditRequest)`
  returns OpenSSH's answer for a connection as a save of the given
  `UpdateConnectionRequest` (or `CreateConnectionRequest`) would write it:
  the edit is merged into the Host block by the save's own code and the
  resulting file is evaluated like a draft; nothing is written. The result
  (`ConnectionEditEvaluation`) carries that text, the host's own option
  lines in it (`SshConfigOwnLine`), the evaluation, an optional second evaluation
  without the host's own lines for chosen keywords (`without_own`), and a
  `ConnectionEditRefusal` code when the save would be refused. The
  connection editor uses it for every SSH option it shows. Requires
  `connections.config.read`. The API implementation version is 0.120;
  Protocol remains 1.0.
- `SftpCopyRequest` gains `destination_service_id`: the copy (or move) lands
  on that second SFTP service, owned by the same client, while the source
  stays on `service_id`. Such a copy always runs as an `sftp_copy_tree`
  operation (`runs_as_operation`), so `sftp_copy` returns an
  `OperationSummary`. Another server receives the bytes through its own
  session; two services on the same connection copy through the source
  session alone, so the server's `copy-data` still applies. The folder-into-
  itself check applies only on one server. An existing destination fails
  with `destination_already_exists`; a failure on the receiving side is
  reported against the destination service (its lost connection fails that
  service, not the source). The field is sent only when set, so other copies
  are unchanged on the wire. The API implementation version is 0.119;
  Protocol remains 1.0.
- Terminal output flow control (capability `terminal.flow_control`):
  `AttachSessionRequest` gains `flow_control` (sent only when true, so older
  daemons are unaffected), and `acknowledge_terminal_output` sends a new
  binary `ACK` frame (`TerminalFrameKind.ACK = 5`) carrying a
  `TerminalOutputAck`. While the input owner's flow-controlled attachment is
  more than 1 MiB behind, the daemon stops reading the session's PTY instead
  of dropping output for that peer; reads resume within 256 KiB, and on
  detach, disconnect, ownership change, child exit and close. The client's
  terminal dispatch queue is bounded by bytes (16 MiB) instead of 256 frames.
  The `TRUNCATED` output flag is now set only on the first frame of a replay
  whose requested start was evicted, not on every frame of a replay that
  stops short of the live end; `DaemonClient` reports `TRUNCATED` frames as
  continuity loss, so chunked replay recovery previously restarted on every
  chunk.
  Additive. The API implementation version is 0.118; Protocol remains 1.0.
- `open_draft_test_connection` (`connections.open_draft_test`, capability
  `sessions.write`, plus `connections.config.read`) registers an unsaved
  target that reaches a host as an SSH configuration draft would: it takes
  an `EvaluateSshConfigDraftRequest`, reads the draft as a launch reads the
  saved file, and returns the `ConnectionDetails` of a transient connection
  whose launch passes the draft with `-F`. Commands run on it through the
  ordinary launch path (Advanced Configuration's Test Connection). A draft
  with a `Match exec` command that is not in `allowed_exec` is refused with
  `INVALID_REQUEST`. Additive. The API implementation version is 0.117;
  Protocol remains 1.0.
- A `Host` pattern (a wildcard or a negation) is refused as a connection
  name, on create, rename and split: a connection is one host, and the
  pattern used to be written as a rule block that showed up as no connection
  at all. The refusal is `VALIDATION_FAILED` with `details["reason"]`, a new
  `ValidationReason`: `host_pattern`. The frontend owns the wording; a
  `VALIDATION_FAILED` without a reason says no more than before. The API
  implementation version is 0.116; Protocol remains 1.0.
- A connection change refused before anything was written says which
  refusal it is. `MUTATION_AMBIGUOUS` covered two different things: a write
  whose outcome the daemon could not determine, and a change it would not
  start. The second now carries `details["refusal"]`, a `MutationRefusal`:
  `identity_unresolved` (hosts left the SSH configuration while others with
  the same destination arrived, so the daemon cannot tell which of them the
  connections it knew are), `shared_declaration` (the `Host` line names
  other hosts and the update did not set `shared_block`),
  `multiple_declarations` (more than one `Host` line declares the
  connection) and `declaration_changed` (the declaring line is gone). The
  message is `The connection-store change was refused`; without a refusal it
  stays `... may have completed`. The frontend owns the wording. Additive: a
  client that does not read `details` behaves as before. The API
  implementation version is 0.115; Protocol remains 1.0.
- The files an SSH configuration reads through `Include` can be read,
  evaluated and saved, not only the root. `SshConfigText.files` lists every
  file of the configuration as `SshConfigFileRef(file, display_name,
  writable)`, the root first with an empty `file`; `SshConfigText.file` names
  the file the text is of. `connections.get_ssh_config_text` takes an optional
  `file`, and `SaveSshConfigTextRequest` and `EvaluateSshConfigDraftRequest`
  gained a `file` field (empty: the root, as before). A `file` is a name the
  daemon gave out, never a path of the client's choosing: one that is not in
  the daemon's own reading of the configuration fails with
  `VALIDATION_ERROR`. `revision` stays that of the whole configuration. The
  draft of an included file is evaluated where the root reads the file,
  after everything read before it: `matched_blocks` is empty and every line
  `inactive` when the root does not read the file for the host (an `Include`
  under a `Host` line that does not apply), and a line another file decides
  is `shadowed` with that file in `decided_file`. All of it is optional on
  the wire. The API implementation version is 0.114; Protocol remains 1.0.
- An SSH `Host` line that names more than one host is no longer a dead end.
  `ConnectionEditorDetails.shared_host_tokens` lists the other tokens on the
  line that declares the connection (more names, patterns, negations); empty
  means the block is the connection's alone. `connections.update` still
  refuses such a block with `MUTATION_AMBIGUOUS`, unless
  `UpdateConnectionRequest.shared_block` is true: the block is then edited
  for every host of the line, the line itself is kept as written, and a
  changed nickname fails with `VALIDATION_ERROR` (`connections.split` gives
  the connection a block of its own). Both fields are optional on the wire:
  an older daemon omits the first and an older client the second.
  Behaviour, no schema: a plain name beside a pattern on a `Host` line is
  now a connection (`Host *.prod edge` lists `edge`; the line stays a rule
  too), unless a wildcard on the same line already matches it (`Host old *`
  declares nothing). Deleting or splitting a name off such a line keeps the
  patterns, and drops a line left with negations only. The API
  implementation version is 0.113; Protocol remains 1.0.
- `SessionFailureCode.AUTH_METHODS_NOT_TRIED` (`auth_methods_not_tried`, no
  parameters): an SSH session was denied and OpenSSH attempted none of the
  methods the server accepts, because the connection's configuration
  (`PreferredAuthentications`, a method switched off) leaves all of them out.
  Such a failure was `SSH_DIAGNOSTIC` before; `diagnostic` still carries
  OpenSSH's `Permission denied (...)` line, which names the methods the
  server accepts. The API implementation version is 0.112; Protocol remains
  1.0.
- `connections.evaluate_ssh_config_draft(EvaluateSshConfigDraftRequest(text,
  host, user, port, allowed_exec))` returns `SshConfigDraftEvaluation`: what
  OpenSSH (`ssh -G`) would use for `host` if `text` were saved as the root
  SSH configuration. The draft is read as a launch reads the saved file: with
  the system-wide configuration when the root is the user's `~/.ssh/config`
  (`system_config` names it), without it for a root launched with `-F`
  (Isolated Mode), with `Include` lines read by OpenSSH, and with the options
  Settings force (`forced`). `matched_blocks` are the `Host`/`Match` blocks of
  the draft that apply, asked of OpenSSH itself; `lines` gives each option
  line a `SshConfigDraftLineState`, `sources` the line behind each value, and
  `includes` the files each `Include` read. OpenSSH runs `Match exec`
  commands to evaluate them, so a draft is not evaluated while it holds a
  command that neither the saved configuration nor `allowed_exec` contains,
  word for word: `pending_exec` lists those. Evaluations run on a lane of
  their own, and a client's newer request supersedes its earlier ones, which
  fail with `OPERATION_CANCELLED`. A rejected draft
  returns `errors` with OpenSSH's own diagnostics. Nothing is written.
  Capability `connections.config.read`. Added in 0.110 with a boolean
  `run_new_exec`; 0.111 replaced it with `allowed_exec`, so agreeing to one
  command cannot cover another. The API implementation version is 0.111;
  Protocol remains 1.0.
- Behaviour only, no schema change. A login-profile settings payload that
  omits `identities_only` comes from a client where no field could be left
  unset, so its form defaults are not settings: `forward_agent: false` and
  `key_select_mode: 0` without keys read as not set, and a password-mode
  profile (`auth_method: 1`) sets none of the key fields that mode hid.
  Current clients' values are taken as sent. In a connection `config_patch`,
  `auth_method` and `pubkey_auth_no` edit the Host block's authentication
  lines only when they differ from what the block reads as (for a new
  connection: from key login with public keys allowed), so sending back the
  details that were read changes nothing.
- `LoginProfileSettings.identities_only` (`bool | null`, `null` = not set)
  holds a login profile's IdentitiesOnly, as the connection editor edits it,
  and `LoginProfileField.IDENTITIES_ONLY` names it in assignment previews
  (raw values `yes`, `no`, or empty). `key_select_mode` is now legacy input
  only: a stored or sent mode is read as `identities_only` (1 = `true`;
  Automatic drops the key list it never wrote) and the daemon always
  returns `null` for it. A profile owns `identities_only` and
  `identity_files` separately, so one that lists keys leaves a linked
  connection's own IdentitiesOnly alone. A settings payload may omit
  `identities_only` (older clients do); it reads as `null`. Links recorded
  before keep their fingerprints, including ones that list
  `key_select_mode` among their fields, which then move to the profile's
  current fields without rewriting the Host block. The API implementation version is 0.109; Protocol remains 1.0.
- `identities_only_explicit_no` is an editable connection config field (a
  boolean in `EDITABLE_CONFIG_FIELDS`). The connection editor now edits
  `IdentitiesOnly` as Default / Yes / No on its own, with no key selection
  mode: `key_select_mode` stays the stored encoding (1 = `IdentitiesOnly yes`,
  2 = `IdentityFile` lines without it, 0 = neither), derived by the editor,
  and the flag lets choosing Default remove an authored `IdentitiesOnly no`.
  The API implementation version is 0.108; Protocol remains 1.0.
- `preview_login_profile_update(PreviewLoginProfileUpdateRequest(profile_id,
  settings))` returns `LoginProfileUpdatePreview(linked_count, replaced)`: the
  linked connections whose own values an edit would replace, because the
  edited profile starts setting that field. Requires `login_profiles.read`. The
  API implementation version is 0.107; Protocol remains 1.0.
- `connections.get_inherited_auth(host)` returns, as `EarlierDirective` lines,
  what a host would get for `PreferredAuthentications` and the per-method
  authentication switches if its own blocks set none of them: the first line
  of the files a launch reads that sets each, outside the host's own `Host`
  blocks. A keyword no line sets is absent (OpenSSH's default applies). Works
  for a host that is not saved yet. The connection editor uses it for a value
  reset after loading and for new connections. Requires
  `connections.config.read`. The API implementation version is 0.106;
  Protocol remains 1.0.
- A login profile applies only what it sets. `LoginProfileSettings.key_select_mode`
  and `forward_agent` are optional (`null` = not set); empty text and lists are
  not set. A linked connection keeps its own value for every field the profile
  leaves unset, and the dialog locks only the rows the profile sets. Links
  record a `v4:` fingerprint of the fields they own (link metadata `fields`),
  so editing anything else never detaches. Profiles stored by earlier versions
  read Automatic key selection and an off agent switch as not set. The API
  implementation version is 0.105; Protocol remains 1.0.
- Login profiles hold their authentication order and per-method switches as
  plain lines of `extra_ssh_config` (`PreferredAuthentications`,
  `PubkeyAuthentication`, `PasswordAuthentication`,
  `KbdInteractiveAuthentication`, `GSSAPIAuthentication`,
  `HostbasedAuthentication`), now accepted there. Lines a profile sets
  replace a linked connection's own; what it leaves unset stays the
  connection's (a key-login profile no longer removes a connection's
  password-first order). `LoginProfileSettings.auth_method` and
  `pubkey_auth_no` are deprecated: a profile created, updated or stored with
  `auth_method` 1 or `pubkey_auth_no` true is converted to those lines and
  reads back with 0 and false. Links applied from now on record a `v3:`
  fingerprint of what the profile owns; links recorded before keep their
  fingerprint until the profile is next applied. Preview changes no longer
  report `auth_method` or `pubkey_auth_no`; the lines appear under `extra`.
  The API implementation version is 0.104; Protocol remains 1.0.
- A connection's authentication settings are plain Host-block lines.
  `PreferredAuthentications` and `PubkeyAuthentication` are no longer
  generated by the writer: like `PasswordAuthentication`,
  `KbdInteractiveAuthentication`, `GSSAPIAuthentication` and
  `HostbasedAuthentication`, they are carried in `extra_ssh_config` exactly as
  the block writes them, and a save that does not change them leaves them as
  written. `auth_method` and `pubkey_auth_no` in a config patch still work:
  password login puts `keyboard-interactive,password` first in the order
  (OpenSSH's order otherwise) unless it already puts `password` ahead of
  `publickey`; key login removes such an order and `PubkeyAuthentication no`;
  `pubkey_auth_no` sets or removes `PubkeyAuthentication no`. Read back,
  `ConnectionDetails.authentication_method` and
  `ConnectionEditorDetails.pubkey_auth_no` are derived from those lines. A
  saved password no longer changes the order, and lists earlier versions
  wrote are no longer rewritten. The API implementation version is 0.103;
  Protocol remains 1.0.
- Login profiles gain a `proxy_command` field, shown as its own Proxy command
  row in the profile editor, matching the connection dialog. When the profile
  sets a command, that command is written to each linked connection and a
  later edit of the connection's command detaches the profile. When the row
  is empty, the connection keeps its own ProxyCommand. Extra SSH options
  reject a `ProxyCommand` line; a profile file that still stores one loads
  that command into the field. The API implementation version is 0.102;
  Protocol remains 1.0.
- `connections.list_config_syntax_errors()` returns a `ConfigSyntaxError` for
  every line that makes OpenSSH refuse the SSH configuration a launch reads:
  the file, the line and OpenSSH's own text for it (an opaque diagnostic).
  OpenSSH is asked (`ssh -G`), so a line in any block or included file it
  reads is found. Empty when the configuration is accepted, and when OpenSSH
  could not be asked. The main window shows a banner while there is one,
  since no SSH connection starts until it is corrected. `EffectiveConfigComparison.earlier`
  is now filled also when `available` is false for that reason. Requires
  `connections.config.read`. The API implementation version is 0.101;
  Protocol remains 1.0.
- `connections.list_config_conflicts()` returns a `ConfigConflict` for every
  saved SSH host whose own Host block sets a value that an earlier block
  (`Host *`, `Match all`, ...) already decides, so the host's value is never
  used. Each carries the host, the keyword, the unused value and the
  `EarlierDirective` that wins. Only the files are read: a `Match` block only
  OpenSSH could judge is left out. The main window uses it for a notice
  that returns only for conflicts the user has not dismissed. Requires `connections.config.read`. The API
  implementation version is 0.100; Protocol remains 1.0.
- `connections.get_earlier_directives(host)` returns the `EarlierDirective`
  values the SSH configuration already decides for a host that has no block
  yet. A new Host block is appended to the end of the root file, so every
  applicable line precedes it. The connection editor asks it for the alias of
  a new connection, to mark a field whose value would not be used. Requires
  `connections.config.read`; an alias that is not a valid Host name yields an
  empty list. The API implementation version is 0.99; Protocol remains 1.0.
- A launch of a saved SSH host now resolves exactly as `ssh <alias>` does.
  Nothing from the connection's own Host block is repeated on the command
  line, so OpenSSH's first-value-wins precedence applies between that block
  and any `Host *` or `Match` block before it. The launch names no `-F` file
  when the configuration root is the user's `~/.ssh/config` (OpenSSH then
  also reads `/etc/ssh/ssh_config`); any other root is passed whole, also for
  a host declared in an included file. `connections.get_effective_config`
  resolves the same way.
- `EffectiveConfigComparison.earlier` lists the options a block before the
  host's own block already decides, as `EarlierDirective` values (`key`,
  `value`, `block`, `file`, `line`), one per keyword. A value the host's own
  block gives for one of them is not used; frontends mark those fields.
  Options OpenSSH accumulates (`IdentityFile`, the forwards, `SetEnv`, ...)
  never appear. The field is additive and optional on the wire.
- The keepalive (`ssh.apply_default_keepalive`) is a fallback, not an
  override: `ServerAliveInterval` is sent only for a host whose resolved
  configuration sets none, and `ServerAliveCountMax` only while the resolved
  count is OpenSSH's default. `GlobalSshOverrides.forced_options` therefore
  no longer lists the keepalive pair.
- The API implementation version is 0.98; Protocol remains 1.0.
- `GlobalSshOverrides.forced_options` lists every `Keyword=value` a launch
  sends ahead of a connection's own options: the override fields as composed,
  the free-form options, the legacy-algorithm and multiplexing options, and the
  keepalive pair (`ServerAliveInterval`, `ServerAliveCountMax`) while that
  switch is on. OpenSSH keeps the first value per keyword, so the list is in
  launch order. Frontends use it to tell which of a connection's settings are
  overridden. It is read-only (not a patch field), outside the revision, and
  additive and optional on the wire; the API implementation version is 0.97;
  Protocol remains 1.0.
- `connections.get_effective_config` resolves the effective side the way a
  terminal launch does: those same options first, then the options the launch
  re-emits from the connection's own Host block (which is why an earlier
  `Host *` does not override them). The authored side is unchanged.
- `GlobalSshOverrides` gains two fields, with matching
  `UpdateGlobalSshOverridesRequest` patch fields. `address_family` is `""`
  (not sent), `inet` (IPv4 only) or `inet6` (IPv6 only) and is sent as
  `-o AddressFamily=`. `legacy_algorithms` is a boolean that re-enables old key
  exchange, host key and cipher algorithms for legacy devices; the daemon
  appends them with the `+` form, limited to what the installed OpenSSH still
  supports. Both are additive and optional on the wire; the API implementation
  version is 0.96; Protocol remains 1.0.
- `GlobalSshOverrides.extra_options` (and the matching
  `UpdateGlobalSshOverridesRequest` patch field) holds free-form SSH options:
  a list of `Keyword=value` strings, each sent last as one `-o` argument. A
  patch accepts `Keyword value` too and stores the canonical form. Only shape
  is validated, plus two refusals: config-file structure (`Host`, `Match`,
  `Include`) and options that have their own override field or app setting
  (`ConnectTimeout`, `StrictHostKeyChecking`, `Compression`, `LogLevel`,
  `ServerAlive*`, `Control*`). The field is additive and optional on the
  wire; the API implementation version is 0.95; Protocol remains 1.0.
- `GlobalSshOverrides` and `UpdateGlobalSshOverridesRequest` lose four fields:
  `batch_mode`, `connection_attempts`, `server_alive_interval` and
  `server_alive_count_max`. A global `BatchMode` or `ConnectionAttempts` is no
  longer offered; keepalive is the single app setting
  (`ssh.apply_default_keepalive` with `ssh.default_keepalive_interval` /
  `ssh.default_keepalive_count`). The settings file moves to `config_version`
  6; the upgrade drops the two removed values and moves a saved keepalive
  override into the app keepalive, turning it on. Fields are removed, so the
  API implementation version is 0.94; Protocol remains 1.0.
- `GlobalSshOverrides.batch_mode` and `GlobalSshOverrides.compression` (and the
  matching `UpdateGlobalSshOverridesRequest` patch fields) are tri-state
  strings: empty means don't set (nothing injected), `yes` / `no` inject the
  matching `-o BatchMode=` / `-o Compression=` value. They were booleans where
  `false` meant unset and `true` meant force-yes, so force-no was impossible.
  The settings file moves to `config_version` 5; the upgrade maps `true` →
  `yes` and `false` → empty. Type and accepted values change, so the API
  implementation version is 0.93; Protocol remains 1.0.
- `GlobalSshOverrides.strict_host_key_checking` and the matching
  `UpdateGlobalSshOverridesRequest` patch field accept the empty string, which
  means "do not configure": no `StrictHostKeyChecking` option is sent and
  OpenSSH resolves it from the user's SSH configuration. It is the new default
  (previously `accept-new`, which was sent on every launch and overrode a
  `Host *` value). The settings file moves to `config_version` 4; the upgrade
  turns a saved `accept-new` into the empty value once and keeps an explicit
  `yes`/`no`/`ask`. New accepted value and default, so the API implementation
  version is 0.92; Protocol remains 1.0.
- `ConnectionStoreSnapshot.ssh_config_unavailable` (new enum
  `SshConfigUnavailableReason`: `dangling_link`, `permission_denied`,
  `sandbox_hidden`, `unreadable`, `invalid`) and
  `ConnectionStoreSnapshot.ssh_config_unavailable_path` (wire fields sent only
  when a reason is set) say why the daemon could not read the selected SSH
  config and which path is at fault: a link it cannot follow (inside the
  Flatpak usually a NixOS Home Manager link into `/nix/store`), a folder or
  file that refuses access, a folder the Flatpak sandbox does not share, an
  included file it cannot read, or a config it cannot parse. While a reason
  is set the store holds no SSH connections and refuses every change with
  `ssh_config_read_only`, instead of reconciling saved identities, groups and
  metadata against an empty config; a config that cannot be read at startup
  no longer stops the daemon. These replace the unreleased
  `ssh_config_missing_link_target` (0.90), now `dangling_link` with its
  target as the path. New fields and enum, so the API implementation version
  is 0.91; Protocol remains 1.0.
- `ConnectionStoreSnapshot.ssh_config_missing_link_target` (wire field
  `ssh_config_missing_link_target`, sent only when set) is the absolute target
  of a root SSH config that is a link the daemon cannot see -- inside the
  Flatpak usually a NixOS Home Manager link into `/nix/store` -- so a frontend
  can explain an empty list instead of showing nothing. New field, so the API
  implementation version is 0.90; Protocol remains 1.0.
- A linked `~/.ssh/config` (Home Manager, GNU Stow, chezmoi) is followed the
  way OpenSSH follows it: writes go to the file the link names, in place, and
  the link survives. A file the daemon cannot write is now reported instead of
  failing generically: new error code `ssh_config_read_only` on SSH connection
  writes and raw SSH config saves; `ConnectionSummary.config_read_only` (wire
  field `config_read_only`, sent only when true) marks an SSH connection whose
  Host block lives in such a file; and `ConnectionStoreSnapshot.ssh_config_read_only`
  (sent only when true) says the root config cannot take a new SSH
  connection. Non-SSH connections are never marked. New error code and
  fields, so the API implementation version is 0.89; Protocol remains 1.0.
- New client method `run_pre_connect` with wire method
  `connections.run_pre_connect` (capability `sessions.write`), taking a
  `connection_id` and the `scope_id` its notices are published under and
  returning `{"proceed": bool}`. It runs a connection's pre-connection steps
  for a launch the frontend owns -- the embedded RDP tab -- which skipped them
  until now. Pre-connection steps gain Wake-on-LAN: `PreCommandStage` gains
  `wake`, published before a knock or command when the connection has a
  `wol_mac` and its host does not answer (`wol_on_connect` metadata, on by
  default, turns it off). A wake that timed out finishes with `timed_out`, one
  whose packet could not be sent with `start_failed`; neither refuses the
  launch. New method and enum value, so the API implementation version is 0.88;
  Protocol remains 1.0.
- Bitwarden backup exports too large for a secure note are now stored as an
  attachment on the note, when the account has attachments (Bitwarden Premium or
  Vaultwarden). The note limit is corrected to 7,439 characters, because the
  server's 10,000 applies after encryption. `SecretTransferMessageCode` gains
  `bitwarden_attachment_needs_premium`, a warning on an export the account
  cannot store, and `bitwarden_attachment_restore_needs_premium`, the error on
  a preview or import of an attachment backup without Premium. New enum values,
  so the API implementation version is 0.87; Protocol remains 1.0.
- `get_terminal_input_status` (`terminal.input_status`, capability
  `terminal.input`) takes the new `TerminalInputStatusRequest` and returns the
  new `TerminalInputStatus` with the session input queue's `queued_bytes` and
  `capacity_bytes`, so a client can split input over the 64 KiB frame limit and
  send it no faster than the remote reads it. New method and models, so the API
  implementation version is 0.86; Protocol remains 1.0.
- `SecretTransferMessageCode` gains four merge-restore warnings, returned in
  `SecretTransferResult.warnings` by every backup import in merge mode:
  `merge_global_rules_skipped` (`count`: `Host *`, `Match` and other global
  stanzas the backup had that merge never writes),
  `merge_partial_name_collision` (`count`, `hosts`: multi-name `Host` lines
  imported only for their new names), `merge_existing_hosts_kept` (`count`,
  `hosts`: backup hosts not imported because this machine defines a host of
  that name differently) and `merge_host_routed_through_existing` (`host`,
  `via`: an imported host whose `ProxyJump` or `ProxyCommand` now goes through
  this machine's own `via`). New enum values, so the API implementation
  version is 0.85; Protocol remains 1.0.
- `delete_connections` (`connections.delete_many`, capability
  `connections.write`) takes the new `DeleteConnectionsRequest` and returns
  the new `DeleteConnectionsResult`. It deletes every listed connection with
  one SSH config replacement per declaring file and one
  `connection_store.changed` event. An unknown id fails the whole request
  with `connection_not_found`, and any reported failure restores every
  touched file, so nothing is deleted. Hosts in one file are crash-safe
  together; hosts spread over several Include files are committed file by
  file, so a daemon killed between those commits can leave the earlier
  files' hosts deleted. Deleting several selected connections in the sidebar
  uses it. New method and models, so the API implementation version is 0.84;
  Protocol remains 1.0.
- `PluginSessionFailureCode` gains `serial_plink_unavailable` and
  `serial_plink_terminal_options_unsupported` (no parameters): on Windows a
  serial connection opens its COM port with PuTTY's `plink -serial`, and
  these report plink missing or a line-ending, local-echo or log option it
  cannot honour. New enum values, so the API implementation version is
  0.83; Protocol remains 1.0.
- `RememberPolicy` gains `remember_for_session`, guarded by the new
  `interactions.session_secrets` capability: the daemon keeps an accepted
  password or passphrase in memory until it exits and autofills later
  prompts for the same connection or key, dropping it when a prompt repeats.
  New enum value and capability, so the API implementation version is 0.82;
  Protocol remains 1.0.
- `UnsavedHostCheckRequest` gains `target`, `(field, value)` pairs naming a
  target that has no host (serial's `device`, a container, a pod); it is sent
  as a JSON object and only when non-empty. `check_unsaved_host` now answers
  for every protocol: a mosh, telnet or RDP destination is saved when a
  connection of that protocol has the same host, and the same user and port
  when they are given; a hostless one when a connection of that protocol has
  the same `target` values. A saved SSH connection no longer stands in for
  another protocol. The save prompt uses it to offer saving any unsaved
  target opened from the search box. New field, so the API implementation
  version is 0.81; Protocol remains 1.0.
- `open_transient_connection` (`connections.open_transient`, capability
  `sessions.write`, plus `connections.write` and, with a `config_patch`,
  `connections.config.write`, as `create_connection` needs) takes a
  `CreateConnectionRequest` and returns the
  `ConnectionDetails` of a connection the daemon can open but never stores:
  `open_session` accepts its id until the daemon exits. Nothing is written to
  the SSH config or `connections.json`, and the connection is not listed. An
  SSH target launches through a private config holding its Host block followed
  by `Include` of the user's SSH config, so the user's `Host` patterns still
  apply. This is what opens `ssh user@host`, `mosh user@host` or
  `telnet host 2323` typed into the search box or passed on the command line
  without saving them first. New method, so the API implementation version is
  0.80; Protocol remains 1.0.
- `set_connection_layout` (`connections.set_layout`, capability
  `connections.groups`) takes the new `SetConnectionLayoutRequest` (ungrouped
  connection order plus a `GroupLayout` per group: parent, connections in
  order, sibling position by list order) and replaces the whole arrangement
  in one commit, returning the store generation. It must place exactly the
  existing connections and groups, otherwise it fails with
  `stale_connection_state`. Dragging in a sorted sidebar saves the sorted
  view as the manual order with it, and its Undo restores the previous
  arrangement. New method and models, so the API implementation version is
  0.79; Protocol remains 1.0.
- `sftp_resolve_ids` (`sftp.resolve_ids`, capability `sftp.metadata`) takes
  the new `SftpResolveIdsRequest` (up to 1024 uids and gids) and returns the
  new `SftpIdNames`: the server's user and group names for those ids, in
  request order, `null` where the server has none. It uses OpenSSH's
  `users-groups-by-id@openssh.com` (OpenSSH 9.1+); a server without the
  extension fails with `remote_unsupported_operation`. The file manager's
  properties dialog shows remote owners by name instead of numeric ids. New
  method and models, so the API implementation version is 0.78; Protocol
  remains 1.0.
- `SftpCopyRequest.as_operation` (wire field `as_operation`, sent only when
  true) runs a single-file `sftp.copy` as a cancellable operation that
  returns an `OperationSummary`, like a recursive copy. The plain request
  waits for the whole copy, so a large file outlasted the client's 5 s
  request timeout and the client tore down its daemon connection while the
  copy carried on. The operation reports byte progress, can be cancelled
  between blocks, removes a partial destination, and reports as
  `sftp_copy_tree` so older clients can still decode it. Without the flag the
  reply shape is unchanged. API implementation version is 0.77; Protocol
  remains 1.0.
- `start_transfer_batch` (wire `transfers.batch.start`, capability
  `transfers.batch`) runs several upload or download items as one transfer:
  one queue slot, one byte total, one terminal state. New models
  `StartTransferBatchRequest`, `TransferItem` and `TransferItemFailure`;
  `TransferSummary` gains `items_total`, `items_done` and `item_failures`,
  sent on the wire only for batch transfers. A failed item does not stop the
  batch; the batch ends `failed` when any item did. `transfer.item_completed`,
  declared since 0.10, is now emitted once per batch item or pipelined window.
  API implementation version is 0.76; Protocol remains 1.0.
- `PluginSessionFailureCode.TELNET_UNAVAILABLE` (`telnet_unavailable`,
  parameter `program`: `telnet`) reports a missing telnet client; a telnet
  connection without a host now reports `host_required`. Both previously
  surfaced as `start_failed` with an untranslated message. API
  implementation version is 0.75; Protocol remains 1.0.
- `SessionFailureCode` gains `PROCESS_EXITED` (`process_exited`, parameter
  `status`) and `PROCESS_FAILED` (`process_failed`), the protocol-neutral
  reasons for non-SSH sessions. A telnet refusal or a serial console exiting
  non-zero no longer reports `ssh_diagnostic`, `ssh_exited` or
  `auth_incomplete`; SSH sessions are unchanged. API implementation version
  is 0.74; Protocol remains 1.0.
- `ConnectionSummary.target_summary` (wire field `target_summary`, sent only
  when non-empty) describes a non-SSH connection's target in one line —
  `web · podman`, `/dev/ttyUSB0 @ 115200` — from its built-in protocol
  backend's `summary()`. Empty for SSH and for third-party protocols; list
  views fall back to the host. `PluginSessionFailureCode` gains
  `SERIAL_DEVICE_ACCESS_DENIED` (`serial_device_access_denied`, parameters
  `device` / `group`: the group to join) and
  `SERIAL_SCREEN_TERMINAL_OPTIONS_UNSUPPORTED`
  (`serial_screen_terminal_options_unsupported`, parameters
  `fallback_program` / `preferred_program`) for line-ending, echo and log
  options only picocom provides. API implementation version is 0.73;
  Protocol remains 1.0.
- `PluginSessionFailureCode.RDP_CLIENT_UNAVAILABLE` (`rdp_client_unavailable`,
  parameters `preferred_program` / `fallback_program`) reports a missing
  FreeRDP 3 client for the new built-in `rdp` protocol. A bad
  `extra_rdp_args` field reuses `arguments_invalid`. API implementation
  version is 0.72; Protocol remains 1.0.
- Login profiles are localized in the frontend. `LoginProfileFieldChange`
  drops `label` and names its setting with the new `LoginProfileField`;
  `before`/`after` are raw values instead of English display text. Rejected
  `login_profiles.*` requests name a `LoginProfileErrorReason` in the error
  details under `login_profile_error` (plus `keyword` for
  `extra_managed_option`). API implementation version is 0.71; Protocol
  remains 1.0.
- Login profiles: reusable authentication bundles linked to SSH connections
  explicitly or through groups, resolved by the daemon into each linked Host
  block. New capabilities `login_profiles.read` / `login_profiles.write`,
  client methods `get_login_profiles`, `create_login_profile`,
  `update_login_profile`, `delete_login_profile`,
  `preview_login_profile_assignment`, `assign_login_profile`,
  `set_group_login_profile` and `set_login_profile_secret` (protected secret
  transport), daemon methods `login_profiles.*`, the models in
  `sshpilot.api.models.login_profiles`, and the `login_profiles.changed`
  event. API implementation version is 0.70; Protocol remains 1.0.

- Recursive `sftp.remove` refuses the filesystem root, `.`, `~`, `..`
  chains, and the service's login directory with `VALIDATION_FAILED` and the
  new `SftpFailureCode.recursive_delete_protected_path`. Operation failures
  carry it as the structured `SftpFailure`; a direct RPC rejection names it in
  the error details under `sftp_failure_code`, so GTK translates it instead of
  showing the daemon's English message. The recursive copy/move rejection
  `directory_cannot_be_copied_into_itself` now names its reason under the
  same key. API implementation version is 0.69; Protocol remains 1.0.
- `update_identity_configuration` rejects socket changes unless the `custom`
  provider is selected (`VALIDATION_FAILED` /
  `custom_socket_not_applicable`). Non-custom providers such as `auto` keep
  the system default agent; a no-op empty-socket request remains allowed.
- Multi-path `sftp.remove`: an additive optional `paths` list on
  `SftpPathRequest` deletes several non-directory targets in one RPC. The
  daemon pipelines `FXP_REMOVE` (and recursive tree deletes pipeline sibling
  file children the same way). Multi-path non-recursive remove returns
  `SftpRemoveResult` with per-path failures; single-path non-recursive still
  returns `null`. Recursive multi-path remove stays one `sftp_remove_tree`
  operation. API implementation version is 0.68; Protocol remains 1.0.
- `sftp_filesystem_usage` (`sftp.filesystem_usage`, capability
  `sftp.metadata`) returns the new `SftpFilesystemUsage` — total, free, and
  available bytes of the remote filesystem holding a path — from OpenSSH's
  `statvfs@openssh.com`. Servers without the extension fail with
  `remote_unsupported_operation`. The file manager's properties dialog shows
  remote free space, and the SSH-server backup pre-check now knows it. New
  method and model, so the API implementation version is 0.67; Protocol
  remains 1.0.
- Generic daemon session failures now carry a strict `SessionFailureCode`,
  separate machine `ErrorCode`, exact parameters, and an optional opaque
  diagnostic. GTK translates known startup, authentication, queue, termination,
  and SSH exit reasons before formatting; OpenSSH and PTY diagnostics remain
  untranslated. This replaces the generic `{code, message}` session failure
  wire shape in API 0.66. `PluginSessionFailure` and Protocol 1.0 are unchanged.
- Ásbrú import previews and results now carry `AsbruImportMessage` values in
  `warnings`, `errors`, `partial_failures`, and the result `message`. Each value
  has a stable `AsbruImportMessageCode`, exact string parameters, and a separate
  opaque diagnostic. GTK translates known reasons and pluralizes connection,
  group, and skipped nickname counts. The Ásbrú wire model changes in API 0.65;
  Protocol remains 1.0. Generic error and backup models are unchanged.
- Host Info summary failures now carry a strict `HostInfoFailure` with a stable
  reason, machine `ErrorCode`, exact parameters, and a separate opaque
  diagnostic. GTK and WebKit translate the same reason before formatting;
  unreadable remote output is returned as a structured failure instead of a
  rendered daemon exception. This changes the Host Info wire model, so the
  API implementation version is 0.64. Protocol remains 1.0, and the shared
  `ServiceFailure` contract is unchanged.
- Direct SFTP RPC failures now use their existing `ErrorCode` values as the
  presentation contract instead of transporting rendered English messages.
  GTK maps those codes to gettext messages and keeps an optional raw SFTP
  server diagnostic separate. The `ErrorData` shape and error-code inventory
  are unchanged, so that direct-error change required no API bump.
- Daemon-only retirement repairs now preserve protected broadcast input
  registration, truthful operation-mode recovery, atomic reconnect publication,
  and cross-process shared-settings transactions. These are implementation
  correctness fixes within the current contract; no downgrade or
  frontend backend fallback is supported.

## API 0.63 (current)

### API 0.63 A knock or a command, not both

- New metadata key `pre_command_mode` and model `PreCommandMode`
  (`knock`/`command`). A connection uses one half or the other; both are
  stored, so switching between them in the editor does not destroy what was
  typed, but only the selected one runs. `PreCommandSettings` gains `mode`
  and the derived `runs_knock`/`runs_command`, and `configured` now answers
  for the live half alone.
- Alternatives rather than layers because composing them is the rare case and
  the escape hatch already covers it: someone who needs a knock *and* a VPN
  writes both into one shell line. Offering the two together would have asked
  every user to reason about an ordering question that only the escape
  hatch's users have — and that ordering was wrong in 0.62, which ran the
  sequence first even though a command that brings up a VPN has to run before
  a host behind it can be knocked at all.
- The mode is stored rather than inferred from which field is empty, because
  inference cannot tell "I chose a command and have not written it yet" from
  "I chose a knock": clearing a command to disable it would silently reopen
  the connection in knock mode. An absent key resolves to whichever half is
  set, so every connection written before this keeps running what it ran.

## API 0.62

### API 0.62 Native port-knock sequences

- Per-connection metadata gains `pre_command_knock`, a knock sequence in
  `knock(1)` syntax (`7000,8000,9000`, or `7000:udp 8000:tcp`). The daemon
  sends it itself with plain sockets before the pre-connection command runs;
  the two compose, sequence first. `PreCommandSettings` gains `knock_sequence`
  and `hostname`, and exposes the parsed `knock_steps`.
- Knocking natively rather than shelling out to `knock` is what makes the
  feature work in the Flatpak at all: no knock tool is installed in the
  sandbox and none can be, so the command path has to leave via
  `flatpak-spawn --host` and hope the user installed one there. A knock is
  only a TCP SYN or a UDP datagram to a closed port, so a socket reproduces
  it exactly, on every platform, with nothing to install. The command field
  stays for `fwknop`, whose encrypted single-packet authorisation is a real
  protocol and not a port sequence.
- New models `KnockProtocol`, `KnockStep` and `PreCommandStage`, plus
  `parse_knock_sequence`/`format_knock_sequence`. `PreConnectionCommandNotice`
  and `PreCommandTestResult` gain `stage`, so a frontend can say "Sending the
  port knock…" rather than naming a command the connection never configured.
  A knock notice carries no exit code — a knock runs no process — and that is
  enforced by the model.
- `test_pre_command` gains an optional `knock` parameter, so the editor's Test
  button exercises the sequence the same way a launch would. Additive: an
  older caller that omits it is unaffected.
- A knock that cannot be sent reports `START_FAILED`, the existing reason for
  "nothing ran", rather than adding one every frontend would have to learn.
  A *refused* or *dropped* knock is not a failure: a knocked port is meant to
  be silent, so refusal and timeout both prove delivery and are the normal
  case. Only the unreachable family (`ENETUNREACH` and friends) counts as a
  failure to send.

## API 0.61

### API 0.61 Pre-connection command settings and Test

- The pre-connection command moves out of `config_patch` and into per-connection
  **metadata** (`pre_command`, `pre_command_timeout`, `pre_command_abort`),
  where Wake-on-LAN already lives. It is an app-owned action that happens
  before connecting, not an SSH directive, and a `# sshpilot:PreCommand`
  comment in `~/.ssh/config` invited the reader to believe OpenSSH honoured
  it. Metadata is JSON, so a multi-line command needs no escaping, and it
  applies to every protocol — `PLUGIN_EDITABLE_CONFIG_FIELDS` and the
  plugin-specific `config_patch` allowance added in 0.60 are withdrawn as
  unnecessary. `record.data` is still read as a fallback, so connections
  written by an older build keep working.
- New models `PreCommandSettings` and `PreCommandTestResult`.
  `PreConnectionCommandNotice` gains `aborted` and `output`. `output` is
  carried only on a finished, failed notice and is bounded: a shell shows
  you a failing command's own words, and the terminal tab is where a user
  is already looking. Success stays silent, as it does in a shell.
- New client method `test_pre_command` with wire method
  `connections.test_pre_command` (capability `connections.config.read`). It
  runs a supplied command once and returns its reason, exit status, duration
  and bounded output, so the editor's Test button exercises the same path a
  launch would rather than a frontend-local imitation.
- A connection may now refuse its launch when the command fails
  (`pre_command_abort`, off by default). Protocol stays v1.

## API 0.60

### API 0.60 Pre-connection command notices

- The connection's pre-connection command (`pre_command`, stored as the
  `# sshpilot:PreCommand` config comment) is now executed by the daemon
  launcher rather than by the GTK frontend, and it runs for every launch kind
  — terminal, SFTP, forward, SCP, remote command and `ssh-copy-id` — plus the
  external-terminal launch. Previously only in-app terminal tabs ran it, so a
  knock-gated host refused every other path.
- New event `connection.pre_command` (`EventType.PRE_CONNECTION_COMMAND`)
  carrying `PreConnectionCommandNotice`, with new enums
  `PreCommandLaunchKind`, `PreCommandPhase` and `PreCommandReason`. The notice
  carries a stable reason code, an exit status and a duration — never the
  command text, its output, or a rendered sentence. Frontends show the running
  phase inline and alert on a finished phase whose reason is not `ok`.
- Plugin-protocol connections may now carry `pre_command` in `config_patch`,
  which `connections.create`/`connections.update` previously refused outright
  for any non-SSH protocol. New `PLUGIN_EDITABLE_CONFIG_FIELDS` names that
  subset so a client filter and the daemon's validation cannot disagree; every
  other key in `EDITABLE_CONFIG_FIELDS` stays refused for them. Docker over
  `ssh://` and Mosh open real SSH connections, so a host behind port knocking
  has to be reachable from those too. `extract_plugin_data` excludes the same
  keys, so the value is stored as configuration and never also as plugin data.
  This widens what a request may contain and rejects nothing that was
  previously accepted, so no client has to change.
- The step never fails a launch, so no existing failure vocabulary changed:
  `SessionFailure`, `SftpFailureCode`, `ScpFailureCode` and
  `IdentityFailureCode` are untouched, and no `ErrorCode` was added.
- Bumped `API_IMPLEMENTATION_VERSION` because the event inventory and the
  model surface grew. `PROTOCOL_VERSION` stays `1.0`: the framing, the
  envelope shapes and every existing method are unchanged.

## API 0.59

### API 0.59 Public keys from online identities

- New client method `fetch_public_keys` with wire method
  `authorized_keys.fetch` (capability `identity.read`). It performs the fetch
  step of `ssh-import-id` in the daemon — `gh:`, `gl:`, `lp:` user IDs or any
  HTTPS URL such as `https://github.com/user.keys` — and returns validated,
  option-free key lines labelled `# ssh-import-id <source>` as
  `ImportedPublicKeyList`. New models `FetchPublicKeysRequest`,
  `ImportedPublicKey`, `ImportedPublicKeyList`. Protocol stays v1.

## API 0.58

### API 0.58 Host Info listening-port bind address

- `ListeningPort` gained `address` (bind host from `ss`/`netstat`, empty when
  unknown). Older wire payloads without `address` still decode. Frontends use
  it to decide between a local forward and a direct browser URL when opening
  well-known web UIs from Host Info. Protocol stays v1.

## API 0.57

### API 0.57 Ásbrú Connection Manager import

- New client methods `preview_asbru_import` and `import_asbru`, with wire
  methods `connections.preview_asbru_import` and `connections.import_asbru`
  (capability `connections.write`). They parse Ásbrú's **Export selected
  connections** YAML in core, dry-run against the current store, then create
  missing groups and SSH hosts (ProxyJump + local/remote forwards) through the
  existing connection mutation path. Duplicate nicknames are skipped; Ásbrú
  expect/macros/variables and non-SSH methods are not imported. Protocol stays
  v1.

## API 0.56

### API 0.56 deploy a pasted public key via ssh-copy-id

- `DeployKeyRequest` now accepts exactly one of `key_id` (daemon key store) or
  `public_key` (a single OpenSSH public-key line). Pasted text is validated on
  the request, written to a daemon-owned temporary `.pub` for native
  `ssh-copy-id -i`, then removed. The key-id wire shape is unchanged when
  `public_key` is omitted, so existing deploy callers stay compatible.
  Protocol stays v1.

## API 0.55

### API 0.55 multiplexed Host Info probes

- `BroadcastExecutionPolicy` gained `require_master` (default `False`, omitted
  from the wire unless `True`, so old clients and servers interoperate
  unchanged). When set, the daemon injects its shared multiplex fragment
  (`ControlMaster=auto` + `ControlPath` + `ControlPersist`) into the command's
  SSH option argv (before the destination) so OpenSSH treats it as options.
  That forced fragment is first among ControlMaster values, so it wins over
  both a disabled `ssh.controlmaster` preference and an authored per-host
  `ControlMaster` / `ControlPath` — Host Info must hold a master even when
  multiplexing is otherwise off.
- Every Host Info probe (`FULL`, `LIVE`, `NETWORK_COUNTERS`) now sets
  `require_master`. The interactive gather authenticates once and becomes the
  master; the autofill-only samples ride it instead of re-authenticating. This
  fixes live CPU utilization (which exists only between two readings) on
  connections whose password was typed but not stored, where every sample used
  to fail authentication silently. Ordinary broadcasts default to `False` and
  are unchanged: commands that can prompt or autofill from the store need no
  lingering authenticated transport. Protocol stays v1.

## API 0.54

### API 0.54 CPU utilization, live sampling and the rest of what /proc says

- `HostInfoSnapshot` gained `cpu_times`: the cumulative jiffy counters of
  `/proc/stat`, the aggregate line first and then one entry per logical
  processor. These are counters, not percentages -- a utilization exists only
  between two readings -- and `sshpilot.core.host_info.rates` turns a pair of
  them into a `CpuUtilization`. The snapshot previously carried no CPU
  utilization at all, so frontends were dividing the one-minute load average by
  the CPU count and labelling the result "CPU", which reports something else
  entirely on a host stalled on I/O.
- `HostInfoProbe` gained `LIVE`, a probe that reads `/proc/net/dev`,
  `/proc/stat`, `/proc/meminfo` and `/proc/loadavg` in one round trip, and
  `HostInfoSummary` gained `live`, carrying its `LiveSample`. It supersedes
  `NETWORK_COUNTERS`, which still works and still means exactly what it did:
  removing a wire value narrows the protocol for no gain. Like
  `NETWORK_COUNTERS`, a `LIVE` probe is autofill-only and never raises an
  interaction of its own.
- `HostInfoSnapshot` gained `cpu_pressure_some`/`cpu_pressure_full` and
  `memory_pressure_some`/`memory_pressure_full` alongside the I/O pressure it
  already reported. `/proc/pressure/cpu` publishes no `full` line, so that
  field is routinely `null` there rather than absent through a parse failure.
- `HostInfoSnapshot` gained `process_counts` (`ProcessCounts`), plus
  `context_switches` and `interrupts` from `/proc/stat`. A host whose `ps` has
  no `-o` -- every BusyBox one -- still reports `running` from
  `procs_running`, with the rest of the breakdown `null`.
- `FilesystemUsage` gained `options` from `/proc/self/mounts` and
  `inodes_total`/`inodes_used`/`inodes_free` from `df -i`. Inodes are the other
  way a filesystem fills: a host can sit at 3% of its bytes and still fail
  every write with ENOSPC. Filesystems with no fixed inode table report `null`
  rather than zero.
- `MemoryInfo` gained `active_bytes`, `inactive_bytes`, `shmem_bytes`,
  `dirty_bytes`, `writeback_bytes`, `slab_bytes` and `slab_reclaimable_bytes`.
  All are optional, because BusyBox and older kernels genuinely omit them and a
  zero would read as "none in use" rather than "not reported".

## API 0.53

### API 0.53 host information beyond what one session can see

- `HostInfoSnapshot` gained `os_id`, `os_version_id` and `architecture`. The
  distro identifier and version come from `/etc/os-release`, which the probe
  already read for `os_pretty_name`, and the architecture is the machine field
  of `uname -srm`, which `kernel` already carried. Inventory work needs the
  identifier and the architecture as fields, not as substrings of a display
  name.
- `listening_ports` reports every TCP port the host accepts on as
  `ListeningPort(port, process)`. The listening table was already parsed to
  decide socket direction and the SSH port, and everything else was discarded.
  The process name is empty when the host answered without privilege to name
  it.
- `processes` reports the host's own CPU ranking as `ProcessUsage(command,
  cpu_percent, memory_percent)`. `cpu_percent` is a share of one CPU as the
  host reports it, so it exceeds 100 for a busy multi-threaded process.
  BusyBox publishes no `%MEM`, so `memory_percent` is `null` there rather than
  carrying a share of virtual size under a memory label.
- `failed_units` reports systemd units in the failed state as
  `FailedUnit(name, description)`. A host without systemd reports none, which
  is indistinguishable from a healthy host -- neither has any to report.
- `host_keys` reports public SSH host key fingerprints as
  `HostKeyFingerprint(algorithm, fingerprint, bits)`. Public material only:
  the probe reads `/etc/ssh/ssh_host_*_key.pub` through `ssh-keygen -l` and
  never opens a private key.
- `io_pressure_some` and `io_pressure_full` carry `/proc/pressure/io` as
  `PressureStall(avg10, avg60, avg300)`, the share of each window spent
  stalled on I/O. Both are `null` before Linux 4.20 and on kernels built
  without PSI. Cumulative counters were considered and rejected: read once
  they describe the whole uptime rather than the present.

## API 0.52

### API 0.52 daemon-owned remote host information

- Added `start_host_info`, `get_host_info`, and `cancel_host_info` with the new
  `host_info.read` capability, served by daemon methods `hostinfo.start`,
  `hostinfo.get`, and `hostinfo.cancel`. The capability is advertised exactly
  when broadcast execution is available, because host information is a
  projection over the same daemon-owned execution path.
- The daemon owns the probe text and its parsing. Clients send a
  `HostInfoRequest` naming a connection and a `HostInfoProbe` (`full` or
  `network_counters`) and receive a typed `HostInfoSummary`; no frontend
  carries shell text or parses remote output.
- `HostInfoSnapshot` and its members (`CpuInfo`, `MemoryInfo`, `LoadAverage`,
  `FilesystemUsage`, `NetworkInterface`, `InterfaceCounters`,
  `TemperatureReading`, `LoginSession`, `SocketConnection`) carry values only:
  bytes as integers, temperatures as numbers, no localized or formatted text.
  A reading the host does not publish is `null` rather than a substituted
  default, so frontends can distinguish "unknown" from "zero".
- `operation.state_changed` is now delivered over the daemon event stream to
  the client that owns the operation. The event type, its payload, and the
  codec were already part of the contract, but the daemon forwarded no
  operation events, so a client could not observe its own long-running work
  finishing without polling. Delivery is scoped to the owning client because an
  `OperationSummary` names its owner and may carry a result.
- Additive only: no existing method, model, capability, or error changed, and
  the wire protocol stays at `1.0`.

## API 0.51

### API 0.51 structured builtin plugin session launch failures

- Bumped `API_IMPLEMENTATION_VERSION` because builtin Docker, Kubernetes,
  Mosh, and Serial launch-preparation failures in `SessionSummary.failure`
  now use the strict `PluginSessionFailure` wire object rather than the
  generic rendered `SessionFailure` text.
- The discriminated `kind: plugin_launch` object carries a stable
  `PluginSessionFailureCode`, the existing machine `ErrorCode`, strict
  technical parameters, and an optional opaque diagnostic. GTK maps the code
  to gettext, formats only after translation, and appends diagnostics
  unchanged.
- The generic `SessionFailure` model and its exact `{code, message}` wire shape
  remain unchanged for SSH startup, authentication, readiness, termination,
  runtime-exit, scheduling, and non-builtin-plugin failures.
- `PROTOCOL_VERSION` remains `1.0`; exact API implementation negotiation
  rejects mismatched peers before session traffic.

## API 0.50

### API 0.50 structured native SCP and identity failures

- Bumped `API_IMPLEMENTATION_VERSION` because native SCP `TransferSummary`
  failures and public-key deployment `OperationSummary` failures now use the
  strict `ScpFailure` and `IdentityFailure` wire objects instead of generic
  rendered `ServiceFailure` text.
- Both objects carry a stable presentation code, the existing machine
  `ErrorCode`, strict parameters, and an optional opaque diagnostic. GTK maps
  the presentation code to gettext and appends diagnostics unchanged.
- `ServiceFailure` and its `{code, message}` wire shape remain unchanged for
  authorized-key removal, broadcast, forwards, and every other consumer not
  selected by the native SCP backend or key-deployment operation kind.
- Protected secret interaction errors now identify the stable
  `protected_secret_interactions` capability in the existing `ErrorData.details`
  object. This additive detail uses the existing error wire shape.

## API 0.49

### API 0.49 structured SFTP summary failures

- Bumped `API_IMPLEMENTATION_VERSION` because SFTP lifecycle, recursive
  operation, and upload/download summaries now carry `SftpFailure` instead of
  a rendered English `ServiceFailure`. The strict SFTP wire object contains a
  stable presentation code, the existing machine `ErrorCode`, validated
  parameters, and an optional opaque server diagnostic.
- GTK maps `SftpFailureCode` values to gettext msgids, translates before
  formatting parameters, and appends diagnostics unchanged. SFTP producers do
  not call gettext and no dynamic path or server diagnostic becomes a msgid.
- The generic `ServiceFailure` model and its `{code, message}` wire shape remain
  unchanged for native SCP transfers, identity operations, forwards, and
  broadcast command results. Transfer backend and operation kind select the
  permitted failure model, preventing accidental cross-domain payloads.

## API 0.48

### API 0.48 plugin connection editor data

- Bumped `API_IMPLEMENTATION_VERSION` because `ConnectionDetails` and
  `ConnectionEditorDetails` now carry optional `plugin_data` so non-SSH
  FieldSpec values (serial device, docker container, k8s pod, mosh options,
  …) round-trip through `get_connection` / the connection editor.

## API 0.47

### API 0.47 structured backup/import presentation

- Bumped `API_IMPLEMENTATION_VERSION` because `SecretTransferResult` now
  carries structured `SecretTransferMessage` values for its primary message
  and ordered warnings instead of rendered strings, and backup preview methods
  now return a strict `SecretTransferPreview` rather than an untyped mapping.
- Backup/import producers return stable `SecretTransferMessageCode` values,
  validated JSON-safe parameters, and optional opaque diagnostics. Dynamic
  backup-section identifiers remain stable data and are mapped to localized
  labels only by GTK.
- GTK selects gettext templates, applies plural rules where counts affect the
  sentence, formats parameters after translation, and appends diagnostics
  unchanged. Backup, import, Bitwarden-note, SSH-server-backup, validation, and
  connection-store restore messages share this presentation boundary.

## Historical API entries

### API 0.46 structured secret status presentation

- Bumped `API_IMPLEMENTATION_VERSION` because `SecretUnlockResult`,
  `SecretOperationResult`, `BitwardenStatus`, and `RbwStatus` replace their
  free-text `message` field with required `message_code`,
  `message_parameters`, and `diagnostic` fields. Strict 0.45 decoders reject
  the new shape, while strict 0.46 decoders require it.
- Secret lifecycle producers now return stable `SecretMessageCode` values and
  validated non-secret parameters. Diagnostics returned by external tools such
  as `bw` remain unmodified in the separate `diagnostic` field and are never
  parsed as machine contracts.
- GTK maps only user-visible secret result codes to gettext msgids, translates
  at display time, formats parameters afterward, and appends any external
  diagnostic without translating it. Backend-unavailable `SshPilotError`
  envelopes use `secret_backend_unavailable` plus a structured backend value
  instead of a rendered English sentence.

### API 0.45 structured secret prompt presentation

- Bumped `API_IMPLEMENTATION_VERSION` because password-prompt metadata now
  includes the required `secret_prompt_kind` and `secret_prompt_parameters`
  fields. Strict 0.44 decoders reject those fields, while strict 0.45 decoders
  require them.
- Daemon-owned Bitwarden, KeePass, remembered-password, and backup-passphrase
  prompts now carry a stable `SecretPromptKind` plus validated, non-secret
  display parameters. They no longer use `username` and `hostname` to carry
  rendered English interface text.
- GTK maps each structured prompt kind to gettext msgids, translates at display
  time, and formats the validated parameters afterward. Ordinary SSH password
  prompts retain their existing username/hostname contract and carry a null
  prompt kind with an empty parameter object.

### API 0.44 clearable connection port

- Bumped `API_IMPLEMENTATION_VERSION` because `UpdateConnectionRequest.port`
  now accepts `""` to mean "clear the authored Port so the host inherits
  again". A 0.43 daemon validates the field as an integer in 1-65535 and
  rejects the empty string, so a newer client's clear request is not
  wire-compatible with it.
- This mirrors how an emptied `username` already clears `User`. Without it a
  port could never be un-authored: `None` means preserve for the core identity
  fields, so the editor had no way to express "no Port line", and every saved
  connection carried one — permanently overriding a global `Port`.
- Integer values and `UNSET`/`None` are unchanged; only the empty string is new.

### API 0.43 launch-command introspection

- Bumped `API_IMPLEMENTATION_VERSION` because `connections.get_launch_command`
  is a new method: a 0.42 daemon advertising `terminal.external_launch` does
  not implement it, so capability advertisement alone no longer implies the
  method is present.
- Returns the SSH argv a connection actually runs, as an
  `ExternalTerminalLaunchSpec` (no new model). It resolves with the `normal`
  interaction policy — the one a real in-app session launches with — unlike
  `prepare_external_terminal_launch`, which deliberately uses `none` and so
  adds `BatchMode=yes`/`StrictHostKeyChecking=yes`. That is right for handing a
  session to a terminal emulator but wrong as an answer to "what does this
  connection run", and such a command cannot prompt for a password or an
  unknown host key.
- Carries no secrets: only `SSH_AUTH_SOCK` crosses in the environment, and the
  daemon's private askpass transport is injected later by the interaction
  broker and is deliberately absent from this argv.

### API 0.42 authored-directive evidence

- Bumped `API_IMPLEMENTATION_VERSION` because `ConnectionEditorDetails` now
  carries `authored_directives` on every `connections.get_editor` response. A
  0.41 decoder's strict field-set check rejects unknown fields, so the added
  key is not wire-compatible with it. The field is decoded as optional, so a
  newer client still accepts a payload from a daemon that omits it.
- `authored_directives` lists the lowercased directives the SSH `Host` block
  itself authored. Everything else an editor displays is inherited — OpenSSH
  resolves it from a global block (`Host *`, `Match`) or its own defaults — and
  must not be presented as a value the user set. An empty tuple means "no
  evidence", never "authored nothing".
- This backs a behavior change in the launch path: only authored directives are
  re-emitted as command-line options, so an editor value can no longer be
  silently overridden by an earlier `Host *` block, while an unauthored one
  keeps inheriting. Defaults are never emitted.

### API 0.41 operation-mode file visibility

- Bumped `API_IMPLEMENTATION_VERSION` because `OperationModeResult` gained
  required-shape additive fields (`default_files`, `isolated_files`,
  `app_config_path`, `app_config_exists`) that a 0.40 decoder's strict
  field-set check would reject.
- Added `OperationModeFiles` (`root_config_path`, `known_hosts_path`,
  `imported_fragment_path`, and their `_exists` flags), resolved by the
  daemon for both the default and isolated SSH configuration scopes and
  returned on every `daemon.get_operation_mode`/`daemon.set_operation_mode`
  response, so a frontend can show which real files back each mode instead
  of a generic description.

### API 0.40 daemon-only retirement compatibility boundary

- Bumped `API_IMPLEMENTATION_VERSION` because protected command-input
  transport, session credentials, operation-mode recovery results, and
  unsaved-host request semantics are not wire-compatible with a 0.39 daemon.
- A resident daemon advertising API 0.39 is rejected with a restart/recovery
  result before any incompatible mutation is attempted. The client never
  falls back to plaintext secret transport or a frontend backend.
- Added daemon-owned session-credential replacement and explicit clearing;
  persistent password correction and deletion clear any temporary credential.
- Preserved omitted CLI ports as `None` in unsaved-host requests so OpenSSH
  aliases retain configured `Port` values; explicit `-p 22` remains an
  override, and ephemeral CLI projections do not claim durable IDs.
- Added `connections.clear_session_password` and documented protected-input
  lifecycle limits and ownership.

### API 0.39 (historical snapshot)

This snapshot is preserved exactly for compatibility testing. It predates the
0.40 protected-input, operation-mode-result, and unsaved-host contract changes;
it is not a current daemon/frontend pairing.

The entries below record superseded implementation stages. They are not
current production instructions; the current daemon-only contract is above.

### API 0.38

- Added the daemon-owned `daemon.get_operation_mode` status operation used by
  restore-safety UI.

### API 0.37

- Added the daemon-only client method contract for operation-mode transitions.

### API 0.36

- Bumped `API_IMPLEMENTATION_VERSION` to `0.36`; `PROTOCOL_VERSION` stays
  `1.0`. Added daemon-owned `daemon.set_operation_mode`, with semantic
  Default/Isolated requests, secure target preparation, live resource
  preconditions, rollback, confirmed mode and generation in the result.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.35`; `PROTOCOL_VERSION` stays
  `1.0`. Added daemon-owned `connections.check_unsaved_host`, which compares
  semantic destination facts against the authoritative connection snapshot
  without exposing SSH config paths or running OpenSSH in the frontend.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.34`; `PROTOCOL_VERSION` stays
  `1.0`. Added daemon-owned `connections.get_effective_config`, returning a
  generation-tagged authored-versus-effective OpenSSH comparison. Frontends no
  longer run `ssh -G` or select the active config root for this decision.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.33`; `PROTOCOL_VERSION` stays
  `1.0`. Added the daemon-owned `connections.prepare_external_terminal_launch`
  operation and `ExternalTerminalLaunchSpec`. External terminal launch argv is
  prepared from the daemon's active SSH configuration; only an approved agent
  socket environment addition may cross the API, and secret autofill is
  intentionally unsupported.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.31`; `PROTOCOL_VERSION` stays
  `1.0`. Added optional `force_tty` to open-session requests. When set, the
  daemon forces a remote TTY allocation (`ssh -t`) so interactive remote
  commands such as `docker exec -it <container> sh` receive a PTY on the far
  side instead of failing with "stdin is not a terminal".
- Bumped `API_IMPLEMENTATION_VERSION` to `0.30`; `PROTOCOL_VERSION` stays
  `1.0`. Added optional `remote_command` to open-session requests so daemon
  terminal sessions can run a command inside a connection (for example
  `docker exec -it <container> sh` or `docker logs -f <container>`) instead
  of only a plain interactive shell; advertised as the new
  `sessions.command` capability.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.29`; `PROTOCOL_VERSION` stays
  `1.0`. Added an additive broadcast execution interaction mode so passive
  remote-history autocomplete can use stored authentication without
  publishing user prompts; ordinary broadcast commands remain interactive.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.28`; `PROTOCOL_VERSION` stays
  `1.0`. Completed the Phase 7 plugin ownership migration: remote plugin
  commands, streamed output, namespaced settings, and session reads/writes
  now use daemon-owned API services. Plugin multiplexing remains a deprecated
  compatibility no-op, and protected command input uses the existing binary
  secret-frame boundary.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.27`; `PROTOCOL_VERSION` stays
  `1.0`. Added the daemon-owned, provider-scoped agent-key read
  `identity.provider.keys.get` (client method `list_provider_agent_keys` with
  `ListProviderAgentKeysRequest`). The daemon runs the native `ssh-add -l`
  against the named provider's agent environment (`'auto'` = the system
  ssh-agent inherited by the daemon), so a caller can observe a specific
  provider regardless of which provider is selected.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.26`; `PROTOCOL_VERSION` stays
  `1.0`. Added typed daemon-owned SSH key deletion by opaque `KeyId` and
  `KeyStoreScope` through `Capability.KEYS_WRITE`.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.25`; `PROTOCOL_VERSION` stays
  `1.0`. `GenerateKeyRequest` now carries only an `encrypted` choice and an
  opaque interaction scope, never a passphrase. Added the daemon-owned
  `keys.verify_passphrase` method. Encrypted generation and verification use
  protected interaction secret frames and native askpass. Key-passphrase
  storage now uses the same protected frame boundary, so key passphrases are
  absent from ordinary request JSON, process argv, and process environment.
  `PassphrasePrompt.confirmation_required` lets frontends collect and compare
  a new key passphrase twice while sending it through the protected frame only
  once.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.24`; `PROTOCOL_VERSION` stays `1.0`.
  Added typed `daemon.set_log_level` control for `warning`, `info`, and `debug`.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.23`; `PROTOCOL_VERSION` stays `1.0`.
- Added `terminal.broadcast_input` and `BroadcastTerminalInputRequest` for
  writing a command to the existing daemon-owned interactive sessions. The
  daemon validates session/input ownership and appends the command newline;
  this is separate from `broadcast.*`, which runs one-shot commands against
  saved connection IDs.
- Added typed daemon-owned broadcast execution (`broadcast.start`,
  `broadcast.get`, and `broadcast.cancel`) against saved connection IDs.

Broadcast command execution is daemon-owned one-shot native SSH execution
against saved connection IDs. It does not inject input into existing terminal
sessions and does not use a local shell.

Command Blocks distinguish one-shot execution from explicitly interactive
terminal execution. Commands requiring a PTY, streaming output, or user input
remain terminal-session actions and are rejected by the headless Broadcast
Command action. Saved and ad-hoc custom commands expose the choice explicitly;
interactive insertion continues to honor the `insert_only` preference.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.21`; `PROTOCOL_VERSION` stays `1.0`.
  Closes out the SFTP operation-lifecycle integration:
  - Recursive `sftp.copy`/`sftp.remove` and `sftp.directory_size` now enforce
    the no-follow symlink policy at the tree *root*, not just for entries
    encountered mid-walk: the root is `lstat`-ed (never `stat`-ed), a
    directory-symlink root is rejected for recursive copy/move instead of
    being walked, `directory_size` rejects a non-directory/symlink root, and
    move cleanup now reuses the same lstat-based no-follow walker as
    `sftp.remove` instead of a separate tree-delete helper that could follow a
    symlinked root into its target.
  - `get_operation`/`cancel_operation` and the wire methods `operations.get` /
    `operations.cancel` moved off `identity.read`/`identity.operate` onto new
    generic `operations.read`/`operations.control` capabilities, gated on the
    shared `OperationRuntime` rather than the identity service. An SFTP-only
    daemon with no identity service now correctly advertises the capabilities
    it needs to poll and cancel its own `sftp_directory_size` /
    `sftp_copy_tree` / `sftp_remove_tree` operations.
  - `operations.get`/`operations.cancel` are now owner-gated: a client may
    only inspect or cancel an operation it started (including one recorded
    with no owner at all); any other client gets `service_owner_required`.
  - The GTK file-manager backend (`DaemonSftpManager`) now wires
    `Future.cancel()` on directory-size/recursive-copy-or-move/recursive-remove
    futures through to `operations.cancel` (including the race where Cancel is
    pressed before the start RPC has returned the operation id), and surfaces
    polled operation progress through the existing `progress` signal instead
    of only resolving on the terminal state.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.20`; `PROTOCOL_VERSION` stays `1.0`.
  Recursive remote size, copy, and delete now run through the daemon operation
  lifecycle instead of blocking the per-service SFTP command stream:
  `sftp.directory_size` always starts a `sftp_directory_size` operation and
  `sftp.remove`/`sftp.copy` with `recursive=true` start `sftp_remove_tree` /
  `sftp_copy_tree` operations, each returning an `OperationSummary` immediately.
  The heavy tree walk runs on the shared operation worker with safe progress,
  cooperative cancellation (`operations.cancel`), and the same no-follow
  symlink policy as before. `OperationSummary` gains an optional wire-safe
  `result` payload so a succeeded directory-size operation carries the
  `SftpDirectorySizeResult`; the frontend resolves it from the terminal
  summary. Non-recursive `sftp.remove`/`sftp.copy` keep the plain synchronous
  RPC shape. Recursive copy is now write-gated like recursive removal, and the
  generated API artifacts were regenerated.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.19`; `PROTOCOL_VERSION` stays `1.0`.
  The additive `recursive` field on the existing `sftp.remove` RPC is sent to
  strict daemons only at API `0.19` and newer, so the client now refuses a
  recursive remove against an older API implementation with the canonical
  `api_version_mismatch` restart error before any wire request is sent.

- Added an optional `recursive` field to `SftpPathRequest`. `sftp_remove` with
  `recursive=true` deletes an entire remote directory tree inside the daemon
  (`SftpServiceRuntime`) using lstat-based traversal that never follows
  symlinks; a missing path is idempotent. The field is sent on the wire only
  when true and defaults to `false` when absent, so Protocol v1 strict daemons
  remain compatible. The frontend no longer issues a per-entry remove loop for
  recursive deletion.

- Added the daemon-owned `sftp.directory_size` RPC (`SftpDirectorySizeRequest` /
  `SftpDirectorySizeResult`). The daemon recursively summarises a remote
  directory tree (total bytes plus file/directory counts) with the same
  no-follow symlink policy as recursive transfers, and the GTK file-manager
  backend now issues a single request instead of walking the tree through
  repeated frontend listings. The remote properties dialog reads owner/group
  numerically and fetches mode/uid/gid/mtime through typed daemon metadata
  (`sftp.stat`/`sftp.lstat`) instead of raw frontend SFTP access to
  `/etc/passwd` and `/etc/group`.

- Added daemon-owned recursive directory transfers. `transfers.start` with
  `recursive=true` now walks and copies an entire local/remote directory tree
  inside `TransferRuntime` — per-file atomic temp+rename, cumulative byte
  progress, the per-file conflict policy (`FAIL` / `OVERWRITE` / `SKIP` /
  `RENAME`), and mid-tree cancellation. `DaemonSftpManager.upload_directory` /
  `download_directory` issue a single recursive transfer instead of a
  frontend-owned walk-and-manifest loop, and the frontend no longer carries a
  one-shot `ssh <host> <command>` escape hatch for the SFTP manager.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.18`; `PROTOCOL_VERSION` stays `1.0`.

- Added the semantic `sftp.privileged_file` capability. `sftp_read_file` and
  `sftp_replace_file` accept an `access` (`SftpFileAccess.NORMAL` / `SUDO`)
  field; privileged operations require the new capability and are refused with
  `UNSUPPORTED_CAPABILITY` when the daemon privileged file runner is absent —
  there is no frontend sudo fallback. Sudo file access is daemon-owned:
  passwordless sudo first, stored `sudo_password_spec` secret next, then a
  protected password interaction through the interaction broker. The one-use
  secret is fed directly to the child stdin and never appears in DTOs, events,
  logs, or errors. Privileged replacement is revision-safe under the per-target
  lock and preserves an existing file's owner/mode via `sudo tee`.

- Added the daemon-owned `sftp.create_file` RPC (`SftpCreateFileRequest` /
  `SftpCreateFileResult`). Remote file creation is a daemon-side touch; the
  frontend no longer uploads a temporary file or fakes a transfer. Already-exists,
  permission, and path failures surface as structured errors.

- Removed plaintext connection-password and key-passphrase lookup methods from
  the public client RPC surface. Added metadata-only availability methods and
  explicit reveal methods with separate capabilities. Reveal acknowledgments use
  ordinary JSON, while returned values use a one-use binary secret frame; daemon
  launch preparation and the interaction broker retain daemon-internal lookups.
  Plugin-secret retrieval uses the same binary response path, and the reveal
  capability is advertised only after binary-secret negotiation.

- Added daemon-owned atomic `connections.move` for sidebar drag-and-drop
  placement. It moves one or more connections as a contiguous ordered block,
  supports group/root destinations and optional above/below targets, rejects
  stale snapshot generations, and publishes one refreshed authoritative store
  snapshot. GTK retains gesture, indicator, and preview presentation only.

- Made `groups.place` (sidebar group reorder, reparent, and nest) revision-safe.
  `PlaceGroupRequest` now carries an optional `expected_generation`; the daemon
  repository rejects a stale generation with `STALE_CONNECTION_STATE` before any
  mutation and publishes no changed snapshot. The sidebar captures the
  authoritative projection generation with the drop target and sends it with the
  request; `GroupMutationController` reconciles a stale rejection with exactly
  one refresh, never retries the mutation, and reports the original error. GTK
  retains gesture, indicator, and preview presentation only.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.17`; `PROTOCOL_VERSION` stays `1.0`.
  The additive `expected_generation` wire field on the existing `groups.place`
  RPC must not be sent to strict `0.16` daemons, so clients now treat an old API
  implementation as write-incompatible for group mutations and reject them with
  the canonical restart error before any wire request.

- Added the daemon-only native SCP slice through `start_scp_transfer` and the
  `transfers.scp` capability. SCP uses the shared `TransferRuntime` lifecycle,
  canonical OpenSSH launch/authentication and interaction-broker paths, bounded
  multi-source typed paths, direct native `scp`, and one controlled `-O`
  compatibility retry. GTK retains chooser, portal, browser, progress, and
  cancellation presentation only; it no longer owns SCP subprocesses, VTE
  execution, authentication environments, argv construction, or remote listing.
  SFTP transfer ownership and general remote operations remain separate and
  pending. Native SCP conflict behavior is overwrite-only; non-overwrite
  policies are rejected, and process cancellation/terminal observation are
  daemon-owned.

- Restored the raw SSH config editor with daemon-owned file resolution and
  writing. Added `connections.get_ssh_config_text` and
  `connections.save_ssh_config_text` (`get_ssh_config_text` /
  `save_ssh_config_text` client methods) plus the `SshConfigText` and
  `SaveSshConfigTextRequest` models. The daemon selects the active SSH config
  root (normal or isolated mode), serves exact text with a whole-configuration
  revision, rejects stale saves, and writes through the existing hardened
  atomic writer (one-shot backup, permissions, symlink refusal). A successful
  save reloads connection state synchronously, so the normal connection update
  events fire before the RPC responds; the polling configuration watcher
  continues to handle external edits. `SshConfigText.text` and
  `SaveSshConfigTextRequest.text` are sensitive fields (excluded from model
  reprs and generated safe representations). GTK never resolves or writes the
  file itself.

- Corrected the bounded SFTP file contract: `SftpReadFileResult.content` and
  `SftpReplaceFileRequest.content` are sensitive fields (excluded from model
  reprs and generated safe representations). Replacements serialize the complete
  per-target compare-and-replace sequence (read, revision compare, backup,
  temporary write, atomic replace, publish) so two concurrent replacements with
  the same original revision resolve to exactly one success and one
  `file_revision_conflict`, for both the remote target and the local
  `~/.ssh/authorized_keys` target. Unrelated services and paths are not blocked.

- Completed and reviewed frontend-neutral identity and authorized-key management.
  `IdentityStateService` and `DaemonIdentityService` now own provider state,
  effective identity resolution through `ssh -G`, native `ssh-add` inspection and
  mutation, native `ssh-copy-id` deployment, fixed ordinary-`ssh` authorized-key
  operations, authentication preparation, and shared operation cancellation.
  `identity.read`, `identity.write`, and `identity.operate` are advertised only
  when the production identity service is installed; unsupported clients receive
  canonical errors without a GTK fallback.
- Extended the existing generic SFTP contract with bounded
  `SftpReadFileRequest`/`SftpReadFileResult` and
  `SftpReplaceFileRequest`/`SftpReplaceFileResult`. Reads return daemon-computed
  content revisions; replacements enforce optimistic revision checks, bounded
  content, daemon-selected temporary/backup paths, atomic replacement, backup
  copies, and secure `0700`/`0600` permissions. A constrained daemon-local
  `~/.ssh/authorized_keys` target supports the local editor without exposing
  arbitrary daemon filesystem access.
- Migrated GTK agent discovery, public-key deployment, and the full authorized-key
  editor to typed client calls. GTK retains selection, document editing,
  confirmation, interaction presentation, and progress display; it no longer
  owns SSH/SFTP subprocesses, authentication environments, agent inspection, or
  authorized-key file I/O. Private keys, passphrases, passwords, askpass answers,
  secret records, and full environments remain outside public DTOs/events/logs.

- Completed and reviewed the shared daemon operation infrastructure. The existing
  `OperationRuntime` is the single lifecycle owner for queued/running/terminal
  snapshots, safe progress and typed failures, immutable operation events,
  cooperative cancellation hooks and supervised processes, bounded terminal
  retention, and bounded daemon shutdown. Runtime locking, completion-versus-
  cancellation races, callback reentrancy, event/get consistency, codec parity,
  capability absence, and security leakage are covered by focused tests. The
  existing identity operation producers exercise this runtime, but identity
  state/provider services and identity feature review remain pending and are
  deliberately not closed by this entry.

- Completed the reviewed daemon-owned secret backend phase. `SecretBackendService`
  is authoritative for backend selection, revision-safe configuration and
  selection, lifecycle, and `secrets.*` operations. Preferences, Bitwarden, and
  rbw setup use the typed frontend-neutral API; the daemon runs the existing
  backend implementations rather than rewriting them. Bitwarden password,
  API-key, SSO, 2FA, and authentication-challenge flows are daemon-owned; rbw
  retains its native agent/pinentry lifecycle; KDBX create, unlock, lock, and
  remembered-password support remain daemon-owned through existing
  platform-keyring identities. The daemon also owns `.spbk`, Bitwarden, and
  SSH-server backup export/import and reuses `BackupManager`, `CredentialManager`,
  `backup_archive`, and `backup_backends` with the existing format and merge
  behavior. Protected interactions carry sensitive input; secret values,
  `BW_SESSION`, transformed KDBX keys, and backup manifests do not cross the
  ordinary public API. GTK owns presentation, file selection, and interaction
  presentation only. Explicit backend selection remains exclusive and `auto`
  preserves its existing compatibility behavior. Capabilities are advertised
  only when services are installed; unsupported clients receive canonical
  `unsupported_capability` errors and never fall back to frontend backend code.

- Implemented `get_global_ssh_overrides`, `update_global_ssh_overrides`, and
  `reset_global_ssh_overrides` over the `ssh_overrides.get`, `ssh_overrides.update`,
  and `ssh_overrides.reset` RPCs. The daemon-owned `SshOverridesService` is the
  authoritative source for global SSH overrides: strict validation and
  normalization, deterministic revision tokens, optimistic concurrency control
  on writes, and atomic persistence of the settings file. The daemon advertises
  `ssh_overrides.read` / `ssh_overrides.write` only when that service is
  installed; otherwise clients receive canonical `unsupported_capability`
  errors and never fall back to GTK-owned config handling.
- Published the SSH overrides schema and contract: `GlobalSshOverrides`,
  `UpdateGlobalSshOverridesRequest`, `EDITABLE_FIELDS`, plus the
  `revision_conflict`, `settings_malformed`, and `settings_persistence_failed`
  error codes. `PROTOCOL_VERSION` stays `1.0`.

- Completed the reviewed daemon-backed connection-store phase:
  `connections.snapshot`, group mutation RPCs, and connection metadata/tag
  mutation methods are implemented through `ConnectionRepository` and
  `ConnectionApplicationService`. The published `ConnectionStoreSnapshot`,
  `GroupSummary`, `ConnectionMetadataSummary`, `GroupId`, group mutation
  requests, hardened `UpdateConnectionMetadataRequest`, and
  `connection_store.changed` event are runtime-backed; the daemon publishes
  them according to the documented capability contract. `Host` aliases remain
  connection identity and compatibility lifecycle events are retained.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.16`; `PROTOCOL_VERSION` stays
  `1.0`.

- Implemented `DaemonClient.list_keys`, `DaemonClient.read_public_key`, and
  `DaemonClient.generate_key` over the `keys.list`, `keys.get_public`, and
  `keys.generate` RPCs. Key generation uses a safe mutation-ambiguity
  description (`MUTATION_AMBIGUOUS` when the request may have been sent), and
  `known_hosts.remove` now carries the generic description as well.
- Published the `list_keys`, `read_public_key`, and `generate_key` client
  contract methods plus their models. The contract is daemon-only: local
  clients report the methods as unsupported with canonical
  `unsupported_capability` errors and never fall back to local key I/O.
- Declared `keys.read` and `keys.write` capability enum values and published
  the SSH-key schema: `KeyId`, `KeyStoreScope`, `KeySummary`, `KeyList`,
  `ListKeysRequest`, `ReadPublicKeyRequest`, `PublicKeyResult`,
  `GenerateKeyRequest`, and `GenerateKeyResult`. Added `key_not_found`,
  `key_already_exists`, `key_public_unavailable`, and `key_generation_failed`
  error codes.
- M1 complete: the daemon key service implements `keys.list`, `keys.get_public`,
  and `keys.generate`, and advertises `keys.read` / `keys.write` only when that
  service is installed. `KeyManager` became a GObject adapter over the daemon
  client with no local key I/O.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.15`; `PROTOCOL_VERSION` stays `1.0`.

- Implemented `DaemonClient.list_known_hosts` and
  `DaemonClient.remove_known_host_entries` over the `known_hosts.list` and
  `known_hosts.remove` RPCs. Removal uses an optimistic revision check and
  surfaces `stale_editor` when the file changed since the snapshot.
- Published the `list_known_hosts` and `remove_known_host_entries` client
  contract methods plus their models (`KnownHostsSnapshot`,
  `KnownHostEntrySummary`, `RemoveKnownHostEntriesRequest`,
  `KnownHostsMutationResult`, `KnownHostEntryId`). Both methods are daemon-only;
  local clients keep reporting them as unsupported.
- Declared `known_hosts.read` and `known_hosts.write` capability enum values.
  A daemon advertises them when its known-hosts service is installed; until
  then clients must treat them as unavailable.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.14`; `PROTOCOL_VERSION` stays `1.0`.

- Bumped `API_IMPLEMENTATION_VERSION` to `0.13` for the expanded interaction
  API, including typed generic confirmations.

### GTK daemon migration parity (Added)

- Added daemon-owned connection duplication and saved login-password lookup
  (`connections.duplicate`, `connections.lookup_password`) so GTK callers do
  not bypass the daemon's connection and secret ownership boundaries.
- Added optional `plugin_data` to connection create/update requests, allowing
  plugin connection types to preserve their frontend-neutral custom fields.

### Daemon askpass parity (Added)

- Added typed keyboard-interactive and security-key-presence prompts so daemon
  sessions can route OTP, PIN, PAM, and hardware-presence interactions through
  the same frontend-neutral interaction protocol as passwords and passphrases.
- Daemon-owned SSH children always install the interaction broker so unknown
  host decisions, unstored credentials, MFA/PIN, and hardware presence remain
  reachable; the normal auth resolver still decides stored-secret autofill.

### Phase 11: Daemon lifecycle and management (Added)

- Added `DaemonLifecycleState` and management models (`DaemonStatus`,
  `DaemonDiagnostics`, stop/restart requests/results).
- Added wire methods `daemon.status`, `daemon.diagnostics`, `daemon.stop`,
  and `daemon.restart` with `daemon.status` / `daemon.control` /
  `daemon.events` capabilities.
- Added idle shutdown policy, graceful drain, and runtime askpass cleanup.
- Transfer `QUEUED` now means no worker assigned; `STARTING` means a worker is
  validating; `RUNNING` means bytes are transferring.
- Bumped `API_IMPLEMENTATION_VERSION` to `0.11`.

### Phase 10.1: Production validation and ownership completion (Changed)

- GTK extended-service routing no longer silently falls back to local
  `ssh -s sftp` / SCP / `ssh -N`; explicit legacy settings or in-process mode
  are required (`sshpilot.extended_service_policy`).
- Transfer runtime bounds concurrent workers (default 4) and queue depth
  (default 32); excess `transfers.start` returns `SERVER_BUSY`.
- `transfers.cancel` returns `null` on the wire (matches client codec).
- Forward launch does not use `ClearAllForwardings=yes` (it wiped ad-hoc
  `-L`/`-R`/`-D` on current OpenSSH); isolated config strips static forwards.
- Local/dynamic `ACTIVE` requires a successful local bind probe; remote uses a
  short process-alive window with `ExitOnForwardFailure=yes`.
- Real OpenSSH integration tests cover SFTP, transfers, forwards, and
  lifecycle races against an ephemeral daemon (not the user socket).

### Phase 10: SFTP, Transfers, and Forwards (Added)

- Added daemon-owned SFTP service lifecycle with narrow capabilities
  (`sftp.read`, `sftp.write`, `sftp.events`, `sftp.metadata`, `sftp.mutate`)
  and client methods for open/attach/list/metadata/mutate operations.
- Added daemon-owned transfers with narrow capabilities
  (`transfers.read`, `transfers.write`, `transfers.events`, `transfers.upload`,
  `transfers.download`) for daemon-path upload/download and cancel.
- Added daemon-owned port forwards with narrow capabilities
  (`forwards.read`, `forwards.write`, `forwards.events`, `forwards.local`,
  `forwards.remote`, `forwards.dynamic`) for local/remote/dynamic forwards.
- Added matching CoreEvent types, ErrorCode values, and live DTOs; legacy coarse
  `sftp` and `port_forwarding` capabilities remain schema-only and are never
  advertised.
- `API_IMPLEMENTATION_VERSION` is `0.10`. Protocol remains additive `1.0`.

### Phase 9.3: GUI Transport Stability (Changed)

- PTY autofill uses the canonical `feed_child_data` widget/backend input API.
  Daemon-backed SSH terminals disable PTY autofill; authentication stays on
  interaction dialogs. Local/legacy GTK-owned children keep one-shot sudo /
  residual password fills without logging secrets.
- `DaemonClient` logs structured, payload-free transport timeout diagnostics
  (request id, method, elapsed time, instance id, queue depths, thread
  liveness) and exposes `threads_alive()` / `build_mismatch()` for tests.
- Handshake may include optional `daemon_started_at`, `development_revision`
  (`SSHPILOT_DEV_REVISION`), and `api_implementation_version`. Mismatch is
  surfaced as a safe warning; active sessions are never killed automatically.
- GUI tests isolate `XDG_RUNTIME_DIR` and force
  `SSHPILOT_CLIENT_MODE=in_process` so the suite cannot attach to a developer
  user daemon. Explicit env `in_process` wins over Stage C
  `terminal.daemon_backed_ssh` auto-promotion.
- Daemon session restore lists sessions through `GtkClientBridge` so a blocked
  control RPC cannot stall the GTK main loop behind welcome
  `connections.list`.

### Phase 9.2: Non-Blocking Session Open Acknowledgement (Changed)

- `sessions.open` now returns the accepted `starting` `SessionSummary` as soon
  as the bounded executor admits startup work. It no longer waits for PTY
  allocation, OpenSSH launch, host-key/password/passphrase interaction, or
  `running`.
- Startup failures after acknowledgement are reported only through session
  lifecycle events and `sessions.get`/`sessions.list`, never as a second RPC
  response for the same open.
- Executor admission rejection still returns retryable `server_busy` and marks
  the prepared record `failed` without a misleading `starting` summary.
- GTK `DaemonTerminalSessionController` treats `STARTING` as a successful open,
  attaches immediately, and updates the existing tab from asynchronous
  `failed`/`exited`/`closed` events.
- The normal five-second `DEFAULT_REQUEST_TIMEOUT` is unchanged.
- Follow-up: optional client-generated `client_open_token` for idempotent open
  reconciliation after genuine transport loss.

### Phase 9.1: Strict Terminal Routing (Added)

- Separated SSH terminal route selection (`SshTerminalRoute`) from daemon
  readiness (`DaemonTerminalReadiness`)
- Daemon route failures show clear readiness errors and never silently launch
  local internal SSH
- Secret vault unlock runs only after route resolution (and after daemon
  readiness for the daemon route)
- Preferences wording: “Use legacy local SSH terminals” (explicit mode, not
  automatic failure fallback)

### Phase 9: GTK Terminal Migration (Added)

- Added production GTK daemon SSH terminal path with VTE emulation as default
- Added multi-attachment support allowing multiple GTK tabs per daemon session
- Added exclusive input ownership with `claim_terminal_input` and `release_terminal_input` APIs
- Added session persistence across GTK restarts through detach/reattach mechanism
- Added `DaemonTerminalTabState` for per-tab session state tracking
- Added `TerminalSessionController` interface with `DaemonTerminalSessionController` implementation
- Added session restoration manager with safe metadata persistence (no secrets/output)
- Added live daemon sessions dialog for developer session discovery and reattachment
- Added continuity loss detection with local GTK markers (never sent to daemon)
- Added Stage C rollout: `terminal.daemon_backed_ssh` defaults to `True`
- Added explicit legacy fallback via `terminal.legacy_local_ssh_fallback` setting
- Added daemon terminal close policies: detach (default), terminate, or ask
- Added broadcast command integration limited to input-owning terminals
- Added VTE as unified daemon SSH emulator (PyXtermJS remains for local terminals)

### Phase 9: Behavior Changes

- **Breaking**: `terminal.daemon_backed_ssh` now defaults to `True` (was `False`)
- Changed daemon SSH from experimental to production for SSH terminal sessions
- Changed terminal activation to prefer daemon when capabilities available
- Changed close behavior to detach by default (preserves running sessions)

### Added

- Added daemon-owned typed host-key, password, and private-key-passphrase
  interactions with strict daemon-lifetime IDs, claim ownership, deadlines,
  cancellation, bounded retention, and safe lifecycle events.
- Added capability-gated `binary-secret-v1` one-use responder-bound frames;
  secret values never enter JSON, events, terminal replay, logs, argv, or
  process environment.
- Added a private same-user daemon askpass helper channel, conservative prompt
  classification, bounded attempts, existing selected-backend lookup, and
  remember-after-authentication-success storage.
- Added unknown-host accept/reject handling by routing OpenSSH askpass prompts
  through the typed interaction API. OpenSSH remains responsible for policy.
- Added experimental daemon-mode GTK interaction dialogs on an independent
  bridge lane so authentication UI does not block terminal streaming.
- Added daemon-owned Unix PTYs with exact child/process-group ownership, one
  shared non-blocking PTY I/O owner, bounded input, and final-output draining.
- Added negotiated `binary-terminal-v1` frames, per-session absolute byte
  sequences, bounded 2 MiB replay rings, attach-time replay, and explicit
  slow-peer continuity loss.
- Added truthful `terminal.output`, `terminal.input`, `terminal.resize`, and
  `terminal.replay` capabilities plus daemon terminal subscriptions, input,
  resize, and replay operations.
- Added a development-only VTE feed integration through the bounded GTK bridge;
  the normal terminal launch path remains unchanged.

- Added daemon-owned monitoring for the SSH root, resolved includes, wildcard
  include directories, and JSON-backed connection metadata.
- Added debounced authoritative reload with last-known-good rollback and
  stable-ID semantic diff publication through existing connection events.
- Added single-token stale UUID-marker recognition for rename-safe external
  edits.
- Added `DaemonClient`, the `python -m sshpilot.daemon` development entry point,
  secure per-user Unix-socket lifecycle, strict length-prefixed JSON envelopes,
  Protocol v1 handshake, request correlation, and structured transport errors.

- Added explicit daemon methods `system.handshake`,
  `system.get_capabilities`, `connections.list`, and `connections.get`.
- Added shared connection contracts across `InProcessClient` and
  `DaemonClient`, plus framing, handshake, socket-security, and lifecycle tests.
- Added the experimental `SSHPILOT_CLIENT_MODE=daemon` GTK composition path,
  bounded on-demand daemon launcher, application-scoped GTK worker bridge, and
  safe compatibility-mode fallback.
- Added typed daemon forwarding for `connection.created`,
  `connection.updated`, and `connection.deleted`, with daemon-global sequences,
  bounded per-peer queues, selector-driven partial writes, and explicit
  overflow disconnection.
- Added one persistent `DaemonClient` reader, pending-response correlation,
  bounded event dispatch isolated from socket reads, sequence validation, and
  application-scoped coalesced GTK refreshes.
- Added the truthful `connections.events` capability; experimental GTK daemon
  selection now requires both snapshot reads and live connection events.
- Added Protocol v1 `connections.create`, `connections.update`, and
  `connections.delete`, the truthful `connections.write` capability, strict
  secret-free mutation codecs, and shared write contracts across both clients.
- Added non-retryable `mutation_ambiguous`, `connection_already_exists`, and
  `persistence_failed` errors for deliberate mutation failure handling.
- Added a 4 MiB total per-peer outbound bound covering responses and events.
- Added immutable UUIDv4 identity to every persisted connection, secure
  idempotent upgrade migration, duplicate/malformed identity repair, and
  UUID-based group, metadata, and saved-layout references.
- Added stable `connection:<uuid>` public IDs plus deprecated Protocol v1
  lookup compatibility for the former nickname-derived ID form.
- Added daemon-owned `session:<uuid>` lifecycle records, an explicit
  `created`/`starting`/`running`/`closing`/`exited`/`failed`/`closed` state
  machine, bounded closed-record retention, and logical multi-client
  attachment bookkeeping.
- Added Protocol v1 `sessions.list`, `sessions.get`, `sessions.open`,
  `sessions.attach`, `sessions.detach`, and `sessions.close`, plus truthful
  `sessions.read`, `sessions.write`, and `sessions.events` capabilities.
- Added typed `session.created`, `session.state_changed`, `session.exited`, and
  `session.closed` forwarding on the existing daemon-global event sequence.
- Added a daemon-internal process-runner boundary with exact process ownership,
  one shared reaper, and bounded terminate/kill shutdown; Phase 7 supplies the
  non-interactive PTY runner.
- Added a daemon-scoped four-worker session command executor with a hard
  64-command bound, per-session serialization, stable internal peer tokens,
  selector-owned deferred response completion, and bounded shutdown draining.
- Added retryable `server_busy` for non-blocking session-command admission
  failure.
- Added the schema-only `replay_terminal` client operation and complete
  package-level convenience exports for all documented model types.
- Aligned schema-only `delete_connection` with `DeleteConnectionRequest`.

### Changed

- Daemon connection mutations now share a bounded configuration command lane
  with external reload. Self-write notifications reconcile as semantic no-ops,
  so Protocol v1 methods, capabilities, DTOs, and event names are unchanged.
- Increased `API_IMPLEMENTATION_VERSION` to `0.9`; `PROTOCOL_VERSION` remains
  compatible `1.0`.
- The broker-enabled native SSH launch keeps the canonical builder/auth
  resolver, disables `BatchMode` only when a capable typed responder path
  exists, and keeps strict exact-key verification. Unrestricted
  keyboard-interactive prompts remain unsupported.
- Capability discovery over `DaemonClient` now comes from the negotiated daemon
  response and advertises only contract-tested runtime capabilities.
- Defined publisher-global serial FIFO event delivery, including concurrent,
  re-entrant, unsubscription, and shutdown behaviour.
- Connection DTOs, mutation results, and events now always emit stable
  UUID-backed IDs. Rename and host metadata changes retain identity across
  reload and daemon restart.
- The GTK welcome page now keeps a non-blocking safe fallback visible when a
  structured connection-read error occurs.
- Daemon-backed GTK connection reads now run off the GTK main thread and use
  GLib delivery with refresh/destruction stale-result suppression. In-process
  mode remains the default.
- Daemon event continuity is process-lifetime only. Queue overflow, malformed
  events, sequence gaps, or transport loss close the affected client; no replay
  or automatic reconnect is implied.
- Experimental GTK daemon mode now requires read, event, and write
  capabilities. Basic CRUD runs on the GTK client worker without optimistic
  row changes; unsupported advanced, metadata, and secret edits are rejected
  rather than discarded.
- Renaming through `update_connection` returns and emits the same stable ID.
  Mutation requests are never automatically retried after ambiguous transport
  failure.
- `sessions.open` and `sessions.close` process-runner work no longer executes
  on the daemon selector. Open returns the captured `starting` acceptance
  snapshot as soon as the executor admits startup; later state changes arrive
  as events and never as a second open response. Close responds after bounded
  worker termination. Neither mutation is automatically retried after ambiguous
  transport loss, while logical attach/detach remain idempotent set operations
  on one connection.
- Replaced the pre-runtime schema-only session states with the seven-state
  daemon lifecycle and removed caller-supplied client IDs from open/attach
  requests. This is an API 0.6 Python source change but not a Protocol v1 wire
  break because the former models had no implemented session wire methods.

### Deprecated

- Nickname-derived `connection:v1:<hash>` values are accepted only as current
  lookup aliases during the remaining Protocol v1 compatibility window. They
  are never emitted and are scheduled for removal in Protocol v2.

### Removed

### Fixed

### Security

- UUID migration uses mode-0600 same-directory temporary files, atomic replace,
  one-shot backups, symlink refusal for JSON state, and safe rollback without
  logging raw connection records.
- Restricted daemon endpoints to owned mode-0700 directories and mode-0600
  sockets; stale cleanup verifies type and inode and refuses symlinks or
  non-socket paths.
- The GTK launcher validates endpoint ownership/type/permissions before
  connecting, uses an argv launch with `shell=False`, detaches child output,
  and strips known session-secret environment variables.
- Wire serialization accepts only strict JSON envelopes and explicit public DTO
  codecs with a 1 MiB frame limit; pickle, marshal, arbitrary objects, raw
  exceptions, persistence records, and secret values cannot cross the boundary.
- Excluded terminal output bytes, replay bytes, and plugin operation result
  values from dataclass `repr`; drift tests now enforce this for every field
  classified sensitive.
- Event payloads are now bound to approved public payload types and excluded
  from event `repr`; structured error details accept only validated safe values
  and exclude details from error `repr`.
- Session wire payloads expose only stable IDs, typed state, timestamps, safe
  exit information, sanitised failures, capabilities, and attachment counts;
  command lines, environments, process handles, PTY paths, prompts, and secret
  material remain private or absent.

## Protocol v1 — Initial documented baseline

### Added

- Protocol version `1.0` and API implementation version `0.1`.
- Synchronous `SshPilotClient` protocol.
- `InProcessClient` adapter.
- Capability discovery with stable capability identifiers.
- Implemented `connections.read` operations: connection list and retrieval.
- Secret-free `ConnectionSummary` and `ConnectionDetails` projections.
- Transitional opaque connection IDs derived from protocol and nickname.
- Structured `SshPilotError` envelopes and stable error codes.
- Frontend-neutral `CoreEvent`, subscription, and publisher infrastructure.
- Runtime `connection.created`, `connection.updated`, and
  `connection.deleted` event adaptation from manager signals.
- Schema-only connection-write, session, terminal-byte, replay, interaction,
  transfer, SFTP, port-forward, and plugin models.
- Schema-only session and asynchronous error event identifiers.
- Contract-test foundations and one migrated GTK connection-read path.
- Maintained API reference, compatibility policy, structural catalog,
  documentation drift checks, and public-surface snapshot.

### Security

- Ordinary connection DTOs exclude passwords, passphrases, key/certificate
  paths, provider objects, environments, and internal records.
- Terminal and interaction secret-bearing fields are classified sensitive;
  secret input models suppress values from `repr` where implemented.
- Structured errors exclude raw exceptions and stack traces.

### Not implemented

- Connection writes
- Core-owned runtime sessions, PTYs, terminal input/output, attach, or replay
- Interaction broker
- SFTP, forwarding, plugin, or secret client operations
- Remote access, TCP/WebSocket transport, named pipes, and terminal/session
  event transport
