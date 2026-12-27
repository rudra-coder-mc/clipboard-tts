#!/usr/bin/env python3
"""
Modern native Wayland GTK 4 + Libadwaita dashboard for Clipboard TTS.

Designed to match the obsidian-glass Dynamic Island HUD aesthetic with
sky-cyan and emerald accents, pill controls, native switches, clean sliders,
and a sleek side-by-side speech-cleaner inspector.

Communicates with tts_app.py using line-delimited JSON on stdin/stdout.
"""

import json
import sys
import threading
import traceback

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango


APP_CSS = """
window,
window.background,
.tts-root {
    background-color: #0b0e15;
    background-image:
        radial-gradient(circle at 12% 0%, rgba(99, 209, 255, 0.08), transparent 42%),
        radial-gradient(circle at 88% 8%, rgba(71, 230, 158, 0.055), transparent 40%),
        linear-gradient(180deg, #0e111a 0%, #0a0c12 100%);
    color: #edf1f8;
    font-family: "Adwaita Sans", "Cantarell", "Noto Sans", sans-serif;
}

headerbar.tts-header {
    background-color: transparent;
    background-image: none;
    border: none;
    box-shadow: none;
    min-height: 54px;
    padding: 4px 10px 0px 10px;
}

.tts-brand-icon {
    min-width: 30px;
    min-height: 30px;
    border-radius: 10px;
    background-image: linear-gradient(135deg, rgba(99, 209, 255, 0.24), rgba(71, 230, 158, 0.22));
    border: 1px solid rgba(99, 209, 255, 0.34);
    color: #79daff;
}

.tts-title {
    font-size: 16px;
    font-weight: 700;
    color: #f3f6fc;
    letter-spacing: -0.2px;
}

.tts-subtitle {
    font-size: 11px;
    font-weight: 500;
    color: #7e879c;
}

.tts-status-pill {
    padding: 4px 11px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 600;
    border: 1px solid rgba(255, 255, 255, 0.09);
    background-color: rgba(255, 255, 255, 0.05);
    color: #9ba4b8;
    transition: background-color 180ms ease, color 180ms ease, border-color 180ms ease;
}

.tts-status-dot {
    min-width: 7px;
    min-height: 7px;
    border-radius: 999px;
    background-color: #6b748a;
}

.tts-status-speaking {
    background-color: rgba(71, 230, 158, 0.13);
    border-color: rgba(71, 230, 158, 0.35);
    color: #6af0b2;
}
.tts-status-speaking .tts-status-dot {
    background-color: #47e69e;
    box-shadow: 0 0 8px rgba(71, 230, 158, 0.75);
}

.tts-status-synthesizing {
    background-color: rgba(255, 199, 64, 0.13);
    border-color: rgba(255, 199, 64, 0.35);
    color: #ffd36b;
}
.tts-status-synthesizing .tts-status-dot {
    background-color: #ffc740;
    box-shadow: 0 0 8px rgba(255, 199, 64, 0.75);
}

.tts-status-paused {
    background-color: rgba(255, 158, 56, 0.13);
    border-color: rgba(255, 158, 56, 0.35);
    color: #ffb76b;
}
.tts-status-paused .tts-status-dot {
    background-color: #ff9e38;
    box-shadow: 0 0 8px rgba(255, 158, 56, 0.65);
}

.tts-counter-pill {
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    color: #7bd8ff;
    background-color: rgba(99, 209, 255, 0.12);
    border: 1px solid rgba(99, 209, 255, 0.28);
}

.tts-keycap {
    padding: 4px 10px;
    border-radius: 8px;
    font-size: 11px;
    font-weight: 600;
    color: #b7c0d4;
    background-color: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(255, 255, 255, 0.11);
    box-shadow: 0 1px 0 rgba(255, 255, 255, 0.05) inset;
}

.tts-card {
    background-color: rgba(18, 22, 33, 0.92);
    background-image: linear-gradient(180deg, rgba(255, 255, 255, 0.032) 0%, rgba(255, 255, 255, 0.0) 28%);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 18px;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.34);
}

.tts-card-solid {
    background-color: #121621;
    background-image: none;
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 18px;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.34);
}

.tts-dock {
    background-color: rgba(16, 20, 30, 0.96);
    background-image: linear-gradient(180deg, rgba(255, 255, 255, 0.05) 0%, rgba(255, 255, 255, 0.0) 60%);
    border: 1px solid rgba(99, 209, 255, 0.16);
    border-radius: 999px;
    padding: 8px 12px;
    box-shadow:
        0 10px 28px rgba(0, 0, 0, 0.45),
        0 0 24px rgba(99, 209, 255, 0.06);
}

.tts-section-label {
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: 0.9px;
    color: #778199;
}

.tts-meta-label {
    font-size: 11px;
    font-weight: 500;
    color: #7d879e;
}

.tts-setting-title {
    font-size: 13px;
    font-weight: 600;
    color: #e9edf7;
}

.tts-setting-sub {
    font-size: 11px;
    color: #7c859b;
}

.tts-value-chip {
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    color: #7ad7ff;
    background-color: rgba(99, 209, 255, 0.11);
    border: 1px solid rgba(99, 209, 255, 0.22);
}

.tts-value-chip-muted {
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    color: #9ba5bc;
    background-color: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(255, 255, 255, 0.09);
}

.tts-divider {
    background-color: rgba(255, 255, 255, 0.07);
    min-height: 1px;
    border: none;
}

.tts-vdivider {
    background-color: rgba(255, 255, 255, 0.10);
    min-width: 1px;
    min-height: 22px;
    border: none;
}

.tts-editor-scroll,
.tts-editor-scroll viewport {
    background-color: #121621;
    background-image: none;
}

textview.tts-editor {
    background-color: #121621;
    background-image: none;
    color: #e8edf8;
    font-size: 14px;
    caret-color: #63d1ff;
}

textview.tts-editor text {
    background-color: #121621;
    color: #e8edf8;
}

textview.tts-editor text selection {
    background-color: rgba(99, 209, 255, 0.28);
    color: #ffffff;
}

textview.tts-log-text,
textview.tts-log-text text {
    background-color: #121621;
    background-image: none;
    color: #d6deee;
    font-size: 13px;
}

/* Buttons */
button.tts-btn-primary {
    background-image: linear-gradient(135deg, #63d1ff 0%, #42b4ec 100%);
    background-color: #63d1ff;
    color: #071019;
    border: none;
    border-radius: 999px;
    padding: 8px 16px;
    font-size: 12.5px;
    font-weight: 700;
    box-shadow: 0 4px 16px rgba(99, 209, 255, 0.28);
    transition: opacity 150ms ease, box-shadow 150ms ease;
}

button.tts-btn-primary:hover {
    background-image: linear-gradient(135deg, #82dcff 0%, #58c2f4 100%);
    box-shadow: 0 6px 20px rgba(99, 209, 255, 0.38);
}

button.tts-btn-primary:active {
    opacity: 0.9;
}

button.tts-btn-soft {
    background-color: rgba(255, 255, 255, 0.065);
    background-image: none;
    color: #e4eaf5;
    border: 1px solid rgba(255, 255, 255, 0.11);
    border-radius: 999px;
    padding: 7px 14px;
    font-size: 12px;
    font-weight: 600;
    box-shadow: none;
    transition: background-color 150ms ease, border-color 150ms ease;
}

button.tts-btn-soft:hover {
    background-color: rgba(255, 255, 255, 0.12);
    border-color: rgba(255, 255, 255, 0.20);
}

button.tts-btn-ghost {
    background-color: transparent;
    background-image: none;
    color: #8a94ab;
    border: none;
    border-radius: 999px;
    padding: 4px 10px;
    font-size: 11px;
    font-weight: 600;
    box-shadow: none;
    transition: background-color 150ms ease, color 150ms ease;
}

button.tts-btn-ghost:hover {
    background-color: rgba(255, 255, 255, 0.07);
    color: #eef2fa;
}

button.tts-circle-btn {
    min-width: 34px;
    min-height: 34px;
    padding: 0px;
    border-radius: 999px;
    background-color: rgba(255, 255, 255, 0.065);
    background-image: none;
    border: 1px solid rgba(255, 255, 255, 0.10);
    color: #e9eef8;
    box-shadow: none;
    transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}

button.tts-circle-btn:hover {
    background-color: rgba(255, 255, 255, 0.14);
    border-color: rgba(255, 255, 255, 0.24);
}

button.tts-circle-main {
    min-width: 38px;
    min-height: 38px;
    background-color: rgba(99, 209, 255, 0.18);
    border-color: rgba(99, 209, 255, 0.42);
    color: #86deff;
}

button.tts-circle-main:hover {
    background-color: rgba(99, 209, 255, 0.28);
    border-color: rgba(99, 209, 255, 0.65);
}

button.tts-circle-stop {
    min-width: 34px;
    min-height: 34px;
    background-color: rgba(255, 105, 97, 0.11);
    border-color: rgba(255, 105, 97, 0.28);
    color: #ff7a72;
}

button.tts-circle-stop:hover {
    background-color: #ff453a;
    border-color: #ff6961;
    color: #ffffff;
}

button.tts-step-btn {
    min-width: 24px;
    min-height: 22px;
    padding: 0px 6px;
    border-radius: 999px;
    background-color: rgba(255, 255, 255, 0.07);
    background-image: none;
    border: 1px solid rgba(255, 255, 255, 0.11);
    color: #dce3f2;
    font-size: 12px;
    font-weight: 700;
    box-shadow: none;
}

button.tts-step-btn:hover {
    background-color: rgba(99, 209, 255, 0.18);
    border-color: rgba(99, 209, 255, 0.35);
    color: #ffffff;
}

button.tts-danger-soft {
    background-color: rgba(255, 105, 97, 0.12);
    background-image: none;
    color: #ff8a84;
    border: 1px solid rgba(255, 105, 97, 0.28);
    border-radius: 999px;
    padding: 5px 12px;
    font-size: 11.5px;
    font-weight: 600;
    box-shadow: none;
}

button.tts-danger-soft:hover {
    background-color: rgba(255, 69, 58, 0.85);
    color: #ffffff;
}

/* Voice DropDown */
dropdown.tts-dropdown > button {
    background-color: rgba(255, 255, 255, 0.055);
    background-image: none;
    border: 1px solid rgba(255, 255, 255, 0.11);
    border-radius: 12px;
    padding: 7px 12px;
    color: #edf2fb;
    font-size: 12.5px;
    font-weight: 500;
    box-shadow: none;
}

dropdown.tts-dropdown > button:hover {
    background-color: rgba(255, 255, 255, 0.095);
    border-color: rgba(99, 209, 255, 0.34);
}

/* Sleek Sliders */
scale.tts-scale trough {
    min-height: 5px;
    border-radius: 999px;
    background-color: rgba(255, 255, 255, 0.09);
    border: none;
}

scale.tts-scale highlight {
    min-height: 5px;
    border-radius: 999px;
    background-image: linear-gradient(90deg, #63d1ff 0%, #47e69e 100%);
    border: none;
}

scale.tts-scale slider {
    min-width: 16px;
    min-height: 16px;
    margin: -6px;
    border-radius: 999px;
    background-color: #f4f7fc;
    background-image: none;
    border: 2px solid #63d1ff;
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.45);
}

scale.tts-scale slider:hover {
    border-color: #8ee2ff;
    box-shadow: 0 0 0 4px rgba(99, 209, 255, 0.18), 0 2px 8px rgba(0, 0, 0, 0.45);
}

scale.tts-scale-muted highlight {
    background-image: none;
    background-color: rgba(155, 168, 198, 0.55);
}

scale.tts-scale-muted slider {
    border-color: #8d9bb8;
}

/* Native Switches */
switch.tts-switch {
    background-color: rgba(255, 255, 255, 0.12);
    border: 1px solid rgba(255, 255, 255, 0.10);
    border-radius: 999px;
    min-width: 40px;
    min-height: 22px;
    padding: 0px;
}

switch.tts-switch:checked {
    background-image: linear-gradient(135deg, #63d1ff 0%, #47e69e 100%);
    border-color: rgba(99, 209, 255, 0.4);
}

switch.tts-switch slider {
    min-width: 18px;
    min-height: 18px;
    border-radius: 999px;
    background-color: #f5f8fd;
    background-image: none;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.35);
    margin: 1px;
}

/* History List */
listbox.tts-history {
    background-color: transparent;
}

listbox.tts-history row {
    background-color: rgba(255, 255, 255, 0.03);
    border: 1px solid rgba(255, 255, 255, 0.045);
    border-radius: 11px;
    padding: 8px 10px;
    margin-bottom: 6px;
    transition: background-color 140ms ease, border-color 140ms ease;
}

listbox.tts-history row:hover {
    background-color: rgba(99, 209, 255, 0.085);
    border-color: rgba(99, 209, 255, 0.24);
}

listbox.tts-history row:selected {
    background-color: rgba(99, 209, 255, 0.14);
    border-color: rgba(99, 209, 255, 0.38);
}

.tts-hist-time {
    font-size: 10px;
    font-weight: 700;
    color: #77d5ff;
    background-color: rgba(99, 209, 255, 0.10);
    border-radius: 6px;
    padding: 1px 6px;
}

.tts-hist-preview {
    font-size: 12px;
    color: #cfd7e8;
}

.tts-badge-ok {
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    color: #63ebb0;
    background-color: rgba(71, 230, 158, 0.13);
    border: 1px solid rgba(71, 230, 158, 0.32);
}

.tts-badge-warn {
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    color: #ffd06b;
    background-color: rgba(255, 199, 64, 0.14);
    border: 1px solid rgba(255, 199, 64, 0.34);
}

progressbar.tts-progress trough {
    min-height: 6px;
    border-radius: 999px;
    background-color: rgba(255, 255, 255, 0.08);
    border: none;
}

progressbar.tts-progress progress {
    min-height: 6px;
    border-radius: 999px;
    background-image: linear-gradient(90deg, #63d1ff 0%, #47e69e 100%);
    border: none;
}

scrollbar slider {
    background-color: rgba(255, 255, 255, 0.16);
    border-radius: 999px;
    min-width: 5px;
    min-height: 28px;
}

scrollbar slider:hover {
    background-color: rgba(99, 209, 255, 0.45);
}
"""


