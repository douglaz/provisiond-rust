"""Three trading venues on one loopback port, each with its own form of reply, and the trade that converts euros to
dollars, which is named `dollar` here. Nothing here is a real price.

A build with the test hooks reads the address from its control folder, and asks no real venue (D-162)."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
import time

PATHS = dict(kraken='/0/public/Trades?pair=XBTEUR', dollar='/0/public/Trades?pair=EURUSD', bitvavo='/v2/BTC-EUR/trades?', binance='/api/v3/trades?symbol=BTCEUR')
VENUES = [name for name in PATHS if name != 'dollar']


class Exchange(ThreadingHTTPServer):
    """`trades` holds the price that each venue gives, and `last` the time of a trade that no newer one follows. The
    venues are the names in `VENUES`."""
    daemon_threads = True

    def __init__(self, port):
        self.trades, self.last = dict(kraken='45010.00000', bitvavo='45000', binance='44990.25000000', dollar='1.06264'), {}
        super().__init__(('127.0.0.1', port), Handler)
        Thread(target=self.serve_forever, daemon=True).start()

    def stop(self):
        self.shutdown()
        self.server_close()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        name = next(n for n, path in PATHS.items() if self.path.startswith(path))
        at, price = self.server.last.get(name, time.time_ns() // 10**6), self.server.trades[name]
        body = dict(dollar='{"error":[],"result":{"ZEURZUSD":[["%s","100.0",%d.%03d,"b","l","",7]],"last":"1"}}' % (price, at // 1000, at % 1000),
                    kraken='{"error":[],"result":{"XXBTZEUR":[["%s","0.0002",%d.%03d,"b","l","",7]],"last":"1"}}' % (price, at // 1000, at % 1000),
                    bitvavo=json.dumps([dict(id='7', timestamp=at, amount='0.001', price=price, side='buy')]),
                    binance=json.dumps([dict(id=7, price=price, qty='0.001', time=at, isBuyerMaker=False)]))[name].encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass
