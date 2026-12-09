"""Sophon settings and the playbook launcher shared by the laptop (steps 1-2) and the installed InfraVM (step 4)."""
import argparse
import base64
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import subprocess
import sys
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent
FIELDS = {
    'SOPHON_HYPERVISOR': ('Hypervisor', 'Hypervisor', 'choice', 'proxmox', True),
    'SOPHON_PROXMOX_HOST': ('Host', 'Proxmox', 'host', '', True),
    'SOPHON_PROXMOX_PORT': ('API port', 'Proxmox', 'number', '8006', True),
    'SOPHON_PROXMOX_NODE': ('Node', 'Proxmox', 'text', 'proxmox', True),
    'SOPHON_PROXMOX_ISO_STORAGE': ('ISO storage', 'Proxmox', 'text', 'local', True),
    'SOPHON_PROXMOX_DISK_STORAGE': ('VM disk storage', 'Proxmox', 'text', 'local-lvm', True),
    'SOPHON_PROXMOX_PASSWORD': ('Password', 'Proxmox', 'password', '', True),
    'SOPHON_VCENTER_URL': ('HTTPS URL', 'vCenter', 'url', '', True),
    'SOPHON_VCENTER_USERNAME': ('Username', 'vCenter', 'text', 'administrator@vsphere.local', True),
    'SOPHON_VCENTER_PASSWORD': ('Password', 'vCenter', 'password', '', True),
    'SOPHON_VCENTER_CA_FILE': ('CA PEM file (on provisioning laptop)', 'vCenter', 'text', '', False),
    'SOPHON_VCENTER_DATACENTER': ('Datacenter', 'vCenter', 'text', '', True),
    'SOPHON_VCENTER_CLUSTER': ('Cluster', 'vCenter', 'text', '', True),
    'SOPHON_VCENTER_DATASTORE': ('Shared datastore', 'vCenter', 'text', '', True),
    'SOPHON_VCENTER_NETWORK': ('Port group (already configured for its VLAN)', 'vCenter', 'text', '', True),
    'SOPHON_VCENTER_FOLDER': ('VM folder (empty uses datacenter VM root)', 'vCenter', 'text', '', False),
    'SOPHON_HYPERV_HOST': ('Host (WinRM)', 'Hyper-V', 'host', '', True),
    'SOPHON_HYPERV_PORT': ('WinRM port (5985 HTTP, 5986 HTTPS)', 'Hyper-V', 'number', '5985', True),
    'SOPHON_HYPERV_USERNAME': ('Username', 'Hyper-V', 'text', 'Administrator', True),
    'SOPHON_HYPERV_PASSWORD': ('Password', 'Hyper-V', 'password', '', True),
    'SOPHON_HYPERV_CA_FILE': ('CA PEM file for HTTPS (on provisioning laptop)', 'Hyper-V', 'text', '', False),
    'SOPHON_HYPERV_SWITCH': ('Virtual switch (already configured for its VLAN)', 'Hyper-V', 'text', '', True),
    'SOPHON_HYPERV_PATH': ('VM folder on the host (empty uses the host default)', 'Hyper-V', 'text', '', False),
    'SOPHON_VNET_INTERFACE': ('Bridge', 'Network', 'text', 'vmbr0', True),
    'SOPHON_VNET_VLAN': ('VLAN', 'Network', 'number', '', False),
    'SOPHON_INFRAVM_CORES': ('CPU cores', 'VM', 'number', '8', True),
    'SOPHON_INFRAVM_NAME': ('VM name', 'VM', 'text', 'sophon-infravm', True),
    'SOPHON_DEV_INFRAVM_NAME': ('Dev/drill VM name', 'VM', 'text', 'sophon-dev-infravm', False),
    'SOPHON_INFRAVM_MEMORY': ('Memory (MiB)', 'VM', 'number', '12288', True),
    'SOPHON_INFRAVM_DISK_GB': ('Thin disk size (GiB)', 'VM', 'number', '1024', True),
    'SOPHON_BACKUP_VM_DISK_GB': ('Backup VM thin disk size (GiB)', 'VM', 'number', '1536', False),
    'SOPHON_VNET_DNS': ('Upstream DNS', 'Site', 'ipv4', '', False),
    'SOPHON_INFRAVM_IP': ('InfraVM address', 'Site', 'ipv4', '', True),
    'SOPHON_DOMAIN': ('Domain', 'Site', 'host', '', True),
    'SOPHON_ACME_EMAIL': ('ACME email', 'Site', 'email', 'admin@example.com', False),
    'SOPHON_CF_TOKEN': ('Cloudflare API token', 'Site', 'password', '', False),
    'SOPHON_ACME_FILE': ('Pre-issued certificates file on this VM (air-gapped sites; the secret disk is read automatically)',
                         'Site', 'path', '', False),
    'SOPHON_CF_TUNNEL_ENABLED': ('Publish public Cloudflare tunnel and DNS records', 'Site', 'choice', 'true', False),
    'SOPHON_CF_TUNNEL_NAME': ('Cloudflare tunnel name', 'Site', 'text', 'sophon', False),
    'SOPHON_CF_ACCESS_ENABLED': ('Require Cloudflare Zero Trust Access on newly created tunnels', 'Site', 'choice', 'true', False),
    'SOPHON_CF_ACCESS_EMAILS': ('Cloudflare Access operator emails (comma-separated; empty uses ACME email)', 'Site', 'text', '', False),
    'SOPHON_CF_ASSISTANT_ENABLED': ('Enable the Cloudflare network enrollment assistant', 'Site', 'choice', 'false', False),
    'SOPHON_CF_ASSISTANT_TOKEN': ('Cloudflare assistant Access policy API token', 'Site', 'password', '', False),
    'SOPHON_CF_ASSISTANT_SEAT_TOKEN': ('Cloudflare assistant Access seat API token', 'Site', 'password', '', False),
    'SOPHON_CF_ASSISTANT_SECRET': ('Cloudflare assistant signing key (64 hex characters)', 'Site', 'password', '', False),
    'SOPHON_ARCANE_ADMIN_PASSWORD': ('Arcane admin password (12+ characters)', 'Access', 'password', '', True),
    'SOPHON_KEYCLOAK_REALM': ('Keycloak realm', 'Access', 'text', 'sophon', False),
    'SOPHON_KEYCLOAK_REALM_DISPLAY_NAME': ('Realm display name', 'Access', 'text', '', False),
    'SOPHON_KEYCLOAK_REGISTRATION_ALLOWED': ('Allow self-service user registration in Keycloak', 'Access', 'choice', 'true', False),
    'SOPHON_KEYCLOAK_ADMIN_PASSWORD': ('Keycloak admin password', 'Access', 'password', '', True),
    'SOPHON_KEYCLOAK_DB_PASSWORD': ('Keycloak database password', 'Access', 'password', '', True),
    'SOPHON_KEYCLOAK_ARCANE_CLIENT_SECRET': ('Arcane OIDC client secret', 'Access', 'password', '', True),
    'SOPHON_GITEA_ADMIN_PASSWORD': ('Gitea admin password', 'Access', 'password', '', True),
    'SOPHON_NEXUS_ADMIN_PASSWORD': ('Nexus admin password', 'Access', 'password', '', True),
    'SOPHON_NEXUS_ANONYMOUS_ENABLED': ('Enable read-only anonymous access across Nexus registries', 'Access', 'choice', 'true', False),
    'SOPHON_OPENLDAP_ADMIN_PASSWORD': ('LDAP admin password', 'Access', 'password', '', True),
    'SOPHON_OPENLDAP_EXAMPLE_USER_PASSWORD': ('LDAP seed-user password', 'Access', 'password', '', True),
    'SOPHON_OPENLDAP_EXAMPLE_ADMIN_PASSWORD': ('LDAP seed-admin password', 'Access', 'password', '', True),
    'SOPHON_GITEA_DB_PASSWORD': ('Gitea database password (empty uses the Arcane password)', 'Access', 'password', '', False),
    'SOPHON_NEXUS_DB_PASSWORD': ('Nexus database password (empty uses the Arcane password)', 'Access', 'password', '', False),
    'SOPHON_KOPIA_PASSWORD': ('Repository encryption password (new or existing; retain in your password manager)', 'Backup', 'password', '', True),
    'SOPHON_KOPIA_SERVER_USERNAME': ('Kopia UI username', 'Backup', 'text', 'admin', True),
    'SOPHON_KOPIA_SERVER_PASSWORD': ('Kopia UI password', 'Backup', 'password', '', True),
    'SOPHON_KOPIA_SFTP_HOST': ('SFTP host', 'Backup', 'host', '', True),
    'SOPHON_KOPIA_SFTP_PORT': ('SFTP port', 'Backup', 'number', '22', True),
    'SOPHON_KOPIA_SFTP_USERNAME': ('SFTP username', 'Backup', 'text', '', True),
    'SOPHON_KOPIA_SFTP_PATH': ('Absolute SFTP repository path', 'Backup', 'text', '', True),
    'SOPHON_KOPIA_SFTP_PRIVATE_KEY_B64': ('Imported base64 SSH private key (optional override)', 'Backup', 'password', '', False),
    'SOPHON_KOPIA_SFTP_KNOWN_HOSTS_B64': ('Imported base64 verified SSH known_hosts (optional override)', 'Backup', 'password', '', False),
    'SOPHON_KOPIA_CREATE_REPOSITORY': ('Confirm creation only if no repository exists', 'Backup', 'choice', 'false', False),
    'SOPHON_KOPIA_CLIENT_USERNAME': ('Backup source username', 'Backup', 'text', 'backup', True),
    'SOPHON_KOPIA_CLIENT_HOSTNAME': ('Backup source hostname', 'Backup', 'text', 'sophon', True),
    'SOPHON_KOPIA_BACKUPS_ENABLED': ('Enable scheduled backups', 'Backup', 'choice', 'true', True),
    'SOPHON_KOPIA_SNAPSHOT_INTERVAL': ('Snapshot interval', 'Backup', 'text', '6h', True),
    'SOPHON_KOPIA_COARSE_ENABLED': ('Enable weekly live Btrfs volume snapshots (true/false)', 'Backup', 'choice', 'false', False),
    'SOPHON_KOPIA_COARSE_VOLUMES_DIR': ('Host Btrfs Podman volumes subvolume (read-only source)', 'Backup', 'text',
                                        '/var/home/sophon/.local/share/containers/storage/volumes', False),
    'SOPHON_KOPIA_COARSE_WORK_DIR': ('Dedicated host Btrfs working directory outside the volumes subvolume',
                                     'Backup', 'text', '/var/home/sophon/sophon-coarse', False),
}
LIMITS = {'SOPHON_PROXMOX_PORT': (1, 65535), 'SOPHON_HYPERV_PORT': (1, 65535), 'SOPHON_VNET_VLAN': (1, 4094),
          'SOPHON_INFRAVM_CORES': (1, 256), 'SOPHON_INFRAVM_MEMORY': (1024, 1048576),
          'SOPHON_INFRAVM_DISK_GB': (40, 1048576), 'SOPHON_BACKUP_VM_DISK_GB': (16, 1048576),
          'SOPHON_KOPIA_SFTP_PORT': (1, 65535)}
