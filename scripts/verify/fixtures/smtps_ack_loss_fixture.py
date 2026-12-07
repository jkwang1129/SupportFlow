"""Local Compose relay that drops the acknowledgement for accepted ticket receipts."""

import socket
import socketserver
import ssl


class Relay(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(12)
        try:
            with socket.create_connection(('synthetic-mail', 3465), timeout=8) as relay:
                with self.server.upstream_tls.wrap_socket(relay, server_hostname='synthetic-mail') as upstream:
                    self.exchange(upstream)
        except (ConnectionError, TimeoutError, ssl.SSLError):
            return

    def exchange(self, upstream):
        with upstream.makefile('rb') as responses:
            self.wfile.write(self.response(responses))
            while command := self.rfile.readline():
                upstream.sendall(command)
                response = self.response(responses)
                self.wfile.write(response)
                if command.strip().upper() == b'DATA' and response.startswith(b'354 '):
                    if self.deliver(upstream, responses):
                        return
                elif command.strip().upper() == b'QUIT':
                    return

    def deliver(self, upstream, responses):
        headers = True
        is_receipt = False
        while line := self.rfile.readline():
            upstream.sendall(line)
            if headers and line.lower().startswith(b'message-id: <supportflow-receipt-'):
                is_receipt = True
            if line == b'\r\n':
                headers = False
            if line == b'.\r\n':
                accepted = self.response(responses)
                if is_receipt and accepted.startswith(b'250 '):
                    return True
                self.wfile.write(accepted)
                return False
        return True

    @staticmethod
    def response(stream):
        lines = []
        while line := stream.readline():
            lines.append(line)
            if line[3:4] != b'-':
                return b''.join(lines)
        raise ConnectionError('SMTP peer disconnected')


if __name__ == '__main__':
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain('/tmp/mail-certificate.pem', '/tmp/mail-key.pem')
    with socketserver.ThreadingTCPServer(('0.0.0.0', 3465), Relay) as server:
        server.daemon_threads = True
        server.upstream_tls = ssl.create_default_context(cafile='/tmp/mail-certificate.pem')
        server.socket = server_tls.wrap_socket(server.socket, server_side=True)
        server.serve_forever()
