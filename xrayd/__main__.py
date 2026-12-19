"""Run the xrayd service: python3 -m xrayd"""
import logging, uvicorn
from . import config
from .api import create_app

def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    cfg = config.load()
    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port, log_level='info', access_log=False)

if __name__ == '__main__':
    main()
