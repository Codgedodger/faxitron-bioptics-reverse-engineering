"""Exposure controller: the only code path that can turn the beam on.

Rules enforced here:
- An exposure needs two calls: arm (sets and verifies kV/mA/time on the generator), then fire
  with the arm_id within arm_timeout_s. A stray request cannot fire the tube on its own.
- Limits come from the config file; the API cannot change them.
- One exposure at a time (hardware lock).
- CX0 is sent after every exposure, on any error, on abort and on shutdown.
- A dark frame with the same integration time is taken right after every exposure.
"""
import os, threading, time, uuid, logging, traceback
from concurrent.futures import ThreadPoolExecutor
import numpy as np, cv2
from . import pipeline as xp
from .hw.generator import Generator
from .hw.camera import Detector, DetectorError

log = logging.getLogger('xrayd.controller')
SETUP_CMDS = ('CMSS0024000000', 'CCAL0', 'CX0', 'CMSS0006400064', 'CMSS0001600000')
READOUT_DELAY_S = 0.19            # beam-off to readout, as measured from the vendor software
FLAT_COOLDOWN_S = 5.0
BETWEEN_FRAMES_S = 2.0
DETECTOR_MAX = 16319
HDR_KNEE, HDR_RAMP = 14500.0, 1500.0   # long-exposure raw: full weight below 13000, none above 14500

class Busy(RuntimeError): pass
class Aborted(RuntimeError): pass