def _emit(event_name, **extra):
    payload = {"event": event_name}
    payload.update(extra)
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _rate_to_speed(rate):
    return max(0.5, min(2.0, 1.0 + float(rate) / 100.0))


def _format_rate(rate):
    r = int(round(float(rate)))
    sp = _rate_to_speed(r)
    if r == 0:
        return "0% · 1.00x"
    return f"{r:+d}% · {sp:.2f}x"


def _format_pitch(pitch):
    p = int(round(float(pitch)))
    return "0 Hz" if p == 0 else f"{p:+d} Hz"


def _make_card(padding_h=16, padding_v=14, solid=False):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    box.add_css_class("tts-card-solid" if solid else "tts-card")
    box.set_margin_start(0)
    box.set_margin_end(0)
    inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    inner.set_margin_start(padding_h)
    inner.set_margin_end(padding_h)
    inner.set_margin_top(padding_v)
    inner.set_margin_bottom(padding_v)
    box.append(inner)
    return box, inner


class TTSDashboard:
    def __init__(self, app):
        self.app = app
        self._syncing = False
        self._voices = []  # list of (id, label)
        self._history = []
        self._log_stats = {"total_mb": 0.0, "max_mb": 75.0, "usage_pct": 0.0}
        self._inspector_win = None
        self._last_state = "IDLE"

        style_mgr = Adw.StyleManager.get_default()
        style_mgr.set_color_scheme(Adw.ColorScheme.FORCE_DARK)

        css = Gtk.CssProvider()
        css.load_from_data(APP_CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        self.win = Adw.ApplicationWindow(application=app)
        self.win.set_title("Voice Reader")
        self.win.set_icon_name("clipboard-tts")
        self.win.set_default_size(980, 680)
        self.win.set_size_request(760, 520)
        self.win.connect("close-request", self._on_close_request)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        root.add_css_class("tts-root")
        self.win.set_content(root)

        self._build_header(root)
        self._build_body(root)

    def _build_header(self, root):
        header = Adw.HeaderBar()
        header.add_css_class("tts-header")
        header.set_show_title(False)

        # Left: brand badge + title + live status pill + counter pill
        left = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        left.set_margin_start(6)

        badge = Gtk.Box()
        badge.add_css_class("tts-brand-icon")
        badge.set_valign(Gtk.Align.CENTER)
        badge_icon = Gtk.Image.new_from_icon_name("audio-volume-high-symbolic")
        badge_icon.set_pixel_size(16)
        badge_icon.set_halign(Gtk.Align.CENTER)
        badge_icon.set_valign(Gtk.Align.CENTER)
        badge_icon.set_hexpand(True)
        badge_icon.set_vexpand(True)
        badge.append(badge_icon)
        left.append(badge)

        title_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        title_col.set_valign(Gtk.Align.CENTER)
        t_lbl = Gtk.Label(label="Voice Reader", xalign=0)
        t_lbl.add_css_class("tts-title")
        s_lbl = Gtk.Label(label="Kokoro 82M Neural Offline", xalign=0)
        s_lbl.add_css_class("tts-subtitle")
        title_col.append(t_lbl)
        title_col.append(s_lbl)
        left.append(title_col)

        self.status_pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        self.status_pill.add_css_class("tts-status-pill")
        self.status_pill.set_valign(Gtk.Align.CENTER)
        self.status_pill.set_margin_start(8)
        dot = Gtk.Box()
        dot.add_css_class("tts-status-dot")
        dot.set_valign(Gtk.Align.CENTER)
        self.status_lbl = Gtk.Label(label="Idle")
        self.status_pill.append(dot)
        self.status_pill.append(self.status_lbl)
        left.append(self.status_pill)

        self.counter_lbl = Gtk.Label(label="")
        self.counter_lbl.add_css_class("tts-counter-pill")
        self.counter_lbl.set_valign(Gtk.Align.CENTER)
        self.counter_lbl.set_visible(False)
        left.append(self.counter_lbl)

        header.pack_start(left)

        # Right: shortcut keycap + inspect icon button
        right = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        right.set_margin_end(6)

        keycap = Gtk.Label(label="Super + S")
        keycap.add_css_class("tts-keycap")
        keycap.set_valign(Gtk.Align.CENTER)
        keycap.set_tooltip_text("Press Super + S anywhere to read copied text")
        right.append(keycap)

        inspect_hdr_btn = Gtk.Button()
        inspect_hdr_btn.set_icon_name("edit-find-symbolic")
        inspect_hdr_btn.add_css_class("tts-circle-btn")
        inspect_hdr_btn.set_valign(Gtk.Align.CENTER)
        inspect_hdr_btn.set_tooltip_text("Inspect last cleaned speech log")
        inspect_hdr_btn.connect("clicked", lambda _b: _emit("request_last_log"))
        right.append(inspect_hdr_btn)

        header.pack_end(right)
        root.append(header)

    def _build_body(self, root):
        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        body.set_margin_start(18)
        body.set_margin_end(18)
        body.set_margin_top(10)
        body.set_margin_bottom(18)
        body.set_vexpand(True)
        root.append(body)

        # ── Left column: Editor card + Floating Playback Dock ──
        left_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        left_col.set_hexpand(True)
        left_col.set_vexpand(True)
        body.append(left_col)

        editor_card, editor_inner = _make_card(padding_h=18, padding_v=14, solid=True)
        editor_card.set_vexpand(True)
        editor_inner.set_vexpand(True)
        left_col.append(editor_card)

        # Top caption row inside editor card
        cap_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        cap_lbl = Gtk.Label(label="TEXT", xalign=0)
        cap_lbl.add_css_class("tts-section-label")
        cap_lbl.set_hexpand(True)
        cap_row.append(cap_lbl)

        self.word_lbl = Gtk.Label(label="0 words · 0 chars", xalign=1)
        self.word_lbl.add_css_class("tts-meta-label")
        cap_row.append(self.word_lbl)

        clear_btn = Gtk.Button(label="Clear")
        clear_btn.add_css_class("tts-btn-ghost")
        clear_btn.connect("clicked", self._on_clear_editor)
        cap_row.append(clear_btn)
        editor_inner.append(cap_row)

        div = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        div.add_css_class("tts-divider")
        editor_inner.append(div)

        # Clean borderless scrolled text editor
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        scroll.set_hexpand(True)
        scroll.add_css_class("tts-editor-scroll")

        self.text_view = Gtk.TextView()
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.text_view.set_top_margin(10)
        self.text_view.set_bottom_margin(12)
        self.text_view.set_left_margin(4)
        self.text_view.set_right_margin(10)
        self.text_view.set_pixels_above_lines(2)
        self.text_view.set_pixels_below_lines(6)
        self.text_view.set_pixels_inside_wrap(3)
        self.text_view.add_css_class("tts-editor")
        self.text_buf = self.text_view.get_buffer()
        self.text_buf.connect("changed", self._on_editor_changed)
        self.active_tag = self.text_buf.create_tag(
            "active_sentence",
            background="#1d3345",
            foreground="#f4f8ff",
        )
        scroll.set_child(self.text_view)
        editor_inner.append(scroll)

        # Floating Playback Dock (matches Dynamic Island pill)
        dock_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        dock_wrap.set_halign(Gtk.Align.FILL)
        left_col.append(dock_wrap)

        dock = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        dock.add_css_class("tts-dock")
        dock.set_hexpand(True)
        dock_wrap.append(dock)

        btn_read_cb = Gtk.Button()
        btn_read_cb.add_css_class("tts-btn-primary")
        cb_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        cb_icon = Gtk.Image.new_from_icon_name("edit-paste-symbolic")
        cb_icon.set_pixel_size(14)
        cb_box.append(cb_icon)
        cb_box.append(Gtk.Label(label="Read Clipboard"))
        btn_read_cb.set_child(cb_box)
        btn_read_cb.connect("clicked", lambda _b: _emit("read_clipboard"))
        dock.append(btn_read_cb)

        btn_speak = Gtk.Button()
        btn_speak.add_css_class("tts-btn-soft")
        sp_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        sp_icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic")
        sp_icon.set_pixel_size(13)
        sp_box.append(sp_icon)
        sp_box.append(Gtk.Label(label="Speak Text"))
        btn_speak.set_child(sp_box)
        btn_speak.connect("clicked", self._on_speak_editor)
        dock.append(btn_speak)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        dock.append(spacer)

        vdiv = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        vdiv.add_css_class("tts-vdivider")
        vdiv.set_valign(Gtk.Align.CENTER)
        dock.append(vdiv)

        btn_prev = Gtk.Button()
        btn_prev.set_icon_name("media-skip-backward-symbolic")
        btn_prev.add_css_class("tts-circle-btn")
        btn_prev.set_tooltip_text("Previous sentence")
        btn_prev.connect("clicked", lambda _b: _emit("prev"))
        dock.append(btn_prev)

        self.btn_play_pause = Gtk.Button()
        self.btn_play_pause.set_icon_name("media-playback-pause-symbolic")
        self.btn_play_pause.add_css_class("tts-circle-btn")
        self.btn_play_pause.add_css_class("tts-circle-main")
        self.btn_play_pause.set_tooltip_text("Pause / Resume")
        self.btn_play_pause.connect("clicked", lambda _b: _emit("toggle_pause"))
        dock.append(self.btn_play_pause)

        btn_next = Gtk.Button()
        btn_next.set_icon_name("media-skip-forward-symbolic")
        btn_next.add_css_class("tts-circle-btn")
        btn_next.set_tooltip_text("Next sentence")
        btn_next.connect("clicked", lambda _b: _emit("next"))
        dock.append(btn_next)

        btn_stop = Gtk.Button()
        btn_stop.set_icon_name("media-playback-stop-symbolic")
        btn_stop.add_css_class("tts-circle-btn")
        btn_stop.add_css_class("tts-circle-stop")
        btn_stop.set_tooltip_text("Stop playback")
        btn_stop.connect("clicked", lambda _b: _emit("stop"))
        dock.append(btn_stop)

        # ── Right column: Voice & Settings card + History card ──
        right_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        right_col.set_size_request(312, -1)
        right_col.set_vexpand(True)
        body.append(right_col)

        # Card 1: Voice & Playback Settings
        settings_card, settings_inner = _make_card(padding_h=16, padding_v=14)
        right_col.append(settings_card)

        v_lbl = Gtk.Label(label="VOICE", xalign=0)
        v_lbl.add_css_class("tts-section-label")
        settings_inner.append(v_lbl)

        self.voice_model = Gtk.StringList()
        self.voice_dd = Gtk.DropDown(model=self.voice_model)
        self.voice_dd.add_css_class("tts-dropdown")
        self.voice_dd.connect("notify::selected", self._on_voice_changed)
        settings_inner.append(self.voice_dd)

        # Speed row
        sp_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        sp_hdr.set_margin_top(4)
        sp_title = Gtk.Label(label="Speed", xalign=0)
        sp_title.add_css_class("tts-setting-title")
        sp_title.set_hexpand(True)
        sp_hdr.append(sp_title)

        self.rate_chip = Gtk.Label(label="0% · 1.00x")
        self.rate_chip.add_css_class("tts-value-chip")
        sp_hdr.append(self.rate_chip)

        btn_sp_down = Gtk.Button(label="−")
        btn_sp_down.add_css_class("tts-step-btn")
        btn_sp_down.set_tooltip_text("Slower (-0.1x)")
        btn_sp_down.connect("clicked", lambda _b: _emit("speed_delta", delta=-10))
        sp_hdr.append(btn_sp_down)

        btn_sp_up = Gtk.Button(label="+")
        btn_sp_up.add_css_class("tts-step-btn")
        btn_sp_up.set_tooltip_text("Faster (+0.1x)")
        btn_sp_up.connect("clicked", lambda _b: _emit("speed_delta", delta=10))
        sp_hdr.append(btn_sp_up)
        settings_inner.append(sp_hdr)

        self.rate_adj = Gtk.Adjustment(value=0, lower=-40, upper=80, step_increment=5, page_increment=10)
        self.rate_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.rate_adj)
        self.rate_scale.set_draw_value(False)
        self.rate_scale.add_css_class("tts-scale")
        self.rate_scale.connect("value-changed", self._on_rate_changed)
        settings_inner.append(self.rate_scale)

        # Pitch row (fallback only)
        pt_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        pt_hdr.set_margin_top(2)
        pt_title = Gtk.Label(label="Pitch", xalign=0)
        pt_title.add_css_class("tts-setting-title")
        pt_title.set_hexpand(True)
        pt_hdr.append(pt_title)

        pt_sub = Gtk.Label(label="fallback")
        pt_sub.add_css_class("tts-meta-label")
        pt_hdr.append(pt_sub)

        self.pitch_chip = Gtk.Label(label="0 Hz")
        self.pitch_chip.add_css_class("tts-value-chip-muted")
        pt_hdr.append(self.pitch_chip)
        settings_inner.append(pt_hdr)

        self.pitch_adj = Gtk.Adjustment(value=0, lower=-40, upper=40, step_increment=5, page_increment=10)
        self.pitch_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.pitch_adj)
        self.pitch_scale.set_draw_value(False)
        self.pitch_scale.add_css_class("tts-scale")
        self.pitch_scale.add_css_class("tts-scale-muted")
        self.pitch_scale.connect("value-changed", self._on_pitch_changed)
        settings_inner.append(self.pitch_scale)

        d1 = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        d1.add_css_class("tts-divider")
        d1.set_margin_top(2)
        settings_inner.append(d1)

        # Switch row 1: Floating HUD
        hud_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        hud_txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        hud_txt.set_hexpand(True)
        hl1 = Gtk.Label(label="Floating Island HUD", xalign=0)
        hl1.add_css_class("tts-setting-title")
        hl2 = Gtk.Label(label="Compact top-center controller", xalign=0)
        hl2.add_css_class("tts-setting-sub")
        hud_txt.append(hl1)
        hud_txt.append(hl2)
        hud_row.append(hud_txt)

        self.hud_switch = Gtk.Switch()
        self.hud_switch.add_css_class("tts-switch")
        self.hud_switch.set_valign(Gtk.Align.CENTER)
        self.hud_switch.connect("state-set", self._on_hud_toggled)
        hud_row.append(self.hud_switch)
        settings_inner.append(hud_row)

        # Switch row 2: Smart Text Cleaner
        cl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        cl_txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        cl_txt.set_hexpand(True)
        cl1 = Gtk.Label(label="Smart Text Cleaner", xalign=0)
        cl1.add_css_class("tts-setting-title")
        cl2 = Gtk.Label(label="Markdown, HTML, paths & code", xalign=0)
        cl2.add_css_class("tts-setting-sub")
        cl_txt.append(cl1)
        cl_txt.append(cl2)
        cl_row.append(cl_txt)

        self.clean_switch = Gtk.Switch()
        self.clean_switch.add_css_class("tts-switch")
        self.clean_switch.set_valign(Gtk.Align.CENTER)
        self.clean_switch.connect("state-set", self._on_clean_toggled)
        cl_row.append(self.clean_switch)
        settings_inner.append(cl_row)

        d2 = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        d2.add_css_class("tts-divider")
        d2.set_margin_top(2)
        settings_inner.append(d2)

        # Debug inspector action row
        dbg_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_dbg = Gtk.Button()
        btn_dbg.add_css_class("tts-btn-soft")
        dbg_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        dbg_icon = Gtk.Image.new_from_icon_name("edit-find-symbolic")
        dbg_icon.set_pixel_size(12)
        dbg_box.append(dbg_icon)
        dbg_box.append(Gtk.Label(label="Inspect Last Clean"))
        btn_dbg.set_child(dbg_box)
        btn_dbg.connect("clicked", lambda _b: _emit("request_last_log"))
        dbg_row.append(btn_dbg)

        self.log_lbl = Gtk.Label(label="0.0 / 75 MB", xalign=1)
        self.log_lbl.add_css_class("tts-meta-label")
        self.log_lbl.set_hexpand(True)
        dbg_row.append(self.log_lbl)
        settings_inner.append(dbg_row)

        # Card 2: Recent Readings History
        hist_card, hist_inner = _make_card(padding_h=14, padding_v=12)
        hist_card.set_vexpand(True)
        hist_inner.set_vexpand(True)
        right_col.append(hist_card)

        h_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        h_lbl = Gtk.Label(label="RECENT READINGS", xalign=0)
        h_lbl.add_css_class("tts-section-label")
        h_lbl.set_hexpand(True)
        h_hdr.append(h_lbl)

        h_clear = Gtk.Button(label="Clear")
        h_clear.add_css_class("tts-btn-ghost")
        h_clear.connect("clicked", lambda _b: _emit("clear_history"))
        h_hdr.append(h_clear)
        hist_inner.append(h_hdr)

        h_scroll = Gtk.ScrolledWindow()
        h_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        h_scroll.set_vexpand(True)

        self.hist_list = Gtk.ListBox()
        self.hist_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.hist_list.add_css_class("tts-history")
        self.hist_list.connect("row-activated", self._on_history_activated)
        h_scroll.set_child(self.hist_list)
        hist_inner.append(h_scroll)

    # ── UI event callbacks ──
    def _on_close_request(self, _win):
        self.win.set_visible(False)
        _emit("close")
        return True

    def _on_clear_editor(self, _btn):
        self.text_buf.set_text("")
        self._update_word_count()

    def _on_editor_changed(self, _buf):
        self._update_word_count()

    def _update_word_count(self):
        start, end = self.text_buf.get_bounds()
        txt = self.text_buf.get_text(start, end, False).strip()
        words = len(txt.split()) if txt else 0
        self.word_lbl.set_label(f"{words} words · {len(txt)} chars")

    def _on_speak_editor(self, _btn):
        start, end = self.text_buf.get_bounds()
        txt = self.text_buf.get_text(start, end, False).strip()
        _emit("speak_text", text=txt)

    def _on_voice_changed(self, dd, _param):
        if self._syncing:
            return
        idx = dd.get_selected()
        if 0 <= idx < len(self._voices):
            _emit("set_config", voice=self._voices[idx][0])

    def _on_rate_changed(self, scale):
        val = int(round(scale.get_value() / 5.0) * 5)
        self.rate_chip.set_label(_format_rate(val))
        if self._syncing:
            return
        _emit("set_config", rate=val)

    def _on_pitch_changed(self, scale):
        val = int(round(scale.get_value() / 5.0) * 5)
        self.pitch_chip.set_label(_format_pitch(val))
        if self._syncing:
            return
        _emit("set_config", pitch=val)

    def _on_hud_toggled(self, _sw, state):
        if not self._syncing:
            _emit("set_config", show_hud=bool(state))
        return False

    def _on_clean_toggled(self, _sw, state):
        if not self._syncing:
            _emit("set_config", clean_text=bool(state))
        return False

    def _on_history_activated(self, _listbox, row):
        idx = row.get_index()
        if 0 <= idx < len(self._history):
            _emit("speak_history", index=idx)

    # ── Commands from daemon ──
    def apply_init(self, msg):
        self._syncing = True
        try:
            voices = msg.get("voices") or []
            self._voices = [(v["id"], v["label"]) for v in voices]
            while self.voice_model.get_n_items() > 0:
                self.voice_model.remove(0)
            for _vid, label in self._voices:
                self.voice_model.append(label)

            self.apply_config(msg.get("config") or {})
            self.apply_history(msg.get("history") or [])
            if msg.get("log_stats"):
                self.apply_log_stats(msg["log_stats"])
            if msg.get("status"):
                self.apply_status(msg["status"])
        finally:
            self._syncing = False

    def apply_config(self, cfg):
        self._syncing = True
        try:
            vid = cfg.get("voice")
            for idx, (item_id, _label) in enumerate(self._voices):
                if item_id == vid:
                    self.voice_dd.set_selected(idx)
                    break
            rate = int(cfg.get("rate", 0))
            self.rate_adj.set_value(rate)
            self.rate_chip.set_label(_format_rate(rate))
            pitch = int(cfg.get("pitch", 0))
            self.pitch_adj.set_value(pitch)
            self.pitch_chip.set_label(_format_pitch(pitch))
            self.hud_switch.set_active(bool(cfg.get("show_hud", True)))
            self.clean_switch.set_active(bool(cfg.get("clean_text", True)))
        finally:
            self._syncing = False

    def apply_log_stats(self, stats):
        self._log_stats = stats or {}
        used = float(self._log_stats.get("total_mb", 0.0))
        cap = float(self._log_stats.get("max_mb", 75.0))
        self.log_lbl.set_label(f"{used:.1f} / {cap:.0f} MB")

    def apply_editor_text(self, text):
        self.text_buf.set_text(text or "")
        self._update_word_count()

    def apply_history(self, items):
        self._history = items or []
        while True:
            row = self.hist_list.get_row_at_index(0)
            if row is None:
                break
            self.hist_list.remove(row)

        for entry in self._history:
            row_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            t_lbl = Gtk.Label(label=entry.get("time", ""), xalign=0)
            t_lbl.add_css_class("tts-hist-time")
            top.append(t_lbl)
            row_box.append(top)

            preview = " ".join((entry.get("text") or "").split())
            if len(preview) > 74:
                preview = preview[:73].rstrip() + "…"
            p_lbl = Gtk.Label(label=preview, xalign=0)
            p_lbl.set_wrap(True)
            p_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            p_lbl.set_lines(2)
            p_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            p_lbl.add_css_class("tts-hist-preview")
            row_box.append(p_lbl)

            row = Gtk.ListBoxRow()
            row.set_child(row_box)
            self.hist_list.append(row)

    def apply_status(self, st):
        state = st.get("state", "IDLE")
        self._last_state = state
        idx = int(st.get("index", 0))
        total = int(st.get("total", 0))
        sentence = (st.get("text") or "").strip()

        for cls in ("tts-status-speaking", "tts-status-synthesizing", "tts-status-paused"):
            self.status_pill.remove_css_class(cls)

        if state == "PLAYING":
            self.status_pill.add_css_class("tts-status-speaking")
            self.status_lbl.set_label("Speaking")
            self.btn_play_pause.set_icon_name("media-playback-pause-symbolic")
        elif state == "SYNTHESIZING":
            self.status_pill.add_css_class("tts-status-synthesizing")
            self.status_lbl.set_label("Preparing")
            self.btn_play_pause.set_icon_name("media-playback-pause-symbolic")
        elif state == "PAUSED":
            self.status_pill.add_css_class("tts-status-paused")
            self.status_lbl.set_label("Paused")
            self.btn_play_pause.set_icon_name("media-playback-start-symbolic")
        else:
            self.status_lbl.set_label("Idle")
            self.btn_play_pause.set_icon_name("media-playback-pause-symbolic")

        if total > 0 and state in ("PLAYING", "SYNTHESIZING", "PAUSED"):
            self.counter_lbl.set_label(f"{idx + 1} / {total}")
            self.counter_lbl.set_visible(True)
            self._highlight_sentence(sentence)
        else:
            self.counter_lbl.set_visible(False)
            self._highlight_sentence("")

        if st.get("rate") is not None:
            self._syncing = True
            try:
                r = int(st["rate"])
                self.rate_adj.set_value(r)
                self.rate_chip.set_label(_format_rate(r))
            finally:
                self._syncing = False

    def _highlight_sentence(self, sentence):
        start, end = self.text_buf.get_bounds()
        self.text_buf.remove_tag(self.active_tag, start, end)
        if not sentence:
            return
        match = start.forward_search(sentence, Gtk.TextSearchFlags.VISIBLE_ONLY, end)
        if match:
            m_start, m_end = match
            self.text_buf.apply_tag(self.active_tag, m_start, m_end)
            self.text_view.scroll_to_iter(m_start, 0.22, False, 0.0, 0.28)

    def show_window(self):
        self.win.set_visible(True)
        self.win.present()

    def show_last_log(self, entry, stats):
        if stats:
            self.apply_log_stats(stats)
        if self._inspector_win is not None:
            try:
                self._inspector_win.destroy()
            except Exception:
                pass
            self._inspector_win = None

        dlg = Adw.Window(transient_for=self.win, modal=False)
        dlg.set_title("Last Cleaned Speech Log")
        dlg.set_default_size(900, 600)
        self._inspector_win = dlg

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.add_css_class("tts-root")
        dlg.set_content(outer)

        hdr = Adw.HeaderBar()
        hdr.add_css_class("tts-header")
        t = Gtk.Label(label="Inspect Last Clean")
        t.add_css_class("tts-title")
        hdr.set_title_widget(t)

        clear_btn = Gtk.Button(label="Clear Logs")
        clear_btn.add_css_class("tts-danger-soft")
        def _do_clear(_b):
            _emit("clear_logs")
            dlg.close()
        clear_btn.connect("clicked", _do_clear)
        hdr.pack_end(clear_btn)
        outer.append(hdr)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        body.set_margin_start(16)
        body.set_margin_end(16)
        body.set_margin_top(8)
        body.set_margin_bottom(16)
        body.set_vexpand(True)
        outer.append(body)

        # Summary card
        sum_card, sum_inner = _make_card(padding_h=16, padding_v=12)
        body.append(sum_card)

        st_stats = stats or self._log_stats or {}
        used = float(st_stats.get("total_mb", 0.0))
        cap = max(1.0, float(st_stats.get("max_mb", 75.0)))

        if entry:
            top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            meta = Gtk.Label(
                label=(
                    f"{entry.get('timestamp', '')}  ·  source: {entry.get('source', '')}  ·  "
                    f"cleaner: {'ON' if entry.get('cleaner_enabled') else 'OFF'}  ·  "
                    f"{entry.get('raw_chars', 0)} → {entry.get('clean_chars', 0)} chars"
                ),
                xalign=0,
            )
            meta.add_css_class("tts-setting-title")
            meta.set_hexpand(True)
            top_row.append(meta)

            flagged = entry.get("flagged_artifacts") or []
            badge = Gtk.Label(label=f"{len(flagged)} flagged" if flagged else "Clean · 0 flagged")
            badge.add_css_class("tts-badge-warn" if flagged else "tts-badge-ok")
            top_row.append(badge)
            sum_inner.append(top_row)

            rules = entry.get("rules_applied") or {}
            rules_str = "  ·  ".join(f"{k}: {v}" for k, v in rules.items()) or "no rules triggered"
            r_lbl = Gtk.Label(label=f"Rules: {rules_str}", xalign=0)
            r_lbl.set_wrap(True)
            r_lbl.add_css_class("tts-setting-sub")
            sum_inner.append(r_lbl)

            if flagged:
                f_str = ";  ".join(f"{a.get('kind')}: {a.get('sample')}" for a in flagged[:6])
                f_lbl = Gtk.Label(label=f"Leftovers: {f_str}", xalign=0)
                f_lbl.set_wrap(True)
                f_lbl.add_css_class("tts-meta-label")
                sum_inner.append(f_lbl)
        else:
            empty_lbl = Gtk.Label(label="No sanitized readings logged yet.", xalign=0)
            empty_lbl.add_css_class("tts-setting-sub")
            sum_inner.append(empty_lbl)

        # Storage bar
        st_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        bar = Gtk.ProgressBar()
        bar.add_css_class("tts-progress")
        bar.set_fraction(max(0.0, min(1.0, used / cap)))
        bar.set_hexpand(True)
        bar.set_valign(Gtk.Align.CENTER)
        st_row.append(bar)
        st_lbl = Gtk.Label(label=f"{used:.2f} MB / {cap:.0f} MB", xalign=1)
        st_lbl.add_css_class("tts-meta-label")
        st_row.append(st_lbl)
        sum_inner.append(st_row)

        # Side-by-side Cleaned vs Original
        panes = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        panes.set_vexpand(True)
        panes.set_homogeneous(True)
        body.append(panes)

        for title_text, body_text, accent_color in (
            ("CLEANED (SPOKEN)", (entry or {}).get("clean_text", ""), "#63ebb0"),
            ("ORIGINAL (RAW INPUT)", (entry or {}).get("raw_text", ""), "#8f9bb4"),
        ):
            card, inner = _make_card(padding_h=14, padding_v=12, solid=True)
            card.set_vexpand(True)
            inner.set_vexpand(True)
            lbl = Gtk.Label(xalign=0)
            lbl.set_markup(f'<span foreground="{accent_color}" weight="bold" size="small">{GLib.markup_escape_text(title_text)}</span>')
            inner.append(lbl)

            d = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
            d.add_css_class("tts-divider")
            inner.append(d)

            sc = Gtk.ScrolledWindow()
            sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            sc.set_vexpand(True)
            sc.add_css_class("tts-editor-scroll")
            tv = Gtk.TextView()
            tv.set_editable(False)
            tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            tv.set_top_margin(6)
            tv.set_bottom_margin(8)
            tv.set_left_margin(2)
            tv.set_right_margin(8)
            tv.set_pixels_above_lines(2)
            tv.set_pixels_below_lines(4)
            tv.set_pixels_inside_wrap(2)
            tv.add_css_class("tts-log-text")
            tv.get_buffer().set_text(body_text)
            sc.set_child(tv)
            inner.append(sc)
            panes.append(card)

        dlg.present()