STEPS = ('provision', 'configure')
CHOICES = {'SOPHON_HYPERVISOR': ('proxmox', 'vcenter', 'hyperv'),
           'SOPHON_CF_TUNNEL_ENABLED': ('false', 'true'),
           'SOPHON_CF_ACCESS_ENABLED': ('false', 'true'),
           'SOPHON_CF_ASSISTANT_ENABLED': ('false', 'true'),
           'SOPHON_KEYCLOAK_REGISTRATION_ALLOWED': ('false', 'true'),
           'SOPHON_NEXUS_ANONYMOUS_ENABLED': ('false', 'true'),
           'SOPHON_KOPIA_BACKUPS_ENABLED': ('false', 'true'),
           'SOPHON_KOPIA_CREATE_REPOSITORY': ('false', 'true'),
           'SOPHON_KOPIA_COARSE_ENABLED': ('false', 'true')}
PROVISION_GROUPS = ('Hypervisor', 'Proxmox', 'vCenter', 'Hyper-V', 'Network', 'VM')
SITE_FIELDS = tuple(name for name, field in FIELDS.items()
                    if field[2] not in ('password', 'path') and field[1] not in (*PROVISION_GROUPS, 'Backup') and name != 'SOPHON_DOMAIN')
CF_ASSISTANT_FIELDS = tuple(name for name in FIELDS if name.startswith('SOPHON_CF_ASSISTANT_'))


