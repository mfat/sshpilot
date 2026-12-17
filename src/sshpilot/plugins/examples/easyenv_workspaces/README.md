# EasyEnv Labs for sshPilot

Real Linux machines in the cloud, one click away in sshPilot.

## What is EasyEnv?

[EasyEnv](https://easyenv.io) gives you real Linux machines on demand. A
**lab** is one or more machines, each built from a **recipe** (Ubuntu,
Debian, Rocky, a Python or Go toolchain, PostgreSQL, Docker, a Kubernetes
cluster and many more), networked together, and gone when its time is up.
**Templates** set up common combinations in one go, and **stacks** add
languages and tools to a machine.

It is a good fit when you want to:

- try a Linux distribution, a package or a config change without touching your
  own computer;
- test a script, an install guide or an Ansible playbook on a clean machine,
  then throw the machine away;
- stand up a Kubernetes cluster, a database or a CI runner in minutes, to
  learn, to teach, or to reproduce a bug;
- run several machines that talk to each other (a cluster, an app and its
  database);
- give an AI agent a machine of its own instead of your laptop.

**Free to start:** a free EasyEnv account includes **10 hours of machine time
every month**. Sign up at [dashboard.easyenv.io](https://dashboard.easyenv.io);
the plugin shows how much time is left and links to more when you need it.

## What the plugin does

- **Sign in** by pasting the token the EasyEnv dashboard shows you.
- **See your lab hours**, and get a **Buy hours** button when they run low or
  run out.
- **A place of its own in sshPilot**: an EasyEnv button on the rail at the
  window's edge, under Connections and Configuration. The sidebar lists your
  labs, with the account button (hours, switching accounts, SSH keys,
  sign out), Refresh, Settings, search, a filter (Active, Ended or All) and
  New Lab; the main area shows the lab you pick, with its machines. (sshPilot
  6.6 and earlier, without rail views, open it as a tab with one bar on top
  and the labs in a list instead.)
- **Your labs in the sidebar**: each with its status and time left, and,
  while the pointer is on a running one, a console button that opens it. The
  account button shows your name and avatar (or the account's title, for a
  team account).
- **Your machines in Connections too**: every running machine is listed in
  sshPilot's connection list, in an **EasyEnv** group, next to your other
  servers, and taken away again when its lab ends. Prefer them only
  here? Choose **None** under Show in main connection list in Settings: the
  machines you open from EasyEnv then open without being saved, and none is
  ever listed. (sshPilot 6.6 and earlier save a machine you open and list it
  while it runs.)
- **Create labs** in two steps. First **choose a template**: Blank, your
  own templates and then EasyEnv's, as tiles in a scrolling grid with a
  search, and **Next**. Then the **name and machines**: the template you
  picked (with Change to go back), the name, how long it runs, and the
  machines laid out from the template; **Create and start**. Going back and
  on with the same template keeps your edits. Each machine has its own recipe
  (searchable, with logos), its **size** (vCPU, RAM, disk, from the recipe's
  default up to the plan's cap, or fixed where the plan fixes it), and its
  **stacks**, added one by one from a searchable list (languages come with
  a version).
- **The lab you pick**: its time left with a bar, when it stops by itself,
  who made it and from which template, Stop, and the ⋮ menu (Copy ssh
  command, Open in dashboard, Run again, Delete). Below, every machine with
  its recipe, address and size, its ssh command and its stacks, and two
  buttons: **Open console** and **Browse files** (sshPilot's file manager;
  sshPilot after 6.6.1).
- **Add machine** (in the details): one more machine for a lab that
  has not started, or a running one with at least an hour left. Running, it
  starts right away, and EasyEnv adds time to the lab with it.
- **Settings** (the gear beside Refresh): Show in main connection list, and how long
  a new lab runs unless you choose otherwise.
- **Open console for all machines**: a lab with several machines opens in
  one split view, a pane per machine, as the dashboard opens a console for
  each (sshPilot after 6.6.1; older versions open a tab each). Or open one
  machine's console. Stop, delete, start, or run an ended lab again.

Machines are reached through EasyEnv's SSH gateway, exactly as the dashboard's
own command does:

```sh
ssh -J easyenv@ssh.easyenv.io easyenv@AbC123.box.easyenv.io
```

No VPN, no public IP, nothing to install: the plugin uses the Python standard
library only.

## Install

From sshPilot: **Preferences ▸ Plugins ▸ Browse**, find **EasyEnv
Labs**, install, and restart sshPilot.

By hand, from a release:

```sh
mkdir -p ~/.local/share/sshpilot/plugins/easyenv-workspaces
unzip easyenv-workspaces.zip -d ~/.local/share/sshpilot/plugins/easyenv-workspaces
```

or from a checkout:

```sh
cp -r easyenv_workspaces ~/.local/share/sshpilot/plugins/easyenv-workspaces
```

Then enable it under **Preferences ▸ Plugins** and restart sshPilot. EasyEnv
is the button with its logo on the rail at the window's left edge (on sshPilot
6.6 and earlier, **EasyEnv Labs** in the app menu's Tools).

## Signing in

1. In EasyEnv's view, press **Open dashboard**. It opens
   `https://dashboard.easyenv.io/integration`, which shows your token once you
   are logged in.
2. Copy the token, paste it in, press **Sign in**.

The token is checked before it is saved, so a mistyped one never replaces one
that works.

It is saved where the `easyenv` CLI keeps it, `~/.config/easyenv/config.yaml`
(mode 0600), next to the chosen account. Signing in here signs the CLI in,
`easyenv auth login` signs the plugin in, and **Sign out** does both. The
`EASYENV_SERVER`, `EASYENV_TOKEN`, `EASYENV_ACCOUNT` and `EASYENV_WEB_URL`
environment variables override the file, as they do for the CLI.

A token version 1 kept in sshPilot's keyring is moved into that file the first
time this version starts.

## Screenshots

See [docs/plugins/images/easyenv](../../../../../docs/plugins/images/easyenv/).

## How SSH works

The gateway admits **an SSH key registered on your EasyEnv profile** and
nothing else, and the machine behind it accepts the same key. If none of the
keys in `~/.ssh` is on your profile, the page says so and offers **Add this
computer's key**, which sends the public half (`~/.ssh/id_ed25519.pub` first)
to your profile. Keys are also managed at
https://dashboard.easyenv.io/dashboard/profile.

A machine learns the profile's keys when it is built, so after adding a key,
start a new lab (or run one again) to use it.

Each running machine becomes an ordinary sshPilot connection in
`~/.ssh/config`, in the EasyEnv group, and is removed when its lab
ends (sshPilot 6.6 and earlier cannot remove it; it stays until you delete
it):

```
Host my-lab-Ubuntu-24.04-LTS
    HostName AbC123.box.easyenv.io
    User easyenv
    ProxyCommand ssh -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR -o ExitOnForwardFailure=yes -W %h:%p easyenv@ssh.easyenv.io
    StrictHostKeyChecking accept-new
    UserKnownHostsFile /dev/null
    LogLevel ERROR
```

That ProxyCommand is what `-J` expands to, spelled out so the host-key setting
reaches the gateway hop too, and so does `LogLevel=ERROR`: the gateway greets
every client with "EasyEnv. Add your public key in account settings to
connect." before it checks the key, and without it that line lands in the
terminal on every connection, though the key is then accepted. Because it is a real SSH host, everything sshPilot
does over SSH works: terminals, the file manager, SFTP, port forwarding.
Connection names have no spaces, since OpenSSH refuses those as a destination.

The copy button puts the dashboard's `ssh -J ...` line on the clipboard.

With **None** under Show in main connection list, a machine is opened the
same way but never saved: on the unsaved path `ssh user@host` typed into
sshPilot's search box takes.

Connections an earlier version wrote are rewritten once, on the first refresh
after an update, so the list never keeps an old ProxyCommand.

## Templates, stacks and size

Templates come from `/v1/workspace_templates/`. Picking one fills in the
machines, one per recipe with the template's stacks for it, which is how the
dashboard does it; the lab is created with a link to the template as
long as its machines are still the template's recipes.

Stacks come from EasyEnv's catalog (`/v1/stack-recipes/`) and follow the
recipe: Kubernetes stacks are offered for cluster recipes, VS Code for Ubuntu
ones. Stacks that need something typed (an Ansible playbook, a Dockerfile, a
list of commands) are left to the dashboard, unless a template brings them
filled in. Only the chosen version is sent; the install script is the
catalog's.

The size limits are the plan's (`effective_max_*`): 0 means sizes are fixed on
the plan, and, as on the dashboard, Change is disabled with an **Upgrade
account** button beside it; -1 means no cap. A size is sent only when it
differs from the recipe's, which is also the only time EasyEnv checks it.

## Lab hours

The account row shows the hours left, counted the way the dashboard counts
them (bought and invited hours included). At 85% used, or with nothing left, a
banner appears with **Buy hours**, which opens the account's usage page on the
dashboard in your browser. Creating or starting a lab on an empty
account says the same thing.

## Development

The plugin is the `easyenv_workspaces/` folder:

| File | What it does |
| --- | --- |
| `__init__.py` | Wires it into sshPilot; every network call on a worker thread |
| `easyenv_api.py` | The EasyEnv REST API (every page of every list) |
| `model.py` | What the page shows: states, order, hours, links. No GTK |
| `page.py` | The view: the sidebar's labs, the account, the notices (and the older page layout) |
| `dialogs.py` | New lab, Add machine, the lab's details, Settings |
| `connections.py` | A machine as an sshPilot connection, through the gateway |
| `cli_config.py` | The easyenv CLI's config file, where the token lives |
| `logos.py` | Recipe and stack logos, cached on disk |

```sh
pip install pytest
pytest                                      # everything but the sshPilot wiring
PYTHONPATH=/path/to/sshpilot/src pytest     # that too
./scripts/package.sh                        # dist/easyenv-workspaces.zip + .sha256
```

Recipe logos are downloaded once into `~/.cache/sshpilot-easyenv/logos`.

EasyEnv's own documentation (API, CLI, concepts, labs, MCP) is saved in
`docs/easyenv/`; check changes against it (`CLAUDE.md` says how).
`python3 scripts/refresh-easyenv-docs.py` fetches it again, and a weekly
workflow puts any change up for review. `assets/easyenv-icons/` holds
EasyEnv's recipe, stack and brand icons for design work; it is not shipped.

A release is `./scripts/package.sh` (it checks that a `v<version>` tag, when
given as `GITHUB_REF_NAME`, matches `plugin.json`) with both files in `dist/`
attached to the GitHub release; the plugin registry points at those two.

## License

GPL-3.0, as sshPilot.
