import types

from sshpilot.api.models import ConnectionMutationResult, ConnectionSummary
from sshpilot.gtk.daemon_connection_services import DaemonConnectionServices


class Projection:
    def __init__(self):
        self.connection = ConnectionSummary(
            id="demo",
            nickname="demo",
            host="demo.example",
            hostname="demo.example",
            username="alice",
            port=22,
        )

    @property
    def connections(self):
        return (self.connection,)

    def get_connections(self):
        return self.connections

    def find_connection_by_nickname(self, nickname):
        return self.connection if nickname == "demo" else None

    get_connection_by_id = find_connection_by_nickname


class Client:
    def __init__(self):
        self.created = None
        self.updated = None
        self.secrets = {}
        self.password_calls = []

    def create_connection(self, request):
        self.created = request
        return ConnectionMutationResult("new", request.nickname, 0)

    def get_connection(self, connection_id):
        return ConnectionSummary(
            id=connection_id,
            nickname=self.created.nickname,
            host=self.created.hostname,
            hostname=self.created.hostname,
            username=self.created.username,
            port=self.created.port,
            protocol=self.created.protocol,
        )

    def update_connection(self, connection_id, request):
        self.updated = (connection_id, request)
        return ConnectionMutationResult(request.nickname or connection_id, request.nickname, 1)

    def delete_connection(self, request):
        self.deleted = request.connection_id
        return types.SimpleNamespace(connection_id=request.connection_id, deleted=True)

    def store_plugin_secret(self, plugin_id, key, value):
        self.secrets[(plugin_id, key)] = value
        return True

    def get_plugin_secret(self, plugin_id, key):
        return self.secrets.get((plugin_id, key))

    def delete_plugin_secret(self, plugin_id, key):
        return self.secrets.pop((plugin_id, key), None) is not None

    def store_connection_password(self, request):
        self.password_calls.append(("store", request))
        return True

    def delete_connection_password(self, request):
        self.password_calls.append(("delete", request))
        return True


def services():
    facade = DaemonConnectionServices(Projection())
    client = Client()
    facade.attach_client(client)
    return facade, client


def test_plugin_secrets_route_to_attached_daemon_client():
    facade, client = services()

    assert facade.store_plugin_secret("plugin", "token", "value") is True
    assert facade.get_plugin_secret("plugin", "token") == "value"
    assert facade.delete_plugin_secret("plugin", "token") is True
    assert client.secrets == {}


def test_plugin_connection_data_routes_through_plugin_payload():
    facade, client = services()

    result = facade.add_connection_from_data(
        {
            "nickname": "serial-demo",
            "hostname": "/dev/ttyUSB0",
            "protocol": "serial",
            "baudrate": 115200,
            "api_token": "must-not-be-persisted",
        }
    )

    assert result.nickname == "serial-demo"
    assert client.created.protocol == "serial"
    assert client.created.config_patch == {}
    assert client.created.plugin_data == {"baudrate": 115200}


def test_ssh_plugin_provisioning_uses_config_patch_not_plugin_data():
    facade, client = services()

    facade.add_connection_from_data(
        {
            "nickname": "new",
            "hostname": "new.example",
            "username": "root",
            "protocol": "ssh",
            "remote_command": "uptime",
        }
    )

    assert client.created.plugin_data == {}
    assert client.created.config_patch == {"remote_command": "uptime"}


def test_update_routes_through_daemon_client():
    facade, client = services()

    assert facade.update_connection(
        facade.find_connection_by_nickname("demo"),
        {"nickname": "demo", "hostname": "changed.example"},
    ) is True
    connection_id, request = client.updated
    assert connection_id == "demo"
    assert request.hostname == "changed.example"


def test_plugin_payload_filter_matches_the_daemon_projection():
    """The write filter must accept exactly what the read projection returns.

    ``extract_plugin_data`` strips core columns and bookkeeping keys when it
    builds ``ConnectionDetails.plugin_data``.  If the write side were more
    permissive, such a key would be persisted into ``record.data`` — colliding
    with the record's own bookkeeping — and then stripped on read, so the
    editor would reopen it blank and save it back empty.
    """
    from sshpilot.api.models.connections import extract_plugin_data

    facade, client = services()
    payload = {
        "nickname": "serial-demo",
        "hostname": "/dev/ttyUSB0",
        "protocol": "serial",
        "device": "/dev/ttyUSB0",
        "baud": "115200",
        # Core columns and record bookkeeping must never reach plugin_data.
        "display_name": "Serial demo",
        "source": "~/.ssh/config",
        "uuid": "0f0f",
        "generation": 3,
        "order": 2,
        "aliases": ["other"],
        "authored_directives": ["Host"],
        # Secret-like names are filtered on both sides too.
        "api_token": "must-not-be-persisted",
    }

    facade.add_connection_from_data(dict(payload))
    assert client.created.plugin_data == extract_plugin_data("serial", payload)
    assert client.created.plugin_data == {"device": "/dev/ttyUSB0", "baud": "115200"}

    facade.update_connection(
        facade.find_connection_by_nickname("demo"), dict(payload)
    )
    _connection_id, request = client.updated
    assert request.plugin_data == extract_plugin_data("serial", payload)
    # display_name still rides its own core column rather than plugin_data.
    assert request.display_name == "Serial demo"


