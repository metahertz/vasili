"""
Configuration file support for Vasili.

Supports loading configuration from YAML or JSON files. Provides sensible
defaults when no config file is present.
"""

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)

# Try to import PyYAML - it's optional but preferred
try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


@dataclass
class InterfaceConfig:
    """WiFi interface preferences."""

    # Preferred interfaces, ordered by priority
    preferred: list[str] = field(default_factory=list)
    # Interfaces to exclude from use
    excluded: list[str] = field(default_factory=list)
    # Dedicated interface for scanning (optional)
    scan_interface: Optional[str] = None


@dataclass
class ModuleConfig:
    """Module enable/disable settings."""

    # List of enabled module names. None means all modules are enabled.
    enabled: Optional[list[str]] = None


@dataclass
class ScannerConfig:
    """Network scanner settings."""

    # Interval between scans in seconds
    scan_interval: int = 5


@dataclass
class ConnectionConfig:
    """WiFi connection attempt timing.

    Weak APs (low signal) associate more slowly and flakily, so they get a
    longer per-attempt timeout and more retries than strong ones — useful for
    pulling in distant networks on the initial connection.
    """

    # Per-attempt nmcli timeout, seconds (normal-signal networks).
    attempt_timeout: float = 10.0
    # Attempts per network (normal-signal networks).
    max_retries: int = 3
    # Base backoff between retries, seconds (doubles each attempt).
    base_delay: float = 1.0
    # A network whose signal (nmcli 0-100 scale) is at or below this is treated
    # as "weak" and gets the longer settings below. Set to 0 to disable
    # weak-signal handling entirely.
    weak_signal_threshold: int = 40
    # Per-attempt timeout for weak-signal networks, seconds.
    weak_signal_timeout: float = 25.0
    # Attempts for weak-signal networks.
    weak_signal_retries: int = 4


@dataclass
class WebConfig:
    """Web interface settings."""

    host: str = '0.0.0.0'
    port: int = 5000
    enabled: bool = True


@dataclass
class LoggingConfig:
    """Logging settings."""

    level: str = 'INFO'


@dataclass
class AutoSelectionConfig:
    """Auto-selection mode settings."""

    # Enable automatic connection selection
    enabled: bool = False
    # Seconds between evaluations of available connections
    evaluation_interval: int = 30
    # Minimum score improvement required to switch connections
    min_score_improvement: float = 10.0
    # Initial delay before first auto-selection (seconds)
    initial_delay: int = 10


@dataclass
class DatabaseConfig:
    """Database settings."""

    # MongoDB connection URI
    mongodb_uri: str = 'mongodb://localhost:27017/'
    # Database name
    db_name: str = 'vasili'


@dataclass
class CaptivePortalConfig:
    """Captive portal module settings."""

    # Detection timeout in seconds
    detection_timeout: int = 10
    # Authentication timeout in seconds
    auth_timeout: int = 15


@dataclass
class KnownNetworksConfig:
    """Encrypted per-SSID credential vault settings."""

    master_key_path: Optional[str] = None


@dataclass
class HostAPConfig:
    """Host Access Point settings."""

    enabled: bool = False
    interface: Optional[str] = None
    ssid: str = 'Vasili-AP'
    security: str = 'wpa2'  # 'open', 'wpa2', 'wpa3'
    password: str = 'vasili1234'
    channel: int = 6


@dataclass
class BLEConfig:
    """Bluetooth Low Energy control-interface settings.

    The BLE GATT peripheral is an out-of-band recovery/control channel: it
    runs independently of the WiFi stack so the device stays reachable from
    a phone even when HostAP fails to start and no Ethernet cable is present.
    """

    # Enable the BLE GATT peripheral.
    enabled: bool = True
    # BlueZ adapter to advertise on.
    adapter: str = 'hci0'
    # Advertised local name (what the phone sees in its scan list).
    device_name: str = 'Vasili'
    # Require BLE pairing/bonding (encrypted link) before control writes are
    # honoured. When False, characteristics are exposed without the encrypt
    # flags (matches the no-auth web UI; only do this on a trusted bench).
    #
    # NOTE: pairing here is "Just Works" (NoInputNoOutput) — it encrypts the
    # link but does NOT authenticate the peer, so on its own it does not stop
    # an attacker in range from pairing and issuing control commands. For real
    # access control, pin the phones you trust via ``allowed_devices`` below.
    require_pairing: bool = True
    # Optional allowlist of BLE device addresses (MACs, any case/separator)
    # permitted to issue *control writes* (select network, HostAP on/off).
    # Empty = allow any connected device (status/scan reads are never gated).
    # Example: ['AA:BB:CC:DD:EE:FF'].
    allowed_devices: list = field(default_factory=list)


