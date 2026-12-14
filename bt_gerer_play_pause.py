import asyncio
import time
from dataclasses import dataclass, field
from dbus_next.aio import MessageBus
from dbus_next.constants import BusType

BLUEZ_SERVICE = "org.bluez"
MEDIA_CONTROL_IFACE = "org.bluez.MediaControl1"
MEDIA_PLAYER_IFACE = "org.bluez.MediaPlayer1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"


def normalize_mac(mac: str) -> str:
    return mac.strip().upper()


def mac_to_bluez_suffix(mac: str) -> str:
    return "/dev_" + normalize_mac(mac).replace(":", "_")


@dataclass
class TrackState:
    title: str = ""
    duration_ms: int = 0
    position_ms: int = 0
    status: str = ""
    last_update: float = 0.0


@dataclass
class BluezDevice:
    mac: str
    state: TrackState = field(default_factory=TrackState)
    monitor_task: asyncio.Task | None = None


class BluezMediaManager:
    def __init__(self) -> None:
        self.bus: MessageBus | None = None
        self.devices: dict[str, BluezDevice] = {}
        self._managed_objects: dict = {}

    async def connect(self) -> None:
        if not self.bus:
            self.bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
            await self.refresh_objects()

    async def close(self) -> None:
        for dev in self.devices.values():
            if dev.monitor_task and not dev.monitor_task.done():
                dev.monitor_task.cancel()
        if self.bus:
            self.bus.disconnect()
            self.bus = None

    async def skip(self, mac: str) -> None:
        await self._call_media_control(mac, "Next")
    
    def get_current_track(self, mac: str) -> TrackState:
        norm = self.add_device(mac)
        return self.devices[norm].state

    async def refresh_objects(self) -> None:
        if not self.bus:
            raise RuntimeError("Bus D-Bus non connecté")
        introspection = await self.bus.introspect(BLUEZ_SERVICE, "/")
        obj = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", introspection)
        obj_manager = obj.get_interface("org.freedesktop.DBus.ObjectManager")
        self._managed_objects = await obj_manager.call_get_managed_objects()

    def add_device(self, mac: str) -> str:
        norm = normalize_mac(mac)
        if norm not in self.devices:
            self.devices[norm] = BluezDevice(mac=norm)
        return norm

    def list_devices(self) -> list[str]:
        return list(self.devices.keys())

    def _find_media_control_path(self, mac: str) -> str | None:
        suffix = mac_to_bluez_suffix(mac)
        for path, interfaces in self._managed_objects.items():
            if path.endswith(suffix) and MEDIA_CONTROL_IFACE in interfaces:
                return path
        return None

    def _find_media_player_path(self, mac: str) -> str | None:
        suffix = mac_to_bluez_suffix(mac)
        for path, interfaces in self._managed_objects.items():
            if path.startswith("/org/bluez/") and suffix in path and MEDIA_PLAYER_IFACE in interfaces:
                return path
        return None

    async def _call_media_control(self, mac: str, method_name: str) -> None:
        await self.connect()
        assert self.bus is not None
        norm = self.add_device(mac)
        await self.refresh_objects()

        path = self._find_media_control_path(norm)
        if not path:
            raise RuntimeError(
                f"{MEDIA_CONTROL_IFACE} introuvable pour {norm}. "
                "Vérifie que l'appareil est déjà appairé/connecté et qu'un lecteur média est actif."
            )

        introspection = await self.bus.introspect(BLUEZ_SERVICE, path)
        proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, path, introspection)
        mc = proxy.get_interface(MEDIA_CONTROL_IFACE)
        await getattr(mc, f"call_{method_name.lower()}")()

    async def pause(self, mac: str) -> None:
        await self._call_media_control(mac, "Pause")

    async def play(self, mac: str) -> None:
        await self._call_media_control(mac, "Play")

    def classify_track_change(
            self,
            dev: BluezDevice,
            new_title: str,
            new_duration_ms: int,
            tolerance_ms: int = 2500,
        ) -> str:
            prev_title = dev.state.title
            prev_duration = dev.state.duration_ms
            prev_pos = dev.state.position_ms

            verdict = "inconnu"
            if prev_title and prev_duration > 0:
                verdict = "fin_de_musique" if prev_pos >= (prev_duration - tolerance_ms) else "skip"

            dev.state = TrackState(
                title=new_title,
                duration_ms=new_duration_ms,
                position_ms=0,
                status=dev.state.status,
                last_update=time.monotonic(),
            )
            return verdict

    async def _read_player_snapshot(self, player_path: str) -> tuple[str, int, int, str]:
        assert self.bus is not None
        introspection = await self.bus.introspect(BLUEZ_SERVICE, player_path)
        proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, player_path, introspection)
        props = proxy.get_interface(PROPS_IFACE)

        track_variant = await props.call_get(MEDIA_PLAYER_IFACE, "Track")
        pos_variant = await props.call_get(MEDIA_PLAYER_IFACE, "Position")
        status_variant = await props.call_get(MEDIA_PLAYER_IFACE, "Status")

        track_dict = track_variant.value or {}
        title = str(track_dict["Title"].value) if "Title" in track_dict else ""
        duration_ms = int(track_dict["Duration"].value) if "Duration" in track_dict else 0
        position_ms = int(pos_variant.value) if pos_variant.value is not None else 0
        status = str(status_variant.value) if status_variant.value else ""
        return title, duration_ms, position_ms, status

    async def _monitor_loop(self, mac: str, poll_interval: float = 0.5) -> None:
        norm = self.add_device(mac)
        dev = self.devices[norm]
        no_player_notified = False

        while True:
            try:
                await self.refresh_objects()
                player_path = self._find_media_player_path(norm)
                if not player_path:
                    if not no_player_notified:
                        print(f"\n[{norm}] Aucun org.bluez.MediaPlayer1 trouvé (lecture inactive ou AVRCP non exposé).")
                        no_player_notified = True
                    await asyncio.sleep(poll_interval)
                    continue

                no_player_notified = False
                title, duration_ms, pos_ms, status = await self._read_player_snapshot(player_path)

                if status and status != dev.state.status:
                    print(f"\n[{norm}] Statut lecteur : '{status}' (piste : '{title or dev.state.title or 'inconnue'}')")
                
                dev.state.status = status

                if title and dev.state.title and title != dev.state.title:
                    verdict = self.classify_track_change(dev, title, duration_ms)
                    print(
                        f"\n[{norm}] Changement de piste -> {verdict.upper()} "
                        f"(nouvelle piste : '{title}', dernière pos connue : {pos_ms} ms / {duration_ms} ms)"
                    )
                elif title and not dev.state.title:
                    dev.state.title = title
                    dev.state.duration_ms = duration_ms
                    print(f"\n[{norm}] Piste détectée : '{title}' ({duration_ms} ms, statut : {status or 'inconnu'})")

                dev.state.position_ms = pos_ms
                dev.state.last_update = time.monotonic()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"\n[{norm}] Erreur watch : {exc}")

            await asyncio.sleep(poll_interval)

    async def start_watch(self, mac: str) -> str:
        await self.connect()
        norm = self.add_device(mac)
        dev = self.devices[norm]
        if dev.monitor_task is None or dev.monitor_task.done():
            dev.monitor_task = asyncio.create_task(self._monitor_loop(norm))
        return norm


