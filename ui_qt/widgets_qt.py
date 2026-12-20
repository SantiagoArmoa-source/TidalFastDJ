"""Widgets pintados a medida con `QPainter` (espectro 60 FPS, sliders retro, EQ 10 bandas, XP, logo)."""

from __future__ import annotations

import logging
import math
import random
import time
from typing import Callable, Optional, Sequence

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QMouseEvent, QPainter, QPaintEvent, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from audio_engine import EQ_FREQUENCIES, EQ_MAX_DB, EQ_MIN_DB
from i18n import tr
from skin_manager import Skin
from ui.callbacks import EQ_BAND_LABELS, EQ_PRESETS, _format_mmss

try:
    from PySide6.QtOpenGL import QOpenGLBuffer, QOpenGLShader, QOpenGLShaderProgram
    from PySide6.QtOpenGLWidgets import QOpenGLWidget
except ImportError:  # pragma: no cover - optional OpenGL module fallback
    QOpenGLBuffer = None  # type: ignore[assignment,misc]
    QOpenGLShader = None  # type: ignore[assignment,misc]
    QOpenGLShaderProgram = None  # type: ignore[assignment,misc]
    QOpenGLWidget = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

_GL_VERTEX_SRC = """
#version 120
attribute vec2 a_pos;
varying vec2 v_uv;
void main() {
    v_uv = a_pos * 0.5 + 0.5;
    gl_Position = vec4(a_pos, 0.0, 1.0);
}
"""

_GL_FRAGMENT_SRC = """
#version 120
varying vec2 v_uv;
uniform float u_levels[14];
uniform float u_peaks[14];
uniform vec3 u_bg;
uniform vec3 u_low;
uniform vec3 u_mid;
uniform vec3 u_high;
uniform vec3 u_peak;
uniform vec3 u_accent;
uniform int u_state;
uniform float u_time;
uniform vec2 u_resolution;

float get_level(int idx) {
    float v = 0.0;
    for (int i = 0; i < 14; ++i) {
        if (i == idx) {
            v = u_levels[i];
        }
    }
    return clamp(v, 0.0, 1.0);
}

float get_peak(int idx) {
    float v = 0.0;
    for (int i = 0; i < 14; ++i) {
        if (i == idx) {
            v = u_peaks[i];
        }
    }
    return clamp(v, 0.0, 1.0);
}

float sd_round_box(vec2 p, vec2 b, float r) {
    vec2 q = abs(p) - b + vec2(r);
    return length(max(q, vec2(0.0))) + min(max(q.x, q.y), 0.0) - r;
}

vec3 bar_palette(float h, float fidx) {
    float t = clamp(h, 0.0, 1.0);
    vec3 grad = (t < 0.52)
        ? mix(u_low, u_mid, t / 0.52)
        : mix(u_mid, u_high, (t - 0.52) / 0.48);

    if (u_state == 1) {
        // Speaking: warm amber/crimson shift on upper energy while honoring active skin.
        vec3 amber = mix(u_mid, vec3(1.0, 0.52, 0.14), 0.58);
        vec3 crimson = mix(u_high, vec3(1.0, 0.14, 0.24), 0.62);
        vec3 speak_grad = (t < 0.48)
            ? mix(amber, u_mid, 0.35 * (1.0 - t / 0.48))
            : mix(amber, crimson, (t - 0.48) / 0.52);
        grad = mix(grad, speak_grad, 0.75);
    } else if (u_state == 2) {
        // Thinking: luminous accent sweep across bars.
        float wave = 0.5 + 0.5 * sin(u_time * 3.2 - fidx * 0.52);
        grad = mix(u_accent, mix(u_mid, u_accent, 0.55), wave * 0.65);
        grad = mix(grad, u_peak, 0.18 * pow(max(t, 0.0), 1.6));
    }
    return grad;
}

void main() {
    float bars = 14.0;
    float segs = 10.0;
    float baseline = 0.19;
    float top_y = 0.96;
    float bar_span = top_y - baseline;

    float bar_pos = v_uv.x * bars;
    int idx = int(clamp(floor(bar_pos), 0.0, 13.0));
    float fx = fract(bar_pos);
    float fidx = float(idx);

    float lvl = get_level(idx);
    float pk = get_peak(idx);

    float bass = (get_level(0) + get_level(1) + get_level(2)) * 0.3333;
    float total_energy = clamp(bass + (get_level(5) + get_level(6)) * 0.25, 0.0, 1.0);
    float breath = 0.5 + 0.5 * sin(u_time * 1.45);
    float aa_px = 1.0 / max(min(u_resolution.x, u_resolution.y), 32.0);
    float aa_cell = clamp(aa_px * 2.2, 0.015, 0.065);

    // 1. Subtle bass-reactive ambient backdrop + horizon glow + vignette.
    vec3 col = u_bg;
    float vig_d = length((v_uv - vec2(0.5, 0.44)) * vec2(1.08, 1.18));
    float vig = 1.0 - smoothstep(0.35, 1.08, vig_d) * 0.28;
    col *= vig;

    vec2 horizon_p = (v_uv - vec2(0.5, baseline)) * vec2(1.05, 2.25);
    float horizon_glow = exp(-dot(horizon_p, horizon_p) * 2.8);
    float amb_strength = 0.07 + 0.18 * bass + 0.045 * breath;
    vec3 amb_col = (u_state == 1)
        ? mix(u_mid, vec3(1.0, 0.34, 0.14), 0.45)
        : ((u_state == 2) ? u_accent : mix(u_low, u_accent, 0.45));
    col += amb_col * horizon_glow * amb_strength;

    // Subtle horizontal scanlines + faint oscilloscope grid.
    float px_y = v_uv.y * max(u_resolution.y, 48.0);
    float scan = 0.96 + 0.04 * sin(px_y * 3.14159);
    float grid_y = exp(-pow(abs(fract((v_uv.y - baseline) / bar_span * 4.0) - 0.5) * 2.0, 2.0) * 60.0);
    float grid_x = exp(-pow(abs(fx - 0.5) * 2.0, 2.0) * 140.0);
    float grid_mask = step(baseline, v_uv.y) * step(v_uv.y, top_y);
    col += mix(u_accent, u_mid, 0.35) * (grid_y * 0.032 + grid_x * 0.012) * grid_mask;

    // 2. Main spectrum zone (rounded glowing LED segments + cross-bar bloom).
    if (v_uv.y >= baseline - 0.012) {
        float h = clamp((v_uv.y - baseline) / bar_span, 0.0, 1.0);
        float seg_pos = h * segs;
        float seg_idx = floor(clamp(seg_pos, 0.0, segs - 1.0));
        float fy = fract(seg_pos);
        float seg_h = (seg_idx + 0.5) / segs;

        // Cross-bar soft bloom from current + adjacent bars.
        float halo = 0.0;
        vec3 halo_col = vec3(0.0);
        for (int off = -1; off <= 1; ++off) {
            int nidx = idx + off;
            if (nidx >= 0 && nidx < 14) {
                float nlvl = get_level(nidx);
                if (nlvl > 0.015) {
                    float ncx = float(nidx) + 0.5;
                    float dx = (bar_pos - ncx);
                    float dy = max(0.0, h - nlvl);
                    float falloff_x = exp(-dx * dx * 2.15);
                    float falloff_y = exp(-dy * dy * 18.0) * (0.45 + 0.55 * smoothstep(0.0, max(nlvl, 0.02), h));
                    float w = falloff_x * falloff_y * (0.14 + 0.24 * nlvl);
                    halo += w;
                    halo_col += bar_palette(min(h, nlvl), float(nidx)) * w;
                }
            }
        }
        col += halo_col * (0.95 + 0.15 * total_energy);

        // Rounded LED segment SDF in cell space.
        vec2 cell_p = vec2(fx - 0.5, fy - 0.5);
        float cell_sd = sd_round_box(cell_p, vec2(0.39, 0.37), 0.11);
        float cell_alpha = 1.0 - smoothstep(-aa_cell, aa_cell, cell_sd);

        vec3 base_col = bar_palette(seg_h, fidx);
        float lit_pos = lvl * segs;
        float seg_fill = clamp(lit_pos - seg_idx, 0.0, 1.0);
        float lit_alpha = smoothstep(0.04, 0.42, seg_fill);

        if (v_uv.y >= baseline && v_uv.y <= top_y) {
            // Subtle dark recessed slot for unlit segments.
            vec3 off_col = mix(u_bg, base_col, 0.055);
            float core = 0.78 + 0.34 * (1.0 - clamp(length(cell_p * vec2(1.4, 1.8)), 0.0, 1.0));
            float bevel = 1.0 + 0.22 * smoothstep(0.0, 0.32, fy) * (1.0 - smoothstep(0.32, 0.55, fy));
            float energy_boost = 0.92 + 0.22 * pow(max(seg_h, 0.0), 1.35);
            vec3 lit_col = clamp(base_col * core * bevel * energy_boost, 0.0, 1.25);

            // Inner LED brightness slightly intensifies near active tip.
            float tip_dist = abs(h - lvl);
            lit_col += base_col * exp(-tip_dist * tip_dist * 42.0) * 0.28 * step(0.03, lvl);

            vec3 seg_col = mix(off_col, lit_col, lit_alpha);
            col = mix(col, seg_col, cell_alpha);

            // Soft tight inner bar glow outside rounded edge.
            float edge_glow = exp(-max(cell_sd, 0.0) * 14.0) * lit_alpha;
            col += base_col * edge_glow * 0.16;
        }

        // Glowing peak cap with gentle traveling shimmer.
        if (pk > 0.015) {
            float shimmer = 0.86 + 0.18 * sin(u_time * 5.2 - fidx * 0.65);
            float pk_y = baseline + pk * bar_span;
            vec2 pk_p = vec2(fx - 0.5, (v_uv.y - pk_y) / 0.042);
            float pk_sd = sd_round_box(pk_p, vec2(0.39, 0.32), 0.14);
            float pk_cap = 1.0 - smoothstep(-0.08, 0.10, pk_sd);
            float pk_halo = exp(-abs(fx - 0.5) * 3.0) * exp(-abs(v_uv.y - pk_y) * 28.0);
            vec3 pk_tint = mix(u_peak, bar_palette(pk, fidx), 0.22) * shimmer;
            col += pk_tint * pk_halo * 0.42;
            col = mix(col, clamp(pk_tint * 1.12, 0.0, 1.0), pk_cap);
        }
    }

    // 3. Mirror floor reflection below baseline (~19% height).
    if (v_uv.y < baseline) {
        float depth = clamp((baseline - v_uv.y) / baseline, 0.0, 1.0);
        float rh = depth * 0.62;
        float rseg_pos = rh * segs;
        float rfy = fract(rseg_pos);
        float rseg_idx = floor(rseg_pos);
        float rseg_h = (rseg_idx + 0.5) / segs;

        vec2 rcell_p = vec2(fx - 0.5, rfy - 0.5);
        float rcell_sd = sd_round_box(rcell_p, vec2(0.39, 0.37), 0.12);
        float rcell_alpha = 1.0 - smoothstep(-aa_cell * 1.6, aa_cell * 1.9, rcell_sd);

        float rlit = smoothstep(0.05, 0.45, clamp(lvl * segs - rseg_idx, 0.0, 1.0));
        float fade = pow(max(1.0 - depth, 0.0), 2.15) * 0.46;
        float ripple = 0.88 + 0.12 * sin(depth * 26.0 - u_time * 2.2 + fidx * 0.5);
        vec3 refl_col = bar_palette(rseg_h, fidx);

        // Floor sheen + reflected bar + subtle reflected bloom.
        vec3 floor_bg = mix(u_bg * 0.72, amb_col * 0.16, (1.0 - depth) * (0.25 + 0.45 * bass));
        col = mix(floor_bg, col, 0.25 * (1.0 - depth));
        col += refl_col * rcell_alpha * rlit * fade * ripple;
        col += refl_col * exp(-abs(fx - 0.5) * 2.6) * fade * lvl * 0.28;
    }

    // Crisp luminous baseline horizon line + idle breathing center dot.
    float line_d = abs(v_uv.y - baseline);
    float base_line = exp(-line_d * max(u_resolution.y * 0.55, 28.0));
    float base_glow = exp(-line_d * 34.0);
    float idle_pulse = (1.0 - total_energy) * (0.35 + 0.65 * breath);
    vec3 line_col = mix(u_low, u_accent, 0.55);
    if (u_state == 1) {
        line_col = mix(u_mid, vec3(1.0, 0.42, 0.16), 0.5);
    } else if (u_state == 2) {
        line_col = u_accent;
    }
    col += line_col * (base_line * (0.32 + 0.45 * bass + 0.14 * idle_pulse) + base_glow * (0.09 + 0.14 * bass));

    // Gentle scanline finish and clamp.
    col *= scan;
    gl_FragColor = vec4(clamp(col, 0.0, 1.0), 1.0);
}
"""


