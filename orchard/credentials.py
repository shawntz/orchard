"""API keys entered in Orchard's settings page.

A key saved here is written to a dotfile next to the database (``.anthropic-api-key``),
readable only by the account running Orchard (mode 600). It is deliberately kept out of
SQLite, so the Litestream replica, database snapshots and workspace exports never contain it,
and the S3 file sync in docs/deploy-aws.md already skips dotfiles. The HTTP API only ever
returns a masked form; the audit trail records that a key was saved or removed, never the key.

A key saved in settings takes precedence over the ANTHROPIC_API_KEY environment variable.
"""
import os
import re

from .db import audit

ANTHROPIC_FILE = '.anthropic-api-key'
KEY_SHAPE = re.compile(r'[\x21-\x7e]{20,400}')  # printable ASCII, no spaces


def _path(s):
    return s.db.path.parent / ANTHROPIC_FILE


def saved_anthropic_key(s):
    try:
        return _path(s).read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        return ''


def anthropic_key(s):
    """(key, source): the key extraction should use and where it came from ('settings', 'environment' or None)."""
    saved = saved_anthropic_key(s)
    if saved:
        return saved, 'settings'
    env = (os.environ.get('ANTHROPIC_API_KEY') or '').strip()
    return (env, 'environment') if env else ('', None)


def mask(key):
    if not key:
        return ''
    return (key[:7] if key.startswith('sk-ant-') else '') + '…' + key[-4:]


def status(s):
    key, source = anthropic_key(s)
    return {'anthropic': {'configured': bool(key), 'source': source, 'masked': mask(key),
                          'saved_in_settings': source == 'settings',
                          'environment_set': bool((os.environ.get('ANTHROPIC_API_KEY') or '').strip())}}


def save_anthropic_key(s, key):
    key = (key or '').strip()
    if not KEY_SHAPE.fullmatch(key):
        raise ValueError('That does not look like an API key. Paste the whole key from the Claude Console (it starts with sk-ant-).')
    path = _path(s)
    tmp = path.with_name(path.name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(key + '\n')
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    with s.db.connect() as c:
        audit(c, 'api_key_saved', None, {'service': 'anthropic'})
    return status(s)


def clear_anthropic_key(s):
    path = _path(s)
    existed = path.exists()
    path.unlink(missing_ok=True)
    if existed:
        with s.db.connect() as c:
            audit(c, 'api_key_removed', None, {'service': 'anthropic'})
    return status(s)