class Controller:
    def __init__(self, cfg, store, imaging, emit):
        self.cfg, self.store, self.img, self.emit = cfg, store, imaging, emit
        self.hw = threading.Lock()
        self.state, self.armed, self.last_error, self.last_shot = 'idle', None, None, None
        self.abort_evt = threading.Event()
        self.pool = ThreadPoolExecutor(1, thread_name_prefix='process')
        self.gen, self.gen_version, self.gen_error = None, None, None
        self._open_generator()
        self.det = Detector(cfg.pci)
        self._dark_p99 = None
        threading.Thread(target=self._expiry_loop, daemon=True, name='arm-expiry').start()
        threading.Thread(target=self._gen_watch, daemon=True, name='gen-watch').start()
        log.info('generator %s, detector ready', self.gen_version or f'OFFLINE ({self.gen_error})')

    # ---------------------------------------------------------------- generator link
    # The service starts and serves the viewer without the generator; arming is refused until it is back.
    def _open_generator(self):
        try:
            g = Generator(self.cfg.serial, log=lambda *a: log.debug(' '.join(map(str, a))))
            self.gen_version = g.query('RVER', 'TVER'); g.send('CX0')
            self.gen, self.gen_error = g, None
            log.info('generator connected on %s: %s', self.cfg.serial, self.gen_version)
            self.emit('generator', online=True, version=self.gen_version)
        except Exception as e:
            self.gen, self.gen_version = None, None
            if str(e) != self.gen_error: log.warning('generator offline: %s', e)
            self.gen_error = str(e)

    def _drop_generator(self, why):
        g, self.gen, self.gen_version, self.gen_error = self.gen, None, None, why
        log.warning('generator lost: %s', why)
        self.disarm('generator lost')
        try: g and g.close()
        except Exception: pass
        self.emit('generator', online=False, error=why)

    def _gen_watch(self):
        while True:
            time.sleep(3)
            if self.state not in ('idle', 'armed', 'error'): continue
            if self.gen is None:
                if os.path.exists(self.cfg.serial): self._open_generator()
            elif not os.path.exists(self.cfg.serial):
                self._drop_generator(f'{self.cfg.serial} disappeared')

    def _require_gen(self):
        if self.gen is None:
            raise RuntimeError(f'generator offline ({self.gen_error}); check its USB cable')
        return self.gen

    def _cx0(self):
        """Beam-off command; never raises."""
        try:
            if self.gen: self.gen.send('CX0')
        except Exception as e:
            log.error('CX0 failed: %s', e)

    # ---------------------------------------------------------------- state
    def _set(self, state, **extra):
        self.state = state
        self.emit('state', state=state, **extra)

    def status(self):
        a = self.armed
        return {
            'state': self.state,
            'armed': None if not a else {k: a[k] for k in ('arm_id', 'kv', 'ma', 'ms')} | {
                'expires_in': round(max(0.0, a['expires'] - time.time()), 1)},
            'last_shot': self.last_shot, 'last_error': self.last_error,
            'generator': {'online': self.gen is not None, 'version': self.gen_version, 'port': self.cfg.serial, 'error': self.gen_error},
            'detector': {'healthy': self.det.healthy, 'pci': self.cfg.pci},
            'calibration': {k: v for k, v in self.img.info.items() if k != 'mtf'} | ({'mtf50': self.img.info['mtf'].get('mtf50')} if self.img.info.get('mtf') else {}),
            'limits': vars(self.cfg.limits),
        }

    # ---------------------------------------------------------------- generator
    def _gen_setup(self, kv, ma, ms):
        g = self._require_gen()
        for c in SETUP_CMDS:
            g.send(c); time.sleep(0.03)
        time.sleep(0.2); g.drain()
        g.send(f'CBA{kv:06.2f}{ma:06.2f}{ms:06d}')
        if not g.wait_for(lambda m: m == '<ACK>', 1.0):
            raise RuntimeError('generator did not acknowledge the exposure settings')
        rb = g.query('RB', 'TBA')
        if not rb or abs(float(rb[3:9]) - kv) > 0.01 or abs(float(rb[9:15]) - ma) > 0.01 or int(rb[-7:]) != ms:
            raise RuntimeError(f'generator readback {rb!r} does not match {kv} kV {ma} mA {ms} ms')
        return rb

    def _wait(self, prefix, timeout):
        t_end = time.time() + timeout
        while time.time() < t_end:
            if self.abort_evt.is_set():
                raise Aborted('aborted')
            r = self.gen.wait_for(lambda m: m.startswith(prefix), min(0.1, t_end - time.time()))
            if r: return r[0]
        return None

    # ---------------------------------------------------------------- arm / disarm
    def arm(self, kv, ma, ms):
        self.cfg.limits.check(kv, ma, ms)
        if not self.hw.acquire(blocking=False):
            raise Busy(f'busy ({self.state})')
        try:
            if self.state not in ('idle', 'armed', 'error'):
                raise Busy(f'busy ({self.state})')
            rb = self._gen_setup(kv, ma, ms)
            self.armed = {'arm_id': uuid.uuid4().hex, 'kv': kv, 'ma': ma, 'ms': ms, 'readback': rb,
                          'expires': time.time() + self.cfg.arm_timeout_s}
            self.abort_evt.clear()
            self._set('armed', kv=kv, ma=ma, ms=ms)
            return {'arm_id': self.armed['arm_id'], 'expires_in': self.cfg.arm_timeout_s, 'readback': rb}
        finally:
            self.hw.release()

    def disarm(self, reason='disarmed'):
        if self.armed:
            self.armed = None
            self._cx0()
            if self.state == 'armed':
                self._set('idle', reason=reason)

    def _expiry_loop(self):
        while True:
            time.sleep(0.5)
            a = self.armed
            if a and self.state == 'armed' and time.time() > a['expires']:
                log.info('arm expired'); self.disarm('arm expired')

    def abort(self):
        """Beam off now, whatever state we are in."""
        self.abort_evt.set()
        self._cx0()
        self.disarm('aborted')
        self.emit('abort')
        log.warning('abort requested')

    # ---------------------------------------------------------------- fire
    def _take_arm(self, arm_id):
        a = self.armed
        if not a or a['arm_id'] != arm_id:
            raise ValueError('unknown or used arm_id: arm again')
        if time.time() > a['expires']:
            self.disarm('arm expired'); raise ValueError('arm expired: arm again')
        self.armed = None
        return a

    def fire(self, arm_id, tag='', frames=1, keep_frames=False, hdr=0):
        """hdr: 0 = off, 2-8 = also take long exposures of hdr x the armed time and merge them in."""
        if not 1 <= frames <= 16:
            raise ValueError('frames must be 1-16')
        if hdr and not 2 <= hdr <= 8:
            raise ValueError('hdr must be 0 (off) or 2-8')
        if not self.hw.acquire(blocking=False):
            raise Busy(f'busy ({self.state})')
        try:
            a0, ms_long = self.armed, 0
            if hdr and a0 and a0['arm_id'] == arm_id:       # check before using up the arm
                ms_long = min(int(a0['ms'] * hdr), int(self.cfg.limits.ms_max))
                if ms_long < 1.5 * a0['ms']:
                    raise ValueError(f'HDR long exposure would be only {ms_long} ms: arm a shorter time')
                self.cfg.limits.check(a0['kv'], a0['ma'], ms_long)
            a = self._take_arm(arm_id)
        except Exception:
            self.hw.release(); raise
        sid = self.store.new_shot_id(tag)
        self._set('exposing', shot_id=sid)
        job = (lambda: self._hdr_job(a, sid, tag, frames, keep_frames, ms_long)) if hdr else (lambda: self._shot_job(a, sid, tag, frames, keep_frames))
        threading.Thread(target=self._run, args=(job,), daemon=True, name='expose').start()
        return sid

    def calibrate_flat(self, arm_id, n=4):
        if not 2 <= n <= 16:
            raise ValueError('n must be 2-16')
        if not self.hw.acquire(blocking=False):
            raise Busy(f'busy ({self.state})')
        try:
            a = self._take_arm(arm_id)
        except Exception:
            self.hw.release(); raise
        self._set('exposing', calibration='flat', frames=n)
        threading.Thread(target=self._run, args=(self._flat_job, a, n), daemon=True, name='flat').start()

    def calibrate_dark(self, ms, n=4):
        """Average n darks of the given integration time. No X-rays."""
        if not self.hw.acquire(blocking=False):
            raise Busy(f'busy ({self.state})')
        self._set('reading', calibration='dark')
        threading.Thread(target=self._run, args=(self._dark_job, ms, n), daemon=True, name='dark').start()

    def _run(self, job, *args):
        """Owns the hardware lock for the job; guarantees beam off and a clean state afterwards."""
        try:
            job(*args)
            self.last_error = None
            self._set('idle')
        except Exception as e:
            msg = str(e) or type(e).__name__
            self.last_error = {'time': time.time(), 'error': msg}
            log.error('job failed: %s\n%s', msg, traceback.format_exc())
            self.emit('error', error=msg)
            if isinstance(e, DetectorError):
                self._reopen_detector()
            self._set('idle' if self.det.healthy else 'error')
        finally:
            self._cx0()
            self.hw.release()

    def _reopen_detector(self):
        try:
            self.det.close()
            self.det = Detector(self.cfg.pci)
        except Exception as e:
            log.error('detector reopen failed: %s', e)

    def _beam(self, kv, ma, ms):
        """One exposure, no dark. Caller holds the hardware lock. Returns (raw, beam info)."""
        beam = {}
        try:
            t_arm = self.det.arm()
            if self.abort_evt.is_set():
                raise Aborted('aborted')
            self.gen.drain(); self.gen.send('CX1')
            t_on = self._wait('TDTR1', 3.0)
            if not t_on:
                raise RuntimeError('no beam-on within 3 s: door open, interlock, or generator fault')
            beam['on_after_arm_s'] = round(t_on - t_arm, 3)
            self.emit('beam_on')
            t_off = self._wait('TDTR0', ms / 1000 + 2.0)
            if not t_off:
                raise RuntimeError('beam did not end on time: forced off')
            beam['beam_s'] = round(t_off - t_on, 3)
            self.emit('beam_off', beam_s=beam['beam_s'])
        except BaseException:
            self.gen.safe()
            raise
        self.gen.send('CX0')                      # beam already ended (TDTR0); full safe sequence after readout
        time.sleep(READOUT_DELAY_S)
        self._set('reading')
        t_read = time.time()
        try:
            raw, dt = self.det.readout()
        finally:
            self.gen.safe()
        integ_ms = int(round((t_read - t_arm) * 1000))
        beam.update(integration_ms=integ_ms, readout_s=round(dt, 3))
        self.emit('readout', readout_s=beam['readout_s'])
        return raw, beam

    def _expose(self, kv, ma, ms):
        """One exposure plus its matched dark."""
        raw, beam = self._beam(kv, ma, ms)
        return raw, self.det.dark(beam['integration_ms']), beam

    def _has_signal(self, raw):
        """An exposed frame is far brighter than a dark one at its brightest pixels."""
        p = float(np.percentile(raw[::4, ::4], 99))
        if self._dark_p99 is None:
            self._dark_p99 = float(np.percentile(self.det.dark(500)[::4, ::4], 99))
        return p > self._dark_p99 + 400

    def _frames(self, kv, ma, ms, n, sid, first=True, keep=None, label=''):
        """n exposures at one setting, averaged. Returns (mean raw, saturated-in-any mask, beams)."""
        acc, sat, beams = None, None, []
        for i in range(n):
            if i or not first:
                time.sleep(BETWEEN_FRAMES_S)
                self._gen_setup(kv, ma, ms)
                self._set('exposing', shot_id=sid, frame=i + 1, frames=n, ms=ms, part=label)
            raw, beam = self._beam(kv, ma, ms)
            if not self._has_signal(raw):
                log.warning('frame %d recorded no X-rays; retrying once', i + 1)
                self.emit('frame_retry', shot_id=sid, frame=i + 1)
                time.sleep(BETWEEN_FRAMES_S); self._gen_setup(kv, ma, ms)
                raw, beam = self._beam(kv, ma, ms)
                if not self._has_signal(raw):
                    raise RuntimeError('detector recorded no X-rays twice in a row: check the door and the beam')
            acc = raw.astype(np.float64) if acc is None else acc + raw
            sat = (raw >= DETECTOR_MAX) if sat is None else (sat | (raw >= DETECTOR_MAX))
            beams.append(beam)
            if keep:
                self.store.save_array(sid, f'{keep}{i:02d}.tif', raw)
            self.emit('frame_done', shot_id=sid, frame=i + 1, frames=n, part=label)
        return (acc / n).astype(np.float32), sat, beams

    def _dark_avg(self, beams, n):
        integ = int(np.median([b['integration_ms'] for b in beams]))
        return np.mean([self.det.dark(integ).astype(np.float32) for _ in range(min(n, 4))], axis=0).astype(np.float32)

    def _shot_job(self, a, sid, tag, frames=1, keep_frames=False):
        """frames exposures averaged, then matched darks (up to 4) averaged."""
        kv, ma, ms = a['kv'], a['ma'], a['ms']
        raw, sat, beams = self._frames(kv, ma, ms, frames, sid, keep='frame_' if keep_frames else None)
        raw[sat] = DETECTOR_MAX                       # any saturated frame marks the pixel
        dark = self._dark_avg(beams, frames)
        self._finish(a, sid, tag, frames, raw, dark, sat, beams, {})

    def _hdr_job(self, a, sid, tag, frames, keep_frames, ms_long):
        """Exposure fusion: frames at the armed time, frames/2 at ms_long, merged by inverse variance
        in units of the short exposure. Long-exposure pixels near saturation get no weight."""
        kv, ma, ms = a['kv'], a['ma'], a['ms']
        raw_b, sat_b, beams = self._frames(kv, ma, ms, frames, sid, keep='frame_' if keep_frames else None, label='short')
        n_l = max(1, frames // 2)
        raw_l, sat_l, beams_l = self._frames(kv, ma, ms_long, n_l, sid, first=False,
                                             keep='long_' if keep_frames else None, label='long')
        self._set('reading', shot_id=sid, part='darks')
        dark_b, dark_l = self._dark_avg(beams, frames), self._dark_avg(beams_l, n_l)
        self._set('processing', shot_id=sid, part='merge')
        net_b, net_l = raw_b - dark_b, raw_l - dark_l
        w = np.clip((HDR_KNEE - raw_l) / HDR_RAMP, 0, 1)
        w[cv2.dilate(sat_l.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0] = 0
        ok = (w >= 1) & (net_b > 300) & ~sat_b
        if ok.sum() < 10000:
            raise RuntimeError('HDR: too few pixels below saturation in the long exposure; use a shorter time or lower mA')
        r = float(np.median(net_l[ok] / net_b[ok]))
        F_eff = (frames + w * n_l * r).astype(np.float32)
        merged = (frames * net_b + w * n_l * net_l) / F_eff
        raw = dark_b + merged
        raw[sat_b] = DETECTOR_MAX
        fmap, _ = xp.to_output_geometry(F_eff, self.img.geo, fill=frames)
        self.store.save_array(sid, 'weights.tif', fmap.astype(np.float16))
        self.store.save_array(sid, 'raw_long.tif', raw_l); self.store.save_array(sid, 'dark_long.tif', dark_l)
        hdr = {'factor': round(ms_long / ms, 2), 'ms_long': ms_long, 'frames_long': n_l, 'ratio': round(r, 3),
               'long_used_fraction': round(float((w > 0).mean()), 3),
               'effective_frames_median': round(float(np.median(F_eff)), 1),
               'beam_s_long': round(float(np.mean([b['beam_s'] for b in beams_l])), 3)}
        log.info('HDR merge %s', hdr)
        self._finish(a, sid, tag, frames, raw, dark_b, sat_b, beams, {'hdr': hdr})

    def _finish(self, a, sid, tag, frames, raw, dark, sat, beams, extra):
        beam = dict(beams[0]); beam['beam_s'] = round(float(np.mean([b['beam_s'] for b in beams])), 3)
        meta = {'id': sid, 'tag': tag, 'created': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'purpose': 'shot',
                'kv': a['kv'], 'ma': a['ma'], 'ms': a['ms'], 'frames': frames, 'darks': min(frames, 4),
                'readback': a['readback'], **beam, **extra,
                'raw_mean': round(float(raw.mean()), 1), 'saturated_fraction': float(sat.mean()),
                'calibration': self.img.info, 'processed': False}
        self.store.save_array(sid, 'raw.tif', raw)
        self.store.save_array(sid, 'dark.tif', dark)
        self.store.write_meta(sid, meta)
        self.last_shot = sid
        self.pool.submit(self._process, sid, raw, dark, meta)

    def _process(self, sid, raw, dark, meta):
        try:
            t = time.time()
            T, open_net = self.img.process(raw, dark)
            self.store.save_array(sid, 'image.tif', T)
            meta.update(processed=True, process_s=round(time.time() - t, 2), open_net=round(open_net, 1))
            self.store.write_meta(sid, meta)
            self.emit('shot_done', shot_id=sid)
        except Exception as e:
            log.error('processing %s failed: %s', sid, e)
            meta.update(processed=False, process_error=str(e)); self.store.write_meta(sid, meta)
            self.emit('error', shot_id=sid, error=f'processing failed: {e}')

    def _flat_job(self, a, n):
        kv, ma, ms = a['kv'], a['ma'], a['ms']
        flats, darks, beams = [], [], []
        for i in range(n):
            if i:
                time.sleep(FLAT_COOLDOWN_S)
                self._gen_setup(kv, ma, ms)
                self._set('exposing', calibration='flat', frame=i + 1, frames=n)
            raw, dark, beam = self._expose(kv, ma, ms)
            flats.append(raw); darks.append(dark); beams.append(beam)
            self.emit('calibration_progress', frame=i + 1, frames=n)
        self._set('processing', calibration='flat')
        gain, defects, stats = self.img.build_flat(darks, flats)
        ver = self.store.save_calibration(gain, defects, {'kv': kv, 'ma': ma, 'ms': ms, **stats, 'beams': beams})
        self.img.reload()
        self.emit('calibration_done', version=ver, **stats)

    def _dark_job(self, ms, n):
        frames = [self.det.dark(ms) for _ in range(n)]
        d = np.mean([f.astype(np.float32) for f in frames], axis=0)
        self.emit('calibration_done', kind='dark', ms=ms, mean=round(float(d.mean()), 1),
                  temporal_noise=round(float(np.std(frames[0].astype(np.float32) - frames[1]) / np.sqrt(2)), 1) if n > 1 else None)

    def shutdown(self):
        self.abort_evt.set()
        if self.gen:
            try: self.gen.send('CX0'); self.gen.safe()
            finally: self.gen.close()
