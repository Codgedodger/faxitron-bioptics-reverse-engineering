"""xrayd HTTP + WebSocket API. All routes under /api/v1 need the bearer token."""
import asyncio, gzip, hmac, json, logging, os, shutil, threading, time
import numpy as np, tifffile
from typing import Optional
from fastapi import FastAPI, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from . import config as config_mod
from .store import Store
from .imaging import Imaging, render
from .controller import Controller, Busy
from .grading import grade, SCALE
from . import bga as bga_mod

log = logging.getLogger('xrayd.api')
DEFAULT_PRESETS = {
    'open-28kv': {'kv': 28, 'ma': 1.0, 'ms': 3000, 'note': 'thin boards, the first test shots'},
    'bga-35kv': {'kv': 35, 'ma': 1.0, 'ms': 3000, 'note': 'typical BGA / PCB inspection'},
    'dense-40kv': {'kv': 40, 'ma': 1.0, 'ms': 5000, 'note': 'thick or shielded parts'},
}

class Hub:
    """Fan-out of controller events (from worker threads) to WebSocket clients."""
    def __init__(self):
        self.loop, self.clients = None, set()
    def emit(self, event_type, **data):
        msg = json.dumps({'type': event_type, 'time': time.time(), **data})
        if self.loop:
            self.loop.call_soon_threadsafe(self._send, msg)
    def _send(self, msg):
        for q in list(self.clients):
            if q.qsize() < 200: q.put_nowait(msg)

class ArmBody(BaseModel):
    kv: Optional[float] = None
    ma: Optional[float] = None
    ms: Optional[int] = None
    preset: Optional[str] = None

class FireBody(BaseModel):
    arm_id: str
    tag: str = Field('', max_length=40)
    frames: int = 1
    keep_frames: bool = False
    hdr: int = 0

class ShotPatch(BaseModel):
    magnification: Optional[float] = Field(None, ge=1.0, le=100.0)
    note: Optional[str] = Field(None, max_length=500)

class BgaBody(BaseModel):
    roi: list[float] = Field(..., min_length=4, max_length=4)
    opts: dict = {}

class FlatBody(BaseModel):
    arm_id: str
    n: int = 4

class DarkBody(BaseModel):
    ms: int
    n: int = 4

class Preset(BaseModel):
    kv: float
    ma: float
    ms: int
    note: str = ''

