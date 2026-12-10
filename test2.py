import os
import pty
import re
import select
import socket
import subprocess
import threading
import time

RFCOMM_CHANNEL = 1
KNOWN_PAIRED = set()
stop_event = threading.Event()


def send_btctl(master_fd, cmd):
    print(f"[SEND -> btctl] {cmd}")
    os.write(master_fd, (cmd + "\n").encode("utf-8"))
    time.sleep(0.25)


def handle_bt_line(master_fd, line):
    print(f"[BTCTL LIVE] {line}")

    # Auto-confirm pairing/passkey prompts if bluetoothctl asks
    if any(k in line for k in ("Authorize service", "Confirm passkey", "Request confirmation", "Accept pairing")):
        send_btctl(master_fd, "yes")

    # Detect newly paired device and trust it immediately
    m_pair = re.search(r"\[CHG\]\s+Device\s+([0-9A-Fa-f:]{17})\s+Paired:\s+yes", line)
    if m_pair:
        mac = m_pair.group(1).upper()
        KNOWN_PAIRED.add(mac)
        send_btctl(master_fd, f"trust {mac}")

    # Detect device unpaired/forgotten and remove stale entry so re-pairing works cleanly
    m_unpair = re.search(r"\[CHG\]\s+Device\s+([0-9A-Fa-f:]{17})\s+Paired:\s+no", line)
    if m_unpair:
        mac = m_unpair.group(1).upper()
        if mac in KNOWN_PAIRED:
            print(f"[AUTO-REPAIR] {mac} unpaired; removing stale device & reopening pairing")
            send_btctl(master_fd, f"remove {mac}")
            send_btctl(master_fd, "pairable on")
            send_btctl(master_fd, "discoverable on")
            KNOWN_PAIRED.discard(mac)


def btctl_stream_loop():
    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        ["bluetoothctl"],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        text=False,
        close_fds=True,
    )
    os.close(slave_fd)

    time.sleep(0.5)
    for cmd in [
        "power on",
        "agent NoInputNoOutput",
        "default-agent",
        "pairable on",
        "discoverable on",
    ]:
        send_btctl(master_fd, cmd)

    buf = b""
    try:
        while not stop_event.is_set() and proc.poll() is None:
            rlist, _, _ = select.select([master_fd], [], [], 0.25)
            if not rlist:
                continue
            try:
                chunk = os.read(master_fd, 4096)
            except OSError:
                break
            if not chunk:
                break

            buf += chunk
            while b"\n" in buf:
                raw_line, buf = buf.split(b"\n", 1)
                # Strip ANSI color/control codes so intermediate messages are clean
                clean = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\r", "", raw_line.decode("utf-8", errors="replace")).strip()
                if clean:
                    handle_bt_line(master_fd, clean)
    finally:
        try:
            os.write(master_fd, b"quit\n")
        except OSError:
            pass
        os.close(master_fd)
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
        print("[BTCTL LIVE] Stream stopped.")


def rfcomm_loop():
    server = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind((socket.BDADDR_ANY, RFCOMM_CHANNEL))
        server.listen(1)
        server.settimeout(1.0)
        print(f"[RFCOMM] Listening on channel {RFCOMM_CHANNEL}...")
    except OSError as exc:
        print(f"[RFCOMM ERR] Bind failed: {exc}")
        return

    try:
        while not stop_event.is_set():
            try:
                client, addr = server.accept()
            except TimeoutError:
                continue

            print(f"[RFCOMM] Connected from {addr}")
            client.settimeout(1.0)
            try:
                client.sendall(b"Connected\n")
                while not stop_event.is_set():
                    try:
                        data = client.recv(1024)
                    except TimeoutError:
                        continue
                    if not data:
                        print(f"[RFCOMM] Disconnected {addr}")
                        break
                    msg = data.decode("utf-8", errors="replace").strip()
                    print(f"[RFCOMM MSG] {addr[0]} -> {msg!r}")
                    client.sendall(f"ACK: {msg}\n".encode("utf-8"))
            except OSError as exc:
                print(f"[RFCOMM IO ERR] {exc}")
            finally:
                client.close()
    finally:
        server.close()


def main():
    t_bt = threading.Thread(target=btctl_stream_loop, daemon=True)
    t_sock = threading.Thread(target=rfcomm_loop, daemon=True)
    t_bt.start()
    t_sock.start()

    try:
        while not stop_event.is_set():
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[STOP] Exiting...")
    finally:
        stop_event.set()
        t_bt.join(timeout=2)
        t_sock.join(timeout=2)


if __name__ == "__main__":
    main()