# --- the pre-connection command is metadata, not configuration ----------------
#
# It briefly travelled in ``config_patch`` with a plugin-specific allowance.
# It now lives in per-connection metadata, where Wake-on-LAN already is: one
# protocol-agnostic path, so this layer needs no allowance at all.


def test_a_plugin_save_carries_no_ssh_configuration():
    facade, client = services()

    facade.add_connection_from_data(
        {
            "nickname": "dockerbox",
            "hostname": "localhost",
            "protocol": "docker",
            "container": "web",
            "pre_command": "knock host",
            "x11_forwarding": True,
        }
    )

    assert client.created.config_patch == {}


def test_the_pre_connection_command_is_never_smuggled_into_plugin_data():
    """It would then be handed to the protocol as a FieldSpec it never
    declared, and saved back as one."""

    facade, client = services()

    facade.add_connection_from_data(
        {
            "nickname": "dockerbox",
            "hostname": "localhost",
            "protocol": "docker",
            "container": "web",
            "pre_command": "knock host",
            "pre_command_timeout": 5,
            "pre_command_abort": True,
        }
    )

    assert client.created.plugin_data == {"container": "web"}


def test_an_ssh_save_still_carries_its_own_configuration():
    facade, client = services()

    facade.add_connection_from_data(
        {
            "nickname": "sshbox",
            "hostname": "example.com",
            "protocol": "ssh",
            "x11_forwarding": True,
        }
    )

    assert client.created.config_patch == {"x11_forwarding": True}


# A plugin FieldSpec keyed ``password`` is a login password: it never rides
# ``plugin_data`` (the sensitive-name filter strips it) and goes to secure
# storage for every protocol, as it did before the daemon migration.


def _plugin_edit(facade, **values):
    return facade.update_connection(
        facade.find_connection_by_nickname("demo"),
        {"nickname": "demo", "hostname": "demo.example", "username": "alice",
         "protocol": "rdp", **values},
    )


def test_a_plugin_password_is_stored_not_persisted():
    facade, client = services()

    facade.add_connection_from_data(
        {
            "nickname": "desk",
            "hostname": "desk.example",
            "username": "alice",
            "protocol": "rdp",
            "password": "hunter2",
            "password_changed": True,
        }
    )

    assert client.created.plugin_data == {}
    [(action, request)] = client.password_calls
    assert action == "store"
    assert request.connection_id == "new"
    assert request.password == "hunter2"


def test_an_untouched_plugin_password_costs_no_secret_io():
    facade, client = services()

    assert _plugin_edit(facade, password="", password_changed=False) is True
    assert _plugin_edit(facade, password="hunter2", password_changed=False) is True

    assert client.password_calls == []


def test_clearing_a_plugin_password_deletes_it():
    facade, client = services()

    _plugin_edit(facade, password="", password_changed=True)

    [(action, request)] = client.password_calls
    assert action == "delete"
    assert request.connection_id == "demo"


def test_a_changed_port_carries_the_plugin_password():
    facade, client = services()
    facade.update_connection(
        facade.find_connection_by_nickname("demo"),
        {"nickname": "demo", "hostname": "demo.example", "username": "alice",
         "port": 4001, "protocol": "rdp", "password": "hunter2",
         "password_changed": False},
    )
    [(action, request)] = client.password_calls
    assert (action, request.password) == ("store", "hunter2")


def test_a_moved_plugin_connection_carries_its_password():
    """The secret is keyed on host and user, so an edit that moves either
    must re-store the unchanged password under the new identity."""
    facade, client = services()

    facade.update_connection(
        facade.find_connection_by_nickname("demo"),
        {"nickname": "demo", "hostname": "moved.example", "username": "alice",
         "protocol": "rdp", "password": "hunter2", "password_changed": False},
    )

    [(action, request)] = client.password_calls
    assert action == "store"
    assert request.password == "hunter2"
    assert request.previous_hostname == "demo.example"
    assert request.previous_username == "alice"


def test_an_api_caller_without_a_password_never_wipes_one():
    """``ctx.update_connection`` callers send no ``password_changed``."""
    facade, client = services()

    _plugin_edit(facade)
    _plugin_edit(facade, password="")

    assert client.password_calls == []


def test_a_renamed_plugin_connection_stores_under_its_new_id():
    facade, client = services()

    facade.update_connection(
        facade.find_connection_by_nickname("demo"),
        {"nickname": "renamed", "hostname": "demo.example", "username": "alice",
         "protocol": "rdp", "password": "hunter2", "password_changed": True},
    )

    [(action, request)] = client.password_calls
    assert action == "store"
    assert request.connection_id == "renamed"


def test_delete_routes_through_daemon_client():
    facade, client = services()
    assert facade.delete_connection(facade.find_connection_by_nickname("demo")) is True
    assert client.deleted == "demo"


def test_a_plugin_deletes_a_connection_by_nickname():
    from sshpilot.plugins.api import PluginContext

    facade, client = services()
    ctx = PluginContext(plugin_id="p", app_config=None, connection_manager=facade,
                        protocol_registry=None, host=None)
    assert ctx.delete_connection("missing") is False
    assert ctx.delete_connection("demo") is True
    assert client.deleted == "demo"
