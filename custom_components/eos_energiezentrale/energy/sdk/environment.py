"""Environment variables of the Home Assistant process that hold a password kept out of the configuration.

A setting names such a variable; a plugin or the InfluxDB access then sends its value to the address
of that setting. The tokens of Home Assistant itself are therefore never read. Names entered from now
on start with ``EOS_``; a name stored by an older version keeps working.
"""
import os
import re

from .failures import PluginParameterError

NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
PREFIX = 'EOS_'
# The tokens of Home Assistant's own API, as the environment of an installation with add-ons holds them.
TOKENS = frozenset({'SUPERVISOR_TOKEN', 'HASSIO_TOKEN'})


class EnvironmentNameRefused(PluginParameterError):
    """A form names a variable it may not save."""


def environment_name(name):
    """Whether ``name`` is a well-formed variable name."""
    return isinstance(name, str) and NAME.fullmatch(name) is not None


def _token(name):
    return name.upper() in TOKENS  # Windows ignores the case of a name.


def environment_secret(name, environment=None):
    """The value of the variable; ``''`` when it is unset, no name or a token of Home Assistant."""
    if not environment_name(name) or _token(name):
        return ''
    return (os.environ if environment is None else environment).get(name) or ''


def may_save(name, stored=''):
    """Whether a form may save ``name``: empty, the stored one or one with the prefix; never a token."""
    return not name or (environment_name(name) and not _token(name) and (name == stored or name.startswith(PREFIX)))


def name_problem(name):
    """What the start notes about a stored name: ``'forbidden'`` (never read), ``'no_prefix'`` (from an
    older version) or None."""
    if not isinstance(name, str) or not name:
        return None
    if _token(name):
        return 'forbidden'
    return None if name.startswith(PREFIX) else 'no_prefix'