def _is_gl_platform_supported() -> bool:
    """Returns False in headless/offscreen Qt modes where OpenGL surfaces must be skipped."""
    if QOpenGLWidget is None or QOpenGLShader is None or QOpenGLShaderProgram is None or QOpenGLBuffer is None:
        return False
    app = QApplication.instance()
    if app is None:
        return False
    platform_name = (app.platformName() or "").strip().lower()
    return platform_name not in ("offscreen", "minimal", "minimalegl")


def _qcolor_vec3(color: QColor) -> tuple[float, float, float]:
    return (color.redF(), color.greenF(), color.blueF())


if QOpenGLWidget is not None:
    class _SpectrumGlCanvas(QOpenGLWidget):  # type: ignore[misc,valid-type]
        """Lightweight GLSL fragment-shader canvas for the 14 spectrum bars."""

        def __init__(
            self,
            parent: QWidget,
            *,
            on_gl_failed: Callable[[], None],
        ) -> None:
            super().__init__(parent)
            self._on_gl_failed = on_gl_failed
            self._program: Optional[QOpenGLShaderProgram] = None
            self._vbo: Optional[QOpenGLBuffer] = None
            self._attr_pos: int = -1
            self._u_state_loc: int = -1
            self._u_time_loc: int = -1
            self._u_res_loc: int = -1
            self._start_mono: float = time.monotonic()
            self._failed = False
            self._ctx_connected = False
            self._levels: list[float] = [0.0] * 14
            self._peaks: list[float] = [0.0] * 14
            self._dj_state: str = "idle"
            self._c_bg: tuple[float, float, float] = (0.0, 0.0, 0.0)
            self._c_low: tuple[float, float, float] = (0.0, 1.0, 0.0)
            self._c_mid: tuple[float, float, float] = (1.0, 1.0, 0.0)
            self._c_high: tuple[float, float, float] = (1.0, 0.0, 0.0)
            self._c_peak: tuple[float, float, float] = (1.0, 1.0, 1.0)
            self._c_accent: tuple[float, float, float] = (0.0, 1.0, 1.0)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        def set_palette_colors(
            self,
            bg: QColor,
            low: QColor,
            mid: QColor,
            high: QColor,
            peak: QColor,
            accent: QColor,
        ) -> None:
            self._c_bg = _qcolor_vec3(bg)
            self._c_low = _qcolor_vec3(low)
            self._c_mid = _qcolor_vec3(mid)
            self._c_high = _qcolor_vec3(high)
            self._c_peak = _qcolor_vec3(peak)
            self._c_accent = _qcolor_vec3(accent)
            if not self._failed:
                self.update()

        def update_spectrum(self, levels: list[float], peaks: list[float], dj_state: str) -> None:
            self._levels = (levels[:14] + [0.0] * 14)[:14]
            self._peaks = (peaks[:14] + [0.0] * 14)[:14]
            self._dj_state = dj_state
            if not self._failed:
                self.update()

        def _fail(self, reason: str) -> None:
            if self._failed:
                return
            self._failed = True
            logger.warning("OpenGL spectrum shader unavailable; falling back to QPainter: %s", reason)
            # Defer teardown until Qt finishes the active initializeGL/resizeGL/paintGL callback;
            # reparenting or calling doneCurrent() synchronously mid-paint crashes Qt C++.
            QTimer.singleShot(0, self._on_gl_failed)

        def cleanup_gl(self) -> None:
            prog = self._program
            vbo = self._vbo
            self._program = None
            self._vbo = None
            self._attr_pos = -1
            self._u_state_loc = -1
            self._u_time_loc = -1
            self._u_res_loc = -1
            if prog is None and vbo is None:
                return
            try:
                ctx = self.context()
                if ctx is not None and ctx.isValid():
                    self.makeCurrent()
                    try:
                        if vbo is not None and vbo.isCreated():
                            vbo.destroy()
                        if prog is not None:
                            prog.release()
                            prog.removeAllShaders()
                    finally:
                        self.doneCurrent()
            except Exception as exc:
                logger.debug("OpenGL cleanup skipped: %s", exc)

        def initializeGL(self) -> None:
            try:
                ctx = self.context()
                if ctx is None or not ctx.isValid():
                    self._fail("invalid QOpenGLContext")
                    return
                if not self._ctx_connected:
                    self._ctx_connected = True
                    ctx.aboutToBeDestroyed.connect(self.cleanup_gl)
                prog = QOpenGLShaderProgram(self)
                if not prog.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, _GL_VERTEX_SRC):
                    self._fail(prog.log() or "vertex shader compile error")
                    return
                if not prog.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, _GL_FRAGMENT_SRC):
                    self._fail(prog.log() or "fragment shader compile error")
                    return
                if not prog.link():
                    self._fail(prog.log() or "shader link error")
                    return
                attr_pos = prog.attributeLocation("a_pos")
                if attr_pos < 0:
                    self._fail("missing a_pos attribute location")
                    return
                import array as _array

                quad = _array.array("f", [-1.0, -1.0, 1.0, -1.0, -1.0, 1.0, 1.0, 1.0])
                quad_bytes = quad.tobytes()
                vbo = QOpenGLBuffer(QOpenGLBuffer.Type.VertexBuffer)
                if not vbo.create() or not vbo.bind():
                    self._fail("failed to create vertex buffer")
                    return
                try:
                    vbo.allocate(quad_bytes, len(quad_bytes))
                finally:
                    vbo.release()
                self._program = prog
                self._vbo = vbo
                self._attr_pos = attr_pos
                self._u_state_loc = prog.uniformLocation("u_state")
                self._u_time_loc = prog.uniformLocation("u_time")
                self._u_res_loc = prog.uniformLocation("u_resolution")
                funcs = ctx.functions()
                renderer = funcs.glGetString(0x1F01) or "unknown"  # GL_RENDERER
                gl_ver = funcs.glGetString(0x1F02) or "unknown"    # GL_VERSION
                if isinstance(renderer, bytes):
                    renderer = renderer.decode("utf-8", "replace")
                if isinstance(gl_ver, bytes):
                    gl_ver = gl_ver.decode("utf-8", "replace")
                logger.info("OpenGL spectrum shader active (renderer=%s, version=%s)", renderer, gl_ver)
            except Exception as exc:
                self._fail(str(exc))

        def resizeGL(self, w: int, h: int) -> None:
            if self._failed:
                return
            try:
                ctx = self.context()
                if ctx is None or not ctx.isValid():
                    return
                dpr = float(self.devicePixelRatioF() or 1.0)
                ctx.functions().glViewport(0, 0, max(1, int(round(w * dpr))), max(1, int(round(h * dpr))))
            except Exception as exc:
                self._fail(str(exc))

        def paintGL(self) -> None:
            prog = self._program
            vbo = self._vbo
            if self._failed or prog is None or vbo is None or self._attr_pos < 0:
                return
            try:
                ctx = self.context()
                if ctx is None or not ctx.isValid():
                    self._fail("lost QOpenGLContext")
                    return
                funcs = ctx.functions()
                dpr = float(self.devicePixelRatioF() or 1.0)
                pw = max(1, int(round(self.width() * dpr)))
                ph = max(1, int(round(self.height() * dpr)))
                funcs.glViewport(0, 0, pw, ph)
                funcs.glClearColor(self._c_bg[0], self._c_bg[1], self._c_bg[2], 1.0)
                funcs.glClear(0x00004000)  # GL_COLOR_BUFFER_BIT
                if not prog.bind():
                    return
                try:
                    prog.setUniformValueArray("u_levels", self._levels, 14, 1)
                    prog.setUniformValueArray("u_peaks", self._peaks, 14, 1)
                    prog.setUniformValue("u_bg", *self._c_bg)
                    prog.setUniformValue("u_low", *self._c_low)
                    prog.setUniformValue("u_mid", *self._c_mid)
                    prog.setUniformValue("u_high", *self._c_high)
                    prog.setUniformValue("u_peak", *self._c_peak)
                    prog.setUniformValue("u_accent", *self._c_accent)
                    if self._u_state_loc >= 0:
                        state_id = 1 if self._dj_state == "speaking" else (2 if self._dj_state == "thinking" else 0)
                        prog.setUniformValue1i(self._u_state_loc, state_id)
                    if self._u_time_loc >= 0:
                        elapsed = float((time.monotonic() - self._start_mono) % 1000.0)
                        prog.setUniformValue1f(self._u_time_loc, elapsed)
                    if self._u_res_loc >= 0:
                        prog.setUniformValue(self._u_res_loc, float(pw), float(ph))
                    if not vbo.bind():
                        return
                    try:
                        prog.enableAttributeArray(self._attr_pos)
                        prog.setAttributeBuffer(self._attr_pos, 0x1406, 0, 2, 0)  # GL_FLOAT
                        funcs.glDrawArrays(0x0005, 0, 4)  # GL_TRIANGLE_STRIP
                        prog.disableAttributeArray(self._attr_pos)
                    finally:
                        vbo.release()
                finally:
                    prog.release()
            except Exception as exc:
                self._fail(str(exc))