PROVIDER_GROUPS = {'Proxmox': 'proxmox', 'Network': 'proxmox', 'vCenter': 'vcenter', 'Hyper-V': 'hyperv'}


def field_provider(group):
    return PROVIDER_GROUPS.get(group)


def step_fields(step='provision'):
    if step == 'provision':
        return {name: field for name, field in FIELDS.items() if field[1] in PROVISION_GROUPS}
    return {name: field for name, field in FIELDS.items()
            if field[1] not in PROVISION_GROUPS}


def new_control(environment, step='provision'):
    values = {}
    for name, definition in step_fields(step).items():
        if name == 'SOPHON_CF_TUNNEL_NAME' and name in environment and environment[name].strip() == '':
            values[name] = ''
        else:
            values[name] = environment.get(name) or definition[3]
    return {'values': values, 'step': step}


def validate_settings(current, changes, step='provision'):
    definitions = step_fields(step)
    if not isinstance(changes, dict) or not changes.keys() <= definitions.keys():
        return None, 'Unexpected deployment setting.'
    for name, value in (current | changes).items():
        limit = 16384 if name in ('SOPHON_KOPIA_SFTP_PRIVATE_KEY_B64', 'SOPHON_KOPIA_SFTP_KNOWN_HOSTS_B64') else 4096
        if not isinstance(value, str) or len(value) > limit or any(ord(character) < 32 for character in value):
            return None, f'{name} must be a single-line string of at most {limit} characters.'
    values = current | changes
    provider = values.get('SOPHON_HYPERVISOR', 'proxmox').strip()
    if provider not in CHOICES['SOPHON_HYPERVISOR']:
        return None, 'Hypervisor must be proxmox, vcenter or hyperv.'
    for name, (label, group, kind, default, required) in definitions.items():
        if field_provider(group) not in (None, provider):
            continue
        value = values[name] if kind == 'password' else values[name].strip()
        values[name] = value
        if required and not value.strip():
            return None, f'{group}: {label} ({name}) is required.'
        if kind == 'password' and value and not value.strip():
            return None, f'{label} ({name}) must not contain only whitespace.'
        if name == 'SOPHON_ARCANE_ADMIN_PASSWORD' and len(value) < 12:
            return None, f'{label} ({name}) must contain at least 12 characters.'
        if not value:
            continue
        try:
            if name == 'SOPHON_KOPIA_SNAPSHOT_INTERVAL' and not re.fullmatch(r'[1-9][0-9]*(s|m|h|d)', value):
                return None, 'Snapshot interval must be a positive integer followed by s, m, h or d.'
            if kind == 'choice' and value not in CHOICES[name]:
                return None, f'{label} ({name}) must be one of {", ".join(CHOICES[name])}.'
            if name in ('SOPHON_KOPIA_SFTP_PRIVATE_KEY_B64', 'SOPHON_KOPIA_SFTP_KNOWN_HOSTS_B64'):
                if not base64.b64decode(value, validate=True).decode('utf-8').strip():
                    return None, f'{label} ({name}) must encode nonempty UTF-8 material.'
            elif name == 'SOPHON_KOPIA_SFTP_PATH' and (
                    not value.startswith('/') or '..' in value.split('/')):
                return None, f'{label} ({name}) must be absolute without parent traversal.'
            elif name in ('SOPHON_KOPIA_CLIENT_USERNAME', 'SOPHON_KOPIA_CLIENT_HOSTNAME') and not re.fullmatch(
                    r'[A-Za-z0-9][A-Za-z0-9_.-]*', value):
                return None, f'{label} ({name}) must contain letters, digits, dots, underscores or hyphens.'
            elif kind == 'ipv4':
                ipaddress.IPv4Address(value)
            elif kind == 'number':
                minimum, maximum = LIMITS[name]
                if not minimum <= int(value) <= maximum:
                    return None, f'{label} must be between {minimum} and {maximum}.'
            elif kind == 'host':
                if len(value) > 253 or not all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', part)
                                               for part in value.rstrip('.').split('.')):
                    return None, f'{label} must be a hostname or IPv4 address, without a URL scheme or port.'
            elif kind == 'email' and ('@' not in value or any(character.isspace() for character in value)):
                return None, f'{label} must be an email address.'
            elif name == 'SOPHON_CF_ACCESS_EMAILS':
                parts = [part.strip() for part in value.split(',') if part.strip()]
                if not parts or any('@' not in part or any(ch.isspace() for ch in part) for part in parts):
                    return None, f'{label} ({name}) must be a comma-separated list of email addresses.'
            elif kind == 'url':
                url = urlsplit(value)
                if (url.scheme != 'https' or not url.hostname or url.username or url.password
                        or url.path not in ('', '/', '/sdk') or url.query or url.fragment):
                    return None, f'{label} must be HTTPS without embedded credentials, query or fragment.'
            elif name == 'SOPHON_INFRAVM_NAME' and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}', value):
                return None, 'VM name must contain 1-80 letters, digits, dots, underscores or hyphens.'
        except ValueError:
            return None, f'{label} is not a valid {kind} value.'
    if values.get('SOPHON_CF_ASSISTANT_ENABLED') == 'true':
        if values.get('SOPHON_CF_ACCESS_ENABLED') != 'true':
            return None, 'Cloudflare Access protection must remain enabled for network enrollment.'
        if not re.fullmatch(r'[0-9a-f]{64}', values['SOPHON_CF_ASSISTANT_SECRET']):
            return None, 'SOPHON_CF_ASSISTANT_SECRET must contain 64 lowercase hex characters (openssl rand -hex 32).'
        if not values['SOPHON_CF_ASSISTANT_TOKEN']:
            return None, 'SOPHON_CF_ASSISTANT_TOKEN is required to enable the assistant.'
        if values.get('SOPHON_NEXUS_ANONYMOUS_ENABLED') != 'false':
            return None, 'Disable anonymous Nexus access before enabling the wildcard IP bypass assistant.'
    if values.get('SOPHON_KOPIA_COARSE_ENABLED') == 'true':
        names = ('SOPHON_KOPIA_COARSE_VOLUMES_DIR', 'SOPHON_KOPIA_COARSE_WORK_DIR')
        for name in names:
            path = values[name]
            if (not re.fullmatch(r'/[A-Za-z0-9_./-]+', path) or path == '/'
                    or '//' in path or '..' in path.split('/') or str(PurePosixPath(path)) != path):
                return None, f'{name} must be a normalized absolute host directory, not /, using letters, numbers, /, _, - and dots.'
        left, right = (PurePosixPath(values[name]) for name in names)
        if left.is_relative_to(right) or right.is_relative_to(left):
            return None, 'Coarse source and working directories must not overlap.'
    if values.get('SOPHON_ACME_FILE'):
        import certificates
        try:
            certificates.validate(values['SOPHON_ACME_FILE'], values['SOPHON_DOMAIN'])
        except (ValueError, OSError, KeyError, TypeError) as error:
            return None, f'Certificate file {values["SOPHON_ACME_FILE"]} is not usable: {error}'
    return values, None