@dataclass
class SystemConfig:
    """Device self-management settings (System page: update + disk clone).

    Used by system_manager.py to self-update the device from git and to clone
    the running card to another disk. These are read-only boot settings; the
    install dir is where vasili lives on the device and must be a git checkout
    for the update feature (the SD-card image provisions it as one).
    """

    # Where vasili is installed on the device (the git checkout root).
    install_dir: str = '/opt/vasili'
    # Git remote to pull updates from.
    git_remote: str = 'https://github.com/metahertz/vasili.git'
    # Branch the device tracks for updates.
    git_branch: str = 'main'


@dataclass
class VasiliConfig:
    """Main configuration container."""

    interfaces: InterfaceConfig = field(default_factory=InterfaceConfig)
    modules: ModuleConfig = field(default_factory=ModuleConfig)
    scanner: ScannerConfig = field(default_factory=ScannerConfig)
    connection: ConnectionConfig = field(default_factory=ConnectionConfig)
    web: WebConfig = field(default_factory=WebConfig)
    # Per-module consent for headless operation: {module_name: bool}
    consent: dict = field(default_factory=dict)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    auto_selection: AutoSelectionConfig = field(default_factory=AutoSelectionConfig)
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    captive_portal: CaptivePortalConfig = field(default_factory=CaptivePortalConfig)
    hostap: HostAPConfig = field(default_factory=HostAPConfig)
    known_networks: KnownNetworksConfig = field(default_factory=KnownNetworksConfig)
    ble: BLEConfig = field(default_factory=BLEConfig)
    system: SystemConfig = field(default_factory=SystemConfig)

    @classmethod
    def from_dict(cls, data: dict) -> 'VasiliConfig':
        """Create a VasiliConfig from a dictionary."""
        config = cls()

        if 'interfaces' in data:
            iface_data = data['interfaces']
            config.interfaces = InterfaceConfig(
                # `or []` coerces a present-but-null YAML key (e.g. a list
                # with every item commented out) to an empty list.
                preferred=iface_data.get('preferred') or [],
                excluded=iface_data.get('excluded') or [],
                scan_interface=iface_data.get('scan_interface'),
            )

        if 'modules' in data:
            mod_data = data['modules']
            config.modules = ModuleConfig(
                enabled=mod_data.get('enabled'),
            )

        if 'scanner' in data:
            scan_data = data['scanner']
            config.scanner = ScannerConfig(
                scan_interval=scan_data.get('scan_interval', 5),
            )

        if 'connection' in data:
            conn_data = data['connection'] or {}
            config.connection = ConnectionConfig(
                attempt_timeout=conn_data.get('attempt_timeout', 10.0),
                max_retries=conn_data.get('max_retries', 3),
                base_delay=conn_data.get('base_delay', 1.0),
                weak_signal_threshold=conn_data.get('weak_signal_threshold', 40),
                weak_signal_timeout=conn_data.get('weak_signal_timeout', 25.0),
                weak_signal_retries=conn_data.get('weak_signal_retries', 4),
            )

        if 'web' in data:
            web_data = data['web']
            config.web = WebConfig(
                host=web_data.get('host', '0.0.0.0'),
                port=web_data.get('port', 5000),
                enabled=web_data.get('enabled', True),
            )

        if 'logging' in data:
            log_data = data['logging']
            config.logging = LoggingConfig(
                level=log_data.get('level', 'INFO'),
            )

        if 'auto_selection' in data:
            auto_data = data['auto_selection']
            config.auto_selection = AutoSelectionConfig(
                enabled=auto_data.get('enabled', False),
                evaluation_interval=auto_data.get('evaluation_interval', 30),
                min_score_improvement=auto_data.get('min_score_improvement', 10.0),
                initial_delay=auto_data.get('initial_delay', 10),
            )

        if 'database' in data:
            db_data = data['database']
            mongodb_uri = db_data.get('mongodb_uri', 'mongodb://localhost:27017/')
            if not mongodb_uri:
                mongodb_uri = 'mongodb://localhost:27017/'
            config.database = DatabaseConfig(
                mongodb_uri=mongodb_uri,
                db_name=db_data.get('db_name', 'vasili'),
            )

        if 'captive_portal' in data:
            cp_data = data['captive_portal']
            config.captive_portal = CaptivePortalConfig(
                detection_timeout=cp_data.get('detection_timeout', 10),
                auth_timeout=cp_data.get('auth_timeout', 15),
            )

        if 'hostap' in data:
            ha_data = data['hostap']
            config.hostap = HostAPConfig(
                enabled=ha_data.get('enabled', False),
                interface=ha_data.get('interface'),
                ssid=ha_data.get('ssid', 'Vasili-AP'),
                security=ha_data.get('security', 'wpa2'),
                password=ha_data.get('password', 'vasili1234'),
                channel=ha_data.get('channel', 6),
            )

        if 'known_networks' in data:
            kn_data = data['known_networks'] or {}
            config.known_networks = KnownNetworksConfig(
                master_key_path=kn_data.get('master_key_path'),
            )

        if 'ble' in data:
            ble_data = data['ble'] or {}
            allowed = ble_data.get('allowed_devices') or []
            config.ble = BLEConfig(
                enabled=ble_data.get('enabled', True),
                adapter=ble_data.get('adapter', 'hci0'),
                device_name=ble_data.get('device_name', 'Vasili'),
                require_pairing=ble_data.get('require_pairing', True),
                allowed_devices=list(allowed) if isinstance(allowed, list) else [],
            )

        if 'system' in data:
            sys_data = data['system'] or {}
            config.system = SystemConfig(
                install_dir=sys_data.get('install_dir', '/opt/vasili'),
                git_remote=sys_data.get(
                    'git_remote', 'https://github.com/metahertz/vasili.git'),
                git_branch=sys_data.get('git_branch', 'main'),
            )

        if 'consent' in data:
            config.consent = data['consent'] if isinstance(data['consent'], dict) else {}

        return config


