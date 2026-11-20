"""Verification-only network tripwire; never installed in production."""
import contextlib
import socket
from unittest.mock import patch


@contextlib.contextmanager
def forbid_inference():
    blocked=[]
    connect=socket.socket.connect
    def guarded(sock,address):
        if isinstance(address,tuple):
            host,port=address[:2]
            if host not in {"127.0.0.1","localhost","::1"} or port in {8188,8189}:
                blocked.append({"host":host,"port":port})
                raise RuntimeError("Offline verification forbids real network/inference")
        return connect(sock,address)
    with patch.object(socket.socket,"connect",guarded):
        yield blocked