def ensure_arcane_encryption_key(root=ROOT):
    """Create or reuse Arcane's local encryption key under project credentials/arcane."""
    root = Path(root)
    for part in (root, root / 'credentials', root / 'credentials/arcane', root / 'credentials/arcane/encryption_key'):
        if part.is_symlink():
            raise ValueError(f'Refusing symlinked Arcane credential path: {part}')
    directory = root / 'credentials/arcane'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    key_file = directory / 'encryption_key'
    if key_file.exists():
        value = key_file.read_text(encoding='utf-8').strip()
        if not re.fullmatch(r'hex:[0-9a-f]{64}', value):
            raise ValueError('Stored Arcane encryption key is malformed.')
        return value
    value = 'hex:' + secrets.token_hex(32)
    descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        stream.write(value + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    return value


def stage_certificates(values):
    """Move a pre-issued certificate file into Traefik's seed location, then remove the copy it came from."""
    values = dict(values)
    source = values.pop('SOPHON_ACME_FILE', '')
    if source:
        import certificates
        certificates.import_file(source, values['SOPHON_DOMAIN'], ROOT / 'artifacts/traefik/acme.json')
        # The secret disk's file was copied under the project's imports folder for this run; do not leave it behind.
        if Path(source).parent == ROOT / 'imports':
            Path(source).unlink(missing_ok=True)
    return values


def load_site_settings():
    site_file = ROOT / 'site.json'
    if not site_file.exists():
        return {}
    site = json.loads(site_file.read_text())
    if not isinstance(site, dict) or not site.keys() <= set(SITE_FIELDS) or any(
            not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value)
            for value in site.values()):
        raise ValueError('site.json must contain only supported non-secret site settings')
    return site


