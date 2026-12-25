#!/usr/bin/env python3
"""
macOS Dynamic Island–style floating pill HUD for Clipboard TTS.
Uses GTK 4 + gtk4-layer-shell (Wayland Overlay Layer) + Cairo/PangoCairo.
Reads JSON commands on stdin and emits JSON events on stdout.
Never steals keyboard focus (KeyboardMode.NONE).
"""

import ctypes
import json
import math
import os
import sys
import threading
import time

# Must be loaded BEFORE libwayland-client / GTK initialization.
try:
    ctypes.CDLL("libgtk4-layer-shell.so.0", mode=ctypes.RTLD_GLOBAL)
except OSError:
    pass

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
try:
    gi.require_version("Gtk4LayerShell", "1.0")
    from gi.repository import Gtk4LayerShell
    HAS_LAYER_SHELL = True
except (ValueError, ImportError):
    HAS_LAYER_SHELL = False

from gi.repository import Gdk, GLib, Gtk, Pango, PangoCairo


# Canvas dimensions (includes generous margin for soft ambient shadow & slide)
CANVAS_W = 740
CANVAS_H = 112
PILL_H = 48
BASE_TOP_Y = 20  # resting Y inside canvas (room for shadow + spring overshoot)
MIN_PILL_W = 450
MAX_PILL_W = 680


def _clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else (hi if v > hi else v)


def _ease_out_cubic(t):
    t = _clamp(t)
    return 1.0 - (1.0 - t) ** 3


def _ease_in_cubic(t):
    t = _clamp(t)
    return t ** 3


def _ease_out_back(t, overshoot=1.35):
    t = _clamp(t)
    c1 = overshoot
    c3 = c1 + 1.0
    return 1.0 + c3 * ((t - 1.0) ** 3) + c1 * ((t - 1.0) ** 2)


def _lerp(a, b, t):
    return a + (b - a) * t


def _lerp_rgb(c1, c2, t):
    return (
        _lerp(c1[0], c2[0], t),
        _lerp(c1[1], c2[1], t),
        _lerp(c1[2], c2[2], t),
    )


def _rounded_rect(cr, x, y, w, h, r):
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def _emit_event(event_name, **extra):
    payload = {"event": event_name}
    payload.update(extra)
    try:
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


# Apple-inspired semantic colors (0..1 RGB)
STATE_COLORS = {
    "synthesizing": (1.0, 0.78, 0.25),   # warm amber-gold
    "speaking": (0.39, 0.82, 1.0),       # crisp sky cyan
    "paused": (1.0, 0.62, 0.22),         # soft peach-orange
    "toast": (0.48, 0.76, 1.0),          # cool sky blue
    "warning": (1.0, 0.68, 0.26),        # warm amber warning
    "error": (1.0, 0.41, 0.38),          # soft coral red
}

SPEAK_SECONDARY = (0.28, 0.90, 0.62)     # emerald gradient accent


def _clean_snippet(text, max_chars=46):
    s = " ".join((text or "").replace("\r", " ").replace("\n", " ").split())
    if len(s) > max_chars:
        s = s[: max_chars - 1].rstrip() + "…"
    return s


def _make_font_desc(size_pt, weight=Pango.Weight.MEDIUM):
    desc = Pango.FontDescription()
    desc.set_family("Adwaita Sans, Cantarell, Noto Sans, Sans")
    desc.set_weight(weight)
    desc.set_absolute_size(size_pt * Pango.SCALE)
    return desc


