import asyncio
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from dbus_next.aio import MessageBus
from dbus_next.constants import BusType

BLUEZ_SERVICE = "org.bluez"
MEDIA_CONTROL_IFACE = "org.bluez.MediaControl1"
MEDIA_PLAYER_IFACE = "org.bluez.MediaPlayer1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

MAC_REGEX = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


class OrdoMode(str, Enum):
    ROUND_ROBIN = "round_robin"


def normalize_mac(mac: str) -> str:
    norm = mac.strip().upper()
    if not MAC_REGEX.match(norm):
        raise ValueError(
            f"Adresse MAC invalide : '{mac}' (attendu XX:XX:XX:XX:XX:XX en hexadécimal, ex. B0:9C:B2:C2:22:AA)."
        )
    return norm


def mac_to_bluez_suffix(mac: str) -> str:
    return "/dev_" + normalize_mac(mac).replace(":", "_")


@dataclass
class TrackState:
    title: str = ""
    duration_ms: int = 0
    position_ms: int = 0
    status: str = ""
    last_update: float = 0.0
    transition_in_progress: bool = False


@dataclass
class BluezDevice:
    mac: str
    state: TrackState = field(default_factory=TrackState)
    monitor_task: asyncio.Task | None = None


class FeatMediaManager:
    def __init__(self, ordo_mode: OrdoMode = OrdoMode.ROUND_ROBIN) -> None:
        self.bus: MessageBus | None = None
        self.devices: dict[str, BluezDevice] = {}
        self.connexions: list[str] = []
        self.current_connexion: str | None = None
        self.ordo_mode: OrdoMode = ordo_mode
        self._managed_objects: dict = {}
        self._dbus_lock = asyncio.Lock()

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

    async def refresh_objects(self) -> None:
        if not self.bus:
            raise RuntimeError("Bus D-Bus non connecté")
        async with self._dbus_lock:
            introspection = await self.bus.introspect(BLUEZ_SERVICE, "/")
            obj = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", introspection)
            obj_manager = obj.get_interface("org.freedesktop.DBus.ObjectManager")
            self._managed_objects = await obj_manager.call_get_managed_objects()

    # --- État & logique FEAT ---

    def tour(self, conn: str) -> bool:
        norm = normalize_mac(conn)
        return self.current_connexion is not None and self.current_connexion == norm

    def next_conn(self, conn: str) -> str | None:
        norm = normalize_mac(conn)
        if not self.connexions:
            return None
        if norm not in self.connexions:
            return self.connexions[0]
        idx = self.connexions.index(norm)
        return self.connexions[(idx + 1) % len(self.connexions)]

    def previous_conn(self, conn: str) -> str | None:
        norm = normalize_mac(conn)
        if not self.connexions:
            return None
        if norm not in self.connexions:
            return self.connexions[0]
        idx = self.connexions.index(norm)
        return self.connexions[(idx - 1) % len(self.connexions)]

    def ensure_device(self, mac: str) -> str:
        norm = normalize_mac(mac)
        if norm not in self.devices:
            self.devices[norm] = BluezDevice(mac=norm)
        return norm

    async def on_connexion(self, mac: str) -> str:
        norm = self.ensure_device(mac)
        was_empty = len(self.connexions) == 0
        if norm not in self.connexions:
            self.connexions.append(norm)
        if was_empty or self.current_connexion is None:
            self.current_connexion = norm
        await self.start_watch(norm)
        return norm

    async def on_deconnexion(self, mac: str) -> str:
        norm = normalize_mac(mac)
        dev = self.devices.get(norm)
        if dev and dev.monitor_task and not dev.monitor_task.done():
            dev.monitor_task.cancel()

        was_current = self.current_connexion == norm
        next_after_removed: str | None = None

        if norm in self.connexions:
            idx = self.connexions.index(norm)
            remaining_count = len(self.connexions) - 1
            if was_current and remaining_count > 0:
                next_after_removed = self.connexions[(idx + 1) % len(self.connexions)]
            self.connexions.remove(norm)

        if was_current:
            if not self.connexions:
                self.current_connexion = None
            else:
                self.current_connexion = next_after_removed
            print(f"\n[FEAT] Déconnexion de {norm} (avait la main) -> nouveau current_connexion : {self.current_connexion}")

        return norm

    def set_current_connexion(self, mac: str) -> str:
        norm = normalize_mac(mac)
        if norm not in self.connexions:
            raise ValueError(f"{norm} n'est pas dans les connexions actives.")
        self.current_connexion = norm
        return norm

    def get_current_track(self, mac: str) -> TrackState:
        norm = self.ensure_device(mac)
        return self.devices[norm].state

    def list_devices(self) -> list[str]:
        return list(self.connexions)

    # --- BlueZ / D-Bus ---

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

    async def _send_media_command(self, mac: str, method_name: str, refresh: bool = True) -> None:
        await self.connect()
        assert self.bus is not None
        norm = self.ensure_device(mac)
        if refresh:
            await self.refresh_objects()

        path = self._find_media_control_path(norm)
        if not path:
            raise RuntimeError(
                f"{MEDIA_CONTROL_IFACE} introuvable pour {norm}. "
                "Vérifie que l'appareil est connecté et qu'un lecteur média (AVRCP) est actif."
            )

        async with self._dbus_lock:
            introspection = await self.bus.introspect(BLUEZ_SERVICE, path)
            proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, path, introspection)
            mc = proxy.get_interface(MEDIA_CONTROL_IFACE)
            await getattr(mc, f"call_{method_name.lower()}")()

    # --- Événements soumis au tour de parole ---

    async def play(self, mac: str, force: bool = False) -> bool:
        norm = normalize_mac(mac)
        if not force and not self.tour(norm):
            print(f"\n[FEAT] play({norm}) ignoré : pas son tour (current={self.current_connexion})")
            return False
        await self._send_media_command(norm, "Play")
        return True

    async def pause(self, mac: str, force: bool = False) -> bool:
        norm = normalize_mac(mac)
        if not force and not self.tour(norm):
            print(f"\n[FEAT] pause({norm}) ignoré : pas son tour (current={self.current_connexion})")
            return False
        await self._send_media_command(norm, "Pause")
        return True

    async def skip(self, mac: str, force: bool = False) -> bool:
        norm = normalize_mac(mac)
        if not force and not self.tour(norm):
            print(f"\n[FEAT] skip({norm}) ignoré : pas son tour (current={self.current_connexion})")
            return False
        await self._send_media_command(norm, "Next")
        return True

    async def rewind(self, mac: str, force: bool = False) -> bool:
        norm = normalize_mac(mac)
        if not force and not self.tour(norm):
            print(f"\n[FEAT] rewind({norm}) ignoré : pas son tour (current={self.current_connexion})")
            return False
        await self._send_media_command(norm, "Previous")
        return True

    async def on_fin_musique(self, mac: str) -> None:
        norm = normalize_mac(mac)
        if not self.tour(norm):
            return

        dev = self.devices.get(norm)
        if dev and dev.state.transition_in_progress:
            return
        if dev:
            dev.state.transition_in_progress = True

        try:
            print(f"\n[FEAT] finMusique({norm}) -> pause {norm} et passage au tour suivant")
            try:
                await self.pause(norm, force=True)
            except Exception as exc:
                print(f"[FEAT] Avertissement pause({norm}) : {exc}")

            if not self.connexions:
                self.current_connexion = None
                return

            candidate = self.next_conn(norm)
            visited: set[str] = set()

            while candidate and candidate not in visited:
                visited.add(candidate)
                if candidate == norm and len(self.connexions) > 1:
                    candidate = self.next_conn(candidate)
                    continue

                self.current_connexion = candidate
                await self.refresh_objects()
                player_path = self._find_media_player_path(candidate)
                print(f"[FEAT] Main passée à {candidate} (player={player_path or 'aucun'})")

                try:
                    await self.play(candidate, force=True)
                    print(f"[FEAT] Lecture lancée sur {candidate}")
                    return
                except Exception as exc:
                    print(f"[FEAT] Impossible de lancer play sur {candidate} : {exc}")

                candidate = self.next_conn(candidate)

            print("[FEAT] Aucun autre appareil n'a pu démarrer la lecture.")
        finally:
            if dev:
                dev.state.transition_in_progress = False

    # --- Suivi position réelle (D-Bus) & classification ---

    def _expected_pos_without_seek(self, state: TrackState, now_mono: float) -> int:
        if state.status == "playing" and state.last_update > 0:
            elapsed_ms = int((now_mono - state.last_update) * 1000)
            return max(0, state.position_ms + max(0, elapsed_ms))
        return max(0, state.position_ms)

    def classify_track_change(
        self,
        dev: BluezDevice,
        new_title: str,
        new_duration_ms: int,
        tolerance_ms: int = 5000,
    ) -> tuple[str, int]:
        now_mono = time.monotonic()
        prev_title = dev.state.title
        prev_duration = dev.state.duration_ms
        # Utilise la dernière position réelle lue sur BlueZ (et non une horloge locale fictive)
        real_pos = dev.state.position_ms

        verdict = "skip"
        if prev_title and prev_duration > 0:
            if real_pos >= max(0, prev_duration - tolerance_ms):
                verdict = "fin_de_musique"

        dev.state.title = new_title
        dev.state.duration_ms = new_duration_ms
        dev.state.position_ms = 0
        dev.state.last_update = now_mono
        return verdict, real_pos

    async def _read_player_snapshot(self, player_path: str) -> tuple[str, int, int, str]:
        assert self.bus is not None
        async with self._dbus_lock:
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

    async def _monitor_loop(self, mac: str, poll_interval: float = 0.5, seek_threshold_ms: int = 2000) -> None:
        norm = self.ensure_device(mac)
        dev = self.devices[norm]
        no_player_notified = False

        while True:
            try:
                await self.refresh_objects()
                player_path = self._find_media_player_path(norm)
                if not player_path:
                    if not no_player_notified:
                        print(f"\n[{norm}] Aucun org.bluez.MediaPlayer1 trouvé.")
                        no_player_notified = True
                    await asyncio.sleep(poll_interval)
                    continue

                no_player_notified = False
                title, duration_ms, pos_ms, status = await self._read_player_snapshot(player_path)
                now_mono = time.monotonic()

                if dev.state.transition_in_progress:
                    await asyncio.sleep(poll_interval)
                    continue

                if status and status != dev.state.status:
                    print(f"\n[{norm}] Statut lecteur : '{status}' (piste : '{title or dev.state.title or 'inconnue'}')")

                if title and dev.state.title and title != dev.state.title:
                    prev_duration = dev.state.duration_ms
                    verdict, real_pos = self.classify_track_change(dev, title, duration_ms)
                    dev.state.status = status
                    print(
                        f"\n[{norm}] Changement de piste -> {verdict.upper()} "
                        f"(nouvelle piste : '{title}', pos_dbus={real_pos} ms / {prev_duration} ms)"
                    )
                    if verdict == "fin_de_musique" and self.tour(norm):
                        await self.on_fin_musique(norm)
                    await asyncio.sleep(poll_interval)
                    continue

                if title and not dev.state.title:
                    dev.state.title = title
                    dev.state.duration_ms = duration_ms
                    dev.state.position_ms = pos_ms
                    dev.state.last_update = now_mono
                    print(f"\n[{norm}] Piste détectée : '{title}' ({duration_ms} ms, statut : {status or 'inconnu'})")
                    await asyncio.sleep(poll_interval)
                    continue

                # Détecte si l'utilisateur a avancé/reculé (seek) dans la piste actuelle via la vraie Position BlueZ
                if dev.state.title and dev.state.last_update > 0 and abs(pos_ms - dev.state.position_ms) > 0:
                    expected = self._expected_pos_without_seek(dev.state, now_mono)
                    if abs(pos_ms - expected) > seek_threshold_ms:
                        print(
                            f"\n[{norm}] Seek détecté sur '{dev.state.title}' : "
                            f"{dev.state.position_ms} ms -> {pos_ms} ms (attendu ~{expected} ms)"
                        )

                if duration_ms > 0:
                    dev.state.duration_ms = duration_ms
                dev.state.position_ms = pos_ms
                dev.state.status = status
                dev.state.last_update = now_mono

            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"\n[{norm}] Erreur watch : {exc}")

            await asyncio.sleep(poll_interval)

    async def start_watch(self, mac: str) -> str:
        await self.connect()
        norm = self.ensure_device(mac)
        dev = self.devices[norm]
        if dev.monitor_task is None or dev.monitor_task.done():
            dev.monitor_task = asyncio.create_task(self._monitor_loop(norm))
        return norm


