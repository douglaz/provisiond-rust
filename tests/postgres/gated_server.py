"""A loopback HTTP server that stops taking connections at an exact point (ADR-0065, CNF-31b)."""
import socket
from http.server import ThreadingHTTPServer
from threading import Lock


class GatedServer(ThreadingHTTPServer):
    gate = Lock()
    shut = False

    def close_gate(self, kind):
        """From here on a new connection is refused (`network`) or never completes (`timeout`). A
        handler calls this before it replies, so that the client's next request meets it."""
        with self.gate:
            self.shut = True
            self.socket.shutdown(socket.SHUT_RDWR)
            if kind == 'timeout':
                # One waiting connection fills the queue, and the system drops every later attempt.
                self.socket.listen(0)
                self.waiting = socket.create_connection(self.server_address)
            else:
                assert kind == 'network', kind

    def open_gate(self):
        with self.gate:
            if self.shut:
                waiting = self.__dict__.pop('waiting', None)
                if waiting:
                    self.socket.shutdown(socket.SHUT_RDWR)
                    waiting.close()
                self.socket.listen(self.request_queue_size)
                self.shut = False

    def get_request(self):
        with self.gate:
            if self.shut:
                raise OSError('the gate is closed')
            return super().get_request()
