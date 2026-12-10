import socket
import subprocess
import threading
import time

RFCOMM_CHANNEL = 1
stop_event = threading.Event()


def bt(*args):
    subprocess.run(
        ["bluetoothctl", *args],
        check=False,
        stdout=subprocess.DEVNULL, # TODO logging dans console ou fichier
        stderr=subprocess.DEVNULL,
    )


def trust_all_paired():
    try:
        out = subprocess.check_output(
            ["bluetoothctl", "devices", "Paired"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.SubprocessError:
        return

    for line in out.splitlines(): # TODO decrire protocole exact en commentaire
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] == "Device":
            bt("trust", parts[1])


def accept_loop():
    server = socket.socket(
        socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM
    )
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((socket.BDADDR_ANY, RFCOMM_CHANNEL))
    server.listen(1)
    server.settimeout(1.0)

    print(f"Listening on RFCOMM channel {RFCOMM_CHANNEL}...")
    try:
        while not stop_event.is_set():
            try:
                client, addr = server.accept()
            except TimeoutError:
                continue

            print(f"Connected: {addr[0]}")
            client.settimeout(1.0)
            try:
                client.sendall(b"Connected to Pi\n")
                while not stop_event.is_set():
                    try:
                        data = client.recv(1024)
                    except TimeoutError:
                        continue
                    if not data:
                        break
                    msg = data.decode("utf-8", errors="replace").strip()
                    print(f"From {addr[0]}: {msg}")
                    client.sendall(f"OK: {msg}\n".encode("utf-8"))
            except OSError:
                pass
            finally:
                client.close()
                print(f"Disconnected: {addr[0]}")
    finally:
        server.close()


def main():
    bt("power", "on")
    bt("agent", "NoInputNoOutput")
    bt("default-agent")
    bt("pairable", "on")
    bt("discoverable", "on")
    print("Bluetooth is discoverable and pairable.")

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()

    try:
        while not stop_event.is_set():
            trust_all_paired()
            time.sleep(3)
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        stop_event.set()
        thread.join(timeout=2)


if __name__ == "__main__":
    main()