class DynamicIslandTTS:
    def __init__(self, app):
        self.app = app
        self.win = Gtk.ApplicationWindow(application=app)
        self.win.set_title("Clipboard TTS HUD")
        self.win.set_decorated(False)
        self.win.set_resizable(False)
        self.win.set_focusable(False)
        self.win.set_default_size(CANVAS_W, CANVAS_H)

        # Transparent window background via CSS
        css = Gtk.CssProvider()
        css.load_from_data(b"""
            window, window.background {
                background: transparent;
                background-color: transparent;
                box-shadow: none;
                border: none;
            }
        """)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        # Configure Wayland Layer Shell (top-center overlay, never steals focus)
        if HAS_LAYER_SHELL and Gtk4LayerShell.is_supported():
            Gtk4LayerShell.init_for_window(self.win)
            Gtk4LayerShell.set_namespace(self.win, "clipboard-tts-hud")
            Gtk4LayerShell.set_layer(self.win, Gtk4LayerShell.Layer.OVERLAY)
            Gtk4LayerShell.set_anchor(self.win, Gtk4LayerShell.Edge.TOP, True)
            # Leaving LEFT & RIGHT unanchored centers the overlay horizontally
            Gtk4LayerShell.set_margin(self.win, Gtk4LayerShell.Edge.TOP, 0)
            Gtk4LayerShell.set_exclusive_zone(self.win, -1)
            Gtk4LayerShell.set_keyboard_mode(self.win, Gtk4LayerShell.KeyboardMode.NONE)

        self.area = Gtk.DrawingArea()
        self.area.set_content_width(CANVAS_W)
        self.area.set_content_height(CANVAS_H)
        self.area.set_draw_func(self._on_draw)
        self.win.set_child(self.area)

        # Mouse hover & click handling
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.area.add_controller(motion)

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("pressed", self._on_click)
        self.area.add_controller(click)

        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._on_scroll)
        self.area.add_controller(scroll)

        # Animation & state variables
        self.state = "idle"
        self.text = ""
        self.index = 0
        self.total = 0
        self.speed = 1.0
        self.rate = 0
        self.toast_kind = "info"
        self.visible = False
        self.closing = False

        self.show_start = 0.0
        self.hide_start = 0.0
        self.state_start = 0.0
        self.last_frame = 0.0
        self.phase = 0.0

        self.cur_w = 460.0
        self.target_w = 460.0
        self.cur_color = STATE_COLORS["speaking"]
        self.target_color = STATE_COLORS["speaking"]
        self.cur_alpha = 0.0
        self.cur_y = BASE_TOP_Y - 28.0
        self.wave_amp = 0.0  # smoothly ramps between 0 (paused) and 1 (speaking)

        self.hover_btn = None
        self.hover_t = {
            "prev": 0.0,
            "play_pause": 0.0,
            "next": 0.0,
            "speed_down": 0.0,
            "speed_up": 0.0,
            "stop": 0.0,
        }
        self.hover_pill = False
        self.btn_rects = {}  # name -> (x, y, w, h) in canvas coordinates
        self.speed_rect = None
        self.pill_rect = (0, 0, 0, 0)
        self._last_region = None
        self._pointer_x = 0.0
        self._pointer_y = 0.0

        self.hide_timer_id = None
        self.tick_id = None

        # Pre-built font descriptions
        self.font_main = _make_font_desc(13.0, Pango.Weight.SEMIBOLD)
        self.font_sub = _make_font_desc(12.2, Pango.Weight.MEDIUM)
        self.font_badge = _make_font_desc(10.0, Pango.Weight.BOLD)
        self.font_btn = _make_font_desc(10.8, Pango.Weight.SEMIBOLD)
        self.font_speed = _make_font_desc(10.5, Pango.Weight.BOLD)

        # Measure helper context
        self._dummy_surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
        self._dummy_cr = cairo.Context(self._dummy_surface)

    def _measure_text(self, text, font_desc):
        layout = PangoCairo.create_layout(self._dummy_cr)
        layout.set_font_description(font_desc)
        layout.set_text(text, -1)
        w, h = layout.get_pixel_size()
        return w, h

    def _controls_cluster_width(self):
        # prev(26) + gap(2) + play_pause(28) + gap(2) + next(26) + gap(6) + speed(76) + gap(6) + stop(28)
        return 200.0

    def _compute_target_width(self):
        ctrl_w = self._controls_cluster_width()
        if self.state == "synthesizing":
            tw, _ = self._measure_text("Preparing voice…", self.font_main)
            badge_w = 0.0
            if self.total > 1:
                bw, _ = self._measure_text(f"{self.index + 1}/{self.total}", self.font_badge)
                badge_w = bw + 18.0
            return max(MIN_PILL_W, min(MAX_PILL_W, 48 + badge_w + tw + 14 + ctrl_w + 12))
        elif self.state == "speaking":
            snippet = _clean_snippet(self.text, 44) or "Speaking…"
            tw, _ = self._measure_text(snippet, self.font_sub)
            badge_w = 0.0
            if self.total > 1:
                bw, _ = self._measure_text(f"{self.index + 1}/{self.total}", self.font_badge)
                badge_w = bw + 18.0
            return max(MIN_PILL_W, min(MAX_PILL_W, 60 + badge_w + tw + 14 + ctrl_w + 12))
        elif self.state == "paused":
            snippet = _clean_snippet(self.text, 34)
            bw, _ = self._measure_text("Paused", self.font_badge)
            tw, _ = self._measure_text(snippet, self.font_sub)
            cnt_w = 0.0
            if self.total > 1:
                cw, _ = self._measure_text(f"{self.index + 1}/{self.total}", self.font_badge)
                cnt_w = cw + 16.0
            content = (bw + 14) + cnt_w + (8 + tw if snippet else 0)
            return max(MIN_PILL_W, min(MAX_PILL_W, 46 + content + 14 + ctrl_w + 12))
        else:  # toast
            msg = _clean_snippet(self.text, 60)
            tw, _ = self._measure_text(msg, self.font_main)
            return max(230.0, min(MAX_PILL_W, 48 + tw + 24))

    def _cancel_hide_timer(self):
        if self.hide_timer_id is not None:
            GLib.source_remove(self.hide_timer_id)
            self.hide_timer_id = None

    def _ensure_ticking(self):
        if self.tick_id is None:
            self.last_frame = time.monotonic()
            self.tick_id = self.area.add_tick_callback(self._on_tick)

    def _stop_ticking(self):
        if self.tick_id is not None:
            self.area.remove_tick_callback(self.tick_id)
            self.tick_id = None

    def _update_input_region(self, x, y, w, h):
        rx = int(max(0, math.floor(x)))
        ry = int(max(0, math.floor(y)))
        rw = int(max(0, math.ceil(w)))
        rh = int(max(0, math.ceil(h)))
        sig = (rx, ry, rw, rh)
        if sig == self._last_region:
            return
        self._last_region = sig
        native = self.win.get_native()
        if not native:
            return
        surface = native.get_surface()
        if not surface:
            return
        try:
            region = cairo.Region(cairo.RectangleInt(rx, ry, rw, rh))
            surface.set_input_region(region)
        except Exception:
            pass

    def _hit_button(self, x, y, pad=1):
        for name, rect in self.btn_rects.items():
            bx, by, bw, bh = rect
            if bx - pad <= x <= bx + bw + pad and by - pad <= y <= by + bh + pad:
                return name
        return None

    def _on_motion(self, _ctrl, x, y):
        self._pointer_x = x
        self._pointer_y = y
        self.hover_pill = (
            self.pill_rect[0] <= x <= self.pill_rect[0] + self.pill_rect[2]
            and self.pill_rect[1] <= y <= self.pill_rect[1] + self.pill_rect[3]
        )
        self.hover_btn = self._hit_button(x, y, pad=0)

        if self.hover_pill:
            self.area.set_cursor_from_name("pointer")
        else:
            self.area.set_cursor_from_name("default")

    def _on_leave(self, _ctrl):
        self.hover_pill = False
        self.hover_btn = None
        self.area.set_cursor_from_name("default")

    def _on_scroll(self, _ctrl, _dx, dy):
        if self.closing or not self.visible or self.state == "toast":
            return False
        if not self.hover_pill:
            return False
        # Scrolling up speeds up (+5%), scrolling down slows down (-5%).
        delta = 5 if dy < 0 else (-5 if dy > 0 else 0)
        if delta:
            _emit_event("speed_delta", delta=delta)
            return True
        return False

    def _on_click(self, _gesture, _n_press, x, y):
        if self.closing or not self.visible:
            return
        hit = self._hit_button(x, y, pad=2)
        if hit == "stop":
            _emit_event("stop")
            return
        elif hit == "prev":
            if self.total >= 1:
                _emit_event("prev")
            return
        elif hit == "next":
            if self.total > 0 and self.index < self.total - 1:
                _emit_event("next")
            return
        elif hit == "play_pause":
            _emit_event("toggle_pause")
            return
        elif hit == "speed_down":
            _emit_event("speed_delta", delta=-10)
            return
        elif hit == "speed_up":
            _emit_event("speed_delta", delta=10)
            return
        if (
            self.pill_rect[0] <= x <= self.pill_rect[0] + self.pill_rect[2]
            and self.pill_rect[1] <= y <= self.pill_rect[1] + self.pill_rect[3]
        ):
            _emit_event("click")

    def show_state(self, state, text="", icon="", index=0, total=0, speed=1.0, rate=0):
        self._cancel_hide_timer()
        now = time.monotonic()

        self.state = state
        self.text = text or ""
        self.index = max(0, int(index))
        self.total = max(0, int(total))
        self.speed = float(speed) if speed else 1.0
        self.rate = int(rate)
        self.state_start = now

        if state == "toast":
            if icon and any(ch in icon for ch in ("⚠", "!")):
                self.toast_kind = "warning"
                self.target_color = STATE_COLORS["warning"]
            elif icon and any(ch in icon for ch in ("✖", "❌")):
                self.toast_kind = "error"
                self.target_color = STATE_COLORS["error"]
            else:
                self.toast_kind = "info"
                self.target_color = STATE_COLORS["toast"]
        else:
            self.target_color = STATE_COLORS.get(state, STATE_COLORS["speaking"])

        new_w = self._compute_target_width()
        self.target_w = new_w

        if not self.visible or self.closing:
            was_closed = not self.visible
            self.visible = True
            self.closing = False
            self.show_start = now
            if was_closed:
                self.cur_w = max(MIN_PILL_W * 0.85, new_w * 0.88)
                self.cur_color = self.target_color
                self.cur_alpha = 0.0
                self.cur_y = BASE_TOP_Y - 26.0
                self.wave_amp = 1.0 if state == "speaking" else 0.0
            self.win.set_visible(True)
            self.win.present()
        self._ensure_ticking()
        self.area.queue_draw()

    def show_toast(self, message, icon="", duration_ms=2500):
        self.show_state("toast", text=message, icon=icon)
        self._cancel_hide_timer()
        self.hide_timer_id = GLib.timeout_add(
            max(600, int(duration_ms)),
            self._auto_hide_cb,
        )

    def _auto_hide_cb(self):
        self.hide_timer_id = None
        self.hide()
        return False

    def hide(self):
        self._cancel_hide_timer()
        if not self.visible or self.closing:
            return
        self.closing = True
        self.hide_start = time.monotonic()
        self.hover_btn = None
        self.hover_pill = False
        self._ensure_ticking()

    def _on_tick(self, _widget, _frame_clock):
        now = time.monotonic()
        dt = min(0.05, max(0.001, now - self.last_frame))
        self.last_frame = now
        self.phase += dt

        # Smooth spring morph of width & accent color
        w_rate = 1.0 - math.exp(-dt * 14.0)
        c_rate = 1.0 - math.exp(-dt * 10.0)
        self.cur_w = _lerp(self.cur_w, self.target_w, w_rate)
        self.cur_color = _lerp_rgb(self.cur_color, self.target_color, c_rate)

        # Hover transitions for all buttons
        h_rate = 1.0 - math.exp(-dt * 18.0)
        for name in self.hover_t:
            target = 1.0 if self.hover_btn == name else 0.0
            self.hover_t[name] = _lerp(self.hover_t[name], target, h_rate)

        # Wave amplitude target
        amp_target = 1.0 if self.state == "speaking" else 0.0
        self.wave_amp = _lerp(self.wave_amp, amp_target, 1.0 - math.exp(-dt * 9.0))

        if self.closing:
            t = _clamp((now - self.hide_start) / 0.20)
            ease = _ease_in_cubic(t)
            self.cur_alpha = 1.0 - ease
            self.cur_y = _lerp(BASE_TOP_Y, BASE_TOP_Y - 22.0, ease)
            self.cur_w = _lerp(self.cur_w, self.target_w * 0.90, dt * 8.0)
            if t >= 1.0:
                self.visible = False
                self.closing = False
                self.cur_alpha = 0.0
                self.win.set_visible(False)
                self._stop_ticking()
                return False
        else:
            t = _clamp((now - self.show_start) / 0.28)
            self.cur_alpha = _ease_out_cubic(min(1.0, t * 1.25))
            slide = _ease_out_back(t, overshoot=1.15)
            self.cur_y = _lerp(BASE_TOP_Y - 26.0, BASE_TOP_Y, slide)

        self.area.queue_draw()
        return True

    def _draw_text(self, cr, text, x, y, font_desc, color_rgba, max_width=None):
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(font_desc)
        layout.set_text(text, -1)
        if max_width is not None and max_width > 10:
            layout.set_width(int(max_width * Pango.SCALE))
            layout.set_ellipsize(Pango.EllipsizeMode.END)
            layout.set_single_paragraph_mode(True)
        _, th = layout.get_pixel_size()
        cr.save()
        cr.set_source_rgba(*color_rgba)
        cr.move_to(x, y - th / 2.0)
        PangoCairo.show_layout(cr, layout)
        cr.restore()
        tw, _ = layout.get_pixel_size()
        return tw

    def _draw_shadow_and_glass(self, cr, x, y, w, h, r, alpha, color):
        # Soft multi-layer ambient drop shadow
        for i in range(6, 0, -1):
            spread = i * 2.4
            dy = 2.0 + i * 1.5
            sa = (0.058 / (1.0 + i * 0.35)) * alpha
            _rounded_rect(cr, x - spread * 0.65, y + dy - spread * 0.35, w + spread * 1.3, h + spread * 0.9, r + spread * 0.5)
            cr.set_source_rgba(0.0, 0.0, 0.0, sa)
            cr.fill()

        # Subtle state-tinted outer halo
        pulse = 0.85 + 0.15 * math.sin(self.phase * 3.2)
        halo_alpha = (0.095 if self.state == "speaking" else 0.075) * pulse * alpha
        for i in (1, 2):
            sp = i * 3.2
            _rounded_rect(cr, x - sp, y - sp * 0.6 + 1.0, w + sp * 2, h + sp * 1.4, r + sp)
            cr.set_source_rgba(color[0], color[1], color[2], halo_alpha / i)
            cr.fill()

        # Clip interior for glass layers
        cr.save()
        _rounded_rect(cr, x, y, w, h, r)
        cr.clip()

        # Deep obsidian glass body gradient
        bg = cairo.LinearGradient(0, y, 0, y + h)
        bg.add_color_stop_rgba(0.0, 0.115, 0.118, 0.165, 0.95 * alpha)
        bg.add_color_stop_rgba(0.55, 0.070, 0.072, 0.105, 0.96 * alpha)
        bg.add_color_stop_rgba(1.0, 0.048, 0.050, 0.078, 0.97 * alpha)
        cr.set_source(bg)
        cr.rectangle(x, y, w, h)
        cr.fill()

        # Left-side ambient state glow bleeding inside the glass
        glow = cairo.RadialGradient(x + 28, y + h * 0.5, 2, x + 28, y + h * 0.5, 88)
        glow.add_color_stop_rgba(0.0, color[0], color[1], color[2], 0.24 * alpha)
        glow.add_color_stop_rgba(0.55, color[0], color[1], color[2], 0.07 * alpha)
        glow.add_color_stop_rgba(1.0, color[0], color[1], color[2], 0.0)
        cr.set_source(glow)
        cr.rectangle(x, y, w, h)
        cr.fill()

        # Subtle sheen sweep while synthesizing
        if self.state == "synthesizing":
            sweep_pos = ((self.phase * 0.65) % 1.6) - 0.3
            sx = x + sweep_pos * w
            sheen = cairo.LinearGradient(sx - 60, 0, sx + 60, 0)
            sheen.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.0)
            sheen.add_color_stop_rgba(0.5, 1.0, 0.94, 0.80, 0.085 * alpha)
            sheen.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
            cr.set_source(sheen)
            cr.rectangle(x, y, w, h)
            cr.fill()

        # Top glass specular sheen (subtle inner top reflection)
        top_shine = cairo.LinearGradient(0, y, 0, y + h * 0.45)
        top_shine.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.075 * alpha)
        top_shine.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
        cr.set_source(top_shine)
        cr.rectangle(x, y, w, h * 0.45)
        cr.fill()

        cr.restore()

        # Crisp hairline outer border (gradient white top -> state tint bottom)
        border = cairo.LinearGradient(0, y, 0, y + h)
        border.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.20 * alpha)
        border.add_color_stop_rgba(0.45, color[0], color[1], color[2], 0.34 * alpha)
        border.add_color_stop_rgba(1.0, color[0], color[1], color[2], 0.22 * alpha)
        _rounded_rect(cr, x + 0.5, y + 0.5, w - 1.0, h - 1.0, r - 0.5)
        cr.set_source(border)
        cr.set_line_width(1.1)
        cr.stroke()

    def _draw_neural_wave(self, cr, cx, cy, alpha, color):
        """Animated 7-bar Siri/Apple Voice–style neural soundwave."""
        n_bars = 7
        bar_w = 3.0
        gap = 3.2
        total_w = n_bars * bar_w + (n_bars - 1) * gap
        start_x = cx - total_w / 2.0
        profile = [0.42, 0.72, 0.96, 1.0, 0.92, 0.68, 0.40]

        for i in range(n_bars):
            bx = start_x + i * (bar_w + gap)
            mix = i / float(n_bars - 1)
            rgb = _lerp_rgb(color, SPEAK_SECONDARY, mix)
            wave = (
                0.55
                + 0.30 * math.sin(self.phase * 6.8 + i * 0.85)
                + 0.15 * math.sin(self.phase * 11.2 - i * 1.15)
            )
            idle_h = 4.0
            active_h = 5.0 + 18.0 * profile[i] * wave
            bh = _lerp(idle_h, active_h, self.wave_amp)
            _rounded_rect(cr, bx, cy - bh / 2.0, bar_w, bh, bar_w / 2.0)
            cr.set_source_rgba(rgb[0], rgb[1], rgb[2], (0.65 + 0.35 * self.wave_amp) * alpha)
            cr.fill()

    def _draw_synth_orb(self, cr, cx, cy, alpha, color):
        """Animated rotating ring + glowing breathing core."""
        pulse = 0.85 + 0.15 * math.sin(self.phase * 5.0)
        # Background track ring
        cr.new_path()
        cr.arc(cx, cy, 9.5, 0, 2.0 * math.pi)
        cr.set_source_rgba(color[0], color[1], color[2], 0.18 * alpha)
        cr.set_line_width(2.2)
        cr.stroke()

        # Spinning arc
        angle = self.phase * 4.8
        cr.new_path()
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.arc(cx, cy, 9.5, angle, angle + math.pi * 1.15)
        cr.set_source_rgba(color[0], color[1], color[2], 0.95 * alpha)
        cr.set_line_width(2.4)
        cr.stroke()

        # Center breathing dot
        cr.new_path()
        cr.arc(cx, cy, 3.2 * pulse, 0, 2.0 * math.pi)
        cr.set_source_rgba(1.0, 0.94, 0.72, 0.92 * alpha)
        cr.fill()

    def _draw_pause_icon(self, cr, cx, cy, alpha, color):
        cr.new_path()
        cr.arc(cx, cy, 11.0, 0, 2.0 * math.pi)
        cr.set_source_rgba(color[0], color[1], color[2], 0.18 * alpha)
        cr.fill()

        for dx in (-4.0, 1.2):
            _rounded_rect(cr, cx + dx, cy - 5.2, 2.8, 10.4, 1.2)
            cr.set_source_rgba(color[0], color[1], color[2], 0.96 * alpha)
            cr.fill()

    def _draw_toast_icon(self, cr, cx, cy, alpha, color):
        cr.new_path()
        cr.arc(cx, cy, 10.5, 0, 2.0 * math.pi)
        cr.set_source_rgba(color[0], color[1], color[2], 0.18 * alpha)
        cr.fill()
        cr.new_path()
        cr.arc(cx, cy, 10.5, 0, 2.0 * math.pi)
        cr.set_source_rgba(color[0], color[1], color[2], 0.65 * alpha)
        cr.set_line_width(1.3)
        cr.stroke()

        if self.toast_kind in ("warning", "error"):
            _rounded_rect(cr, cx - 1.15, cy - 5.2, 2.3, 6.2, 1.1)
            cr.set_source_rgba(color[0], color[1], color[2], 0.98 * alpha)
            cr.fill()
            cr.new_path()
            cr.arc(cx, cy + 3.8, 1.3, 0, 2.0 * math.pi)
            cr.fill()
        else:
            cr.new_path()
            cr.arc(cx, cy - 4.0, 1.3, 0, 2.0 * math.pi)
            cr.set_source_rgba(color[0], color[1], color[2], 0.98 * alpha)
            cr.fill()
            _rounded_rect(cr, cx - 1.15, cy - 1.2, 2.3, 6.2, 1.1)
            cr.fill()

    def _draw_counter_chip(self, cr, x, cy, text, alpha, color):
        tw, _ = self._measure_text(text, self.font_badge)
        cw = tw + 12.0
        ch = 20.0
        _rounded_rect(cr, x, cy - ch / 2.0, cw, ch, ch / 2.0)
        cr.set_source_rgba(color[0], color[1], color[2], 0.14 * alpha)
        cr.fill()
        _rounded_rect(cr, x + 0.5, cy - ch / 2.0 + 0.5, cw - 1.0, ch - 1.0, ch / 2.0 - 0.5)
        cr.set_source_rgba(color[0], color[1], color[2], 0.25 * alpha)
        cr.set_line_width(0.8)
        cr.stroke()
        self._draw_text(
            cr,
            text,
            x + 6.0,
            cy,
            self.font_badge,
            (0.88, 0.91, 0.97, 0.90 * alpha),
        )
        return x + cw

    def _draw_circle_btn(self, cr, bx, cy, size, ht, alpha, enabled=True, tint_rgb=(1.0, 1.0, 1.0)):
        by = cy - size / 2.0
        r = size / 2.0
        fill_a = (_lerp(0.06, 0.22, ht) if enabled else 0.03) * alpha
        _rounded_rect(cr, bx, by, size, size, r)
        cr.set_source_rgba(tint_rgb[0], tint_rgb[1], tint_rgb[2], fill_a)
        cr.fill()
        if ht > 0.02 and enabled:
            _rounded_rect(cr, bx + 0.5, by + 0.5, size - 1.0, size - 1.0, r - 0.5)
            cr.set_source_rgba(tint_rgb[0], tint_rgb[1], tint_rgb[2], 0.30 * ht * alpha)
            cr.set_line_width(0.9)
            cr.stroke()
        return bx + size / 2.0, (bx, by, size, size)

    def _draw_skip_icon(self, cr, cx, cy, direction, rgba):
        """direction=-1 for prev (|<), +1 for next (>|)."""
        cr.set_source_rgba(*rgba)
        if direction < 0:
            # Vertical bar on left
            _rounded_rect(cr, cx - 5.2, cy - 4.8, 1.9, 9.6, 0.9)
            cr.fill()
            # Left-pointing triangle
            cr.new_path()
            cr.move_to(cx - 2.3, cy)
            cr.line_to(cx + 4.8, cy - 4.8)
            cr.line_to(cx + 4.8, cy + 4.8)
            cr.close_path()
            cr.fill()
        else:
            # Right-pointing triangle
            cr.new_path()
            cr.move_to(cx + 2.3, cy)
            cr.line_to(cx - 4.8, cy - 4.8)
            cr.line_to(cx - 4.8, cy + 4.8)
            cr.close_path()
            cr.fill()
            # Vertical bar on right
            _rounded_rect(cr, cx + 3.3, cy - 4.8, 1.9, 9.6, 0.9)
            cr.fill()

    def _draw_play_pause_icon(self, cr, cx, cy, show_play, rgba):
        cr.set_source_rgba(*rgba)
        if show_play:
            cr.new_path()
            cr.move_to(cx - 3.6, cy - 5.2)
            cr.line_to(cx + 5.2, cy)
            cr.line_to(cx - 3.6, cy + 5.2)
            cr.close_path()
            cr.fill()
        else:
            _rounded_rect(cr, cx - 4.2, cy - 4.8, 2.8, 9.6, 1.1)
            cr.fill()
            _rounded_rect(cr, cx + 1.4, cy - 4.8, 2.8, 9.6, 1.1)
            cr.fill()

    def _draw_controls(self, cr, right_edge, cy, alpha):
        """Draw Prev, Play/Pause, Next, Speed (- 1.4x +), and Stop controls right-to-left."""
        self.btn_rects = {}

        # 1. Stop button (28x28 circular, turns red on hover)
        stop_s = 28.0
        stop_x = right_edge - stop_s
        stop_y = cy - stop_s / 2.0
        ht = self.hover_t["stop"]
        fill_r = 1.0
        fill_g = _lerp(1.0, 0.27, ht)
        fill_b = _lerp(1.0, 0.24, ht)
        fill_a = _lerp(0.08, 0.92, ht) * alpha
        _rounded_rect(cr, stop_x, stop_y, stop_s, stop_s, stop_s / 2.0)
        cr.set_source_rgba(fill_r, fill_g, fill_b, fill_a)
        cr.fill()
        _rounded_rect(cr, stop_x + 0.5, stop_y + 0.5, stop_s - 1.0, stop_s - 1.0, stop_s / 2.0 - 0.5)
        cr.set_source_rgba(1.0, _lerp(1.0, 0.45, ht), _lerp(1.0, 0.42, ht), _lerp(0.14, 0.85, ht) * alpha)
        cr.set_line_width(0.9)
        cr.stroke()
        sq_s = 8.4
        sq_rgb = _lerp_rgb((1.0, 0.44, 0.42), (1.0, 1.0, 1.0), ht)
        _rounded_rect(cr, stop_x + (stop_s - sq_s) / 2.0, cy - sq_s / 2.0, sq_s, sq_s, 2.0)
        cr.set_source_rgba(sq_rgb[0], sq_rgb[1], sq_rgb[2], 0.98 * alpha)
        cr.fill()
        self.btn_rects["stop"] = (stop_x, stop_y, stop_s, stop_s)

        # 2. Speed stepper pill: [ -  1.4x  + ]
        sp_w, sp_h = 76.0, 26.0
        sp_x = stop_x - 6.0 - sp_w
        sp_y = cy - sp_h / 2.0
        _rounded_rect(cr, sp_x, sp_y, sp_w, sp_h, sp_h / 2.0)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.07 * alpha)
        cr.fill()
        _rounded_rect(cr, sp_x + 0.5, sp_y + 0.5, sp_w - 1.0, sp_h - 1.0, sp_h / 2.0 - 0.5)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.14 * alpha)
        cr.set_line_width(0.9)
        cr.stroke()

        btn_part_w = 21.0
        # Left '-' hover highlight
        can_slower = self.rate > -40
        hd = self.hover_t["speed_down"]
        if hd > 0.02 and can_slower:
            _rounded_rect(cr, sp_x + 1.0, sp_y + 1.0, btn_part_w, sp_h - 2.0, (sp_h - 2.0) / 2.0)
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.20 * hd * alpha)
            cr.fill()
        # Right '+' hover highlight
        can_faster = self.rate < 80
        hu = self.hover_t["speed_up"]
        if hu > 0.02 and can_faster:
            _rounded_rect(cr, sp_x + sp_w - btn_part_w - 1.0, sp_y + 1.0, btn_part_w, sp_h - 2.0, (sp_h - 2.0) / 2.0)
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.20 * hu * alpha)
            cr.fill()

        # Draw '-' glyph
        m_a = (0.92 if can_slower else 0.30) * alpha
        cr.set_source_rgba(0.92, 0.94, 0.98, m_a)
        _rounded_rect(cr, sp_x + 7.5, cy - 0.85, 7.0, 1.7, 0.8)
        cr.fill()

        # Draw '+' glyph
        p_a = (0.92 if can_faster else 0.30) * alpha
        cr.set_source_rgba(0.92, 0.94, 0.98, p_a)
        px_c = sp_x + sp_w - 11.0
        _rounded_rect(cr, px_c - 3.5, cy - 0.85, 7.0, 1.7, 0.8)
        cr.fill()
        _rounded_rect(cr, px_c - 0.85, cy - 3.5, 1.7, 7.0, 0.8)
        cr.fill()

        # Speed value text centered
        sp_label = f"{self.speed:.1f}x"
        if abs(self.speed * 10 - round(self.speed * 10)) > 0.01:
            sp_label = f"{self.speed:.2f}x"
        lw, _ = self._measure_text(sp_label, self.font_speed)
        self._draw_text(
            cr,
            sp_label,
            sp_x + (sp_w - lw) / 2.0,
            cy,
            self.font_speed,
            (0.96, 0.97, 1.0, 0.95 * alpha),
        )
        self.speed_rect = (sp_x, sp_y, sp_w, sp_h)
        self.btn_rects["speed_down"] = (sp_x, sp_y, btn_part_w + 3.0, sp_h)
        self.btn_rects["speed_up"] = (sp_x + sp_w - btn_part_w - 3.0, sp_y, btn_part_w + 3.0, sp_h)

        # 3. Next sentence button (26x26)
        next_enabled = self.total > 0 and self.index < self.total - 1
        next_x = sp_x - 6.0 - 26.0
        ncx, nrect = self._draw_circle_btn(
            cr, next_x, cy, 26.0, self.hover_t["next"], alpha, enabled=next_enabled
        )
        self._draw_skip_icon(
            cr, ncx, cy, +1, (0.94, 0.96, 1.0, (0.92 if next_enabled else 0.30) * alpha)
        )
        self.btn_rects["next"] = nrect

        # 4. Play / Pause toggle button (28x28)
        pp_x = next_x - 2.0 - 28.0
        pcx, prect = self._draw_circle_btn(
            cr, pp_x, cy, 28.0, self.hover_t["play_pause"], alpha, enabled=True, tint_rgb=self.cur_color
        )
        self._draw_play_pause_icon(
            cr, pcx, cy, show_play=(self.state == "paused"), rgba=(0.97, 0.98, 1.0, 0.96 * alpha)
        )
        self.btn_rects["play_pause"] = prect

        # 5. Previous sentence button (26x26)
        prev_enabled = self.total >= 1
        prev_x = pp_x - 2.0 - 26.0
        bcx, brect = self._draw_circle_btn(
            cr, prev_x, cy, 26.0, self.hover_t["prev"], alpha, enabled=prev_enabled
        )
        self._draw_skip_icon(
            cr, bcx, cy, -1, (0.94, 0.96, 1.0, (0.92 if prev_enabled else 0.30) * alpha)
        )
        self.btn_rects["prev"] = brect

        return prev_x

    def _on_draw(self, _area, cr, width, height):
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        alpha = _clamp(self.cur_alpha)
        if alpha <= 0.005:
            self.btn_rects = {}
            self.speed_rect = None
            return

        pw = self.cur_w
        ph = PILL_H
        px = (width - pw) / 2.0
        py = self.cur_y
        pr = ph / 2.0
        cy = py + ph / 2.0
        color = self.cur_color

        self.pill_rect = (px, py, pw, ph)
        self._update_input_region(px - 2, py - 2, pw + 4, ph + 4)

        self._draw_shadow_and_glass(cr, px, py, pw, ph, pr, alpha, color)

        if self.state == "synthesizing":
            self._draw_synth_orb(cr, px + 26, cy, alpha, color)
            ctrl_left = self._draw_controls(cr, px + pw - 10, cy, alpha)
            text_x = px + 46
            if self.total > 1:
                text_x = self._draw_counter_chip(
                    cr, text_x, cy, f"{self.index + 1}/{self.total}", alpha, color
                ) + 8.0
            dots = "." * (int(self.phase * 2.4) % 4)
            max_tw = max(40, ctrl_left - 10 - text_x)
            self._draw_text(
                cr,
                f"Preparing voice{dots}",
                text_x,
                cy,
                self.font_main,
                (1.0, 0.92, 0.72, 0.96 * alpha),
                max_width=max_tw,
            )

        elif self.state == "speaking":
            self._draw_neural_wave(cr, px + 34, cy, alpha, color)
            ctrl_left = self._draw_controls(cr, px + pw - 10, cy, alpha)
            text_x = px + 60
            if self.total > 1:
                text_x = self._draw_counter_chip(
                    cr, text_x, cy, f"{self.index + 1}/{self.total}", alpha, color
                ) + 8.0
            snippet = _clean_snippet(self.text, 48) or "Speaking…"
            max_tw = max(40, ctrl_left - 10 - text_x)
            self._draw_text(
                cr,
                snippet,
                text_x,
                cy,
                self.font_sub,
                (0.93, 0.95, 0.99, 0.95 * alpha),
                max_width=max_tw,
            )

        elif self.state == "paused":
            self._draw_pause_icon(cr, px + 26, cy, alpha, color)
            ctrl_left = self._draw_controls(cr, px + pw - 10, cy, alpha)

            # Warm "Paused" chip
            bw, _ = self._measure_text("Paused", self.font_badge)
            chip_x = px + 46
            chip_w = bw + 12
            chip_h = 20
            _rounded_rect(cr, chip_x, cy - chip_h / 2.0, chip_w, chip_h, chip_h / 2.0)
            cr.set_source_rgba(color[0], color[1], color[2], 0.20 * alpha)
            cr.fill()
            self._draw_text(cr, "Paused", chip_x + 6, cy, self.font_badge, (color[0], color[1], color[2], 0.98 * alpha))

            tx = chip_x + chip_w + 6
            if self.total > 1:
                tx = self._draw_counter_chip(
                    cr, tx, cy, f"{self.index + 1}/{self.total}", alpha, color
                ) + 8.0
            snippet = _clean_snippet(self.text, 38)
            if snippet:
                max_tw = max(20, ctrl_left - 10 - tx)
                if max_tw > 30:
                    self._draw_text(
                        cr,
                        snippet,
                        tx,
                        cy,
                        self.font_sub,
                        (0.84, 0.87, 0.93, 0.88 * alpha),
                        max_width=max_tw,
                    )

        else:  # toast
            self.btn_rects = {}
            self.speed_rect = None
            self._draw_toast_icon(cr, px + 26, cy, alpha, color)
            msg = _clean_snippet(self.text, 60)
            text_x = px + 46
            max_tw = max(40, px + pw - 20 - text_x)
            self._draw_text(
                cr,
                msg,
                text_x,
                cy,
                self.font_main,
                (0.93, 0.95, 0.99, 0.95 * alpha),
                max_width=max_tw,
            )


