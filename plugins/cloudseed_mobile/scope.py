"""Resolve only the native request profile; integration stores remain root-scoped."""
import os
from pathlib import Path

from hermes_constants import get_default_hermes_root, get_hermes_home


def host_home():
    """The OS account's home. HOME may be profile-scoped; host CLIs and their logins are not."""
    if not hasattr(os, 'getuid'):
        return Path.home()
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir)  # windows-footgun: ok (gated by hasattr above)


def profile_id():
    home = get_hermes_home().resolve()
    root = get_default_hermes_root().resolve()
    if home == root:
        return 'default'
    if home.parent == root / 'profiles':
        return home.name
    # Custom launch homes are the default profile of that installation.
    raise ValueError('Unverified profile scope')


def state_dir():
    return get_default_hermes_root() / 'webui'
