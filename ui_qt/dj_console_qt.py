"""Consola retro 3-Deck AI DJ para PySide6 (reproductor, voz/vibe, cola y EQ)."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QModelIndex, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from i18n import tr
from skin_manager import Skin
from ui.callbacks import _clip, _format_mmss
from ui_qt.models import BlockPlaylistModel
from ui_qt.widgets_qt import (
    GraphicEqWidget,
    RetroSliderWidget,
    StageVisualizerWidget,
    XpBarWidget,
    make_button,
    make_lcd_label,
    make_speaker_icon,
    set_widget_active,
)


def _deck_panel(margins: tuple[int, int, int, int] = (6, 5, 6, 6), spacing: int = 4) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("DeckPanel")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(*margins)
    lay.setSpacing(spacing)
    return frame, lay


def _popup_tool_btn(text: str) -> tuple[QToolButton, QMenu]:
    btn = QToolButton()
    btn.setText(text)
    btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    menu = QMenu(btn)
    btn.setMenu(menu)
    return btn, menu


class DJConsoleWidget(QWidget):
    """Consola 3-Deck AI DJ (usada en la pestaña 'AI DJ' y en modo Mini Winamp)."""

    cfg_requested = Signal()
    eq_toggled_view = Signal()
    mini_full_requested = Signal()
    zoom_cycled = Signal()
    mood_submitted = Signal(str)
    playlist_jumped = Signal(int)
    save_playlist_requested = Signal()
    queue_remove_requested = Signal(int)
    queue_clear_requested = Signal()
    sleep_timer_selected = Signal(str)
    lyrics_toggled = Signal(bool)

    def __init__(
        self,
        skin: Skin,
        *,
        initial_volume: float = 100.0,
        initial_dj_volume: float = 100.0,
        initial_eq_enabled: bool = True,
        initial_eq_gains: Optional[list[float]] = None,
        initial_visualizer_live_fft: bool = True,
        initial_visualizer_gpu_shader: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._skin = skin
        self._track_artist = "TIDALFAST AI DJ"
        self._track_title = tr("dj.standby_title")
        self._marquee_offset = 0
        self._window_visible = True
        self._eq_visible = False
        self._is_mini_mode = False
        self._rpg_level = 1
        self._rpg_xp = 0
        self._ai_model_label = ""
        self._last_pos = 0.0
        self._last_dur = 0.0
        self._last_affinities = 0
        self._has_custom_track = False
        self._has_custom_tag = False
        self._has_custom_status = False
        self._has_custom_script = False
        self._queue_items: list[object] = []
        self._sleep_state: dict[str, object] = {"mode": "off", "active": False, "remaining_seconds": None}
        self._save_playlist_busy: bool = False

        self._marquee_timer = QTimer(self)
        self._marquee_timer.setInterval(260)
        self._marquee_timer.timeout.connect(self._tick_marquee)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 8, 6, 8)
        outer.setSpacing(6)

        # ---- CABECERA AI DJ CON INDICADOR LVL / XP (solo vista AI DJ en FULL) ----
        self.rpg_header_frame = QFrame()
        self.rpg_header_frame.setObjectName("VolBlock")
        rpg_hdr = QHBoxLayout(self.rpg_header_frame)
        rpg_hdr.setContentsMargins(2, 0, 2, 2)
        rpg_hdr.setSpacing(8)
        self.dj_view_title = QLabel(tr("dj.page_title"))
        self.dj_view_title.setObjectName("SectionTitle")
        self.lbl_ai_model = make_lcd_label(tr("dj.model_badge", model=tr("dj.model_none")), "LcdBadgeText")
        self.lbl_lvl_xp = make_lcd_label(tr("dj.lvl_xp_badge", level=1, xp=0), "LcdBadgeAccent")
        rpg_hdr.addWidget(self.dj_view_title)
        rpg_hdr.addStretch(1)
        rpg_hdr.addWidget(self.lbl_ai_model)
        rpg_hdr.addWidget(self.lbl_lvl_xp)
        outer.addWidget(self.rpg_header_frame)

        # ---- DECK 1: REPRODUCTOR + HUD RPG ----
        self.deck1, d1_lay = _deck_panel((6, 6, 6, 6), 5)
        d1_top = QHBoxLayout()
        d1_top.setSpacing(6)

        self.stage = StageVisualizerWidget(
            skin,
            live_fft_enabled=initial_visualizer_live_fft,
            gpu_shader_enabled=initial_visualizer_gpu_shader,
        )
        d1_top.addWidget(self.stage, 0, Qt.AlignmentFlag.AlignTop)

        self.cover_label = QLabel("♪")
        self.cover_label.setObjectName("CoverFallback")
        self.cover_label.setFixedSize(62, 74)
        self.cover_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        d1_top.addWidget(self.cover_label, 0, Qt.AlignmentFlag.AlignTop)

        d1_right = QVBoxLayout()
        d1_right.setSpacing(3)

        self.marquee_label = make_lcd_label(f"TIDALFAST AI DJ — {tr('dj.standby_title')}", "LcdLabel", ignored_h=True)
        d1_right.addWidget(self.marquee_label)

        hud_row = QHBoxLayout()
        hud_row.setSpacing(4)
        self.lbl_lvl = make_lcd_label(tr("dj.lvl_short", level=1), "LcdBadgeAccent")
        self.lbl_xp = make_lcd_label(tr("dj.xp_short", xp=0), "LcdBadgeText")
        self.lbl_tag = make_lcd_label(tr("dj.standby_tag"), "LcdBadgeTag")
        self.lbl_quality = QLabel("HI-RES")
        self.lbl_quality.setObjectName("MutedLabel")
        self.lbl_quality.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.dj_quality_btn, self.dj_quality_menu = _popup_tool_btn("MAX ▾")

        for w in (self.lbl_lvl, self.lbl_xp, self.lbl_tag):
            hud_row.addWidget(w)
        hud_row.addStretch(1)
        hud_row.addWidget(self.lbl_quality)
        hud_row.addWidget(self.dj_quality_btn)
        d1_right.addLayout(hud_row)

        self.xp_bar = XpBarWidget(skin)
        d1_right.addWidget(self.xp_bar)

        util_row = QHBoxLayout()
        util_row.setSpacing(4)
        self.btn_cfg = make_button("CFG", slot=self.cfg_requested.emit)
        self.btn_eq = make_button("EQ", slot=self.eq_toggled_view.emit)
        self.dj_out_btn, self.dj_out_menu = _popup_tool_btn("OUT ▾")
        self.dj_out_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.dj_out_btn.setIconSize(QSize(13, 13))
        self.dj_out_btn.setIcon(make_speaker_icon(skin.button_fg, size=13, exclusive=False))
        self.btn_zoom = make_button("1x", slot=self.zoom_cycled.emit)
        self.btn_mini_full = make_button("MINI", slot=self.mini_full_requested.emit)

        for w in (self.btn_cfg, self.btn_eq, self.dj_out_btn):
            util_row.addWidget(w)
        util_row.addStretch(1)
        util_row.addWidget(self.btn_zoom)
        util_row.addWidget(self.btn_mini_full)
        d1_right.addLayout(util_row)

        d1_top.addLayout(d1_right, 1)
        d1_lay.addLayout(d1_top)

        self.vol_block = QFrame()
        self.vol_block.setObjectName("VolBlock")
        vol_grid = QGridLayout(self.vol_block)
        vol_grid.setContentsMargins(0, 2, 0, 2)
        vol_grid.setHorizontalSpacing(8)
        vol_grid.setVerticalSpacing(4)
        vol_grid.setColumnStretch(1, 1)

        def _add_vol_row(row: int, prefix: str, val: float, obj: str) -> tuple[QLabel, RetroSliderWidget]:
            lbl = QLabel(f"{prefix} {int(round(val))}%")
            lbl.setObjectName(obj)
            lbl.setFixedWidth(72)
            sld = RetroSliderWidget(skin, minimum=0.0, maximum=100.0, value=val)
            sld.setMinimumWidth(140)
            vol_grid.addWidget(lbl, row, 0)
            vol_grid.addWidget(sld, row, 1)
            return lbl, sld

        self.vol_label, self.vol_slider = _add_vol_row(0, "MUS", initial_volume, "MutedLabel")
        self.dj_vol_label, self.dj_vol_slider = _add_vol_row(1, "DJ", initial_dj_volume, "AccentLabel")
        d1_lay.addWidget(self.vol_block)

        self.seek_slider = RetroSliderWidget(skin, minimum=0.0, maximum=100.0, value=0.0, is_seek=True)
        d1_lay.addWidget(self.seek_slider)

        tr_row = QHBoxLayout()
        tr_row.setSpacing(3)
        self.btn_prev = make_button("|<")
        self.btn_play = make_button("▶")
        self.btn_pause = make_button("||")
        self.btn_stop = make_button("■")
        self.btn_next = make_button(">|")
        self.btn_start_vibe = make_button(tr("bar.start_dj"), obj_name="AccentButton")
        self.btn_like = make_button(tr("dj.btn_like_xp"), obj_name="AccentButton")
        self.btn_nope = make_button(tr("dj.btn_nope"), obj_name="DangerButton")

        for b in (self.btn_prev, self.btn_play, self.btn_pause, self.btn_stop, self.btn_next):
            tr_row.addWidget(b)
        tr_row.addSpacing(4)
        tr_row.addWidget(self.btn_start_vibe, 1)
        tr_row.addWidget(self.btn_like)
        tr_row.addWidget(self.btn_nope)
        d1_lay.addLayout(tr_row)
        outer.addWidget(self.deck1)

        # ---- DECK 2: DJ VOICE & VIBE ----
        self.deck2, d2_lay = _deck_panel()
        self.d2_hdr = QLabel(tr("dj.deck_voice_hdr"))
        self.d2_hdr.setObjectName("DeckHeader")
        self.d2_hdr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        d2_lay.addWidget(self.d2_hdr)

        d2_ctrl = QHBoxLayout()
        d2_ctrl.setSpacing(4)
        self.btn_auto_dj = make_button(tr("bar.dj_on"))
        self.btn_mute_dj = make_button(tr("dj.btn_voice"))
        self.btn_lock = make_button(tr("dj.btn_lock"))
        self.status_lcd = make_lcd_label(tr("dj.idle_status"), "LcdLabel", ignored_h=True)
        self.btn_test_voice = make_button(tr("dj.btn_test_voice"))
        self.btn_speak = make_button("🎙")
        for w, stretch in (
            (self.btn_auto_dj, 0),
            (self.btn_mute_dj, 0),
            (self.btn_lock, 0),
            (self.status_lcd, 1),
            (self.btn_test_voice, 0),
            (self.btn_speak, 0),
        ):
            d2_ctrl.addWidget(w, stretch)
        d2_lay.addLayout(d2_ctrl)

        self.script_box = make_lcd_label(tr("dj.initial_script"), "LcdScriptBox", word_wrap=True)
        d2_lay.addWidget(self.script_box)

        mood_frame = QFrame()
        mood_frame.setObjectName("MoodFrame")
        mood_lay = QHBoxLayout(mood_frame)
        mood_lay.setContentsMargins(6, 2, 2, 2)
        mood_lay.setSpacing(4)
        self.mood_prefix = QLabel(">")
        self.mood_prefix.setObjectName("AccentLabel")
        self.mood_entry = QLineEdit()
        self.mood_entry.setPlaceholderText(tr("dj.mood_placeholder"))
        self.mood_entry.returnPressed.connect(self._submit_mood)
        self.btn_mood_go = make_button(tr("dj.mood_go"), slot=self._submit_mood)
        mood_lay.addWidget(self.mood_prefix)
        mood_lay.addWidget(self.mood_entry, 1)
        mood_lay.addWidget(self.btn_mood_go)
        d2_lay.addWidget(mood_frame)
        outer.addWidget(self.deck2)

        # ---- DECK 3: PLAYLIST DEL BLOQUE / COLA ----
        self.deck3, d3_lay = _deck_panel()
        self.d3_hdr = QLabel(tr("dj.deck_playlist_hdr"))
        self.d3_hdr.setObjectName("DeckHeader")
        self.d3_hdr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        d3_lay.addWidget(self.d3_hdr)

        self.pl_model = BlockPlaylistModel(skin, self)
        self.pl_view = QListView()
        self.pl_view.setObjectName("LcdListView")
        self.pl_view.setModel(self.pl_model)
        self.pl_view.setUniformItemSizes(True)
        self.pl_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.pl_view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.pl_view.doubleClicked.connect(self._on_pl_double_clicked)
        d3_lay.addWidget(self.pl_view, 1)

        pl_footer = QHBoxLayout()
        pl_footer.setSpacing(3)
        self.btn_pl_xp = make_button(tr("dj.btn_pl_xp"), obj_name="AccentButton")
        self.btn_pl_nope = make_button(tr("dj.btn_pl_nope"), obj_name="DangerButton")
        self.btn_pl_vibe = make_button(tr("dj.btn_pl_vibe"))
        self.btn_pl_stop = make_button(tr("dj.btn_pl_stop"))
        self.btn_save_playlist = make_button(
            tr("dj.btn_save_playlist"),
            tooltip=tr("dj.btn_save_playlist_tooltip"),
            slot=self.save_playlist_requested.emit,
        )
        self.btn_queue_menu, self.queue_menu = _popup_tool_btn(tr("queue.badge", count=0))
        self.btn_queue_menu.setToolTip(tr("queue.tooltip"))
        self.queue_menu.aboutToShow.connect(self._rebuild_queue_menu)
        self.btn_queue_menu.setVisible(False)
        self.btn_sleep_timer, self.sleep_timer_menu = _popup_tool_btn(tr("sleep.label_off"))
        self.btn_sleep_timer.setToolTip(tr("sleep.tooltip"))
        self.sleep_timer_menu.aboutToShow.connect(self._rebuild_sleep_timer_menu)
        self.btn_lyrics = make_button(
            tr("lyrics.toggle_btn"),
            tooltip=tr("lyrics.toggle_tooltip"),
        )
        self.btn_lyrics.setCheckable(True)
        self.btn_lyrics.setChecked(False)
        self.btn_lyrics.toggled.connect(self.lyrics_toggled.emit)
        self.pl_counter_lbl = make_lcd_label(tr("dj.affinities_counter", pos="00:00", dur="00:00", count=0))
        for b in (
            self.btn_pl_xp,
            self.btn_pl_nope,
            self.btn_pl_vibe,
            self.btn_pl_stop,
            self.btn_save_playlist,
            self.btn_queue_menu,
            self.btn_sleep_timer,
            self.btn_lyrics,
        ):
            pl_footer.addWidget(b)
        pl_footer.addStretch(1)
        pl_footer.addWidget(self.pl_counter_lbl)
        d3_lay.addLayout(pl_footer)
        outer.addWidget(self.deck3, 1)

        # ---- PANEL EQ DESPLEGABLE ----
        self.eq_widget = GraphicEqWidget(
            skin, gains=initial_eq_gains, enabled=initial_eq_enabled, parent=self
        )
        self.eq_widget.setVisible(False)
        outer.addWidget(self.eq_widget)

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        for w in (self.stage, self.xp_bar, self.vol_slider, self.dj_vol_slider, self.seek_slider, self.pl_model, self.eq_widget):
            w.set_skin(skin)
        self.refresh_out_icon(self.dj_out_btn.property("active") == "true")

    def refresh_out_icon(self, exclusive: bool) -> None:
        color = self._skin.button_active_fg if exclusive else self._skin.button_fg
        self.dj_out_btn.setIcon(make_speaker_icon(color, size=13, exclusive=exclusive))

    def set_window_visible(self, visible: bool) -> None:
        self._window_visible = bool(visible)
        self.stage.set_window_visible(visible)
        self._sync_marquee_timer()

    def apply_scale(self, scale: float) -> None:
        self.stage.set_scale(scale)
        clamped = max(1.0, min(2.2, scale))
        self.cover_label.setFixedSize(int(round(62 * clamped)), int(round(74 * clamped)))

    def set_eq_visible(self, visible: bool) -> None:
        self._eq_visible = bool(visible)
        self.eq_widget.setVisible(self._eq_visible)
        set_widget_active(self.btn_eq, self._eq_visible)

    def is_eq_visible(self) -> bool:
        return self._eq_visible

    def set_cover_pixmap(self, pix: Optional[QPixmap]) -> None:
        if pix is None or pix.isNull():
            self.cover_label.setPixmap(QPixmap())
            self.cover_label.setText("♪")
        else:
            scaled = pix.scaled(
                self.cover_label.size(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.cover_label.setText("")
            self.cover_label.setPixmap(scaled)

    def set_mini_mode(self, is_mini: bool) -> None:
        """Oculta el indicador RPG (LVL/XP) en modo MINI para que sea exclusivo de la vista AI DJ."""
        self._is_mini_mode = bool(is_mini)
        show_rpg = not self._is_mini_mode
        for w in (self.rpg_header_frame, self.lbl_lvl, self.lbl_xp, self.xp_bar):
            w.setVisible(show_rpg)

    def update_rpg_stats(self, level: int, xp: int, progress: float) -> None:
        self._rpg_level = int(level)
        self._rpg_xp = int(xp)
        self.lbl_lvl.setText(tr("dj.lvl_short", level=self._rpg_level))
        self.lbl_xp.setText(tr("dj.xp_short", xp=self._rpg_xp))
        self.lbl_lvl_xp.setText(tr("dj.lvl_xp_badge", level=self._rpg_level, xp=self._rpg_xp))
        self.xp_bar.set_progress(progress)

    def set_ai_model_label(self, model_label: str) -> None:
        self._ai_model_label = str(model_label or "").strip()
        shown = self._ai_model_label or tr("dj.model_none")
        self.lbl_ai_model.setText(tr("dj.model_badge", model=shown))

    def retranslate_ui(self) -> None:
        """Actualiza en vivo todos los textos de la consola AI DJ al idioma activo."""
        self.dj_view_title.setText(tr("dj.page_title"))
        self.set_ai_model_label(self._ai_model_label)
        self.lbl_lvl.setText(tr("dj.lvl_short", level=self._rpg_level))
        self.lbl_xp.setText(tr("dj.xp_short", xp=self._rpg_xp))
        self.lbl_lvl_xp.setText(tr("dj.lvl_xp_badge", level=self._rpg_level, xp=self._rpg_xp))
        if not self._has_custom_track:
            self._track_title = tr("dj.standby_title")
            self._update_marquee_text()
        if not self._has_custom_tag:
            self.lbl_tag.setText(tr("dj.standby_tag"))
        if not self._has_custom_status:
            self.status_lcd.setText(tr("dj.idle_status"))
        if not self._has_custom_script:
            self.script_box.setText(tr("dj.initial_script"))

        for w, key in (
            (self.btn_like, "dj.btn_like_xp"),
            (self.btn_nope, "dj.btn_nope"),
            (self.d2_hdr, "dj.deck_voice_hdr"),
            (self.btn_lock, "dj.btn_lock"),
            (self.btn_test_voice, "dj.btn_test_voice"),
            (self.btn_mood_go, "dj.mood_go"),
            (self.d3_hdr, "dj.deck_playlist_hdr"),
            (self.btn_pl_xp, "dj.btn_pl_xp"),
            (self.btn_pl_nope, "dj.btn_pl_nope"),
            (self.btn_pl_vibe, "dj.btn_pl_vibe"),
            (self.btn_pl_stop, "dj.btn_pl_stop"),
            (self.btn_save_playlist, "dj.btn_save_playlist"),
            (self.btn_lyrics, "lyrics.toggle_btn"),
        ):
            w.setText(tr(key))

        for w, key in (
            (self.btn_cfg, "dj.btn_cfg_tooltip"),
            (self.btn_eq, "dj.btn_eq_tooltip"),
            (self.btn_zoom, "dj.btn_zoom_tooltip"),
            (self.btn_like, "bar.like_tooltip"),
            (self.btn_nope, "bar.dislike_tooltip"),
            (self.btn_prev, "bar.prev_tooltip"),
            (self.btn_play, "bar.play_pause_tooltip"),
            (self.btn_pause, "bar.play_pause_tooltip"),
            (self.btn_stop, "bar.stop_tooltip"),
            (self.btn_next, "bar.next_tooltip"),
            (self.btn_speak, "bar.speak_tooltip"),
            (self.btn_save_playlist, "dj.btn_save_playlist_tooltip"),
            (self.btn_queue_menu, "queue.tooltip"),
            (self.btn_sleep_timer, "sleep.tooltip"),
            (self.btn_lyrics, "lyrics.toggle_tooltip"),
        ):
            w.setToolTip(tr(key))

        self.set_queue_items(self._queue_items)
        self.set_sleep_timer_state(self._sleep_state)

        self.mood_entry.setPlaceholderText(tr("dj.mood_placeholder"))
        self.pl_model.retranslate_ui()
        self.update_counters(self._last_pos, self._last_dur, self._last_affinities)
        self.eq_widget.retranslate_ui()

    def set_track_text(self, artist: str, title: str) -> None:
        self._has_custom_track = True
        self._track_artist = artist
        self._track_title = title
        self._marquee_offset = 0
        self._update_marquee_text()
        self._sync_marquee_timer()

    def update_counters(self, position: float, duration: float, affinity_count: int) -> None:
        self._last_pos = float(position)
        self._last_dur = float(duration)
        self._last_affinities = int(affinity_count)
        self.pl_counter_lbl.setText(
            tr("dj.affinities_counter", pos=_format_mmss(position), dur=_format_mmss(duration), count=affinity_count)
        )

    def _sync_marquee_timer(self) -> None:
        full = f"{self._track_artist} — {self._track_title}".upper()
        should_run = self._window_visible and self.isVisible() and len(full) > 34
        if should_run:
            if not self._marquee_timer.isActive():
                self._marquee_timer.start()
        elif self._marquee_timer.isActive():
            self._marquee_timer.stop()

    def _tick_marquee(self) -> None:
        if not self._window_visible or not self.isVisible():
            self._marquee_timer.stop()
            return
        self._marquee_offset += 1
        self._update_marquee_text()

    def _update_marquee_text(self) -> None:
        full = f"{self._track_artist} — {self._track_title}".upper()
        max_chars = 36
        if len(full) <= max_chars:
            self.marquee_label.setText(full)
            return
        padded = full + "   ***   "
        start = self._marquee_offset % len(padded)
        self.marquee_label.setText((padded + padded)[start : start + max_chars])

    def hideEvent(self, event) -> None:
        self._marquee_timer.stop()
        super().hideEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_marquee_timer()

    def _submit_mood(self) -> None:
        txt = self.mood_entry.text().strip()
        if txt:
            self.mood_entry.clearFocus()
            self.mood_submitted.emit(txt)

    def set_save_playlist_busy(self, busy: bool) -> None:
        self._save_playlist_busy = bool(busy)
        self.btn_save_playlist.setEnabled(not self._save_playlist_busy)

    def set_queue_items(self, items: list[object]) -> None:
        self._queue_items = list(items)
        count = len(self._queue_items)
        self.btn_queue_menu.setText(tr("queue.badge", count=count))
        self.btn_queue_menu.setVisible(count > 0)
        set_widget_active(self.btn_queue_menu, count > 0)

    def _rebuild_queue_menu(self) -> None:
        self.queue_menu.clear()
        if not self._queue_items:
            empty_act = self.queue_menu.addAction(tr("queue.empty"))
            empty_act.setEnabled(False)
            return
        for idx, track in enumerate(self._queue_items[:12]):
            title = str(getattr(track, "title", "?"))
            artist = str(getattr(track, "artist", ""))
            label = f"{artist} — {title}" if artist else title
            act = self.queue_menu.addAction(tr("queue.remove_item", title=_clip(label, 38)))
            act.triggered.connect(lambda _=False, i=idx: self.queue_remove_requested.emit(i))
        self.queue_menu.addSeparator()
        act_clear = self.queue_menu.addAction(tr("queue.clear"))
        act_clear.triggered.connect(self.queue_clear_requested.emit)

    def set_sleep_timer_state(self, state: dict[str, object]) -> None:
        self._sleep_state = dict(state or {"mode": "off", "active": False})
        mode = str(self._sleep_state.get("mode", "off"))
        active = bool(self._sleep_state.get("active", mode != "off"))
        if not active or mode == "off":
            self.btn_sleep_timer.setText(tr("sleep.label_off"))
        elif mode == "end_of_block":
            self.btn_sleep_timer.setText(tr("sleep.badge_eob"))
        else:
            rem = self._sleep_state.get("remaining_seconds")
            mins = max(1, int(round(float(rem) / 60.0))) if isinstance(rem, (int, float)) else int(mode.rstrip("m") or 0)
            self.btn_sleep_timer.setText(tr("sleep.badge_min", mins=mins))
        set_widget_active(self.btn_sleep_timer, active)

    def _rebuild_sleep_timer_menu(self) -> None:
        self.sleep_timer_menu.clear()
        current_mode = str(self._sleep_state.get("mode", "off"))
        for mode, key in (
            ("off", "sleep.off"),
            ("15m", "sleep.15m"),
            ("30m", "sleep.30m"),
            ("60m", "sleep.60m"),
            ("end_of_block", "sleep.end_of_block"),
        ):
            mark = "✓ " if mode == current_mode else "   "
            act = self.sleep_timer_menu.addAction(f"{mark}{tr(key)}")
            act.triggered.connect(lambda _=False, m=mode: self.sleep_timer_selected.emit(m))

    def _on_pl_double_clicked(self, index: QModelIndex) -> None:
        if index.isValid() and not self.pl_model.is_placeholder():
            self.playlist_jumped.emit(index.row())
