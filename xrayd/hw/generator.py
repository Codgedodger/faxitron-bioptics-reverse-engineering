"""Bioptics generator on /dev/ttyUSB0: ESC + ASCII + CR at 19200 8N1."""
import serial, threading, time, queue
ESC, CR, ACK = b'\x1b', b'\r', '<ACK>'
class Generator:
    def __init__(self, port='/dev/xray-gen', log=print):
        self.log = log
        self.s = serial.Serial(port, 19200, timeout=0.05)
        self.q = queue.Queue(); self.alive = True
        self.reader = threading.Thread(target=self._reader, daemon=True); self.reader.start()
        self.s.write(CR); time.sleep(0.1)            # wake the link; the first byte after open gets lost
        self.drain()
    def _reader(self):
        buf = b''
        while self.alive:
            buf += self.s.read(64)
            while CR in buf:
                frame, buf = buf.split(CR, 1)
                frame = frame.lstrip(ESC)
                msg = ACK if frame == b'\x06' else frame.decode('ascii', 'replace')
                if msg: self.q.put((time.time(), msg)); self.log('RX', msg)
    @property
    def link_up(self):
        """False once the serial port has gone away: the reader thread ends on the first read error."""
        return self.reader.is_alive()
    def drain(self):
        while not self.q.empty(): self.q.get_nowait()
    def send(self, cmd):
        self.log('TX', cmd); self.s.write(ESC + cmd.encode() + CR)
    def wait_for(self, pred, timeout):
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                t, m = self.q.get(timeout=0.05)
                if pred(m): return t, m
            except queue.Empty: pass
        return None
    def query(self, cmd, prefix, timeout=1.0):
        self.drain(); self.send(cmd); r = self.wait_for(lambda m: m.startswith(prefix), timeout); return r and r[1]
    def safe(self):
        for c in ('CMSS0001600016', 'CMSS0001600000', 'CX0'):
            self.send(c); time.sleep(0.03)
        time.sleep(0.4); self.send('CX0')
    def close(self):
        self.alive = False; time.sleep(0.1); self.s.close()