manager = FeatMediaManager()

HELP_TEXT = (
    "Commandes :\n"
    "  connect <MAC> | disconnect <MAC> | watch <MAC> | current [MAC]\n"
    "  play <MAC> | pause <MAC> | skip <MAC> | rewind <MAC> | end <MAC>\n"
    "  now <MAC> | list | quit"
)


async def cli_loop() -> None:
    await manager.connect()
    print(HELP_TEXT)
    try:
        while True:
            raw = await asyncio.to_thread(input, "> ")
            line = raw.strip()
            if not line:
                continue

            parts = line.split()
            cmd = parts[0].lower()

            try:
                if cmd in ("quit", "exit"):
                    break
                elif cmd == "list":
                    print("Connexions actives :", manager.connexions, "| Main :", manager.current_connexion)
                elif cmd == "connect" and len(parts) == 2:
                    added = await manager.on_connexion(parts[1])
                    print(f"Connexion ajoutée : {added} (main actuelle : {manager.current_connexion})")
                elif cmd == "disconnect" and len(parts) == 2:
                    removed = await manager.on_deconnexion(parts[1])
                    print(f"Connexion retirée : {removed} (main actuelle : {manager.current_connexion})")
                elif cmd == "watch" and len(parts) == 2:
                    watched = await manager.start_watch(parts[1])
                    print(f"Suivi activé pour : {watched}")
                elif cmd == "current" and len(parts) == 1:
                    print("Main actuelle :", manager.current_connexion)
                elif cmd == "current" and len(parts) == 2:
                    cur = manager.set_current_connexion(parts[1])
                    print(f"Main forcée sur : {cur}")
                elif cmd == "now" and len(parts) == 2:
                    st = manager.get_current_track(parts[1])
                    print(
                        f"[{normalize_mac(parts[1])}] Piste : '{st.title or 'aucune'}' | "
                        f"Statut : {st.status or 'inconnu'} | "
                        f"Pos : {st.position_ms} / {st.duration_ms} ms | "
                        f"Tour : {manager.tour(parts[1])}"
                    )
                elif cmd in ("play", "pause", "skip", "rewind") and len(parts) == 2:
                    method = getattr(manager, cmd)
                    executed = await method(parts[1])
                    if executed:
                        print(f"{cmd.upper()} exécuté sur {normalize_mac(parts[1])}")
                elif cmd == "end" and len(parts) == 2:
                    await manager.on_fin_musique(parts[1])
                else:
                    print(HELP_TEXT)
            except Exception as exc:
                print(f"Erreur : {exc}")
    finally:
        await manager.close()


if __name__ == "__main__":
    asyncio.run(cli_loop())