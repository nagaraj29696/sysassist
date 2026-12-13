"""HTTP that the Stop button can interrupt."""
import http.client
import json
import socket
import urllib.parse


def connect(url, timeout):
    u = urllib.parse.urlsplit(url)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    return cls(u.hostname, u.port, timeout=timeout)


def stream_lines(url, body, headers, cancel, on_error, timeout=600):
    """POST and yield response lines. on_error(status, text) returns the exception to raise."""
    u = urllib.parse.urlsplit(url)
    conn = connect(url, timeout)
    unregister = lambda: None
    try:
        conn.connect()
        sock = conn.sock

        def interrupt():
            try:
                sock.shutdown(socket.SHUT_RDWR)  # unblocks a waiting read
            except OSError:
                pass
        unregister = cancel.on_cancel(interrupt)
        cancel.check()
        conn.request("POST", u.path + (f"?{u.query}" if u.query else ""), json.dumps(body),
                     {"Content-Type": "application/json", **headers})
        response = conn.getresponse()
        if response.status != 200:
            raise on_error(response.status, response.read().decode(errors="replace")[:600])
        while line := response.readline():
            cancel.check()
            yield line
        cancel.check()
    except (OSError, http.client.HTTPException):
        cancel.check()
        raise
    finally:
        unregister()
        conn.close()
