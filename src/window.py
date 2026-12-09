# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2021 Adi Hezral <hezral@gmail.com>

from typing import final
import gi
gi.require_version('Handy', '1')
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Handy, GLib, Gdk, Gio
import cairo

try:
    gi.require_version('AyatanaAppIndicator3', '0.1')
    from gi.repository import AyatanaAppIndicator3
except (ValueError, ImportError):
    AyatanaAppIndicator3 = None

from datetime import date, datetime
from time import sleep, monotonic

from .custom_widgets import *
from . import utils

from uuid import uuid4
import threading

import logging
logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(asctime)s, %(funcName)s:%(lineno)d: %(message)s")

# pynput key names of the modifier keys. A held modifier is special-cased: it
# stays on screen until its own release instead of expiring on display-timeout.
MODIFIER_KEYS = frozenset((
    "alt", "alt_l", "alt_r", "alt_gr",
    "ctrl", "ctrl_l", "ctrl_r",
    "shift", "shift_l", "shift_r",
    "cmd", "cmd_l", "cmd_r",
    "super", "super_l", "super_r",
    "win", "win_l", "win_r",
    "meta", "meta_l", "meta_r",
))


def classify_key(key):
    """Return (name, shape_type, is_modifier) for a pynput key."""
    try:
        _key = key.char
        shape_type = "square"
    except AttributeError:
        _key = key.name
        shape_type = "rectangle"
    else:
        # temporary workaround for issue https://github.com/moses-palmer/pynput/issues/215
        # AltGr (ISO_Level3_Shift) is reported through .char with this vk.
        if key.vk == 65032:
            _key = "shift"
            shape_type = "rectangle"
    return _key, shape_type, _key in MODIFIER_KEYS


