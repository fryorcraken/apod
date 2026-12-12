"""apod vnc's bridge, for VNC viewers that take host:port rather than a unix socket's path
(GNOME Connections, Remmina...): python3 vncbridge.py SOCKET PORT exact|next.

It listens on 127.0.0.1:PORT (exact: that port or fail; next: the first free one from PORT up, ten
at most), prints the vnc:// URL to open, and relays each connection to SOCKET, the broker's socket
for a pod's display (which relays to the pod's wayvnc), until Ctrl-C. Any user of this machine can
connect to the port while it runs: the broker's socket is yours alone, the port isn't."""
import socket
import sys
import threading
import time

# At most this many viewers at once: any local user can connect, and each connection holds file
# descriptors here and in the broker, which serves every pod.
MAX_CONNS = 8
slots = threading.BoundedSemaphore(MAX_CONNS)


def pipe(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def serve(conn, path):
    try:
        relay(conn, path)
    finally:
        slots.release()


def relay(conn, path):
    up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        up.connect(path)
    except OSError as e:
        print(f"apod: vnc: the pod's display isn't reachable ({path}: {e.strerror}): has the pod stopped?",
              file=sys.stderr, flush=True)
        conn.close()
        up.close()
        return
    t = threading.Thread(target=pipe, args=(conn, up), daemon=True)
    t.start()
    pipe(up, conn)
    t.join()
    conn.close()
    up.close()


def listen(port, mode):
    last = None
    for p in range(port, port + (1 if mode == "exact" else 10)):
        if p > 65535:
            break
        try:
            return socket.create_server(("127.0.0.1", p))
        except OSError as e:
            last = (p, e)
    if last is None:
        raise SystemExit(f"apod: vnc: no port from {port} up to 65535 to listen on: pick another with --port N")
    p, e = last
    raise SystemExit(f"apod: vnc: can't listen on 127.0.0.1:{p} ({e.strerror})"
                     + ("" if mode == "exact" else f", nor on the {p - port} ports before it")
                     + ": pick another with --port N")


def main(argv):
    if len(argv) != 3 or not argv[1].isdigit() or argv[2] not in ("exact", "next"):
        raise SystemExit("usage: vncbridge.py SOCKET PORT exact|next")
    path, port, mode = argv[0], int(argv[1]), argv[2]
    srv = listen(port, mode)
    port = srv.getsockname()[1]
    print(f"apod: vnc: open vnc://127.0.0.1:{port} in your viewer (127.0.0.1:{port}, no password). "
          f"Any user of this machine can connect while this runs: Ctrl-C to stop.", file=sys.stderr, flush=True)
    try:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:  # out of file descriptors, say: wait, rather than stop
                time.sleep(0.5)
                continue
            if not slots.acquire(blocking=False):
                print(f"apod: vnc: refused a viewer: {MAX_CONNS} already connected", file=sys.stderr, flush=True)
                conn.close()
                continue
            try:
                threading.Thread(target=serve, args=(conn, path), daemon=True).start()
            except RuntimeError:  # no thread to spare: this viewer goes without
                slots.release()
                conn.close()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