def load_config(config_path: Optional[str] = None) -> VasiliConfig:
    """
    Load configuration from a file.

    Args:
        config_path: Path to config file. If None, searches for config.yaml,
                     config.yml, or config.json in the current directory
                     and the directory containing vasili.py.

    Returns:
        VasiliConfig with loaded settings, or defaults if no config found.
    """
    # Determine search paths
    search_paths = []

    if config_path:
        search_paths = [config_path]
    else:
        # Search in current directory and script directory
        script_dir = os.path.dirname(os.path.abspath(__file__))
        search_dirs = [os.getcwd(), script_dir]

        for search_dir in search_dirs:
            search_paths.extend(
                [
                    os.path.join(search_dir, 'config.yaml'),
                    os.path.join(search_dir, 'config.yml'),
                    os.path.join(search_dir, 'config.json'),
                ]
            )

    # Try to load from each path
    for path in search_paths:
        if os.path.exists(path):
            try:
                config = _load_config_file(path)
                logger.info(f'Loaded configuration from {path}')
                return config
            except Exception as e:
                logger.warning(f'Failed to load config from {path}: {e}')

    # Return default configuration
    logger.info('No configuration file found, using defaults')
    return VasiliConfig()


def _load_config_file(path: str) -> VasiliConfig:
    """Load configuration from a specific file."""
    with open(path, 'r') as f:
        content = f.read()

    # Determine file type by extension
    _, ext = os.path.splitext(path)
    ext = ext.lower()

    if ext in ('.yaml', '.yml'):
        if not YAML_AVAILABLE:
            raise ImportError(
                'PyYAML is required to load YAML config files. Install it with: pip install pyyaml'
            )
        data = yaml.safe_load(content)
    elif ext == '.json':
        data = json.loads(content)
    else:
        # Try YAML first (if available), then JSON
        data = None
        if YAML_AVAILABLE:
            try:
                data = yaml.safe_load(content)
            except Exception:
                pass
        if data is None:
            data = json.loads(content)

    # Handle empty files
    if data is None:
        data = {}

    return VasiliConfig.from_dict(data)


def apply_logging_config(config: VasiliConfig) -> None:
    """Apply logging configuration."""
    level_map = {
        'DEBUG': logging.DEBUG,
        'INFO': logging.INFO,
        'WARNING': logging.WARNING,
        'ERROR': logging.ERROR,
        'CRITICAL': logging.CRITICAL,
    }

    level = level_map.get(config.logging.level.upper(), logging.INFO)
    logging.getLogger().setLevel(level)
    logger.debug(f'Set logging level to {config.logging.level}')