def launch(arguments):
    environment = dict(os.environ)
    # The certificate file is staged to Traefik's seed location; the playbook never needs its path.
    environment.pop('SOPHON_ACME_FILE', None)
    try:
        return subprocess.run(['ansible-playbook', *arguments], env=environment).returncode
    except OSError:
        print('Could not start ansible-playbook. Run this through the sophon-tools container '
              '(sh sophon-provision.sh) or install ansible-core.', file=sys.stderr)
        return 127
    except KeyboardInterrupt:
        return 130


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run a Sophon playbook with only the settings its step uses')
    parser.add_argument('--step', choices=STEPS, default=os.environ.get('SOPHON_DEPLOYMENT_STEP', 'provision'),
                        help='provision on the laptop; configure on installed InfraVM')
    parser.add_argument('arguments', nargs=argparse.REMAINDER, help='-- 4-configure.yml [Ansible arguments]')
    options = parser.parse_args(argv)
    try:
        for name, value in load_site_settings().items():
            os.environ.setdefault(name, value)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if options.step == 'configure':
        if os.environ.get('SOPHON_DEPLOYMENT_STEP') != 'configure':
            parser.error('Start step 4 using sophon-deploy on installed InfraVM.')
    elif (os.environ.get('SOPHON_HYPERVISOR') or 'proxmox') not in CHOICES['SOPHON_HYPERVISOR']:
        parser.error('SOPHON_HYPERVISOR must be proxmox, vcenter or hyperv.')
    allowed = set(step_fields(options.step))
    if options.step == 'provision':
        allowed.update((
            'SOPHON_PROXMOX_USER',
            'SOPHON_PROXMOX_VALIDATE_CERTS',
            'SOPHON_PROXMOX_ONBOOT',
            'SOPHON_SECRETS_ISO',
            'SOPHON_BACKUP_SECRETS_ISO',
            'SOPHON_ATTACH_SECRETS_ISO',
            'SOPHON_BACKUP_VM_NAME',
            'SOPHON_BACKUP_VM_CORES',
            'SOPHON_BACKUP_VM_MEMORY',
            'SOPHON_BACKUP_VM_DISK_GB',
            'SOPHON_SKIP_BACKUP_VM',
            'SOPHON_DESTROY_VM_NAME',
            'SOPHON_DESTROY_VM_MARKER',
            'SOPHON_ALLOW_PRODUCTION_DESTROY',
            'SOPHON_MOUNT_SECRETS_VM_NAME',
            'SOPHON_MOUNT_SECRETS_VM_MARKER',
        ))
    if options.step == 'configure':
        allowed.add('SOPHON_ARCANE_ENCRYPTION_KEY')
        allowed.add('SOPHON_KOPIA_PREFLIGHT_COMPLETE')
        allowed.add('SOPHON_PREPARE_RESTORE')
        allowed.add('SOPHON_PREVIOUS_INFRAVM_IP')
    for name in list(os.environ):
        if name.startswith('SOPHON_') and name not in allowed:
            os.environ.pop(name, None)
    os.environ['SOPHON_DEPLOYMENT_STEP'] = options.step
    arguments = options.arguments
    if arguments and arguments[0] == '--':
        arguments = arguments[1:]
    if not arguments:
        parser.print_help()
        return 2
    step_for_playbook = {
        '2-provision.yml': 'provision',
        '2-provision-backup.yml': 'provision',
        '3-destroy-vm.yml': 'provision',
        '3-mount-secrets.yml': 'provision',
        '4-configure.yml': 'configure',
        '5-activate.yml': 'configure',
    }
    required_step = step_for_playbook.get(arguments[0])
    if required_step and required_step != options.step:
        expected = '2-provision.yml' if options.step == 'provision' else '4-configure.yml'
        parser.error(f'{options.step} requires {expected}; choose the correct deployment step.')
    return launch(arguments)


if __name__ == '__main__':
    sys.exit(main())
