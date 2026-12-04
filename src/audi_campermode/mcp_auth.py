"""Preconfigured MCP-only bearer credentials. Audi credentials never enter here."""
import hashlib
import hmac
import json
import os
import re
import secrets

from .config import private_write
from .private_storage import file_lock, open_private, validate_directory

SCOPES = {'status', 'read', 'refresh', 'climate', 'camper', 'simulation'}
TOOL_SCOPES = {'audi_read_vehicle':'read', 'audi_refresh_vehicle':'refresh',
               'audi_start_climate':'climate', 'audi_stop_climate':'climate',
               'audi_start_camper':'camper', 'audi_stop_camper':'camper', 'audi_update_camper':'camper',
               'audi_get_vehicle_snapshot':'read',
               'audi_simulation_start':'simulation', 'audi_simulation_stop':'simulation'}


def create_credentials(directory, principal, scopes):
    from .vehicle import exclusive_runtime
    with exclusive_runtime(directory, 'mcp-auth.lock'):
        _create_credentials(directory, principal, scopes)


def _create_credentials(directory, principal, scopes):
    if principal == 'ui' or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', principal) or not set(scopes) <= SCOPES:
        raise ValueError('invalid_mcp_principal_or_scopes')
    target = directory / 'mcp'
    if (target/'auth.json').exists() or (target/'client-token').exists():
        raise ValueError('mcp_credentials_already_exist')
    secret = secrets.token_urlsafe(48)
    private_write(target/'client-token', secret + '\n')
    private_write(target/'auth.json', json.dumps({'clients':[{'principal':principal,
                  'token_sha256':hashlib.sha256(secret.encode()).hexdigest(), 'scopes':sorted(set(scopes)|{'status'})}]}))


def ensure_default_credentials(directory):
    """Create or validate the private default MCP credential pair."""
    from pathlib import Path

    directory = Path(directory)
    target = directory / 'mcp'
    config_path = target / 'auth.json'
    token_path = target / 'client-token'
    if directory.is_symlink() or target.is_symlink():
        raise ValueError('mcp_default_credentials_invalid')
    # Share configure-mcp's lock and wait for concurrent bootstrap.
    with file_lock(directory / 'mcp-auth.lock'):
        present = [os.path.lexists(path) for path in (config_path, token_path)]
        if any(present) and not all(present):
            raise ValueError('mcp_default_credentials_incomplete')
        if not any(present):
            _create_credentials(directory, 'agent',
                                {'status', 'read', 'refresh', 'climate', 'camper'})
        try:
            validate_directory(target)
            credentials = Credentials(config_path)
            token_fd = open_private(token_path, validate=True)
            with os.fdopen(token_fd, 'r', encoding='ascii') as stream:
                info = os.fstat(stream.fileno())
                if info.st_size > 1024:
                    raise ValueError('unsafe_mcp_token_file')
                secret = stream.read().strip()
            if (not secret or any(character.isspace() for character in secret)
                    or credentials.authenticate('Bearer ' + secret) is None):
                raise ValueError('mismatched_mcp_token')
        except (OSError, ValueError, KeyError, TypeError, UnicodeError):
            raise ValueError('mcp_default_credentials_invalid') from None
        return config_path


class Credentials:
    def __init__(self, path):
        try:
            fd = open_private(path, validate=True)
        except ValueError:
            raise ValueError('mcp_auth_file_permissions_or_size') from None
        with os.fdopen(fd, 'r') as stream:
            info = os.fstat(stream.fileno())
            if info.st_size > 65536:
                raise ValueError('mcp_auth_file_permissions_or_size')
            config = json.load(stream)
        self.clients = config['clients']
        if not self.clients or len(self.clients) > 32:
            raise ValueError('invalid_mcp_auth_config')
        seen = set()
        hashes = set()
        for c in self.clients:
            if (set(c) != {'principal','token_sha256','scopes'} or
                    not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', c['principal']) or c['principal']=='ui' or
                    not re.fullmatch(r'[a-f0-9]{64}', c['token_sha256']) or
                    not isinstance(c['scopes'], list) or not set(c['scopes']) <= SCOPES or
                    'status' not in c['scopes'] or c['principal'] in seen or c['token_sha256'] in hashes):
                raise ValueError('invalid_mcp_auth_config')
            seen.add(c['principal'])
            hashes.add(c['token_sha256'])

    def authenticate(self, authorization):
        if not authorization or not authorization.startswith('Bearer ') or len(authorization) > 1024:
            return None
        secret = authorization[7:]
        if not secret.isascii() or len(secret) < 32:
            return None
        digest = hashlib.sha256(secret.encode()).hexdigest()
        for client in self.clients:
            if hmac.compare_digest(digest, client['token_sha256']):
                return client
        return None
