"""The name a key-passphrase dialog shows, from OpenSSH's own prompts."""
import pytest

from sshpilot.askpass_utils import _extract_key_path
from sshpilot.daemon.interaction_broker import InteractionBroker


@pytest.mark.parametrize("prompt, name", [
    # ssh-keygen, for a new key (OpenSSH 9.9+ quotes the path).
    ('Enter passphrase for "/home/sam/.ssh/web01_2026" (empty for no passphrase): ', "web01_2026"),
    ("Enter passphrase for key '/home/sam/.ssh/id_rsa': ", "id_rsa"),
    ("Enter passphrase for /home/sam/.ssh/id_rsa: ", "id_rsa"),
    ("Enter same passphrase again: ", "SSH key"),
])
def test_the_dialog_names_the_key(prompt, name):
    assert InteractionBroker._key_display_name(_extract_key_path(prompt)) == name


def test_a_new_key_is_not_looked_up_under_its_path():
    """A passphrase saved for an earlier key of that name must not be given to
    the new one, so the prompt does not yield a usable path."""
    path = "/home/sam/.ssh/id_rsa"
    prompt = f'Enter passphrase for "{path}" (empty for no passphrase): '
    assert _extract_key_path(prompt) != path
