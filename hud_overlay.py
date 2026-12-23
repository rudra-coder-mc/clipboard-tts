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
CANVAS_W = 580
CANVAS_H = 112
PILL_H = 48
BASE_TOP_Y = 20  # resting Y inside canvas (room for shadow + spring overshoot)
MIN_PILL_W = 240
MAX_PILL_W = 510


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

        # Animation & state variables
        self.state = "idle"
        self.text = ""
        self.toast_kind = "info"
        self.visible = False
        self.closing = False

        self.show_start = 0.0
        self.hide_start = 0.0
        self.state_start = 0.0
        self.last_frame = 0.0
        self.phase = 0.0

        self.cur_w = 290.0
        self.target_w = 290.0
        self.cur_color = STATE_COLORS["speaking"]
        self.target_color = STATE_COLORS["speaking"]
        self.cur_alpha = 0.0
        self.cur_y = BASE_TOP_Y - 28.0
        self.wave_amp = 0.0  # smoothly ramps between 0 (paused) and 1 (speaking)

        self.hover_stop = False
        self.hover_stop_t = 0.0
        self.hover_pill = False
        self.stop_rect = None  # (x, y, w, h) in canvas coordinates
        self.pill_rect = (0, 0, 0, 0)
        self._last_region = None

        self.hide_timer_id = None
        self.tick_id = None

        # Pre-built font descriptions
        self.font_main = _make_font_desc(13.0, Pango.Weight.SEMIBOLD)
        self.font_sub = _make_font_desc(12.8, Pango.Weight.MEDIUM)
        self.font_badge = _make_font_desc(10.5, Pango.Weight.BOLD)
        self.font_btn = _make_font_desc(11.0, Pango.Weight.SEMIBOLD)

        # Measure helper context
        self._dummy_surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
        self._dummy_cr = cairo.Context(self._dummy_surface)

    def _measure_text(self, text, font_desc):
        layout = PangoCairo.create_layout(self._dummy_cr)
        layout.set_font_description(font_desc)
        layout.set_text(text, -1)
        w, h = layout.get_pixel_size()
        return w, h

    def _compute_target_width(self):
        if self.state == "synthesizing":
            tw, _ = self._measure_text("Preparing voice…", self.font_main)
            return max(260.0, min(MAX_PILL_W, 50 + tw + 18 + 64 + 14))
        elif self.state == "speaking":
            snippet = _clean_snippet(self.text, 44) or "Speaking…"
            tw, _ = self._measure_text(snippet, self.font_sub)
            return max(290.0, min(MAX_PILL_W, 62 + tw + 18 + 62 + 16))
        elif self.state == "paused":
            snippet = _clean_snippet(self.text, 38)
            bw, _ = self._measure_text("Paused", self.font_badge)
            tw, _ = self._measure_text(snippet, self.font_sub)
            content = (bw + 14) + (9 + tw if snippet else 0)
            return max(280.0, min(MAX_PILL_W, 46 + content + 18 + 62 + 16))
        else:  # toast
            msg = _clean_snippet(self.text, 54)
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

    def _on_motion(self, _ctrl, x, y):
        self.hover_pill = (
            self.pill_rect[0] <= x <= self.pill_rect[0] + self.pill_rect[2]
            and self.pill_rect[1] <= y <= self.pill_rect[1] + self.pill_rect[3]
        )
        if self.stop_rect:
            sx, sy, sw, sh = self.stop_rect
            self.hover_stop = sx <= x <= sx + sw and sy <= y <= sy + sh
        else:
            self.hover_stop = False

        if self.hover_pill:
            self.area.set_cursor_from_name("pointer")
        else:
            self.area.set_cursor_from_name("default")

    def _on_leave(self, _ctrl):
        self.hover_pill = False
        self.hover_stop = False
        self.area.set_cursor_from_name("default")

    def _on_click(self, _gesture, _n_press, x, y):
        if self.closing or not self.visible:
            return
        if self.stop_rect:
            sx, sy, sw, sh = self.stop_rect
            if sx - 4 <= x <= sx + sw + 4 and sy - 4 <= y <= sy + sh + 4:
                _emit_event("stop")
                return
        if (
            self.pill_rect[0] <= x <= self.pill_rect[0] + self.pill_rect[2]
            and self.pill_rect[1] <= y <= self.pill_rect[1] + self.pill_rect[3]
        ):
            _emit_event("click")

    def show_state(self, state, text="", icon=""):
        self._cancel_hide_timer()
        now = time.monotonic()

        self.state = state
        self.text = text or ""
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
                self.cur_w = max(MIN_PILL_W * 0.85, new_w * 0.86)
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
        self.hover_stop = False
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

        # Hover transition for Stop button
        hover_target = 1.0 if self.hover_stop else 0.0
        self.hover_stop_t = _lerp(self.hover_stop_t, hover_target, 1.0 - math.exp(-dt * 18.0))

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

    def _draw_stop_button(self, cr, right_edge, cy, alpha):
        bw, bh = 62.0, 28.0
        bx = right_edge - bw
        by = cy - bh / 2.0
        r = bh / 2.0
        ht = self.hover_stop_t

        # Background fill smoothly transitions on hover
        fill_r = _lerp(1.0, 1.0, ht)
        fill_g = _lerp(1.0, 0.27, ht)
        fill_b = _lerp(1.0, 0.24, ht)
        fill_a = _lerp(0.08, 0.90, ht) * alpha
        _rounded_rect(cr, bx, by, bw, bh, r)
        cr.set_source_rgba(fill_r, fill_g, fill_b, fill_a)
        cr.fill()

        # Subtle hairline ring
        br = _lerp(1.0, 1.0, ht)
        bg = _lerp(1.0, 0.45, ht)
        bb = _lerp(1.0, 0.42, ht)
        ba = _lerp(0.14, 0.85, ht) * alpha
        _rounded_rect(cr, bx + 0.5, by + 0.5, bw - 1.0, bh - 1.0, r - 0.5)
        cr.set_source_rgba(br, bg, bb, ba)
        cr.set_line_width(1.0)
        cr.stroke()

        # Crisp stop square
        sq_s = 7.4
        sq_x = bx + 12.0
        sq_y = cy - sq_s / 2.0
        sq_rgb = _lerp_rgb((1.0, 0.44, 0.42), (1.0, 1.0, 1.0), ht)
        _rounded_rect(cr, sq_x, sq_y, sq_s, sq_s, 1.8)
        cr.set_source_rgba(sq_rgb[0], sq_rgb[1], sq_rgb[2], 0.98 * alpha)
        cr.fill()

        # "Stop" label
        txt_rgb = _lerp_rgb((0.92, 0.93, 0.97), (1.0, 1.0, 1.0), ht)
        self._draw_text(
            cr,
            "Stop",
            sq_x + sq_s + 6.0,
            cy,
            self.font_btn,
            (txt_rgb[0], txt_rgb[1], txt_rgb[2], 0.95 * alpha),
        )
        self.stop_rect = (bx, by, bw, bh)
        return bx

    def _on_draw(self, _area, cr, width, height):
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        alpha = _clamp(self.cur_alpha)
        if alpha <= 0.005:
            self.stop_rect = None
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
            stop_x = self._draw_stop_button(cr, px + pw - 10, cy, alpha)
            dots = "." * (int(self.phase * 2.4) % 4)
            text_x = px + 48
            max_tw = max(40, stop_x - 10 - text_x)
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
            stop_x = self._draw_stop_button(cr, px + pw - 10, cy, alpha)
            snippet = _clean_snippet(self.text, 44) or "Speaking…"
            text_x = px + 62
            max_tw = max(40, stop_x - 12 - text_x + 4)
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
            stop_x = self._draw_stop_button(cr, px + pw - 10, cy, alpha)

            # Warm "Paused" chip
            bw, _ = self._measure_text("Paused", self.font_badge)
            chip_x = px + 46
            chip_w = bw + 14
            chip_h = 22
            _rounded_rect(cr, chip_x, cy - chip_h / 2.0, chip_w, chip_h, chip_h / 2.0)
            cr.set_source_rgba(color[0], color[1], color[2], 0.20 * alpha)
            cr.fill()
            self._draw_text(cr, "Paused", chip_x + 7, cy, self.font_badge, (color[0], color[1], color[2], 0.98 * alpha))

            snippet = _clean_snippet(self.text, 38)
            if snippet:
                tx = chip_x + chip_w + 9
                max_tw = max(20, stop_x - 12 - tx + 4)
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
            self.stop_rect = None
            self._draw_toast_icon(cr, px + 26, cy, alpha, color)
            msg = _clean_snippet(self.text, 54)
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
                    GLib.idle_add(hud.show_state, msg.get("state", "speaking"), msg.get("text", ""), msg.get("icon", ""))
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
                hud.show_state("synthesizing", "Preparing voice")
            elif state == "paused":
                hud.show_state("paused", "The quick brown fox jumps over the lazy dog.")
            else:
                hud.show_state("speaking", "Reading your clipboard aloud with Kokoro neural voice.")
            GLib.timeout_add(4500, gtk_app.quit)
        else:
            _start_stdin_reader(hud, gtk_app)
            _emit_event("ready")

    app.connect("activate", on_activate)
    app.run([])


if __name__ == "__main__":
    main()