def create_app(cfg=None):
    cfg = cfg or config_mod.load()
    store = Store(cfg.data_dir)
    hub = Hub()
    imaging = Imaging(store)
    ctl = Controller(cfg, store, imaging, hub.emit)
    presets_path = os.path.join(cfg.data_dir, 'presets.json')
    if not os.path.exists(presets_path):
        json.dump(DEFAULT_PRESETS, open(presets_path, 'w'), indent=1)

    app = FastAPI(title='xrayd', version='0.1', docs_url='/api/v1/docs', openapi_url='/api/v1/openapi.json')
    app.add_middleware(CORSMiddleware, allow_origins=cfg.cors_origins, allow_methods=['*'], allow_headers=['*'],
                       expose_headers=['X-Width', 'X-Height', 'X-Scale', 'X-Frames'])

    def auth(request: Request):
        h = request.headers.get('authorization', '')
        got = h[7:] if h.lower().startswith('bearer ') else ''
        if not hmac.compare_digest(got.encode(), cfg.token.encode()):
            raise HTTPException(401, 'bad or missing token')

    @app.on_event('startup')
    async def _startup():
        hub.loop = asyncio.get_running_loop()

    @app.on_event('shutdown')
    def _shutdown():
        ctl.shutdown()

    def busy(e):
        return HTTPException(409, str(e))

    r = '/api/v1'

    @app.get(r + '/status', dependencies=[Depends(auth)])
    def status():
        return ctl.status() | {'detector_geometry': {'pixel_mm': cfg.pixel_mm, 'sdd_mm': cfg.sdd_mm}}

    @app.get(r + '/presets', dependencies=[Depends(auth)])
    def presets():
        return json.load(open(presets_path))

    @app.put(r + '/presets/{name}', dependencies=[Depends(auth)])
    def put_preset(name: str, p: Preset):
        if not name.replace('-', '').replace('_', '').isalnum() or len(name) > 40:
            raise HTTPException(400, 'preset name: letters, digits, - and _ only')
        try:
            cfg.limits.check(p.kv, p.ma, p.ms)
        except ValueError as e:
            raise HTTPException(400, str(e))
        d = json.load(open(presets_path)); d[name] = p.model_dump(); json.dump(d, open(presets_path, 'w'), indent=1)
        return d[name]

    @app.delete(r + '/presets/{name}', dependencies=[Depends(auth)])
    def del_preset(name: str):
        d = json.load(open(presets_path)); d.pop(name, None); json.dump(d, open(presets_path, 'w'), indent=1)
        return {'deleted': name}

    @app.post(r + '/arm', dependencies=[Depends(auth)])
    def arm(b: ArmBody):
        if b.preset:
            p = json.load(open(presets_path)).get(b.preset)
            if not p: raise HTTPException(404, f'no preset {b.preset}')
            kv, ma, ms = p['kv'], p['ma'], p['ms']
        else:
            if None in (b.kv, b.ma, b.ms): raise HTTPException(400, 'give kv, ma and ms, or a preset')
            kv, ma, ms = b.kv, b.ma, b.ms
        try:
            return ctl.arm(float(kv), float(ma), int(ms))
        except Busy as e: raise busy(e)
        except (ValueError, RuntimeError) as e: raise HTTPException(400, str(e))

    @app.post(r + '/disarm', dependencies=[Depends(auth)])
    def disarm():
        ctl.disarm('disarmed by client'); return ctl.status()

    @app.post(r + '/shots', status_code=202, dependencies=[Depends(auth)])
    def fire(b: FireBody):
        try:
            return {'shot_id': ctl.fire(b.arm_id, b.tag, b.frames, b.keep_frames, b.hdr)}
        except Busy as e: raise busy(e)
        except ValueError as e: raise HTTPException(400, str(e))

    @app.post(r + '/abort', dependencies=[Depends(auth)])
    def abort():
        ctl.abort(); return ctl.status()

    @app.get(r + '/shots', dependencies=[Depends(auth)])
    def shots(limit: int = 50, before: Optional[str] = None):
        return store.list_shots(min(limit, 500), before)

    def shot_or_404(sid):
        try: return store.read_meta(sid)
        except (KeyError, FileNotFoundError): raise HTTPException(404, 'no such shot')

    @app.get(r + '/shots/{sid}', dependencies=[Depends(auth)])
    def shot(sid: str):
        return shot_or_404(sid)

    @app.get(r + '/shots/{sid}/raw.tif', dependencies=[Depends(auth)])
    def shot_raw(sid: str):
        shot_or_404(sid); return FileResponse(os.path.join(store.shot_dir(sid), 'raw.tif'), media_type='image/tiff')

    @app.get(r + '/shots/{sid}/dark.tif', dependencies=[Depends(auth)])
    def shot_dark(sid: str):
        shot_or_404(sid); return FileResponse(os.path.join(store.shot_dir(sid), 'dark.tif'), media_type='image/tiff')

    @app.get(r + '/shots/{sid}/image.tif', dependencies=[Depends(auth)])
    def shot_image(sid: str):
        m = shot_or_404(sid)
        if not m.get('processed'): raise HTTPException(409, 'not processed yet')
        return FileResponse(os.path.join(store.shot_dir(sid), 'image.tif'), media_type='image/tiff')

    @app.get(r + '/shots/{sid}/view.png', dependencies=[Depends(auth)])
    def shot_view(sid: str, mode: str = 'log', clahe: bool = True, invert: bool = False,
                  lut: Optional[str] = None, width: Optional[int] = None):
        m = shot_or_404(sid)
        if not m.get('processed'): raise HTTPException(409, 'not processed yet')
        if mode not in ('log', 'linear') or (lut and lut not in ('inferno', 'jet', 'turbo', 'viridis', 'hot', 'bone')):
            raise HTTPException(400, 'mode: log|linear; lut: inferno|jet|turbo|viridis|hot|bone')
        width = None if not width else max(64, min(width, 3200))
        key = f'{mode}-{int(clahe)}-{int(invert)}-{lut or "gray"}-{width or "full"}'
        path = store.view_png(sid, key, lambda T: render(T, mode, clahe, invert, lut, width))
        return FileResponse(path, media_type='image/png')

    grade_locks = {}

    def open_net_of(sid, m):
        if m.get('open_net'):
            return float(m['open_net'])
        raw = store.load_array(sid, 'raw.tif').astype(np.float32); dark = store.load_array(sid, 'dark.tif').astype(np.float32)
        x = (raw - dark) / imaging.cal.gain
        v = float(np.percentile(x[~imaging.cal.defects], 99.5)); m['open_net'] = round(v, 1); store.write_meta(sid, m)
        return v

    def graded(sid, m, denoise, detail, fine, equalize, deblur):
        """Path of the cached graded uint16 data for these settings (built on first use)."""
        q = lambda v: round(min(max(v, 0.0), 3.0) * 4) / 4
        denoise, detail, fine, equalize, deblur = q(denoise), q(detail), q(fine), q(equalize), q(deblur)
        path = os.path.join(store.shot_dir(sid), f'data-{denoise:.2f}-{detail:.2f}-{fine:.2f}-{equalize:.2f}-{deblur:.2f}.u16.gz')
        lock = grade_locks.setdefault(path, threading.Lock())
        with lock:
            if not os.path.exists(path):
                T = store.load_array(sid, 'image.tif')
                wpath = os.path.join(store.shot_dir(sid), 'weights.tif')
                frames = tifffile.imread(wpath).astype(np.float32) if os.path.exists(wpath) else m.get('frames', 1)
                u = grade(T, open_net_of(sid, m), frames, imaging.alpha, denoise, detail, fine, equalize, deblur, imaging.mtf)
                with gzip.open(path + '.tmp', 'wb', compresslevel=1) as f:
                    f.write(u.astype('<u2').tobytes())
                os.replace(path + '.tmp', path)
                if not m.get('shape'):
                    m['shape'] = list(u.shape); store.write_meta(sid, m)
        return path

    @app.get(r + '/shots/{sid}/data.bin', dependencies=[Depends(auth)])
    def shot_data(sid: str, denoise: float = 1.0, detail: float = 1.0, fine: float = 0.5, equalize: float = 2.0, deblur: float = 0.0):
        """Log attenuation as little-endian uint16 (gzip), attenuation = code * X-Scale.
        denoise/detail/fine/equalize/deblur 0..3 are baked in here; window, gamma and colour happen in the browser."""
        m = shot_or_404(sid)
        if not m.get('processed'): raise HTTPException(409, 'not processed yet')
        path = graded(sid, m, denoise, detail, fine, equalize, deblur)
        h, w = store.load_array(sid, 'image.tif').shape if not m.get('shape') else m['shape']
        return FileResponse(path, media_type='application/octet-stream',
                            headers={'Content-Encoding': 'gzip', 'X-Width': str(w), 'X-Height': str(h),
                                     'X-Scale': repr(SCALE), 'X-Frames': str(m.get('frames', 1)),
                                     'Cache-Control': 'private, max-age=86400'})

    @app.post(r + '/shots/{sid}/reprocess', dependencies=[Depends(auth)])
    def shot_reprocess(sid: str):
        """Correct the shot's raw frames again with the current code and calibration; clears cached views."""
        m = shot_or_404(sid); d = store.shot_dir(sid)
        if ctl.state != 'idle' and ctl.last_shot == sid: raise HTTPException(409, 'shot in progress')
        raw = store.load_array(sid, 'raw.tif'); dark = store.load_array(sid, 'dark.tif')
        t = time.time(); T, open_net = imaging.process(raw, dark)
        store.save_array(sid, 'image.tif', T)
        for f in os.listdir(d):
            if f.startswith('data-') or f.startswith('view-'): os.remove(os.path.join(d, f))
        m.update(processed=True, open_net=round(open_net, 1), process_s=round(time.time() - t, 2),
                 reprocessed=time.strftime('%Y-%m-%dT%H:%M:%S%z'), calibration=imaging.info)
        m.pop('shape', None); store.write_meta(sid, m)
        return m

    @app.patch(r + '/shots/{sid}', dependencies=[Depends(auth)])
    def shot_patch(sid: str, b: ShotPatch):
        """Per-shot settings the operator can change afterwards: geometric magnification, a note."""
        m = shot_or_404(sid)
        if b.magnification is not None: m['magnification'] = round(b.magnification, 4)
        if b.note is not None: m['note'] = b.note
        store.write_meta(sid, m); return m

    @app.get(r + '/shots/{sid}/annotations', dependencies=[Depends(auth)])
    def get_annotations(sid: str):
        shot_or_404(sid); p = os.path.join(store.shot_dir(sid), 'annotations.json')
        return json.load(open(p)) if os.path.exists(p) else []

    @app.put(r + '/shots/{sid}/annotations', dependencies=[Depends(auth)])
    async def put_annotations(sid: str, request: Request):
        """A list of drawn items (ruler lines, arrows, boxes, text) in image pixel coordinates."""
        shot_or_404(sid); body = await request.body()
        if len(body) > 256 * 1024: raise HTTPException(413, 'annotations too large')
        try:
            items = json.loads(body)
        except ValueError:
            raise HTTPException(400, 'not JSON')
        if not isinstance(items, list) or len(items) > 1000 or not all(isinstance(i, dict) for i in items):
            raise HTTPException(400, 'expected a list of up to 1000 objects')
        p = os.path.join(store.shot_dir(sid), 'annotations.json')
        json.dump(items, open(p + '.tmp', 'w')); os.replace(p + '.tmp', p)
        return {'saved': len(items)}

    @app.post(r + '/shots/{sid}/bga', dependencies=[Depends(auth)])
    def shot_bga(sid: str, b: BgaBody):
        """Find and check the solder balls of a BGA inside roi = [x0, y0, x1, y1] (image pixels)."""
        m = shot_or_404(sid)
        if not m.get('processed'): raise HTTPException(409, 'not processed yet')
        opts = {k: float(v) for k, v in b.opts.items() if k in bga_mod.DEFAULTS and isinstance(v, (int, float))}
        path = graded(sid, m, 1.0, 0.0, 0.0, 0.0, 1.5)
        h, w = m.get('shape') or store.load_array(sid, 'image.tif').shape
        with gzip.open(path, 'rb') as f:
            A = np.frombuffer(f.read(), '<u2').reshape(h, w).astype(np.float32) * SCALE
        t = time.time()
        try:
            res = bga_mod.analyse(A, b.roi, cfg.pixel_mm / float(m.get('magnification') or 1.0), opts)
        except ValueError as e:
            raise HTTPException(422, str(e))
        res.update(shot_id=sid, created=time.strftime('%Y-%m-%dT%H:%M:%S%z'), seconds=round(time.time() - t, 2),
                   magnification=float(m.get('magnification') or 1.0))
        p = os.path.join(store.shot_dir(sid), 'bga.json')
        json.dump(res, open(p + '.tmp', 'w')); os.replace(p + '.tmp', p)
        return res

    @app.get(r + '/shots/{sid}/bga', dependencies=[Depends(auth)])
    def get_bga(sid: str):
        shot_or_404(sid); p = os.path.join(store.shot_dir(sid), 'bga.json')
        if not os.path.exists(p): raise HTTPException(404, 'no BGA analysis for this shot yet')
        return json.load(open(p))

    @app.get(r + '/shots/{sid}/bga.csv', dependencies=[Depends(auth)])
    def get_bga_csv(sid: str):
        res = get_bga(sid)
        return Response(bga_mod.to_csv(res), media_type='text/csv',
                        headers={'Content-Disposition': f'attachment; filename="{sid}-bga.csv"'})

    grades_path = os.path.join(cfg.data_dir, 'grades.json')
    GRADE_KEYS = {'lut': str, 'lo': float, 'hi': float, 'gamma': float, 'bands': float, 'denoise': float,
                  'deblur': float, 'equalize': float, 'detail': float, 'fine': float, 'invert': bool, 'auto': bool}

    @app.get(r + '/grades', dependencies=[Depends(auth)])
    def grades():
        return json.load(open(grades_path)) if os.path.exists(grades_path) else {}

    @app.put(r + '/grades/{name}', dependencies=[Depends(auth)])
    def put_grade(name: str, g: dict):
        """A saved look: colour map, window, gamma and the processing sliders."""
        if not name.replace('-', '').replace('_', '').replace(' ', '').isalnum() or len(name) > 40:
            raise HTTPException(400, 'grade name: letters, digits, space, - and _ only')
        clean = {}
        for k, typ in GRADE_KEYS.items():
            if k in g:
                v = g[k]
                if typ is str and isinstance(v, str) and len(v) <= 24: clean[k] = v
                elif typ is bool and isinstance(v, bool): clean[k] = v
                elif typ is float and isinstance(v, (int, float)) and not isinstance(v, bool) and -100 <= v <= 100: clean[k] = float(v)
        d = grades(); d[name] = clean
        json.dump(d, open(grades_path + '.tmp', 'w'), indent=1); os.replace(grades_path + '.tmp', grades_path)
        return clean

    @app.delete(r + '/grades/{name}', dependencies=[Depends(auth)])
    def del_grade(name: str):
        d = grades(); d.pop(name, None)
        json.dump(d, open(grades_path + '.tmp', 'w'), indent=1); os.replace(grades_path + '.tmp', grades_path)
        return {'deleted': name}

    @app.get(r + '/shots/{sid}/thumb.png', dependencies=[Depends(auth)])
    def shot_thumb(sid: str):
        m = shot_or_404(sid)
        if not m.get('processed'): raise HTTPException(409, 'not processed yet')
        path = store.view_png(sid, 'thumb', lambda T: render(T, 'log', True, False, None, 360))
        return FileResponse(path, media_type='image/png', headers={'Cache-Control': 'private, max-age=86400'})

    @app.delete(r + '/shots/{sid}', dependencies=[Depends(auth)])
    def shot_delete(sid: str):
        shot_or_404(sid)
        if ctl.state != 'idle' and ctl.last_shot == sid: raise HTTPException(409, 'shot in progress')
        shutil.rmtree(store.shot_dir(sid)); return {'deleted': sid}

    @app.get(r + '/calibration', dependencies=[Depends(auth)])
    def calibration():
        return imaging.info

    @app.post(r + '/calibration/flat', status_code=202, dependencies=[Depends(auth)])
    def cal_flat(b: FlatBody):
        try:
            ctl.calibrate_flat(b.arm_id, b.n); return {'started': True, 'frames': b.n}
        except Busy as e: raise busy(e)
        except ValueError as e: raise HTTPException(400, str(e))

    @app.post(r + '/calibration/dark', status_code=202, dependencies=[Depends(auth)])
    def cal_dark(b: DarkBody):
        if not (100 <= b.ms <= 20000 and 1 <= b.n <= 16): raise HTTPException(400, 'ms 100-20000, n 1-16')
        try:
            ctl.calibrate_dark(b.ms, b.n); return {'started': True}
        except Busy as e: raise busy(e)

    @app.websocket(r + '/events')
    async def events(ws: WebSocket):
        """The client sends {"token": ...} as its first message, so the token never appears in a URL or a log."""
        await ws.accept()
        try:
            got = str(json.loads(await asyncio.wait_for(ws.receive_text(), 5.0)).get('token', ''))
        except Exception:
            await ws.close(code=4401); return
        if not hmac.compare_digest(got.encode(), cfg.token.encode()):
            await ws.close(code=4401); return
        q = asyncio.Queue(); hub.clients.add(q)
        try:
            await ws.send_text(json.dumps({'type': 'hello', 'status': ctl.status()}))
            while True:
                await ws.send_text(await q.get())
        except WebSocketDisconnect:
            pass
        finally:
            hub.clients.discard(q)

    @app.middleware('http')
    async def ui_no_cache(request: Request, call_next):
        resp = await call_next(request)
        if request.url.path.startswith('/ui'):
            resp.headers['Cache-Control'] = 'no-cache'          # always revalidate, so UI updates show on reload
        return resp

    web = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web')
    if os.path.isdir(web):
        app.mount('/ui', StaticFiles(directory=web, html=True), name='ui')
        @app.get('/')
        def root():
            return RedirectResponse('/ui/')
    return app