else:
    _SpectrumGlCanvas = None  # type: ignore[assignment,misc]


def set_widget_active(widget: QWidget, active: bool) -> None:
    """Actualiza la propiedad QSS `active` y refresca el estilo del widget sin duplicar boilerplate."""
    val = "true" if active else "false"
    if widget.property("active") == val:
        return
    widget.setProperty("active", val)
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)


def make_button(
    text: str,
    *,
    obj_name: str = "",
    slot: Optional[Callable] = None,
    fixed_size: Optional[tuple[int, int]] = None,
    fixed_height: Optional[int] = None,
    tooltip: str = "",
    parent: Optional[QWidget] = None,
) -> QPushButton:
    """Crea un `QPushButton` con cursor interactivo, objectName y conexión opcionales."""
    btn = QPushButton(text, parent)
    if obj_name:
        btn.setObjectName(obj_name)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    if fixed_size is not None:
        btn.setFixedSize(*fixed_size)
    if fixed_height is not None:
        btn.setFixedHeight(fixed_height)
    if tooltip:
        btn.setToolTip(tooltip)
    if slot is not None:
        btn.clicked.connect(slot)
    return btn


def make_lcd_label(
    text: str,
    obj_name: str = "LcdLabel",
    *,
    ignored_h: bool = False,
    word_wrap: bool = False,
    parent: Optional[QWidget] = None,
) -> QLabel:
    """Crea una etiqueta estilo LCD con fondo opaco automático."""
    lbl = QLabel(text, parent)
    lbl.setObjectName(obj_name)
    lbl.setAutoFillBackground(True)
    if ignored_h:
        lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    if word_wrap:
        lbl.setWordWrap(True)
    return lbl