class KeystrokesWindow(Handy.ApplicationWindow):
    __gtype_name__ = 'KeystrokesWindow'

    Handy.init()

    key_listener = None
    mouse_listener = None

    last_key = None
    last_key_id = None
    last_active_app = None

    active_app = None

    key_ids = {}
    key_timeouts = {}
    # (kind, name) -> (key_id, press_time) of a bubble held on screen until
    # its release: kind is "modifier" for a modifier key, "click" for a mouse
    # button. The kind keeps namespaces apart (the left arrow key and the left
    # mouse button are both named "left").
    held_key_ids = {}

    key_press_timestamp = datetime.now()
    key_press_timestamp_old = datetime.now()
    key_press_timestamp_diff = 0
    key_press_timeout = 50
    key_press_count = 0

    timeout_id = 0
    repeated_key = None

    app_startup = True

    mouse_distance = 0

    before_xy = None
    current_xy = None
    mouse_moving = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.app = self.props.application

        self.standby_revealer = self.generate_standby_revealer()
        self.movement_revealer = self.generate_movement_revealer()

        self.key_display = KeyDisplayContainer()

        self.grid = Gtk.Grid()
        self.grid.props.expand = True
        self.grid.attach(self.key_display, 0, 0, 1, 1)
        self.grid.attach(self.standby_revealer, 0, 0, 1, 1)
        self.grid.attach(self.movement_revealer, 0, 0, 1, 1)

        # The OSD is a pure display surface: no header, no controls, no mouse
        # interaction at all. It is drawn from the main window node directly.
        self.add(self.grid)
        self.props.name = "main"

        # One provider, reloaded on every transparency change, and one-time
        # signal connections: setup_ui() is called again by the settings slider.
        self.css_provider = Gtk.CssProvider()
        self.get_style_context().add_provider(self.css_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.connect("configure-event", self.on_configure_event)
        self.connect("map-event", self.on_map_event)
        self.connect("size-allocate", self.on_size_allocate)

        # Session-only pause flag: never written to gsettings, reset at launch.
        self.keys_paused = False
        # The window position is persisted in gsettings (pos-x, pos-y,
        # last-position) instead of being kept in RAM, so it survives a
        # restart. Until the first restore has run, configure events must not
        # record the position: the WM places the window itself when it is
        # mapped, and that placement must not overwrite the remembered one.
        self.position_restore_pending = True
        self.app.gio_settings.connect("changed::hide-when-idle", self.on_hide_when_idle_changed)

        self.setup_ui()
        self.show_all()
        self.set_resizable(False)
        # OSD window: it must never take the focus, otherwise mapping it while
        # the user types steals the keyboard focus from the active window.
        # This also covers hide-when-idle: hiding then re-showing the window
        # between two keys must not move the focus away from the active app.
        # The window stays clickable/focusable=no: i3 can still move it with
        # Mod+drag (the drag does not need the window to own the focus).
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_can_focus(False)
        self.set_keep_above(True)
        self.set_size_request(200, 180)
        self.reposition()
        self.restore_input_region()
        # At startup with hide-when-idle there is nothing to display yet.
        self.sync_visibility()
        # Keep a reference on the instance: an indicator that is not referenced
        # from Python gets collected and silently disappears from the tray.
        self.tray_indicator = self.generate_tray_indicator()
        if self.app.window_manager is not None:
            self.app.window_manager._run(callback=self.on_active_window_changed)
        
        # screen = self.get_screen()
        # display = screen.get_display()
        # display.connect("monitor-added", self.on_n_monitor_changed, "monitor-added")
        # display.connect("monitor-removed", self.on_n_monitor_changed, "monitor-removed")
        # n_monitors = display.get_n_monitors()
        ...

    def setup_ui(self, transparency_value=None):
        if transparency_value is None:
            transparency_value = float(self.app.gio_settings.get_int("display-transparency")/100)

        # Paint the window ourselves and use an RGBA visual, otherwise the alpha
        # of the CSS background is dropped by X and the window stays opaque.
        # set_visual() only works before the window is realized.
        if not self.get_realized():
            screen = self.get_screen()
            if screen.is_composited():
                rgba_visual = screen.get_rgba_visual()
                if rgba_visual is not None:
                    self.set_visual(rgba_visual)
            self.set_app_paintable(True)

        # For a GTK/CSD window the whole window area is painted by the
        # "decoration" node, the window node only covers the content area.
        # Style the decoration so the full surface follows display-transparency,
        # and keep the window node itself transparent to avoid double alpha.
        css = (
            "window#main.background {background-color: transparent;}"
            "window#main decoration {"
            "background-color: rgba(0,0,0," + str(transparency_value) + ");"
            "border-color: transparent;"
            "border-radius: 16px;}"
        )
        self.css_provider.load_from_data(bytes(css.encode()))

        if self.app.gio_settings.get_value("sticky-mode"):
            self.stick()

    def restore_input_region(self):
        """Keep the whole window clickable, so i3 can drag it from anywhere.

        GTK shrinks the X input shape of a CSD window to the inner area, which
        leaves the outer band click-through: a Mod+drag started there would
        move the window underneath instead of the OSD. Combining an input
        region covering the whole window gives its full surface back.
        """
        gdk_window = self.get_window()
        if gdk_window is None:
            # Not realized yet; the map-event handler applies it later.
            return False
        width = gdk_window.get_width()
        height = gdk_window.get_height()
        if width > 0 and height > 0:
            region = cairo.Region(cairo.RectangleInt(0, 0, width, height))
            gdk_window.input_shape_combine_region(region, 0, 0)
        return False

    def on_map_event(self, widget, event):
        # GTK recomputes the window shape when it is (re)mapped, which would
        # clip the input region again.
        GLib.idle_add(self.restore_input_region)
        # Every map goes through the same restore, startup and hide-when-idle
        # re-maps included: geometry is only valid once the window is mapped.
        GLib.idle_add(self.restore_after_resume)
        return False

    def on_size_allocate(self, widget, allocation):
        # Same after every resize.
        GLib.idle_add(self.restore_input_region)

    def generate_standby_revealer(self):
        standby_label = Gtk.Label("•••")
        standby_label.props.name = "standby"
        standby_label.props.expand = True
        standby_label.props.halign = standby_label.props.valign = Gtk.Align.CENTER
        standby_revealer = Gtk.Revealer()
        standby_revealer.props.transition_duration = 0
        standby_revealer.props.transition_type = Gtk.RevealerTransitionType.NONE
        standby_revealer.add(standby_label)
        standby_revealer.set_reveal_child(True)
        return standby_revealer

    def generate_movement_revealer(self):
        label = "x: 0\ny: 0"
        self.movement_label = Gtk.Label()
        self.movement_label.props.name = "movement"
        self.movement_label.props.expand = True
        self.movement_label.props.margin_top = 24
        self.movement_label.props.justify = Gtk.Justification.LEFT
        self.movement_label.props.halign = Gtk.Align.CENTER
        self.movement_label.props.valign = Gtk.Align.CENTER
        self.movement_label.set_label(label)
        movements_image = Gtk.Image().new_from_icon_name(icon_name="movements6", size=Gtk.IconSize.DIALOG)
        movements_image.props.expand = True
        movements_image.props.margin_bottom = 24
        movements_image.props.valign = Gtk.Align.START
        movements_grid = Gtk.Grid()
        movements_grid.props.expand = True
        movements_grid.attach(movements_image, 0, 0, 1, 1)
        movements_grid.attach(self.movement_label, 0, 0, 1, 1)
        movement_revealer = Gtk.Revealer()
        movement_revealer.props.transition_duration = 0
        movement_revealer.props.transition_type = Gtk.RevealerTransitionType.NONE
        movement_revealer.props.name = "movement-revealer"
        movement_revealer.props.expand = True
        movement_revealer.props.halign = Gtk.Align.CENTER
        movement_revealer.props.valign = Gtk.Align.CENTER
        movement_revealer.props.margin_top = 10
        movement_revealer.props.margin_bottom = 10
        movement_revealer.props.margin_left = 15
        movement_revealer.props.margin_right = 15
        movement_revealer.add(movements_grid)
        return movement_revealer

    def generate_tray_indicator(self):
        """StatusNotifierItem living as long as the app, independent of the window."""
        if AyatanaAppIndicator3 is None:
            logging.warning("AyatanaAppIndicator3 is not available, tray icon disabled")
            return None

        indicator = AyatanaAppIndicator3.Indicator.new(
            self.app.app_id,
            "input-keyboard-symbolic",
            AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)

        menu = Gtk.Menu()

        # Session-only pause toggle. Deliberately NOT bound to
        # monitor-key-press: pausing must never touch gsettings, the persistent
        # preference stays under the control of the settings window.
        self.tray_pause_item = Gtk.CheckMenuItem(label="Pause")
        self.tray_pause_item.set_active(False)
        self.tray_pause_item.connect("toggled", self.on_tray_pause_toggled)
        menu.append(self.tray_pause_item)

        settings_item = Gtk.MenuItem(label="Settings")
        # The tray menu is now the only way to open the preferences: the OSD
        # window itself is transparent to all pointer events.
        settings_item.connect("activate", self.on_settings_clicked)
        menu.append(settings_item)

        menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", self.on_tray_quit)
        menu.append(quit_item)

        menu.show_all()
        indicator.set_menu(menu)
        # The menu must stay referenced too.
        self.tray_menu = menu

        # Keep the reference before updating the icon: update_tray_icon() reads
        # self.tray_indicator, which does not exist yet on the caller side.
        self.tray_indicator = indicator
        self.app.gio_settings.connect("changed::monitor-key-press", self.on_tray_monitor_key_press_changed)
        self.update_tray_icon()
        self.update_tray_pause_item()
        return indicator

    def keys_displayed(self):
        """Effective state: persistent preference AND not paused for this session."""
        return self.app.gio_settings.get_boolean("monitor-key-press") and not self.keys_paused

    def idle_hiding(self):
        """Persistent preference: hide the window when nothing is displayed."""
        return self.app.gio_settings.get_boolean("hide-when-idle")

    def has_display_content(self):
        """True when a key, click, scroll or movement should be on screen."""
        if self.key_ids:
            return True
        if self.mouse_moving:
            return True
        return self.movement_revealer.get_reveal_child()

    def show_standby(self):
        """Reveal the standby placeholder, unless hiding when idle is enabled."""
        if self.idle_hiding():
            return
        self.standby_revealer.set_reveal_child(True)

    def sync_key_alignment(self):
        """Centre a lone bubble, keep a group flush right.

        KeyDisplayContainer right-aligns the key grid, which is what keeps the
        right edge of a growing group anchored. A single bubble in that layout
        sits against the OSD corner and looks off centre, so it is centred as
        long as it is alone.
        """
        alignment = Gtk.Align.CENTER if len(self.key_ids) == 1 else Gtk.Align.END
        self.key_display.set_halign(alignment)
        self.key_display.key_grid.set_halign(alignment)

    def remembered_position(self):
        """Persisted window position, or None when there is nothing to restore.

        Ignored with auto-position on: the window is placed by gravity then.
        """
        settings = self.app.gio_settings
        if settings.get_boolean("auto-position"):
            return None
        if not settings.get_boolean("last-position"):
            return None
        return settings.get_int("pos-x"), settings.get_int("pos-y")

    def remember_position(self):
        """Persist the current position when it changed. Never moves the window.

        Nothing reacts to pos-x/pos-y/last-position, so writing them can never
        call reposition() back: no feedback loop with the WM. Writing only on a
        real change keeps the frequent hide-when-idle map/unmap cycles silent.
        """
        if self.position_restore_pending or not self.get_mapped():
            # The window was only mapped by the WM at its own place: the saved
            # position is still the reference until the restore has run.
            return
        x, y = self.get_position()
        settings = self.app.gio_settings
        if settings.get_int("pos-x") == x and settings.get_int("pos-y") == y:
            return
        settings.set_int("pos-x", x)
        settings.set_int("pos-y", y)
        settings.set_boolean("last-position", True)

    def clamp_to_monitor(self, x, y):
        """Keep a restored position on screen.

        The saved coordinates may come from another monitor setup: clamping to
        the monitor under the point avoids restoring the OSD off screen.
        """
        screen = self.get_screen()
        width, height = self.get_size()
        if width <= 1 or height <= 1:
            # Not allocated yet (first map): fall back to the requested size,
            # otherwise the clamp would squash the position to the left edge.
            width, height = self.get_size_request()
        monitor = screen.get_monitor_at_point(x, y)
        geometry = screen.get_monitor_geometry(monitor)
        x = min(max(x, geometry.x), geometry.x + max(geometry.width - width, 0))
        y = min(max(y, geometry.y), geometry.y + max(geometry.height - height, 0))
        return x, y

    def reveal_for_content(self):
        """Map the window again after it was hidden for being idle."""
        if self.keys_paused or self.get_visible():
            return
        # The WM may re-place the window on re-map: block position recording
        # until the restore queued by on_map_event() has put it back.
        self.position_restore_pending = True
        self.show()

    def hide_for_idle(self):
        if not self.get_visible():
            return
        self.remember_position()
        self.position_restore_pending = True
        self.hide()

    def sync_visibility(self):
        """Apply hide-when-idle: show if there is content, hide otherwise."""
        if not self.idle_hiding() or self.keys_paused:
            return
        if self.has_display_content():
            self.standby_revealer.set_reveal_child(False)
            self.reveal_for_content()
        else:
            self.hide_for_idle()

    def on_hide_when_idle_changed(self, settings, key):
        if settings.get_boolean("hide-when-idle"):
            # The standby placeholder must never appear with this option on.
            self.standby_revealer.set_reveal_child(False)
            self.sync_visibility()
        else:
            # Back to the current behaviour: placeholder when nothing to show.
            if not self.has_display_content():
                self.show_standby()
            self.reveal_for_content()

    def update_tray_icon(self, *args):
        indicator = getattr(self, "tray_indicator", None)
        if indicator is None:
            return
        if self.keys_displayed():
            indicator.set_icon_full("input-keyboard-symbolic", "Keystrokes: keys displayed")
        else:
            indicator.set_icon_full("media-playback-pause-symbolic", "Keystrokes: paused")

    def update_tray_pause_item(self, *args):
        item = getattr(self, "tray_pause_item", None)
        if item is None:
            return
        # Avoid re-entering on_tray_pause_toggled while syncing the widget.
        item.handler_block_by_func(self.on_tray_pause_toggled)
        item.set_active(self.keys_paused)
        item.handler_unblock_by_func(self.on_tray_pause_toggled)

    def set_paused(self, paused):
        """Apply the session pause: hide/show the display window, then sync icon."""
        self.keys_paused = bool(paused)
        self.update_tray_pause_item()

        if self.keys_paused:
            # Remember where the window was so the resume puts it back there
            # even with auto-position off (the WM may re-place a re-mapped
            # floating window).
            self.remember_position()
            self.position_restore_pending = True
            # The display window must actually leave the screen, the tray item
            # and the settings dialog are independent of it.
            self.hide()
        elif not (self.idle_hiding() and not self.has_display_content()):
            # With hide-when-idle, resuming with nothing to display keeps the
            # window hidden.
            self.show()

        self.update_tray_icon()

    def restore_after_resume(self):
        """Single restore path: startup, pause/resume and hide-when-idle.

        Runs once the window is mapped, the only moment its geometry is valid.
        With auto-position on the window is placed by gravity; otherwise it
        goes back to the persisted position.
        """
        self.reposition()
        position = self.remembered_position()
        if position is not None:
            self.move(*self.clamp_to_monitor(*position))
        # From now on configure events may record the position again.
        self.position_restore_pending = False
        return False

    def on_tray_pause_toggled(self, item):
        self.set_paused(item.get_active())

    def on_tray_monitor_key_press_changed(self, settings, key):
        self.update_tray_icon()

    def on_tray_quit(self, *args):
        settings_dialog = getattr(self, "settings_dialog", None)
        if settings_dialog is not None:
            settings_dialog.destroy()

        indicator = getattr(self, "tray_indicator", None)
        if indicator is not None:
            # Unregister the StatusNotifierItem explicitly, the app is leaving.
            indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.PASSIVE)

        self.destroy()
        self.app.quit()

    def generate_settings_dialog(self, *args):

        self.settings_grid = Settings(gtk_application=self.app)

        self.settings_dialog = CustomDialog(
            dialog_parent_widget=self,
            dialog_title="Keystrokes Settings",
            dialog_content_widget=self.settings_grid,
            action_button_label=None,
            action_button_name=None,
            action_callback=None,
            action_type=None,
            size=[400, 300],
            data=None
        )

        self.settings_dialog.header.props.show_close_button = True

    def reposition(self, *args):

        # defaults
        a, b, c, d = 0, 1, 1, 2
        align = Gtk.Align.END

        # clear key_info_grid
        # for i in range(4):
        #     self.key_info_grid.remove_column(0)

        if self.app.gio_settings.get_value("auto-position"):

            gravity = Gdk.Gravity(self.app.gio_settings.get_int("screen-position"))

            window_width, window_height = self.get_size()
            root_x, root_y = self.get_position()
            
            screen = self.get_screen()
            screen_width = screen.width()
            screen_height = screen.height()
            # logging.info("screen:{0}".format((screen_width, screen_height)))

            display = screen.get_display()
            n_monitors = display.get_n_monitors()
            # logging.info("n_monitors:{0}".format(n_monitors))

            monitor = screen.get_monitor_at_window(self.get_window())
            # logging.info("get_monitor_at_window:{0}".format(monitor))
            
            monitor_geometry = screen.get_monitor_geometry(monitor)
            # logging.info("get_monitor_at_window:{0}".format((monitor_geometry.x, monitor_geometry.y, monitor_geometry.width, monitor_geometry.height)))

            work_area = screen.get_monitor_workarea(monitor)
            # logging.info("work_area:{0}".format((work_area.x, work_area.y, work_area.width, work_area.height)))

            offset_x = monitor_geometry.height - work_area.height
            offset_y = (screen_height-work_area.height)-work_area.y
            # logging.info("offset:{0}".format((offset_x, offset_y)))

            monitor = screen.get_primary_monitor()
            # logging.info("get_primary_monitor:{0}".format(monitor))

            monitor_geometry = screen.get_monitor_geometry(monitor)
            # logging.info("get_monitor_at_window:{0}".format((monitor_geometry.x, monitor_geometry.y, monitor_geometry.width, monitor_geometry.height)))

            work_area = screen.get_monitor_workarea(monitor)
            # logging.info("work_area:{0}".format((work_area.x, work_area.y, work_area.width, work_area.height)))

            offset_y = monitor_geometry.height - work_area.height
            offset_x = (screen_height-work_area.height)-work_area.y
            # logging.info("offset:{0}".format((offset_x, offset_y)))

            safe_area_width = screen_width - (screen_height - work_area.height - work_area.y) * 2
            # logging.info("safe_area:{}, window_width:{}".format(safe_area_width,window_width))

            # defaults
            # x, y = screen_width-window_width-(screen_height-work_area.height)+work_area.y, screen_height-window_height

            self.set_position(Gtk.WindowPosition.NONE)

            if gravity.value_name == "GDK_GRAVITY_NORTH_WEST":
                x, y = (screen_height-work_area.height)-work_area.y, (screen_height-work_area.height)
                a, b, c, d = 2, 1, 1, 0
                align = Gtk.Align.START
            elif gravity.value_name =="GDK_GRAVITY_NORTH":
                x, y = (screen_width/2)-(window_width/2), (screen_height-work_area.height)
                align = Gtk.Align.CENTER
            elif gravity.value_name == "GDK_GRAVITY_NORTH_EAST":
                x, y = screen_width-window_width-(screen_height-work_area.height)+work_area.y, (screen_height-work_area.height)
                align = Gtk.Align.END
            elif gravity.value_name == "GDK_GRAVITY_EAST":
                x, y = screen_width-window_width-(screen_height-work_area.height)+work_area.y, (screen_height/2)-(window_height/2)
                align = Gtk.Align.END
            elif gravity.value_name == "GDK_GRAVITY_SOUTH_EAST":
                x, y = screen_width-window_width-(screen_height-work_area.height)+work_area.y, screen_height-window_height
                align = Gtk.Align.END
            elif gravity.value_name == "GDK_GRAVITY_SOUTH":
                x, y = (screen_width/2)-(window_width/2), screen_height-window_height
                align = Gtk.Align.CENTER
            elif gravity.value_name == "GDK_GRAVITY_SOUTH_WEST":
                x, y = (screen_height-work_area.height)-work_area.y, screen_height-window_height
                a, b, c, d = 2, 1, 1, 0
                align = Gtk.Align.START
            elif gravity.value_name == "GDK_GRAVITY_WEST":
                x, y = (screen_height-work_area.height)-work_area.y, (screen_height/2)-(window_height/2)
                a, b, c, d = 2, 1, 1, 0
                align = Gtk.Align.START
            elif gravity.value_name == "GDK_GRAVITY_CENTER":
                x, y = (screen_width/2)-(window_width/2), (screen_height/2)-(window_height/2)
                align = Gtk.Align.CENTER
            else:
                pass

            x, y = int(x), int(y)
            # logging.info("move:{0}".format((x,y)))
            self.move(x, y)
            # gdk_window.move(x, y)

        else:
            if self.app.gio_settings.get_string("current-position") in ["upper-left", "lower-left"] :
                a, b, c, d = 2, 1, 1, 0
                align = Gtk.Align.START
                gravity = Gdk.Gravity.NORTH_WEST
            elif self.app.gio_settings.get_string("current-position") in ["upper-right", "lower-right"] :
                a, b, c, d = 0, 1, 1, 2
                align = Gtk.Align.END
                gravity = Gdk.Gravity.NORTH_EAST

        self.set_gravity(gravity)
        # self.key_info_grid.props.halign = align
        # self.key_info_grid.attach(self.movement_revealer, a, 0, 1, 1)
        # self.key_info_grid.attach(self.key_press_revealer, b, 0, 1, 1)
        # self.key_info_grid.attach(self.key_release_revealer, c, 0, 1, 1)
        # self.key_info_grid.attach(self.active_app_image, d, 0, 1, 1)
        ...

    def on_n_monitor_changed(self, display, monitor, event_type):
        logging.info((event_type, monitor))

    def on_configure_event(self, widget, event):
        position = ""

        # Persist the position as soon as it changes (user drag, WM move,
        # gravity placement). Never turn this into a reposition() call: that
        # would fight the WM over the position.
        self.remember_position()

        root_x, root_y = self.get_position()

        screen = self.get_screen()

        display = screen.get_display()
        n_monitors = display.get_n_monitors()

        monitor = screen.get_monitor_at_window(self.get_window())
        monitor = screen.get_primary_monitor()

        monitor_geometry = screen.get_monitor_geometry(monitor)

        work_area = screen.get_monitor_workarea(monitor)

        if root_x >= 0 and root_x <= monitor_geometry.width/2 and root_y >= 0 and root_y <= monitor_geometry.height/2:
            position = "upper-left"
        elif root_x >= monitor_geometry.width/2 and root_y >= 0 and root_y <= monitor_geometry.height/2:
            position = "upper-right"
        elif root_x >= 0 and root_x <= monitor_geometry.width/2 and root_y >= monitor_geometry.height/2:
            position = "lower-left"
        elif root_x >= monitor_geometry.width/2 and root_y >= monitor_geometry.height/2:
            position = "lower-right"

        if position not in self.app.gio_settings.get_string("current-position"):
            self.app.gio_settings.set_string("current-position", position)
            self.reposition()
            ...

    def is_own_app(self, app_name):
        """True when app_name is this application (the OSD itself)."""
        if not app_name:
            return False
        return self.app.app_id.split(".")[-1].lower() in app_name.lower()

    def on_active_window_changed(self, window_id):

        app_data = self.app.utils.get_app_by_window_id(window_id)

        if app_data is not None and len(app_data) != 0:
            app_name = app_data[0]
            # focus_follows_mouse makes i3 report the OSD itself as the active
            # window as soon as the pointer hovers it, without moving the X
            # focus. That is not a real app switch: keep the last foreign app
            # instead, otherwise on_event() would stop displaying keys every
            # time the pointer crosses the OSD.
            if not self.is_own_app(app_name):
                self.active_app = app_name

        self.app_startup = False

    def on_settings_clicked(self, item):
        """Reached from the tray menu item only (the OSD has no gear button)."""
        self.generate_settings_dialog()

    def on_screen_changed(self, widget, previous_screen):
        logging.info(previous_screen)
        self.reposition()
        ...
      
    def on_event(self):
        GLib.idle_add(self.reposition, None)
        if self.active_app is None:
            return False
        if self.is_own_app(self.active_app):
            return False
        else:
            return True
        
    def on_key_event(self, key, event):
        if self.on_event():
            self.key_press_timestamp = datetime.now()
            key_type = "keyboard"

            key, shape_type, is_modifier = classify_key(key)

            # if key == self.last_key:
            #     self.repeat_key_counter += 1

            data = {(key, key_type, shape_type, event, self.active_app, "modifier" if is_modifier else None)}
            self.queue_to_display(data)

            # self.last_key = key
            ...
    
    def on_key_press(self, key):
        if self.keys_displayed():
            self.on_key_event(key, "pressed")

    def on_key_release(self, key):
        # Runs on the pynput listener thread: only idle_add touches GTK.
        key_name, _, is_modifier = classify_key(key)
        if is_modifier:
            # A held modifier always leaves the screen when released, whatever
            # monitor-key-release says: that preference only decides whether
            # release events of regular keys are displayed. Queue it even when
            # no bubble is registered yet: the matching press may still be
            # waiting in the main loop, and idle sources run in the order they
            # were added, so add_key() always runs first.
            GLib.idle_add(self.release_held, ("modifier", key_name))
        if self.app.gio_settings.get_value("monitor-key-release"):
            self.on_key_event(key, "released")

    def release_held(self, held_id):
        """Remove the bubble of a modifier key or mouse button just released."""
        entry = self.held_key_ids.pop(held_id, None)
        if entry is None:
            return False
        key_id, press_time = entry

        if held_id[0] == "modifier":
            # A modifier leaves the screen as soon as it comes back up.
            self.remove_key(key_id)
            return False

        # Mouse button: a quick click must still be readable, so keep the
        # bubble until display-timeout has elapsed since its press. A button
        # held longer than that is removed right away.
        elapsed_ms = int((monotonic() - press_time) * 1000)
        remaining_ms = self.app.gio_settings.get_int("display-timeout") - elapsed_ms
        if remaining_ms <= 0:
            self.remove_key(key_id)
        else:
            self.key_timeouts[key_id] = GLib.timeout_add(remaining_ms, self.remove_key, key_id)
        return False

    def on_mouse_move(self, x=0, y=0):

        @utils.run_async
        def queue_movement_revealer_remove():
            while self.mouse_moving:
                if self.before_xy == self.current_xy:
                    sleep(1)
                    self.mouse_moving = False
                    self.movement_revealer.set_reveal_child(False)
                    sleep(0.25)
                    self.movement_revealer.set_reveal_child(False)
                    if not self.key_ids:
                        GLib.idle_add(self.show_standby)

                    self.grid.remove(self.movement_revealer)
                    GLib.idle_add(self.sync_visibility)

                    break
                self.before_xy = self.current_xy
        
        def update_movement(data):
            self.before_xy = self.current_xy
            self.current_xy = data
            self.new_x, self.new_y = data
            self.movement_label.props.label = "x: {0}\ny: {1}".format(self.new_x, self.new_y)
            
        if self.app.gio_settings.get_value("monitor-movements"):

            if not self.key_ids:
                self.movement_revealer.set_reveal_child(True)
                self.standby_revealer.set_reveal_child(False)
            else:
                self.movement_revealer.set_reveal_child(False)

            GLib.idle_add(update_movement, (x, y))
            # Never touch GTK from this listener thread.
            GLib.idle_add(self.reveal_for_content)

    def on_mouse_click(self, x, y, button, pressed):
        # Runs on the pynput listener thread: only idle_add touches GTK.
        key = getattr(button, "name", None)
        if key is None:
            return

        if not pressed:
            # A held button always leaves the screen when released, whatever
            # monitor-clicks says: that preference only decides whether presses
            # are displayed. Queue it even when no bubble is registered yet:
            # idle sources run in the order they were added, so the press is
            # always handled first.
            GLib.idle_add(self.release_held, ("click", key))
            return

        if self.app.gio_settings.get_value("monitor-clicks"):
            if self.on_event():
                self.key_press_timestamp = datetime.now()
                key_type = "mouse"
                shape_type = "square"
                data = {(key, key_type, shape_type, "clicked", self.active_app, "click")}
                self.queue_to_display(data)

    def on_mouse_scroll(self, x, y, dx, dy):
        if self.app.gio_settings.get_value("monitor-scrolls"):
            if self.on_event():
                key_type = "mouse"
                try:
                    if dy < 0:
                        key = "scrolldown"
                    elif dy > 0:
                        key = "scrollup"
                    elif dx < 0:
                        key = "scrollleft"
                    elif dx > 0:
                        key = "scrollright"
                    shape_type= "square"
                    
                    data = {(key, key_type, shape_type, "scroll", self.active_app, None)}
                    self.queue_to_display(data)
                except AttributeError:
                    pass

    def add_key(self, key, key_type, shape_type, event, active_app, hold_kind=None):

        # A modifier repeats its press event while it stays down: keep the
        # single bubble and never touch the repeat counter.
        # Only the known held kinds count: anything else is a normal event that
        # keeps the display-timeout (a truthy/falsy mix-up here once left
        # scrolls on screen forever).
        held_id = (hold_kind, key) if hold_kind in ("modifier", "click") else None
        if hold_kind == "modifier" and held_id in self.held_key_ids:
            return False

        if hold_kind != "modifier" and self.app.gio_settings.get_value("monitor-repeatkeys") and key == self.last_key and self.last_key_id in self.key_ids:
            container = self.key_ids[self.last_key_id]
            container.repeat_key_counter += 1
            container.counter.set_text(str(container.repeat_key_counter))
            container.counter.set_visible(True)
            if held_id is not None:
                # The same bubble is pressed again: drop its pending timeout
                # so it stays on screen while the button is held.
                self.cancel_key_timeout(self.last_key_id)
                self.held_key_ids[held_id] = (self.last_key_id, monotonic())
            else:
                self.restart_key_timeout(self.last_key_id)
            return False

        if shape_type == "square":
            if key_type == "mouse":
                widget = MouseContainer(key, key_type, event)
            else:
                widget = KeySquareContainer(key, key_type, event)
        else:
            widget = KeyRectangleContainer(key, key_type, event)

        key_id = uuid4().hex
        container = ContainerRevealer(key, widget, key_id, event, active_app)

        self.key_display.key_grid.add(container)
        container.show_all()
        container.counter.set_visible(False)

        self.key_ids[key_id] = container
        self.sync_key_alignment()

        self.last_key = key
        self.last_key_id = key_id
        self.last_active_app = active_app

        if held_id is not None:
            # Held key or button: no timeout at all, the bubble is only removed
            # by release_held() when it comes back up.
            self.held_key_ids[held_id] = (key_id, monotonic())
        else:
            self.restart_key_timeout(key_id)
        # Re-show the window from the main loop: hide-when-idle may have
        # unmapped it while this key was queued.
        self.sync_visibility()
        return False

    def cancel_key_timeout(self, key_id):
        old_source = self.key_timeouts.pop(key_id, None)
        if old_source is not None:
            GLib.source_remove(old_source)

    def restart_key_timeout(self, key_id):
        self.cancel_key_timeout(key_id)
        self.key_timeouts[key_id] = GLib.timeout_add(
            self.app.gio_settings.get_int("display-timeout"), self.remove_key, key_id
        )

    def remove_key(self, key_id):
        self.key_timeouts.pop(key_id, None)

        for held_id, held_entry in list(self.held_key_ids.items()):
            if held_entry[0] == key_id:
                del self.held_key_ids[held_id]

        container = self.key_ids.pop(key_id, None)
        if container is not None:
            container.destroy()

        self.sync_key_alignment()

        if key_id == self.last_key_id:
            self.last_key = None
            self.last_key_id = None

        if not self.key_ids:
            self.show_standby()
            self.reposition()
            self.sync_visibility()

        return False

    def queue_to_display(self, data):
        '''
        data = {(key, key_type, shape_type, event, self.active_app, hold_kind)}
        receive parameters as set to make the values immutable

        then convert it back into list and individual variables
        key, key_type, shape_type, event, active_app, hold_kind = list(data)[0]
        '''

        key, key_type, shape_type, event, active_app, hold_kind = list(data)[0]

        # While paused nothing is displayed at all, whatever the event type.
        if self.keys_paused:
            return

        if (event == "pressed" and self.app.gio_settings.get_value("monitor-key-press")) or (event == "clicked" and self.app.gio_settings.get_value("monitor-clicks")) or (event == "scroll" and self.app.gio_settings.get_value("monitor-scrolls")):
            GLib.idle_add(self.standby_revealer.set_reveal_child, False)
            GLib.idle_add(self.movement_revealer.set_reveal_child, False)
            GLib.idle_add(self.add_key, key, key_type, shape_type, event, active_app, hold_kind)

    def get_safe_area(self):
        window_width, window_height = self.get_size()
        root_x, root_y = self.get_position()

        screen = self.get_screen()
        screen_width = screen.width()
        screen_height = screen.height()
        # logging.info("screen:{0}".format((screen_width, screen_height)))

        display = screen.get_display()
        n_monitors = display.get_n_monitors()
        # logging.info("n_monitors:{0}".format(n_monitors))

        monitor = screen.get_monitor_at_window(self.get_window())
        # logging.info("get_monitor_at_window:{0}".format(monitor))

        monitor_geometry = screen.get_monitor_geometry(monitor)
        # logging.info("get_monitor_at_window:{0}".format((monitor_geometry.x, monitor_geometry.y, monitor_geometry.width, monitor_geometry.height)))

        work_area = screen.get_monitor_workarea(monitor)
        # logging.info("work_area:{0}".format((work_area.x, work_area.y, work_area.width, work_area.height)))

        offset_x = monitor_geometry.height - work_area.height
        offset_y = (screen_height-work_area.height)-work_area.y
        # logging.info("offset:{0}".format((offset_x, offset_y)))

        monitor = screen.get_primary_monitor()
        # logging.info("get_primary_monitor:{0}".format(monitor))

        monitor_geometry = screen.get_monitor_geometry(monitor)
        # logging.info("get_monitor_at_window:{0}".format((monitor_geometry.x, monitor_geometry.y, monitor_geometry.width, monitor_geometry.height)))

        work_area = screen.get_monitor_workarea(monitor)
        # logging.info("work_area:{0}".format((work_area.x, work_area.y, work_area.width, work_area.height)))

        offset_y = monitor_geometry.height - work_area.height
        offset_x = (screen_height-work_area.height)-work_area.y
        # logging.info("offset:{0}".format((offset_x, offset_y)))

        safe_area_width = screen_width - (screen_height - work_area.height - work_area.y) * 2
        # logging.info("safe_area:{}, window_width:{}".format(safe_area_width,window_width))

        return safe_area_width, window_width