"""xrayd configuration, read from /etc/xrayd/config.toml (or $XRAYD_CONFIG)."""
import os, tomllib
from dataclasses import dataclass, field

@dataclass
class Limits:
    kv_min: float = 10.0
    kv_max: float = 40.0
    ma_min: float = 0.1
    ma_max: float = 1.0
    ms_min: int = 100
    ms_max: int = 15000

    def check(self, kv, ma, ms):
        if not (self.kv_min <= kv <= self.kv_max):
            raise ValueError(f'kV {kv} outside {self.kv_min}-{self.kv_max}')
        if not (self.ma_min <= ma <= self.ma_max):
            raise ValueError(f'mA {ma} outside {self.ma_min}-{self.ma_max}')
        if not (self.ms_min <= ms <= self.ms_max):
            raise ValueError(f'time {ms} ms outside {self.ms_min}-{self.ms_max}')

@dataclass
class Config:
    host: str = '127.0.0.1'
    port: int = 8740
    token: str = ''
    cors_origins: list = field(default_factory=lambda: ['*'])
    pci: str = '0000:03:04.0'
    serial: str = '/dev/xray-gen'
    data_dir: str = '/var/lib/xrayd'
    arm_timeout_s: float = 30.0
    pixel_mm: float = 0.048846     # detector pixel pitch
    sdd_mm: float = 589.28         # source to detector distance
    limits: Limits = field(default_factory=Limits)

def load(path=None):
    path = path or os.environ.get('XRAYD_CONFIG', '/etc/xrayd/config.toml')
    with open(path, 'rb') as f:
        raw = tomllib.load(f)
    c = Config()
    s = raw.get('server', {})
    c.host, c.port = s.get('host', c.host), int(s.get('port', c.port))
    c.token, c.cors_origins = s.get('token', ''), s.get('cors_origins', c.cors_origins)
    h = raw.get('hardware', {})
    c.pci, c.serial = h.get('pci', c.pci), h.get('serial', c.serial)
    c.data_dir = raw.get('storage', {}).get('data_dir', c.data_dir)
    c.arm_timeout_s = float(raw.get('safety', {}).get('arm_timeout_s', c.arm_timeout_s))
    d = raw.get('detector', {})
    c.pixel_mm, c.sdd_mm = float(d.get('pixel_mm', c.pixel_mm)), float(d.get('sdd_mm', c.sdd_mm))
    c.limits = Limits(**raw.get('limits', {}))
    if len(c.token) < 24:
        raise SystemExit('config: server.token must be set (24+ characters)')
    return c