class _SkinnedWidget(QWidget):
    """Base ligera para widgets pintados con `QPainter` que reaccionan a cambios de `Skin`."""

    def __init__(self, skin: Skin, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._skin = skin

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        self.update()


class DiamondLogoWidget(_SkinnedWidget):
    """Logo retro de 4 diamantes pintado con `QPainter` según el estado del DJ."""

    def __init__(self, skin: Skin, parent: Optional[QWidget] = None) -> None:
        super().__init__(skin, parent)
        self._dj_state: str = "idle"
        self._auto_dj: bool = True
        self.setFixedSize(28, 22)

    def set_state(self, dj_state: str, auto_dj: bool) -> None:
        if dj_state != self._dj_state or auto_dj != self._auto_dj:
            self._dj_state = dj_state
            self._auto_dj = auto_dj
            self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            skin = self._skin
            color_hex = {
                "playing": skin.accent_color,
                "speaking": skin.spectrum_mid,
                "thinking": skin.lcd_accent,
                "error": skin.danger_color,
            }.get(self._dj_state, skin.text_muted if not self._auto_dj else skin.accent_color)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(color_hex))
            r = 3.5
            for cx, cy in ((6.0, 7.0), (14.0, 7.0), (22.0, 7.0), (14.0, 15.0)):
                p.drawPolygon(
                    QPolygonF(
                        [
                            QPointF(cx, cy - r),
                            QPointF(cx + r, cy),
                            QPointF(cx, cy + r),
                            QPointF(cx - r, cy),
                        ]
                    )
                )
        finally:
            p.end()