def _start_stdin_reader(dash, app):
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
                if cmd == "init":
                    GLib.idle_add(dash.apply_init, msg)
                elif cmd == "show":
                    GLib.idle_add(dash.show_window)
                elif cmd == "hide":
                    GLib.idle_add(dash.win.set_visible, False)
                elif cmd == "status":
                    GLib.idle_add(dash.apply_status, msg.get("status") or {})
                elif cmd == "config":
                    GLib.idle_add(dash.apply_config, msg.get("config") or {})
                elif cmd == "history":
                    GLib.idle_add(dash.apply_history, msg.get("history") or [])
                elif cmd == "editor_text":
                    GLib.idle_add(dash.apply_editor_text, msg.get("text", ""))
                elif cmd == "log_stats":
                    GLib.idle_add(dash.apply_log_stats, msg.get("log_stats") or {})
                elif cmd == "last_log_data":
                    GLib.idle_add(dash.show_last_log, msg.get("entry"), msg.get("stats"))
                elif cmd == "quit":
                    GLib.idle_add(app.quit)
                    return
        except Exception:
            pass
        GLib.idle_add(app.quit)

    threading.Thread(target=reader, daemon=True).start()


def main():
    demo = "--demo" in sys.argv
    GLib.set_prgname("io.github.clipboardtts")
    GLib.set_application_name("Voice Reader")
    app = Adw.Application(
        application_id="io.github.clipboardtts",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )
    failed = [False]

    def on_activate(adw_app):
        if Gdk.Display.get_default() is None:
            print("[TTS UI] No graphical display available (DISPLAY/WAYLAND_DISPLAY unset).", file=sys.stderr, flush=True)
            failed[0] = True
            adw_app.quit()
            return
        try:
            dash = TTSDashboard(adw_app)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            failed[0] = True
            adw_app.quit()
            return
        adw_app.hold()
        if demo:
            dash.apply_init({
                "voices": [
                    {"id": "af_heart", "label": "Heart (US Female - Best Default)"},
                    {"id": "af_bella", "label": "Bella (US Female - Warm & Natural)"},
                    {"id": "am_michael", "label": "Michael (US Male - Natural Studio)"},
                ],
                "config": {
                    "voice": "af_heart",
                    "rate": 50,
                    "pitch": 0,
                    "show_hud": True,
                    "clean_text": True,
                },
                "history": [
                    {"time": "18:47:59", "text": "I have built and added the speech cleaner along with a size capped debug log."},
                    {"time": "18:45:35", "text": "Update Complete. Check tts_sanitizer.py and github.com. Code block skipped."},
                    {"time": "18:42:17", "text": "Your text to speech project is now fully synced with GitHub."},
                ],
                "log_stats": {"total_mb": 0.04, "max_mb": 75.0, "usage_pct": 0.05},
                "status": {
                    "state": "PLAYING",
                    "index": 1,
                    "total": 12,
                    "rate": 50,
                    "text": "For file links and file paths, it strips the hidden full path and reads only the final filename.",
                },
            })
            dash.apply_editor_text(
                "I have built and added the speech cleaner along with a size capped debug log, restarted your text to speech service, verified it live, and pushed everything to GitHub.\n\n"
                "For file links and file paths, it strips the hidden full path and reads only the final filename. Code blocks are skipped automatically while plain text blocks are read naturally.\n\n"
                "Press Super + S anywhere to read your copied text aloud."
            )
            dash.show_window()
        else:
            _start_stdin_reader(dash, adw_app)
            _emit("ready")

    app.connect("activate", on_activate)
    app.run([])
    if failed[0]:
        sys.exit(1)


if __name__ == "__main__":
    main()
