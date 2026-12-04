"""Read-only local Prometheus adapter for the existing signed AI metrics endpoint."""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import os
import time

PATH = '/api/internal/metrics/prometheus'
MAX_BYTES = 2 * 1024 * 1024


def main():
    key = os.environ['SUPPORTFLOW_AI_OPS_SECRET'].encode()
    if len(key) < 32:
        raise RuntimeError('A dedicated AI ops credential is required')

    class MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != '/metrics':
                self.send_error(404)
                return
            expires = str(int(time.time()) + 30)
            canonical = '\n'.join(('supportflow-ai:v1', 'ops', expires, 'GET', PATH, ''))
            signature = hmac.digest(key, canonical.encode(), 'sha256').hex()
            upstream = HTTPConnection('ai-service', 9100, timeout=4)
            try:
                upstream.request('GET', PATH, headers={'X-SupportFlow-AI-Auth': f'ops:{expires}:{signature}'})
                response = upstream.getresponse()
                content = response.read(MAX_BYTES + 1)
                if response.status != 200 or len(content) > MAX_BYTES:
                    self.send_error(502)
                    return
            except OSError:
                self.send_error(502)
                return
            finally:
                upstream.close()
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; version=0.0.4; charset=utf-8')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('0.0.0.0', 9191), MetricsHandler) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