class StageVisualizerWidget(_SkinnedWidget):
    """Escenario retro estilo Winamp: reloj LCD + icono de estado + 14 barras a 60 FPS."""

    def __init__(
        self,
        skin: Skin,
        parent: Optional[QWidget] = None,
        *,
        live_fft_enabled: bool = True,
        gpu_shader_enabled: bool = False,
    ) -> None:
        super().__init__(skin, parent)
        self._dj_state: str = "idle"
        self._is_paused: bool = False
        self._position: float = 0.0
        self._window_visible: bool = True
        self._window_active: bool = True
        self._resizing: bool = False
        self._bars: int = 14
        self._levels: list[float] = [0.0] * self._bars
        self._peaks: list[float] = [0.0] * self._bars
        self._phase: float = 0.0
        self._scale: float = 1.0
        self._last_tick_mono: float = time.monotonic()
        self._live_fft_enabled: bool = bool(live_fft_enabled)
        self._gpu_shader_enabled: bool = bool(gpu_shader_enabled)
        self._gl_failed: bool = False
        self._gl_canvas: Optional[object] = None
        self._spectrum_provider: Optional[Callable[[int], Optional[list[float]]]] = None
        self._external_bands: Optional[list[float]] = None
        self._using_live_fft: bool = False
        self._cache_colors(skin)
        self._cache_fonts()
        self.setFixedSize(124, 74)
        self._sync_gl_canvas()

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self._sync_timer()

    def _spectrum_rect(self) -> tuple[int, int, int, int]:
        cw = max(80, self.width())
        ch = max(48, self.height())
        sx, sy = cw / 124.0, ch / 74.0
        spec_x0, spec_y0 = int(6 * sx), int(32 * sy)
        spec_w = int(112 * sx)
        spec_h = max(16, ch - spec_y0 - int(6 * sy))
        return spec_x0, spec_y0, spec_w, spec_h

    def _on_gl_canvas_failed(self) -> None:
        self._gl_failed = True
        self._destroy_gl_canvas()
        self.update()

    def _destroy_gl_canvas(self) -> None:
        canvas = self._gl_canvas
        self._gl_canvas = None
        if canvas is not None:
            try:
                canvas.cleanup_gl()  # type: ignore[attr-defined]
            except Exception:
                pass
            canvas.hide()  # type: ignore[attr-defined]
            canvas.setParent(None)  # type: ignore[attr-defined]
            canvas.deleteLater()  # type: ignore[attr-defined]

    def _sync_gl_canvas(self) -> None:
        want_gl = self._gpu_shader_enabled and not self._gl_failed and _is_gl_platform_supported()
        if not want_gl:
            if self._gl_canvas is not None:
                self._destroy_gl_canvas()
            return
        is_shown = self._window_visible and self.isVisible()
        if self._gl_canvas is None:
            if not is_shown or _SpectrumGlCanvas is None:
                return
            try:
                canvas = _SpectrumGlCanvas(self, on_gl_failed=self._on_gl_canvas_failed)
                canvas.set_palette_colors(
                    self._c_bg,
                    self._c_low,
                    self._c_mid,
                    self._c_high,
                    self._c_peak,
                    self._c_lcd_acc,
                )
                self._gl_canvas = canvas
            except Exception as exc:
                logger.warning("Could not create QOpenGLWidget spectrum canvas; using QPainter: %s", exc)
                self._gl_failed = True
                self._gl_canvas = None
                return
        if self._gl_canvas is not None:
            x0, y0, sw, sh = self._spectrum_rect()
            self._gl_canvas.setGeometry(x0, y0, sw, sh)  # type: ignore[attr-defined]
            self._gl_canvas.setVisible(is_shown)  # type: ignore[attr-defined]
            if is_shown:
                self._gl_canvas.update_spectrum(self._levels, self._peaks, self._dj_state)  # type: ignore[attr-defined]

    def live_fft_enabled(self) -> bool:
        return self._live_fft_enabled

    def set_live_fft_enabled(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag != self._live_fft_enabled:
            self._live_fft_enabled = flag
            if not flag:
                self._external_bands = None
                self._using_live_fft = False
            self._sync_timer()

    def gpu_shader_enabled(self) -> bool:
        return self._gpu_shader_enabled

    def is_using_gpu_shader(self) -> bool:
        return self._gl_canvas is not None and not self._gl_failed

    def is_using_live_fft(self) -> bool:
        return self._using_live_fft

    def set_gpu_shader_enabled(self, enabled: bool) -> None:
        flag = bool(enabled)
        self._gpu_shader_enabled = flag
        if flag:
            # Allow retry when user explicitly re-enables on a supported desktop platform.
            self._gl_failed = False
        self._sync_gl_canvas()
        self.update()

    def set_spectrum_provider(self, provider: Optional[Callable[[int], Optional[list[float]]]]) -> None:
        """Sets an optional callback returning live `0.0..1.0` bands or `None` for fallback."""
        self._spectrum_provider = provider
        if provider is None:
            self._using_live_fft = False

    def set_spectrum_bands(self, bands: Optional[Sequence[float]]) -> None:
        """Feeds explicit normalized FFT bands (`0.0..1.0`); `None` reverts to simulated/provider."""
        if bands is None:
            self._external_bands = None
            self._using_live_fft = False
            return
        cleaned: list[float] = []
        for raw in list(bands)[: self._bars]:
            try:
                val = float(raw)
            except (TypeError, ValueError):
                val = 0.0
            if not math.isfinite(val) or val < 0.0:
                val = 0.0
            elif val > 1.0:
                val = 1.0
            cleaned.append(val)
        if len(cleaned) < self._bars:
            cleaned.extend([0.0] * (self._bars - len(cleaned)))
        self._external_bands = cleaned
        self._using_live_fft = True
        self._sync_timer()

    def _cache_colors(self, skin: Skin) -> None:
        self._c_bg = QColor(skin.lcd_bg)
        self._c_border = QColor(skin.bevel_dark)
        self._c_accent = QColor(skin.accent_color)
        self._c_fg = QColor(skin.lcd_fg)
        self._c_low = QColor(skin.spectrum_low)
        self._c_mid = QColor(skin.spectrum_mid)
        self._c_high = QColor(skin.spectrum_high)
        self._c_lcd_acc = QColor(skin.lcd_accent)
        self._c_peak = QColor(skin.spectrum_peak)
        self._pen_peak = QPen(self._c_peak, 1)

    def _cache_fonts(self) -> None:
        lcd_font = self._skin.font_lcd or "Consolas"
        self._font_icon = QFont(lcd_font, max(11, int(12 * self._scale)), QFont.Weight.Bold)
        self._font_time = QFont(lcd_font, max(13, int(15 * self._scale)), QFont.Weight.Bold)

    def set_skin(self, skin: Skin) -> None:
        self._cache_colors(skin)
        self._skin = skin
        self._cache_fonts()
        if self._gl_canvas is not None:
            self._gl_canvas.set_palette_colors(  # type: ignore[attr-defined]
                self._c_bg,
                self._c_low,
                self._c_mid,
                self._c_high,
                self._c_peak,
                self._c_lcd_acc,
            )
        self.update()

    def set_scale(self, scale: float) -> None:
        self._scale = max(1.0, min(2.2, scale))
        self._cache_fonts()
        self.setFixedSize(int(round(124 * self._scale)), int(round(74 * self._scale)))
        self._sync_gl_canvas()
        self.update()

    def set_playback(self, *, dj_state: str, is_paused: bool, position: float) -> None:
        changed = (
            dj_state != self._dj_state
            or is_paused != self._is_paused
            or abs(position - self._position) >= 0.25
        )
        self._dj_state = dj_state
        self._is_paused = is_paused
        self._position = position
        if is_paused or dj_state not in ("playing", "speaking"):
            self._using_live_fft = False
        self._sync_timer()
        if changed:
            self.update()

    def set_window_visible(self, visible: bool) -> None:
        self._window_visible = bool(visible)
        if self._gl_canvas is not None:
            self._gl_canvas.setVisible(self._window_visible and self.isVisible())  # type: ignore[attr-defined]
        self._sync_timer()

    def set_window_active(self, active: bool) -> None:
        self._window_active = bool(active)
        self._sync_timer()

    def set_resizing(self, resizing: bool) -> None:
        self._resizing = bool(resizing)
        self._sync_timer()

    def _is_animating(self) -> bool:
        if self._resizing or not self._window_visible or not self.isVisible():
            return False
        active = self._dj_state in ("playing", "speaking", "thinking") and not self._is_paused
        return active or any(lv > 0.001 or pk > 0.001 for lv, pk in zip(self._levels, self._peaks))

    def _sync_timer(self) -> None:
        if self._is_animating():
            target_interval = 16 if self._window_active else 33
            if self._timer.interval() != target_interval:
                self._timer.setInterval(target_interval)
            if not self._timer.isActive():
                self._last_tick_mono = time.monotonic()
                self._timer.start()
        elif self._timer.isActive():
            self._timer.stop()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        if self._gl_canvas is not None:
            self._gl_canvas.hide()  # type: ignore[attr-defined]
        super().hideEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_gl_canvas()
        self._sync_timer()

    def _resolve_live_bands(self) -> Optional[list[float]]:
        if not self._live_fft_enabled:
            self._using_live_fft = False
            return None
        if self._external_bands is not None:
            self._using_live_fft = True
            return self._external_bands
        if self._spectrum_provider is not None:
            raw = self._spectrum_provider(self._bars)
            if raw is not None and len(raw) > 0:
                cleaned = [
                    0.0 if (not math.isfinite(float(v)) or float(v) < 0.0) else min(1.0, float(v))
                    for v in raw[: self._bars]
                ]
                if len(cleaned) < self._bars:
                    cleaned.extend([0.0] * (self._bars - len(cleaned)))
                self._using_live_fft = True
                return cleaned
        self._using_live_fft = False
        return None

    def _tick(self) -> None:
        if not self._window_visible or not self.isVisible():
            self._timer.stop()
            return
        now_mono = time.monotonic()
        dt = min(0.1, max(0.0, now_mono - self._last_tick_mono))
        self._last_tick_mono = now_mono
        step = dt * 60.0
        self._phase += 0.14 * step
        st = self._dj_state
        active = st in ("playing", "speaking", "thinking") and not self._is_paused
        live_bands = self._resolve_live_bands() if (active and st in ("playing", "speaking")) else None
        dirty = active
        for i in range(self._bars):
            if live_bands is not None:
                target = live_bands[i]
                alpha = (0.45 if target >= self._levels[i] else 0.78) ** step
                nxt = self._levels[i] * alpha + target * (1.0 - alpha)
                self._levels[i] = 0.0 if (nxt < 0.001 and target == 0.0) else nxt
            elif st == "thinking" and not self._is_paused:
                target = 0.15 + 0.55 * (0.5 + 0.5 * math.sin(self._phase * 1.4 - i * 0.45))
                alpha = 0.65 ** step
                self._levels[i] = self._levels[i] * alpha + target * (1.0 - alpha)
            elif st == "speaking" and not self._is_paused:
                ctr = 1.0 - abs(i - self._bars / 2.0) / (self._bars / 2.0)
                target = min(1.0, max(0.12, (0.35 + 0.65 * ctr) * random.uniform(0.55, 1.0)))
                alpha = 0.6 ** step
                self._levels[i] = self._levels[i] * alpha + target * (1.0 - alpha)
            elif active:
                bias = 1.0 - (i / self._bars) * 0.30
                wave = 0.5 + 0.5 * math.sin(self._phase + i * 0.65)
                target = min(1.0, max(0.08, (0.28 + 0.52 * wave) * bias + random.uniform(-0.10, 0.14)))
                alpha = 0.72 ** step
                self._levels[i] = self._levels[i] * alpha + target * (1.0 - alpha)
            elif self._levels[i] > 0.0:
                self._levels[i] = max(0.0, self._levels[i] - 0.06 * step)
                dirty = True

            if self._levels[i] >= self._peaks[i]:
                self._peaks[i] = self._levels[i]
            elif self._peaks[i] > 0.0:
                self._peaks[i] = max(0.0, self._peaks[i] - 0.015 * step)
                dirty = True

        if dirty:
            if self._gl_canvas is not None:
                self._gl_canvas.update_spectrum(self._levels, self._peaks, self._dj_state)  # type: ignore[attr-defined]
            self.update()
        else:
            self._timer.stop()

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        try:
            cw = max(80, self.width())
            ch = max(48, self.height())
            p.fillRect(0, 0, cw, ch, self._c_bg)
            p.setPen(self._c_border)
            p.drawRect(0, 0, cw - 1, ch - 1)

            sx, sy = cw / 124.0, ch / 74.0
            icon = {"playing": "▶", "paused": "||", "speaking": "🎙", "thinking": "◌", "error": "!"}.get(
                self._dj_state, "■"
            )
            p.setPen(self._c_accent)
            p.setFont(self._font_icon)
            p.drawText(QRectF(6 * sx, 3 * sy, 18 * sx, 22 * sy), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, icon)

            p.setPen(self._c_fg)
            p.setFont(self._font_time)
            p.drawText(
                QRectF(26 * sx, 2 * sy, cw - 30 * sx, 24 * sy),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                _format_mmss(self._position),
            )

            # Skip QPainter bars when the optional QOpenGLWidget canvas is active.
            if self._gl_canvas is not None and not self._gl_failed and self._gl_canvas.isVisible():  # type: ignore[attr-defined]
                return

            spec_x0, spec_y0, spec_w, spec_h = self._spectrum_rect()
            bar_gap = 2
            bar_w = max(3, (spec_w - bar_gap * (self._bars - 1)) // self._bars)
            segments = 8
            seg_h = max(2, (spec_h - segments) // segments)

            for i in range(self._bars):
                bx0 = spec_x0 + i * (bar_w + bar_gap)
                lit = int(round(self._levels[i] * segments))
                for s in range(min(lit, segments)):
                    sy1 = spec_y0 + spec_h - s * (seg_h + 1)
                    if self._dj_state == "speaking":
                        col = self._c_mid if s < 5 else self._c_high
                    elif self._dj_state == "thinking":
                        col = self._c_lcd_acc
                    elif s >= segments - 2:
                        col = self._c_high
                    elif s >= segments - 4:
                        col = self._c_mid
                    else:
                        col = self._c_low
                    p.fillRect(bx0, sy1 - seg_h, bar_w, seg_h, col)

                pk = int(round(self._peaks[i] * segments))
                if pk > 0:
                    py = spec_y0 + spec_h - min(segments, pk) * (seg_h + 1)
                    p.setPen(self._pen_peak)
                    p.drawLine(bx0, py, bx0 + bar_w, py)
        finally:
            p.end()


class RetroSliderWidget(_SkinnedWidget):
    """Slider horizontal estilo retro para Seekbar y volúmenes independientes MUS / DJ."""

    value_changed = Signal(float)
    drag_started = Signal()
    drag_finished = Signal(float)

    def __init__(
        self,
        skin: Skin,
        *,
        minimum: float = 0.0,
        maximum: float = 100.0,
        value: float = 0.0,
        is_seek: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(skin, parent)
        self._min = float(minimum)
        self._max = float(maximum)
        self._value = float(value)
        self._is_seek = bool(is_seek)
        self._dragging = False
        self.setFixedHeight(14)
        self.setMinimumWidth(60)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_range(self, minimum: float, maximum: float) -> None:
        self._min = float(minimum)
        self._max = max(self._min + 1e-6, float(maximum))
        self._value = max(self._min, min(self._max, self._value))
        self.update()

    def set_value(self, value: float) -> None:
        clamped = max(self._min, min(self._max, float(value)))
        if abs(clamped - self._value) >= 0.001:
            self._value = clamped
            self.update()

    def value(self) -> float:
        return self._value

    def is_dragging(self) -> bool:
        return self._dragging

    def _update_from_x(self, x: float) -> float:
        w = max(1, self.width() - 4)
        ratio = max(0.0, min(1.0, (x - 2.0) / float(w)))
        self._value = self._min + ratio * (self._max - self._min)
        self.update()
        return self._value

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self.drag_started.emit()
            self.value_changed.emit(self._update_from_x(event.position().x()))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            self.value_changed.emit(self._update_from_x(event.position().x()))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self.drag_finished.emit(self._update_from_x(event.position().x()))
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        try:
            skin = self._skin
            w = max(12, self.width())
            h = max(10, self.height())
            p.fillRect(0, 0, w, h, QColor(skin.progress_bg))
            p.setPen(QColor(skin.bevel_dark))
            p.drawRect(0, 0, w - 1, h - 1)

            span = max(1e-6, self._max - self._min)
            ratio = max(0.0, min(1.0, (self._value - self._min) / span))
            usable = max(1, w - 4)
            fill_w = int(round(ratio * usable))
            fill_col = skin.progress_fill if self._is_seek else skin.slider_fill
            if fill_w > 0:
                p.fillRect(2, 3, fill_w, max(4, h - 6), QColor(fill_col))

            knob_w = min(8, max(2, w - 4))
            kx = max(2, min(w - knob_w - 2, 2 + fill_w - knob_w // 2))
            knob_col = skin.progress_knob if self._is_seek else skin.slider_knob
            p.fillRect(kx, 1, knob_w, h - 2, QColor(knob_col))
            p.setPen(QColor(skin.bevel_dark))
            p.drawRect(kx, 1, knob_w - 1, h - 3)
        finally:
            p.end()


class XpBarWidget(_SkinnedWidget):
    """Barra delgada de progreso de nivel RPG."""

    def __init__(self, skin: Skin, parent: Optional[QWidget] = None) -> None:
        super().__init__(skin, parent)
        self._progress: float = 0.0
        self.setFixedHeight(5)

    def set_progress(self, progress: float) -> None:
        clamped = max(0.0, min(1.0, float(progress)))
        if abs(clamped - self._progress) >= 0.005:
            self._progress = clamped
            self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        try:
            w = max(10, self.width())
            h = max(3, self.height())
            p.fillRect(0, 0, w, h, QColor(self._skin.progress_bg))
            fw = int(round(self._progress * w))
            if fw > 0:
                p.fillRect(0, 0, fw, h, QColor(self._skin.accent_color))
        finally:
            p.end()


class _EqCanvasWidget(_SkinnedWidget):
    """Área interactiva de 10 bandas pintada con `QPainter` (drag + doble clic reset a 0 dB)."""

    band_changed = Signal(int, float)

    def __init__(self, skin: Skin, gains: list[float], enabled: bool, parent: Optional[QWidget] = None) -> None:
        super().__init__(skin, parent)
        self._gains = list(gains)
        self._enabled = bool(enabled)
        self._drag_band: Optional[int] = None
        self.setMinimumHeight(108)
        self.setCursor(Qt.CursorShape.SizeVerCursor)

    def set_state(self, gains: list[float], enabled: bool) -> None:
        count = len(EQ_FREQUENCIES)
        padded = [float(g) for g in gains[:count]]
        if len(padded) < count:
            padded.extend([0.0] * (count - len(padded)))
        self._gains = padded
        self._enabled = bool(enabled)
        self.update()

    def _geom(self) -> tuple[float, float, float, float]:
        w = max(280, self.width())
        h = max(96, self.height())
        pad = 20.0
        step = (w - pad * 2.0) / max(1, len(EQ_FREQUENCIES) - 1)
        top_y = 18.0
        bot_y = max(top_y + 42.0, float(h) - 24.0)
        return pad, step, top_y, bot_y

    def _band_from_x(self, x: float) -> int:
        pad, step, _, _ = self._geom()
        max_idx = max(0, len(self._gains) - 1)
        return max(0, min(max_idx, int(round((x - pad) / max(1.0, step)))))

    def _gain_from_y(self, y: float) -> float:
        _, _, top_y, bot_y = self._geom()
        ratio = min(1.0, max(0.0, (y - top_y) / max(1.0, bot_y - top_y)))
        return round((EQ_MAX_DB - ratio * (EQ_MAX_DB - EQ_MIN_DB)) * 2.0) / 2.0

    def _set_band_gain(self, band: int, gain: float) -> None:
        if 0 <= band < len(self._gains):
            self._gains[band] = gain
            self.update()
            self.band_changed.emit(band, gain)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            b = self._band_from_x(event.position().x())
            self._drag_band = b
            self._set_band_gain(b, self._gain_from_y(event.position().y()))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_band is not None:
            self._set_band_gain(self._drag_band, self._gain_from_y(event.position().y()))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._drag_band is not None and event.button() == Qt.MouseButton.LeftButton:
            self._drag_band = None
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._set_band_gain(self._band_from_x(event.position().x()), 0.0)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        try:
            skin = self._skin
            p.fillRect(self.rect(), QColor(skin.panel_bg))
            pad, step, top_y, bot_y = self._geom()
            mid_y = (top_y + bot_y) / 2.0
            n_bands = max(1, len(EQ_FREQUENCIES) - 1)

            p.setPen(QPen(QColor(skin.bevel_light), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(6.0, mid_y), QPointF(pad * 2.0 + step * n_bands - 6.0, mid_y))
            p.setFont(QFont(skin.font_lcd or "Consolas", 8, QFont.Weight.Bold))

            c_trough = QColor(skin.slider_trough)
            c_dark = QColor(skin.bevel_dark)
            c_fill = QColor(skin.slider_fill if self._enabled else skin.text_muted)
            c_knob = QColor(skin.slider_knob if self._enabled else skin.button_bg)
            c_val = QColor(skin.accent_color if self._enabled else skin.text_muted)
            c_txt = QColor(skin.text_fg)

            for i, (lbl, g) in enumerate(zip(EQ_BAND_LABELS, self._gains)):
                cx = pad + i * step
                trough = QRectF(cx - 3.0, top_y, 6.0, bot_y - top_y)
                p.fillRect(trough, c_trough)
                p.setPen(c_dark)
                p.drawRect(trough)

                ky = top_y + ((EQ_MAX_DB - g) / (EQ_MAX_DB - EQ_MIN_DB)) * (bot_y - top_y)
                fill_h = abs(ky - mid_y)
                if fill_h > 0.5:
                    p.fillRect(QRectF(cx - 2.0, min(mid_y, ky), 4.0, fill_h), c_fill)

                knob = QRectF(cx - 8.0, ky - 4.0, 16.0, 8.0)
                p.fillRect(knob, c_knob)
                p.setPen(c_dark)
                p.drawRect(knob)

                if abs(g) >= 0.5 or self._drag_band == i:
                    p.setPen(c_val)
                    p.drawText(QRectF(cx - 18.0, 1.0, 36.0, 14.0), Qt.AlignmentFlag.AlignCenter, f"{g:+.0f}")

                p.setPen(c_txt)
                p.drawText(QRectF(cx - 18.0, bot_y + 4.0, 36.0, 16.0), Qt.AlignmentFlag.AlignCenter, lbl)
        finally:
            p.end()


class GraphicEqWidget(QFrame):
    """Panel completo de EQ gráfico de 10 bandas (`lavfi`) con presets y debounce 35 ms."""

    band_committed = Signal(int, float)
    preset_selected = Signal(tuple)
    toggled = Signal(bool)

    def __init__(
        self,
        skin: Skin,
        *,
        gains: Optional[list[float]] = None,
        enabled: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("EqFrame")
        self._skin = skin
        self._enabled = bool(enabled)
        self._gains = (
            [float(g) for g in gains]
            if gains is not None and len(gains) == len(EQ_FREQUENCIES)
            else [0.0] * len(EQ_FREQUENCIES)
        )
        self._pending_band: Optional[tuple[int, float]] = None

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(35)
        self._debounce.timeout.connect(self._flush_band)

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 4)
        root.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.setSpacing(4)
        self.title_lbl = QLabel(tr("eq.title"))
        self.title_lbl.setObjectName("DeckHeader")
        hdr.addWidget(self.title_lbl)
        hdr.addStretch(1)

        self.preset_buttons: dict[str, QPushButton] = {}
        for pname in EQ_PRESETS:
            btn = make_button(pname, slot=lambda _=False, n=pname: self._apply_preset(n))
            hdr.addWidget(btn)
            self.preset_buttons[pname] = btn

        self.btn_on = make_button("ON" if self._enabled else "OFF", slot=self._toggle_enabled)
        self.btn_on.setProperty("active", "true" if self._enabled else "false")
        hdr.addWidget(self.btn_on)
        root.addLayout(hdr)

        self.canvas = _EqCanvasWidget(skin, self._gains, self._enabled, self)
        self.canvas.band_changed.connect(self._on_band_changed)
        root.addWidget(self.canvas, 1)

    def _refresh_on_button(self) -> None:
        self.btn_on.setText(tr("eq.on") if self._enabled else tr("eq.off"))
        set_widget_active(self.btn_on, self._enabled)

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        self.canvas.set_skin(skin)

    def retranslate_ui(self) -> None:
        self.title_lbl.setText(tr("eq.title"))
        self.btn_on.setText(tr("eq.on") if self._enabled else tr("eq.off"))

    def gains(self) -> list[float]:
        return list(self._gains)

    def reset(self) -> None:
        self._apply_preset("FLAT")

    def is_enabled(self) -> bool:
        return self._enabled

    def sync_state(self, gains: list[float] | tuple[float, ...], enabled: bool) -> None:
        """Sincroniza ganancias y estado ON/OFF desde otra instancia sin emitir señales."""
        if len(gains) == len(EQ_FREQUENCIES):
            self._gains = [max(-12.0, min(12.0, float(g))) for g in gains]
        self._enabled = bool(enabled)
        self._pending_band = None
        self._debounce.stop()
        self._refresh_on_button()
        self.canvas.set_state(self._gains, self._enabled)

    def _on_band_changed(self, band: int, gain: float) -> None:
        self._gains[band] = gain
        self._pending_band = (band, gain)
        self._debounce.start()

    def _flush_band(self) -> None:
        if self._pending_band is not None:
            band, gain = self._pending_band
            self._pending_band = None
            self.band_committed.emit(band, gain)

    def _toggle_enabled(self) -> None:
        self._enabled = not self._enabled
        self._refresh_on_button()
        self.canvas.set_state(self._gains, self._enabled)
        self.toggled.emit(self._enabled)

    def _apply_preset(self, name: str) -> None:
        self._pending_band = None
        self._debounce.stop()
        gains = EQ_PRESETS[name]
        self._gains = list(gains)
        if not self._enabled and name != "FLAT":
            self._enabled = True
            self._refresh_on_button()
            self.toggled.emit(True)
        self.canvas.set_state(self._gains, self._enabled)
        self.preset_selected.emit(gains)

    def sizeHint(self) -> QSize:
        return QSize(460, 148)


def _render_vector_icon(size: int, draw_fn: Callable[[QPainter, float], None]) -> QIcon:
    dpr = 2
    px = QPixmap(size * dpr, size * dpr)
    px.fill(Qt.GlobalColor.transparent)
    px.setDevicePixelRatio(dpr)
    p = QPainter(px)
    try:
        draw_fn(p, float(size))
    finally:
        p.end()
    return QIcon(px)


def make_search_icon(color: str, size: int = 14) -> QIcon:
    """Genera un icono vectorial minimalista de lupa (monocromo, adaptado a HiDPI)."""
    def _draw(p: QPainter, s: float) -> None:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor(color), 1.45, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        cx, cy, r = s * 0.41, s * 0.41, s * 0.27
        p.drawEllipse(QPointF(cx, cy), r, r)
        offset = r * 0.72
        p.drawLine(QPointF(cx + offset, cy + offset), QPointF(s * 0.86, s * 0.86))

    return _render_vector_icon(size, _draw)


def make_speaker_icon(color: str, size: int = 14, exclusive: bool = False) -> QIcon:
    """Genera un icono vectorial minimalista de salida de audio (monocromo, HiDPI)."""
    def _draw(p: QPainter, s: float) -> None:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor(color), 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPolygon(
            QPolygonF(
                [
                    QPointF(s * 0.14, s * 0.38),
                    QPointF(s * 0.34, s * 0.38),
                    QPointF(s * 0.56, s * 0.20),
                    QPointF(s * 0.56, s * 0.80),
                    QPointF(s * 0.34, s * 0.62),
                    QPointF(s * 0.14, s * 0.62),
                ]
            )
        )
        p.drawArc(QRectF(s * 0.54, s * 0.32, s * 0.26, s * 0.36), -48 * 16, 96 * 16)
        if exclusive:
            p.drawArc(QRectF(s * 0.52, s * 0.18, s * 0.42, s * 0.64), -52 * 16, 104 * 16)

    return _render_vector_icon(size, _draw)


NAV_BUTTON_HEIGHT: int = 38
NAV_PAD_LEFT: int = 12
NAV_ICON_COL: int = 24
NAV_ICON_SIZE: int = 18
NAV_GAP: int = 10


def draw_nav_icon(p: QPainter, kind: str, x: float, y: float, size: float, color: str) -> None:
    """Dibuja un ícono de navegación monocromo de `size`×`size` px con origen en `(x, y)`."""
    s = float(size)
    p.save()
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor(color), max(1.3, s * 0.085), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)

        def pt(u: float, v: float) -> QPointF:
            return QPointF(x + u * s, y + v * s)

        if kind == "home":
            p.drawPolyline(QPolygonF([pt(0.10, 0.52), pt(0.50, 0.14), pt(0.90, 0.52)]))
            p.drawPolyline(QPolygonF([pt(0.22, 0.46), pt(0.22, 0.86), pt(0.78, 0.86), pt(0.78, 0.46)]))
            p.drawRect(QRectF(x + 0.42 * s, y + 0.60 * s, 0.16 * s, 0.26 * s))
        elif kind == "search":
            p.drawEllipse(pt(0.42, 0.42), s * 0.27, s * 0.27)
            p.drawLine(pt(0.62, 0.62), pt(0.88, 0.88))
        elif kind == "dj":
            p.drawArc(QRectF(x + 0.14 * s, y + 0.12 * s, 0.72 * s, 0.72 * s), 0, 180 * 16)
            p.setBrush(QColor(color))
            p.drawRoundedRect(QRectF(x + 0.10 * s, y + 0.50 * s, 0.22 * s, 0.36 * s), s * 0.06, s * 0.06)
            p.drawRoundedRect(QRectF(x + 0.68 * s, y + 0.50 * s, 0.22 * s, 0.36 * s), s * 0.06, s * 0.06)
        elif kind == "collection":
            pts = [
                pt(
                    0.5 + (0.42 if i % 2 == 0 else 0.18) * math.cos(-math.pi / 2 + i * math.pi / 5),
                    0.54 + (0.42 if i % 2 == 0 else 0.18) * math.sin(-math.pi / 2 + i * math.pi / 5),
                )
                for i in range(10)
            ]
            p.drawPolygon(QPolygonF(pts))
        elif kind == "settings":
            p.drawEllipse(pt(0.5, 0.5), s * 0.15, s * 0.15)
            p.drawEllipse(pt(0.5, 0.5), s * 0.28, s * 0.28)
            for i in range(8):
                ang = i * math.pi / 4
                c, sn = math.cos(ang), math.sin(ang)
                p.drawLine(pt(0.5 + 0.28 * c, 0.5 + 0.28 * sn), pt(0.5 + 0.42 * c, 0.5 + 0.42 * sn))
    finally:
        p.restore()


class NavButton(QPushButton):
    """Botón del menú lateral con columna fija de ícono (24 px) y texto alineado a la izquierda."""

    def __init__(
        self,
        nav_id: str,
        text: str,
        icon_kind: str,
        skin: Skin,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(text, parent)
        self.nav_id = nav_id
        self._icon_kind = icon_kind
        self._skin = skin
        self._active = False
        self.setObjectName("NavButton")
        self.setFixedHeight(NAV_BUTTON_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setProperty("active", "false")

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        self.update()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self.setProperty("active", "true" if self._active else "false")
        self.update()

    def is_active(self) -> bool:
        return self._active

    def icon_rect(self) -> QRect:
        x = NAV_PAD_LEFT + (NAV_ICON_COL - NAV_ICON_SIZE) // 2
        y = (self.height() - NAV_ICON_SIZE) // 2
        return QRect(x, y, NAV_ICON_SIZE, NAV_ICON_SIZE)

    def text_x(self) -> int:
        return NAV_PAD_LEFT + NAV_ICON_COL + NAV_GAP

    def paintEvent(self, _event: QPaintEvent) -> None:
        skin = self._skin
        hovered = self.underMouse()
        bg = skin.button_active_bg if self._active else (skin.button_bg if hovered else skin.panel_bg)
        fg = skin.button_active_fg if self._active else skin.text_fg
        p = QPainter(self)
        try:
            p.fillRect(self.rect(), QColor(bg))
            ir = self.icon_rect()
            draw_nav_icon(p, self._icon_kind, float(ir.x()), float(ir.y()), float(NAV_ICON_SIZE), fg)
            p.setFont(QFont(skin.font_ui or "Segoe UI", 11))
            p.setPen(QColor(fg))
            tx = self.text_x()
            text_w = max(10, self.width() - tx - 8)
            elided = p.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, text_w)
            p.drawText(
                QRect(tx, 0, text_w, self.height()),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided,
            )
        finally:
            p.end()