def _start_stdin_reader(hud, app):
    def reader():
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                cmd = msg.get("cmd")
                if cmd == "show":
                    GLib.idle_add(
                        hud.show_state,
                        msg.get("state", "speaking"),
                        msg.get("text", ""),
                        msg.get("icon", ""),
                        msg.get("index", 0),
                        msg.get("total", 0),
                        msg.get("speed", 1.0),
                        msg.get("rate", 0),
                    )
                elif cmd == "toast":
                    GLib.idle_add(
                        hud.show_toast,
                        msg.get("text", ""),
                        msg.get("icon", ""),
                        msg.get("duration_ms", 2500),
                    )
                elif cmd == "hide":
                    GLib.idle_add(hud.hide)
                elif cmd == "quit":
                    GLib.idle_add(app.quit)
                    return
        except Exception:
            pass
        # Parent exited / stdin closed
        GLib.idle_add(app.quit)

    t = threading.Thread(target=reader, daemon=True)
    t.start()


def main():
    demo = "--demo" in sys.argv
    app = Gtk.Application(application_id=None)

    def on_activate(gtk_app):
        gtk_app.hold()
        hud = DynamicIslandTTS(gtk_app)
        if demo:
            state = "speaking"
            for arg in sys.argv[1:]:
                if arg.startswith("--state="):
                    state = arg.split("=", 1)[1]
            if state == "toast":
                hud.show_toast("Clipboard is empty! Copy text with Ctrl+C first.", "warning", 4000)
            elif state == "synthesizing":
                hud.show_state("synthesizing", "Preparing voice", index=0, total=5, speed=1.4, rate=40)
            elif state == "paused":
                hud.show_state("paused", "The quick brown fox jumps over the lazy dog.", index=1, total=5, speed=1.4, rate=40)
            else:
                hud.show_state("speaking", "Reading your clipboard aloud with Kokoro neural voice.", index=1, total=5, speed=1.4, rate=40)
            GLib.timeout_add(4500, gtk_app.quit)
        else:
            _start_stdin_reader(hud, gtk_app)
            _emit_event("ready")

    app.connect("activate", on_activate)
    app.run([])


if __name__ == "__main__":
    main()
