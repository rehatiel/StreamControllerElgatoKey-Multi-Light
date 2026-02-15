# Import StreamController modules
from src.backend.PluginManager.ActionBase import ActionBase

import os
import gi
import threading
import time

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

import requests
from gi.repository import Gtk, Adw, GLib


class Core(ActionBase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lm = self.plugin_base.locale_manager

        self.plugin_base.backend.on_light_state_changed.subscribe(self.update_icon)

        self.supported_lights = {
            "ElgatoKeyLight": {
                "name": "Elgato Key Light",
                "min_brightness": 1,
                "max_brightness": 100,
                "min_temperature": 143,
                "max_temperature": 344,
            }
        }

        self.banner_is_visible = False

        # Per-action connection state: keyed by IP address
        self._connection_states = {}   # { ip: bool }
        self._running_requests = 0
        self._last_request_number = 0

        # UI row widgets for dynamic IP list (created in get_config_rows)
        self._ip_rows = []

    # ------------------------------------------------------------------
    # Settings helpers — all state lives in *per-action* settings
    # ------------------------------------------------------------------

    def _get_ip_list(self) -> list:
        """Return the ordered list of IP addresses configured for this action."""
        local = self.get_settings()
        ips = local.get("ip_addresses") or []
        # Migrate old single-IP format from plugin-level settings
        if not ips:
            global_settings = self.plugin_base.get_settings()
            old_ip = global_settings.get("ip_address")
            if old_ip:
                ips = [old_ip]
        return [ip for ip in ips if isinstance(ip, str) and ip.strip()]

    def _set_ip_list(self, ips: list):
        local = self.get_settings()
        local["ip_addresses"] = [ip.strip() for ip in ips if ip.strip()]
        self.set_settings(local)

    # ------------------------------------------------------------------
    # Running-requests / banner tracking
    # ------------------------------------------------------------------

    @property
    def running_requests(self):
        return self._running_requests

    @running_requests.setter
    def running_requests(self, value):
        self._running_requests = value
        self.set_banner_connection_info()

    # ------------------------------------------------------------------
    # Brightness / Temperature — stored per-action
    # ------------------------------------------------------------------

    @property
    def current_brightness(self):
        local = self.get_settings()
        return local.get("brightness") or self.supported_lights["ElgatoKeyLight"]["min_brightness"]

    @current_brightness.setter
    def current_brightness(self, value):
        local = self.get_settings()
        clamped = max(
            self.supported_lights["ElgatoKeyLight"]["min_brightness"],
            min(value, self.supported_lights["ElgatoKeyLight"]["max_brightness"]),
        )
        local["brightness"] = int(clamped)
        self.set_settings(local)
        self.plugin_base.backend.on_brightness_changed.emit()

        # Push to every light in the list
        self._push_property_to_all_lights("brightness", int(clamped))

    @property
    def current_temperature(self):
        local = self.get_settings()
        return local.get("temperature") or self.supported_lights["ElgatoKeyLight"]["min_temperature"]

    @current_temperature.setter
    def current_temperature(self, value):
        local = self.get_settings()
        clamped = max(
            self.supported_lights["ElgatoKeyLight"]["min_temperature"],
            min(value, self.supported_lights["ElgatoKeyLight"]["max_temperature"]),
        )
        local["temperature"] = int(clamped)
        self.set_settings(local)
        self.plugin_base.backend.on_temperature_changed.emit()

        self._push_property_to_all_lights("temperature", int(clamped))

    # ------------------------------------------------------------------
    # Core light operations — now fan out to all configured IPs
    # ------------------------------------------------------------------

    def _push_property_to_all_lights(self, key, value):
        """Fetch current state from each light, overwrite one key, push back."""
        for ip in self._get_ip_list():
            threading.Thread(
                target=self._push_property_to_light,
                args=[ip, key, value],
                daemon=True,
                name="update_light_%s" % ip,
            ).start()

    def _push_property_to_light(self, ip, key, value):
        data = self._get_light_data_for_ip(ip)
        if data is None:
            return
        data["lights"][0][key] = value
        self._update_light_for_ip(ip, data)

    def modify_brightness(self, amount):
        current = self._read_brightness_from_first_light()
        self.current_brightness = current + amount

    def modify_temperature(self, amount):
        current = self._read_temperature_from_first_light()
        self.current_temperature = current + amount

    def _read_brightness_from_first_light(self):
        ips = self._get_ip_list()
        if ips:
            data = self._get_light_data_for_ip(ips[0])
            if data and "lights" in data:
                return data["lights"][0].get("brightness", self.current_brightness)
        return self.current_brightness

    def _read_temperature_from_first_light(self):
        ips = self._get_ip_list()
        if ips:
            data = self._get_light_data_for_ip(ips[0])
            if data and "lights" in data:
                return data["lights"][0].get("temperature", self.current_temperature)
        return self.current_temperature

    def toggle_light(self):
        """Toggle all lights in this action's list simultaneously."""
        local = self.get_settings()

        # Determine new on/off state from the first light we can reach
        ips = self._get_ip_list()
        current_on = local.get("light_active", 0)
        for ip in ips:
            data = self._get_light_data_for_ip(ip)
            if data and "lights" in data:
                current_on = data["lights"][0].get("on", current_on)
                break

        new_on = current_on ^ 1
        local["light_active"] = new_on
        self.set_settings(local)
        self.plugin_base.backend.on_light_state_changed.emit()

        for ip in ips:
            threading.Thread(
                target=self._toggle_light_for_ip,
                args=[ip, new_on],
                daemon=True,
                name="toggle_light_%s" % ip,
            ).start()

    def _toggle_light_for_ip(self, ip, new_on):
        data = self._get_light_data_for_ip(ip)
        if data is None:
            return
        data["lights"][0]["on"] = new_on
        self._update_light_for_ip(ip, data)

    # ------------------------------------------------------------------
    # Low-level HTTP helpers
    # ------------------------------------------------------------------

    def _get_light_data_for_ip(self, ip):
        url = "http://%s:9123/elgato/lights" % ip
        try:
            r = requests.get(url, timeout=5)
            return r.json()
        except Exception:
            return None

    def _update_light_for_ip(self, ip, data):
        url = "http://%s:9123/elgato/lights" % ip

        request_number = self._last_request_number + 1
        self._last_request_number = request_number
        self.running_requests += 1

        try:
            requests.put(url, json=data, timeout=10)
            self.running_requests -= 1
            if request_number != self._last_request_number:
                return
            self._connection_states[ip] = True
            self.update_icon()
            self.set_banner_connection_info()
        except Exception:
            self.running_requests -= 1
            if request_number != self._last_request_number:
                return
            self._connection_states[ip] = False
            self.set_banner_connection_info()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def on_ready(self):
        self.update_icon()

    # ------------------------------------------------------------------
    # Config UI
    # ------------------------------------------------------------------

    def get_config_rows(self):
        self.connection_banner = Adw.Banner()
        self.connection_banner.set_revealed(True)
        self.banner_is_visible = True

        # Container group for all IP rows + Add button
        self._ip_group = Adw.PreferencesGroup()
        self._ip_group.set_title(self.lm.get("actions.ip_list.title"))

        self._ip_rows = []
        ip_list = self._get_ip_list()

        if not ip_list:
            # Start with one empty row so the user has somewhere to type
            ip_list = [""]

        for ip in ip_list:
            self._append_ip_row(ip)

        self._add_button = Gtk.Button(label=self.lm.get("actions.ip_list.add_button"))
        self._add_button.set_margin_top(6)
        self._add_button.connect("clicked", self._on_add_ip_clicked)

        self.set_banner_connection_info()

        return [self.connection_banner, self._ip_group, self._add_button]

    def _append_ip_row(self, ip_text=""):
        row = Adw.EntryRow(
            title=self.lm.get("actions.ip_entry.title"),
            input_purpose=Gtk.InputPurpose.FREE_FORM,
        )
        row.set_text(ip_text)

        # Remove button inside the row
        remove_btn = Gtk.Button()
        remove_btn.set_icon_name("user-trash-symbolic")
        remove_btn.set_valign(Gtk.Align.CENTER)
        remove_btn.add_css_class("flat")
        remove_btn.connect("clicked", self._on_remove_ip_clicked, row)
        row.add_suffix(remove_btn)

        row.connect("notify::text", self._on_ip_list_changed)

        self._ip_rows.append(row)
        self._ip_group.add(row)
        return row

    def _on_add_ip_clicked(self, button):
        self._append_ip_row("")
        self._save_ip_list_from_rows()

    def _on_remove_ip_clicked(self, button, row):
        self._ip_group.remove(row)
        if row in self._ip_rows:
            self._ip_rows.remove(row)
        self._save_ip_list_from_rows()

    def _on_ip_list_changed(self, entry, *args):
        self._save_ip_list_from_rows()

    def _save_ip_list_from_rows(self):
        ips = [row.get_text() for row in self._ip_rows]
        self._set_ip_list(ips)

    # ------------------------------------------------------------------
    # Banner / icon helpers
    # ------------------------------------------------------------------

    def set_banner_connection_info(self):
        if not self.banner_is_visible:
            return

        if self.running_requests > 0:
            self.connection_banner.set_title(self.lm.get("actions.connection_banner.loading"))
        elif not self._connection_states:
            self.connection_banner.set_title(self.lm.get("actions.connection_banner.not_connected"))
        elif all(self._connection_states.values()):
            n = len(self._connection_states)
            if n > 1:
                self.connection_banner.set_title(
                    self.lm.get("actions.connection_banner.all_connected") % n
                )
            else:
                self.connection_banner.set_title(self.lm.get("actions.connection_banner.connected"))
        else:
            failed = [ip for ip, ok in self._connection_states.items() if not ok]
            self.connection_banner.set_title(
                self.lm.get("actions.connection_banner.partial_connected") % len(failed)
            )

    def update_icon(self):
        local = self.get_settings()
        if local.get("light_active") == 1:
            icon_path = os.path.join(self.plugin_base.PATH, "assets", "ring_light_on.png")
        else:
            icon_path = os.path.join(self.plugin_base.PATH, "assets", "ring_light_off.png")
        self.set_media(media_path=icon_path, size=0.75)

    # ------------------------------------------------------------------
    # Legacy single-light helpers kept for backward compatibility
    # ------------------------------------------------------------------

    def get_light_data(self):
        """Return data from the first configured light (backward compat)."""
        ips = self._get_ip_list()
        if not ips:
            return None
        return self._get_light_data_for_ip(ips[0])

    def update_light(self, data):
        """Push data to all lights (backward compat)."""
        for ip in self._get_ip_list():
            threading.Thread(
                target=self._update_light_for_ip,
                args=[ip, data],
                daemon=True,
                name="update_light_%s" % ip,
            ).start()