manager = BluezMediaManager()


def add_device(mac: str) -> str:
    return manager.add_device(mac)


async def pause(mac: str) -> None:
    await manager.pause(mac)


async def play(mac: str) -> None:
    await manager.play(mac)

async def skip(mac: str) -> None:
    await manager.skip(mac)


async def cli_loop() -> None:
    await manager.connect()
    print("Syntaxe : add <MAC> | watch <MAC> | pause <MAC> | play <MAC> | skip <MAC> | now <MAC> | list | quit")
    try:
        while True:
            raw = await asyncio.to_thread(input, "> ")
            line = raw.strip()
            if not line:
                continue

            parts = line.split()
            cmd = parts[0].lower()

            if cmd in ("quit", "exit"):
                break
            elif cmd == "list":
                print("Appareils enregistrés :", manager.list_devices())
            elif cmd == "add" and len(parts) == 2:
                added = add_device(parts[1])
                print(f"Appareil ajouté : {added}")
            elif cmd == "watch" and len(parts) == 2:
                watched = await manager.start_watch(parts[1])
                print(f"Suivi des changements de piste activé pour : {watched}")
            elif cmd == "now" and len(parts) == 2:
                st = manager.get_current_track(parts[1])
                print(
                    f"[{normalize_mac(parts[1])}] Piste : '{st.title or 'aucune'}' | "
                    f"Statut : {st.status or 'inconnu'} | "
                    f"Pos : {st.position_ms} / {st.duration_ms} ms"
                )
            elif cmd in ("pause", "play", "skip") and len(parts) == 2:
                target = normalize_mac(parts[1])
                try:
                    if cmd == "pause":
                        await pause(target)
                    elif cmd == "skip":
                        await skip(target)
                    else:
                        await play(target)
                    print(f"{cmd.upper()} envoyé vers {target}")
                except Exception as exc:
                    print(f"Erreur sur {target} : {exc}")
            else:
                print("Syntaxe : add <MAC> | watch <MAC> | pause <MAC> | play <MAC> | skip <MAC> | now <MAC> | list | quit")
    finally:
        await manager.close()


if __name__ == "__main__":
    asyncio.run(cli_loop())