"""Precargador en RAM (~10 s) de la siguiente pista con puente HTTP en memoria (0 disco).

Responsabilidades:
- Resuelve en segundo plano el stream de la próxima pista de la cola sin mutar la cola.
- Descarga únicamente en RAM los primeros ~10 segundos de audio (tope estricto de 20 MB,
  cero archivos en disco) con cancelación inmediata vía `threading.Event`.
- Sirve los bytes precargados al instante a `libmpv` mediante un servidor HTTP local
  exclusivo de loopback (`127.0.0.1`) y continúa el resto del archivo desde la URL
  remota de TIDAL de forma transparente (soporta `Range` y seeking sin saltos).
- Invalida y libera la memoria de inmediato al cambiar de pista, cola, calidad, limpiar
  caché o cerrar la aplicación.
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

from config import LazyModule
from tidal_engine import StreamInfo, TrackMetadata

requests = LazyModule("requests")

_PRELOAD_HTTP_LOCK = threading.Lock()
_PRELOAD_HTTP_SESSION: Any = None


def _get_http_session() -> Any:
    global _PRELOAD_HTTP_SESSION
    if _PRELOAD_HTTP_SESSION is None:
        with _PRELOAD_HTTP_LOCK:
            if _PRELOAD_HTTP_SESSION is None:
                from requests.adapters import HTTPAdapter

                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4)
                sess.mount("http://", adapter)
                sess.mount("https://", adapter)
                _PRELOAD_HTTP_SESSION = sess
    return _PRELOAD_HTTP_SESSION


def _http_get(url: str, **kwargs: Any) -> Any:
    """Usa el pool HTTP persistente salvo que `requests.get` esté parcheado en tests."""
    fn = getattr(requests, "get", None)
    if fn is not None and getattr(fn, "__module__", "") != "requests.api":
        return fn(url, **kwargs)
    return _get_http_session().get(url, **kwargs)

logger = logging.getLogger(__name__)

TARGET_PRELOAD_SECONDS: float = 10.0
MAX_PRELOAD_BYTES: int = 20 * 1024 * 1024  # Tope estricto de 20 MB en RAM
DEFAULT_CHUNK_SIZE: int = 64 * 1024
EXPIRY_SAFETY_MARGIN_SECONDS: float = 30.0
PRELOAD_TTL_SECONDS: float = 240.0
MAX_MPD_BYTES: int = 1024 * 1024  # 1 MiB máx. para manifiesto .mpd XML
MAX_DASH_PRELOAD_SEGMENTS: int = 6
MAX_DASH_TOTAL_SEGMENTS: int = 2000

_DASH_NS: str = "urn:mpeg:dash:schema:mpd:2011"
ET.register_namespace("", _DASH_NS)

_UNSAFE_XML_RE = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)
_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$",
    re.IGNORECASE,
)
_DASH_NUM_RE = re.compile(r"\$Number(?:%0(\d+)d)?\$")
_DASH_TIME_RE = re.compile(r"\$Time(?:%0(\d+)d)?\$")
_DASH_ANY_VAR_RE = re.compile(r"\$[^$]+\$")


@dataclass(slots=True)
class _DashPlan:
    """Plan extraído de un manifiesto MPEG-DASH (.mpd) para precarga en RAM."""

    mode: str  # "template" | "list"
    init_url: str
    all_media_urls: list[str]
    preload_count: int
    timescale: str
    presentation_time_offset: str
    period_idx: int
    adaptation_idx: int
    representation_idx: int
    template_owner: str  # "representation" | "adaptation" | "list"


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_ns(tag: str) -> str:
    if tag.startswith("{") and "}" in tag:
        return tag[1:].split("}", 1)[0]
    return ""


def _ns_tag(ns: str, name: str) -> str:
    return f"{{{ns}}}{name}" if ns else name


def _direct_children(elem: ET.Element, name: str) -> list[ET.Element]:
    return [ch for ch in elem if _local_tag(ch.tag) == name]


def _first_child(elem: ET.Element, name: str) -> Optional[ET.Element]:
    for ch in elem:
        if _local_tag(ch.tag) == name:
            return ch
    return None


def _child_base_url(elem: ET.Element, parent_base: str) -> str:
    node = _first_child(elem, "BaseURL")
    if node is not None and node.text and node.text.strip():
        return urljoin(parent_base, node.text.strip())
    return parent_base


def _safe_parse_mpd(manifest_xml: Optional[str]) -> Optional[ET.Element]:
    """Parsea un manifiesto `.mpd` XML rechazando DOCTYPE/ENTITY y payloads excesivos."""
    if not isinstance(manifest_xml, str) or not manifest_xml.strip():
        return None
    if len(manifest_xml.encode("utf-8")) > MAX_MPD_BYTES:
        return None
    if _UNSAFE_XML_RE.search(manifest_xml):
        logger.warning("Manifiesto DASH rechazado por declaración XML no segura (DOCTYPE/ENTITY).")
        return None
    try:
        root = ET.fromstring(manifest_xml)
    except ET.ParseError:
        return None
    if _local_tag(root.tag) != "MPD":
        return None
    return root


def _parse_iso8601_duration(value: Optional[str]) -> Optional[float]:
    if not value or not isinstance(value, str):
        return None
    m = _ISO_DURATION_RE.match(value.strip())
    if not m:
        return None
    days = float(m.group("days") or 0.0)
    hours = float(m.group("hours") or 0.0)
    minutes = float(m.group("minutes") or 0.0)
    seconds = float(m.group("seconds") or 0.0)
    total = days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds
    return total if total > 0.0 else None


def _is_http_url(url: str) -> bool:
    return url.startswith(("http://", "https://"))


def _format_dash_template(
    template: str,
    *,
    rep_id: str,
    bandwidth: str,
    number: Optional[int] = None,
    time_val: Optional[int] = None,
) -> Optional[str]:
    sentinel = "\x00DOLLAR\x00"
    out = template.replace("$$", sentinel)
    out = out.replace("$RepresentationID$", rep_id).replace("$Bandwidth$", bandwidth)

    if number is not None:
        out = _DASH_NUM_RE.sub(
            lambda m: f"{number:0{int(m.group(1))}d}" if m.group(1) else str(number),
            out,
        )
    if time_val is not None:
        out = _DASH_TIME_RE.sub(
            lambda m: f"{time_val:0{int(m.group(1))}d}" if m.group(1) else str(time_val),
            out,
        )

    if _DASH_ANY_VAR_RE.search(out):
        return None
    return out.replace(sentinel, "$")


def _select_audio_representation(
    root: ET.Element,
) -> Optional[tuple[int, ET.Element, int, ET.Element, int, ET.Element, str]]:
    """Devuelve `(p_idx, period, a_idx, adapt, r_idx, rep, rep_base_url)` del stream de audio."""
    mpd_base = _child_base_url(root, "")
    periods = _direct_children(root, "Period")
    for p_idx, period in enumerate(periods):
        period_base = _child_base_url(period, mpd_base)
        adapt_sets = _direct_children(period, "AdaptationSet")
        audio_candidates: list[tuple[int, ET.Element]] = []
        for a_idx, adapt in enumerate(adapt_sets):
            ctype = (adapt.attrib.get("contentType") or "").strip().lower()
            mtype = (adapt.attrib.get("mimeType") or "").strip().lower()
            if ctype == "audio" or mtype.startswith("audio/"):
                audio_candidates.append((a_idx, adapt))
        if not audio_candidates and len(adapt_sets) == 1:
            audio_candidates.append((0, adapt_sets[0]))
        for a_idx, adapt in audio_candidates:
            adapt_base = _child_base_url(adapt, period_base)
            reps = _direct_children(adapt, "Representation")
            if reps:
                rep = reps[0]
                rep_base = _child_base_url(rep, adapt_base)
                return p_idx, period, a_idx, adapt, 0, rep, rep_base
    return None


def _parse_int_attr(elem: ET.Element, name: str, default: int) -> Optional[int]:
    raw = elem.attrib.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return None


def parse_dash_manifest(
    manifest_xml: Optional[str],
    *,
    target_seconds: float = TARGET_PRELOAD_SECONDS,
) -> Optional[_DashPlan]:
    """Extrae URLs de `init` y segmentos media desde un manifiesto MPEG-DASH `.mpd`."""
    root = _safe_parse_mpd(manifest_xml)
    if root is None:
        return None

    selected = _select_audio_representation(root)
    if selected is None:
        return None
    p_idx, period, a_idx, adapt, r_idx, rep, rep_base = selected
    secs = max(2.0, min(15.0, float(target_seconds)))

    # 1. Caso primario: <SegmentTemplate> en <Representation> o <AdaptationSet>
    tpl = _first_child(rep, "SegmentTemplate")
    tpl_owner = "representation"
    if tpl is None:
        tpl = _first_child(adapt, "SegmentTemplate")
        tpl_owner = "adaptation"
        if tpl is not None and len(_direct_children(adapt, "Representation")) != 1:
            return None

    if tpl is not None:
        init_tpl = (tpl.attrib.get("initialization") or "").strip()
        media_tpl = (tpl.attrib.get("media") or "").strip()
        if not init_tpl or not media_tpl:
            return None

        rep_id = (rep.attrib.get("id") or "").strip()
        bandwidth = (rep.attrib.get("bandwidth") or "").strip()
        start_num = _parse_int_attr(tpl, "startNumber", 1)
        timescale_i = _parse_int_attr(tpl, "timescale", 1)
        if start_num is None or timescale_i is None or timescale_i <= 0:
            return None
        timescale_s = str(timescale_i)
        pto_s = (tpl.attrib.get("presentationTimeOffset") or "").strip()

        init_resolved = _format_dash_template(init_tpl, rep_id=rep_id, bandwidth=bandwidth)
        if not init_resolved:
            return None
        init_url = urljoin(rep_base, init_resolved)
        if not _is_http_url(init_url):
            return None

        timeline = _first_child(tpl, "SegmentTimeline")
        all_media_urls: list[str] = []
        preload_count = 0

        if timeline is not None:
            cur_t = 0
            cur_num = start_num
            accum_secs = 0.0
            for s_node in _direct_children(timeline, "S"):
                t_attr = _parse_int_attr(s_node, "t", cur_t)
                d_attr = _parse_int_attr(s_node, "d", 0)
                r_attr = _parse_int_attr(s_node, "r", 0)
                if t_attr is None or d_attr is None or r_attr is None or d_attr <= 0 or r_attr < 0:
                    return None
                cur_t = t_attr
                repeats = r_attr + 1
                if len(all_media_urls) + repeats > MAX_DASH_TOTAL_SEGMENTS:
                    return None
                for _ in range(repeats):
                    media_rel = _format_dash_template(
                        media_tpl,
                        rep_id=rep_id,
                        bandwidth=bandwidth,
                        number=cur_num,
                        time_val=cur_t,
                    )
                    if not media_rel:
                        return None
                    m_url = urljoin(rep_base, media_rel)
                    if not _is_http_url(m_url):
                        return None
                    all_media_urls.append(m_url)
                    if preload_count < MAX_DASH_PRELOAD_SEGMENTS and accum_secs < secs:
                        preload_count += 1
                    accum_secs += d_attr / float(timescale_i)
                    cur_t += d_attr
                    cur_num += 1
        else:
            dur_attr = _parse_int_attr(tpl, "duration", 0)
            if dur_attr is None or dur_attr <= 0:
                return None
            total_secs = _parse_iso8601_duration(period.attrib.get("duration")) or _parse_iso8601_duration(
                root.attrib.get("mediaPresentationDuration")
            )
            if total_secs is None:
                return None
            seg_secs = dur_attr / float(timescale_i)
            total_segs = int((total_secs + seg_secs - 1e-6) // seg_secs)
            if total_segs <= 0 or total_segs > MAX_DASH_TOTAL_SEGMENTS:
                return None
            cur_t = 0
            for offset in range(total_segs):
                cur_num = start_num + offset
                media_rel = _format_dash_template(
                    media_tpl,
                    rep_id=rep_id,
                    bandwidth=bandwidth,
                    number=cur_num,
                    time_val=cur_t,
                )
                if not media_rel:
                    return None
                m_url = urljoin(rep_base, media_rel)
                if not _is_http_url(m_url):
                    return None
                all_media_urls.append(m_url)
                cur_t += dur_attr
            est_count = int((secs + seg_secs - 1e-6) // seg_secs)
            preload_count = max(1, min(MAX_DASH_PRELOAD_SEGMENTS, len(all_media_urls), est_count))

        if not all_media_urls:
            return None
        preload_count = max(1, min(MAX_DASH_PRELOAD_SEGMENTS, len(all_media_urls), preload_count))
        return _DashPlan(
            mode="template",
            init_url=init_url,
            all_media_urls=all_media_urls,
            preload_count=preload_count,
            timescale=timescale_s,
            presentation_time_offset=pto_s,
            period_idx=p_idx,
            adaptation_idx=a_idx,
            representation_idx=r_idx,
            template_owner=tpl_owner,
        )

    # 2. Caso secundario: <SegmentList>
    seg_list = _first_child(rep, "SegmentList")
    if seg_list is not None:
        init_node = _first_child(seg_list, "Initialization")
        if init_node is None:
            return None
        init_src = (init_node.attrib.get("sourceURL") or "").strip()
        if not init_src:
            return None
        init_url = urljoin(rep_base, init_src)
        if not _is_http_url(init_url):
            return None

        seg_nodes = _direct_children(seg_list, "SegmentURL")
        if not seg_nodes or len(seg_nodes) > MAX_DASH_TOTAL_SEGMENTS:
            return None
        all_media_urls = []
        for s_node in seg_nodes:
            m_src = (s_node.attrib.get("media") or "").strip()
            if not m_src:
                return None
            m_url = urljoin(rep_base, m_src)
            if not _is_http_url(m_url):
                return None
            all_media_urls.append(m_url)

        timescale_i = _parse_int_attr(seg_list, "timescale", 1) or 1
        dur_attr = _parse_int_attr(seg_list, "duration", 0) or 0
        if dur_attr > 0 and timescale_i > 0:
            seg_secs = dur_attr / float(timescale_i)
            est_count = int((secs + seg_secs - 1e-6) // seg_secs)
        else:
            est_count = 3
        preload_count = max(1, min(MAX_DASH_PRELOAD_SEGMENTS, len(all_media_urls), est_count))
        return _DashPlan(
            mode="list",
            init_url=init_url,
            all_media_urls=all_media_urls,
            preload_count=preload_count,
            timescale=str(timescale_i),
            presentation_time_offset=(seg_list.attrib.get("presentationTimeOffset") or "").strip(),
            period_idx=p_idx,
            adaptation_idx=a_idx,
            representation_idx=r_idx,
            template_owner="list",
        )

    return None


def rewrite_dash_manifest_urls(
    manifest_xml: Optional[str],
    plan: _DashPlan,
    segment_url_map: dict[str, str],
) -> Optional[str]:
    """Reescribe solo las URLs cacheadas en un `.mpd` efímero, dejando el resto remoto."""
    root = _safe_parse_mpd(manifest_xml)
    if root is None or not segment_url_map:
        return None
    ns = _xml_ns(root.tag)

    periods = _direct_children(root, "Period")
    if not (0 <= plan.period_idx < len(periods)):
        return None
    adapt_sets = _direct_children(periods[plan.period_idx], "AdaptationSet")
    if not (0 <= plan.adaptation_idx < len(adapt_sets)):
        return None
    adapt = adapt_sets[plan.adaptation_idx]
    reps = _direct_children(adapt, "Representation")
    if not (0 <= plan.representation_idx < len(reps)):
        return None
    rep = reps[plan.representation_idx]

    if plan.mode == "list":
        seg_list = _first_child(rep, "SegmentList")
        if seg_list is None:
            return None
        init_node = _first_child(seg_list, "Initialization")
        if init_node is not None and "init" in segment_url_map:
            init_node.attrib["sourceURL"] = segment_url_map["init"]
        seg_nodes = _direct_children(seg_list, "SegmentURL")
        for idx, s_node in enumerate(seg_nodes):
            key = f"seg_{idx}"
            if key in segment_url_map:
                s_node.attrib["media"] = segment_url_map[key]
        return ET.tostring(root, encoding="unicode", xml_declaration=True)

    if plan.mode == "template":
        owner = rep if plan.template_owner == "representation" else adapt
        tpl = _first_child(owner, "SegmentTemplate")
        if tpl is None:
            return None

        sl_attrib: dict[str, str] = {"timescale": plan.timescale}
        if plan.presentation_time_offset:
            sl_attrib["presentationTimeOffset"] = plan.presentation_time_offset
        seg_list = ET.Element(_ns_tag(ns, "SegmentList"), sl_attrib)

        init_el = ET.SubElement(seg_list, _ns_tag(ns, "Initialization"))
        init_el.attrib["sourceURL"] = segment_url_map.get("init", plan.init_url)

        timeline = _first_child(tpl, "SegmentTimeline")
        if timeline is not None:
            seg_list.append(timeline)
        elif tpl.attrib.get("duration"):
            seg_list.attrib["duration"] = tpl.attrib["duration"]

        for idx, remote_url in enumerate(plan.all_media_urls):
            s_el = ET.SubElement(seg_list, _ns_tag(ns, "SegmentURL"))
            s_el.attrib["media"] = segment_url_map.get(f"seg_{idx}", remote_url)

        owner.remove(tpl)
        rep.append(seg_list)
        return ET.tostring(root, encoding="unicode", xml_declaration=True)

    return None


def estimate_preload_bytes(stream_info: StreamInfo, seconds: float = TARGET_PRELOAD_SECONDS) -> int:
    """Estima cuántos bytes corresponden a `seconds` segundos de audio, acotados a `MAX_PRELOAD_BYTES`."""
    secs = max(2.0, min(15.0, float(seconds)))
    q = (stream_info.audio_quality or "").upper()
    if stream_info.bit_depth and stream_info.sample_rate:
        # FLAC suele comprimir ~55-65% del PCM estéreo sin comprimir
        raw_pcm_bps = (int(stream_info.bit_depth) / 8.0) * int(stream_info.sample_rate) * 2.0
        est = int(raw_pcm_bps * 0.65 * secs)
    elif "HI_RES" in q:
        est = int(450_000 * secs)  # ~4.5 MB para 10s
    elif "LOSSLESS" in q:
        est = int(180_000 * secs)  # ~1.8 MB para 10s
    elif "HIGH" in q:
        est = int(44_000 * secs)   # ~440 KB para 10s
    else:
        est = int(16_000 * secs)   # ~160 KB para 10s
    return max(128 * 1024, min(MAX_PRELOAD_BYTES, est))


def _parse_content_range_total(header_val: Optional[str]) -> Optional[int]:
    if not header_val or "/" not in header_val:
        return None
    tail = header_val.rsplit("/", 1)[-1].strip()
    if tail.isdigit():
        return int(tail)
    return None


def _parse_range_header(range_header: Optional[str], total_size: Optional[int]) -> Optional[tuple[int, Optional[int]]]:
    """Parsea `Range: bytes=start-end` devolviendo `(start, end_inclusive)` o None."""
    if not range_header or not range_header.lower().startswith("bytes="):
        return None
    spec = range_header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    start_s = start_s.strip()
    end_s = end_s.strip()
    try:
        if start_s == "":
            if total_size is None or not end_s:
                return None
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(0, total_size - suffix)
            return start, total_size - 1
        start = int(start_s)
        if start < 0:
            return None
        end = int(end_s) if end_s else None
        if end is not None and end < start:
            return None
        if total_size is not None and end is not None:
            end = min(end, total_size - 1)
        return start, end
    except ValueError:
        return None


@dataclass(slots=True)
class PreloadedTrackBuffer:
    """Buffer en RAM de los primeros ~10 s de una pista ya resuelta en TIDAL."""

    track_id: int
    title: str
    artist: str
    quality: str
    stream_info: StreamInfo
    buffer: bytes
    content_type: str
    total_size: Optional[int]
    preloaded_at: float
    dash_segments: Optional[dict[str, tuple[bytes, str]]] = None
    dash_plan: Optional[_DashPlan] = None

    @property
    def size_bytes(self) -> int:
        if self.dash_segments:
            return sum(len(data) for data, _ in self.dash_segments.values())
        return len(self.buffer)

    def clear_payload(self) -> int:
        """Libera de inmediato los buffers en RAM (directo o segmentos DASH)."""
        freed = self.size_bytes
        self.buffer = b""
        if self.dash_segments is not None:
            self.dash_segments.clear()
            self.dash_segments = None
        self.dash_plan = None
        return freed

    def is_expired(self, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else now
        exp = getattr(self.stream_info, "expires_at", None)
        if isinstance(exp, (int, float)) and ts >= (float(exp) - EXPIRY_SAFETY_MARGIN_SECONDS):
            return True
        return (ts - self.preloaded_at) >= PRELOAD_TTL_SECONDS


class InMemoryStreamBridge:
    """Servidor HTTP local (`127.0.0.1`) que sirve el prefijo en RAM y continúa por streaming."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_token: Optional[str] = None
        self._active_entry: Optional[PreloadedTrackBuffer] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._closed: bool = False

    def _ensure_started(self) -> int:
        with self._lock:
            if self._closed:
                raise RuntimeError("InMemoryStreamBridge cerrado.")
            if self._server is not None:
                return int(self._server.server_address[1])

            bridge = self

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

                def do_HEAD(self) -> None:
                    self._serve(head_only=True)

                def do_GET(self) -> None:
                    self._serve(head_only=False)

                def _serve(self, *, head_only: bool) -> None:
                    parsed = urlparse(self.path)
                    parts = [p for p in parsed.path.split("/") if p]
                    if len(parts) == 3 and parts[0] == "dash":
                        self._serve_dash_segment(parts[1], parts[2], head_only=head_only)
                        return
                    if len(parts) != 2 or parts[0] != "preload":
                        self.send_error(404)
                        return
                    token = parts[1]
                    entry = bridge._get_entry(token)
                    if entry is None:
                        self.send_error(404)
                        return

                    total = entry.total_size
                    buf = entry.buffer
                    buf_len = len(buf)
                    range_req = _parse_range_header(self.headers.get("Range"), total)

                    if range_req is not None:
                        start, end = range_req
                        if total is not None and start >= total:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{total}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        if end is None and total is not None:
                            end = total - 1
                        self.send_response(206)
                        self.send_header("Content-Type", entry.content_type or "application/octet-stream")
                        self.send_header("Accept-Ranges", "bytes")
                        if total is not None and end is not None:
                            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                            self.send_header("Content-Length", str(max(0, end - start + 1)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                    else:
                        start = 0
                        end = (total - 1) if total is not None else None
                        self.send_response(200)
                        self.send_header("Content-Type", entry.content_type or "application/octet-stream")
                        self.send_header("Accept-Ranges", "bytes")
                        if total is not None:
                            self.send_header("Content-Length", str(total))
                        self.send_header("Connection", "close")
                        self.end_headers()

                    if head_only:
                        return

                    pos = start
                    try:
                        # 1. Servir inmediatamente desde RAM la porción precargada
                        if pos < buf_len:
                            mem_end = buf_len if end is None else min(buf_len, end + 1)
                            mv = memoryview(buf)
                            while pos < mem_end and not bridge._is_stale(token):
                                chunk_end = min(mem_end, pos + DEFAULT_CHUNK_SIZE)
                                self.wfile.write(mv[pos:chunk_end])
                                pos = chunk_end
                            self.wfile.flush()

                        # 2. Si el archivo ya terminó en RAM o se alcanzó el fin solicitado, terminar
                        if end is not None and pos > end:
                            return
                        if total is not None and pos >= total:
                            return
                        if bridge._is_stale(token):
                            return

                        # 3. Continuar de forma transparente desde la URL remota de TIDAL
                        upstream_range = f"bytes={pos}-{end}" if end is not None else f"bytes={pos}-"
                        with _http_get(
                            entry.stream_info.url,
                            headers={"Range": upstream_range},
                            stream=True,
                            timeout=(8, 25),
                        ) as resp:
                            if resp.status_code not in (200, 206):
                                return
                            for chunk in resp.iter_content(chunk_size=DEFAULT_CHUNK_SIZE):
                                if bridge._is_stale(token):
                                    return
                                if not chunk:
                                    continue
                                if end is not None:
                                    remaining = (end - pos) + 1
                                    if remaining <= 0:
                                        return
                                    if len(chunk) > remaining:
                                        chunk = chunk[:remaining]
                                self.wfile.write(chunk)
                                pos += len(chunk)
                                if end is not None and pos > end:
                                    return
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        return
                    except Exception as exc:
                        logger.debug("Error continuando stream desde puente RAM: %s", exc)

                def _serve_dash_segment(self, token: str, seg_key: str, *, head_only: bool) -> None:
                    entry = bridge._get_entry(token)
                    if entry is None or not entry.dash_segments:
                        self.send_error(404)
                        return
                    seg = entry.dash_segments.get(seg_key)
                    if seg is None:
                        self.send_error(404)
                        return
                    payload, ctype = seg
                    total = len(payload)
                    range_req = _parse_range_header(self.headers.get("Range"), total)

                    if range_req is not None:
                        start, end = range_req
                        if start >= total:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{total}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        if end is None:
                            end = total - 1
                        self.send_response(206)
                        self.send_header("Content-Type", ctype or "audio/mp4")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                        self.send_header("Content-Length", str(max(0, end - start + 1)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                    else:
                        start = 0
                        end = total - 1
                        self.send_response(200)
                        self.send_header("Content-Type", ctype or "audio/mp4")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Length", str(total))
                        self.send_header("Connection", "close")
                        self.end_headers()

                    if head_only:
                        return
                    try:
                        mv = memoryview(payload)
                        pos = start
                        limit_end = end + 1
                        while pos < limit_end and not bridge._is_stale(token):
                            chunk_end = min(limit_end, pos + DEFAULT_CHUNK_SIZE)
                            self.wfile.write(mv[pos:chunk_end])
                            pos = chunk_end
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        return

            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            server.daemon_threads = True
            server.allow_reuse_address = True
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.2},
                name="TidalFast-RamStreamBridge",
                daemon=True,
            )
            thread.start()
            self._server = server
            self._thread = thread
            return int(server.server_address[1])

    def _get_entry(self, token: str) -> Optional[PreloadedTrackBuffer]:
        with self._lock:
            if self._active_token == token:
                return self._active_entry
            return None

    def _is_stale(self, token: str) -> bool:
        with self._lock:
            return self._closed or self._active_token != token

    def register(self, entry: PreloadedTrackBuffer) -> str:
        """Registra un buffer en RAM como stream activo y devuelve su URL loopback."""
        port = self._ensure_started()
        token = secrets.token_urlsafe(12)
        with self._lock:
            prev = self._active_entry
            self._active_token = token
            self._active_entry = entry
        if prev is not None and prev is not entry:
            prev.clear_payload()
        return f"http://127.0.0.1:{port}/preload/{token}"

    def register_dash(self, entry: PreloadedTrackBuffer) -> Optional[str]:
        """Registra segmentos DASH cacheados en RAM y devuelve el `.mpd` efímero reescrito."""
        if not entry.dash_segments or entry.dash_plan is None or not entry.stream_info.manifest_xml:
            return None
        port = self._ensure_started()
        token = secrets.token_urlsafe(12)
        seg_url_map = {
            seg_key: f"http://127.0.0.1:{port}/dash/{token}/{seg_key}"
            for seg_key in entry.dash_segments
        }
        rewritten = rewrite_dash_manifest_urls(entry.stream_info.manifest_xml, entry.dash_plan, seg_url_map)
        if not rewritten:
            return None
        # Plan ya consumido: liberar referencia innecesaria conservando solo los segmentos servidos
        entry.dash_plan = None
        with self._lock:
            prev = self._active_entry
            self._active_token = token
            self._active_entry = entry
        if prev is not None and prev is not entry:
            prev.clear_payload()
        return rewritten

    def clear_active(self) -> None:
        """Invalida el stream activo y libera de inmediato su buffer/segmentos de RAM."""
        with self._lock:
            prev = self._active_entry
            self._active_token = None
            self._active_entry = None
        if prev is not None:
            prev.clear_payload()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            prev = self._active_entry
            self._active_token = None
            self._active_entry = None
            server = self._server
            self._server = None
            self._thread = None
        if prev is not None:
            prev.clear_payload()
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass


class NextTrackPreloader:
    """Precarga cancelable en segundo plano de ~10 s de la siguiente pista (solo RAM)."""

    def __init__(
        self,
        *,
        stream_resolver: Callable[[int], StreamInfo],
        quality_getter: Callable[[], str],
        delay_seconds: float = 2.0,
        target_seconds: float = TARGET_PRELOAD_SECONDS,
        max_bytes: int = MAX_PRELOAD_BYTES,
    ) -> None:
        self._resolve_stream = stream_resolver
        self._get_quality = quality_getter
        self._delay_seconds = max(0.0, float(delay_seconds))
        self._target_seconds = max(2.0, min(15.0, float(target_seconds)))
        self._max_bytes = max(64 * 1024, min(MAX_PRELOAD_BYTES, int(max_bytes)))

        self._lock = threading.Lock()
        self._generation: int = 0
        self._cancel_event = threading.Event()
        self._entry: Optional[PreloadedTrackBuffer] = None
        self._loading_track_id: Optional[int] = None
        self._loading_title: str = ""
        self._closed: bool = False

    def schedule(self, track: Optional[TrackMetadata]) -> None:
        """Programa la precarga en RAM de `track`, cancelando cualquier precarga previa."""
        if track is None:
            self.cancel_and_clear()
            return

        desired_quality = (self._get_quality() or "").strip().upper()
        with self._lock:
            if self._closed:
                return
            # Si ya tenemos esta misma pista precargada con la misma calidad y sin expirar, conservarla
            if (
                self._entry is not None
                and self._entry.track_id == track.track_id
                and self._entry.quality == desired_quality
                and not self._entry.is_expired()
            ):
                return
            # Si ya se está cargando esta misma pista, no reiniciar
            if self._loading_track_id == track.track_id:
                return

            self._cancel_event.set()
            self._generation += 1
            gen = self._generation
            cancel_ev = threading.Event()
            self._cancel_event = cancel_ev
            old_entry = self._entry
            self._entry = None
            self._loading_track_id = track.track_id
            self._loading_title = track.title
        if old_entry is not None:
            old_entry.clear_payload()

        threading.Thread(
            target=self._worker,
            args=(track, desired_quality, gen, cancel_ev),
            name="TidalFast-NextTrackPreload",
            daemon=True,
        ).start()

    def _is_cancelled(self, gen: int, cancel_ev: threading.Event) -> bool:
        if cancel_ev.is_set():
            return True
        with self._lock:
            return self._closed or self._generation != gen

    def _worker(
        self,
        track: TrackMetadata,
        expected_quality: str,
        gen: int,
        cancel_ev: threading.Event,
    ) -> None:
        try:
            if self._delay_seconds > 0.0 and cancel_ev.wait(self._delay_seconds):
                return
            if self._is_cancelled(gen, cancel_ev):
                return

            stream_info = self._resolve_stream(track.track_id)
            if self._is_cancelled(gen, cancel_ev):
                return

            buf_bytes = b""
            content_type = "application/octet-stream"
            total_size: Optional[int] = None
            dash_segments: Optional[dict[str, tuple[bytes, str]]] = None
            dash_plan: Optional[_DashPlan] = None

            if stream_info.is_dash and stream_info.manifest_xml:
                dash_plan, dash_segments = self._download_dash_segments_ram(
                    stream_info.manifest_xml,
                    gen=gen,
                    cancel_ev=cancel_ev,
                )
                if self._is_cancelled(gen, cancel_ev):
                    if dash_segments is not None:
                        dash_segments.clear()
                    return
            elif not stream_info.is_dash and stream_info.url.startswith(("http://", "https://")):
                target_bytes = min(
                    self._max_bytes,
                    estimate_preload_bytes(stream_info, self._target_seconds),
                )
                buf_bytes, content_type, total_size = self._download_prefix_ram(
                    stream_info.url,
                    target_bytes=target_bytes,
                    gen=gen,
                    cancel_ev=cancel_ev,
                )
                if self._is_cancelled(gen, cancel_ev):
                    return

            if self._is_cancelled(gen, cancel_ev):
                if dash_segments is not None:
                    dash_segments.clear()
                return

            entry = PreloadedTrackBuffer(
                track_id=track.track_id,
                title=track.title,
                artist=track.artist,
                quality=expected_quality,
                stream_info=stream_info,
                buffer=buf_bytes,
                content_type=content_type,
                total_size=total_size,
                preloaded_at=time.time(),
                dash_segments=dash_segments,
                dash_plan=dash_plan,
            )
            with self._lock:
                if self._closed or self._generation != gen or cancel_ev.is_set():
                    entry.clear_payload()
                    return
                old_entry = self._entry
                self._entry = entry
                self._loading_track_id = None
                self._loading_title = ""
            if old_entry is not None:
                old_entry.clear_payload()
            logger.debug(
                "Precarga RAM lista: %s — %s (%d bytes)",
                track.artist,
                track.title,
                entry.size_bytes,
            )
        except Exception as exc:
            logger.debug("Precarga silenciosa omitida para '%s': %s", track.title, exc)
            with self._lock:
                if self._generation == gen:
                    self._loading_track_id = None
                    self._loading_title = ""

    def _download_prefix_ram(
        self,
        url: str,
        *,
        target_bytes: int,
        gen: int,
        cancel_ev: threading.Event,
    ) -> tuple[bytes, str, Optional[int]]:
        """Descarga hasta `target_bytes` únicamente en RAM, abortando al instante si se cancela."""
        limit = max(64 * 1024, min(self._max_bytes, int(target_bytes)))
        headers = {"Range": f"bytes=0-{limit - 1}"}
        data = bytearray()
        content_type = "application/octet-stream"
        total_size: Optional[int] = None

        with _http_get(url, headers=headers, stream=True, timeout=(5, 12)) as resp:
            if resp.status_code not in (200, 206):
                raise RuntimeError(f"HTTP {resp.status_code} en precarga RAM")
            content_type = resp.headers.get("Content-Type", content_type)
            total_size = _parse_content_range_total(resp.headers.get("Content-Range"))
            if total_size is None and resp.status_code == 200:
                cl = resp.headers.get("Content-Length", "").strip()
                if cl.isdigit():
                    total_size = int(cl)

            for chunk in resp.iter_content(chunk_size=DEFAULT_CHUNK_SIZE):
                if self._is_cancelled(gen, cancel_ev):
                    return b"", content_type, total_size
                if not chunk:
                    continue
                remaining = limit - len(data)
                if remaining <= 0:
                    break
                if len(chunk) > remaining:
                    data.extend(chunk[:remaining])
                    break
                data.extend(chunk)
                if len(data) >= limit:
                    break

        return bytes(data), content_type, total_size

    def _download_segment_ram(
        self,
        url: str,
        *,
        max_bytes: int,
        gen: int,
        cancel_ev: threading.Event,
    ) -> Optional[tuple[bytes, str]]:
        """Descarga un segmento completo en RAM si cabe dentro de `max_bytes`, o devuelve None."""
        if max_bytes <= 0 or self._is_cancelled(gen, cancel_ev):
            return None
        data = bytearray()
        content_type = "audio/mp4"
        with _http_get(url, stream=True, timeout=(5, 12)) as resp:
            if resp.status_code not in (200, 206):
                raise RuntimeError(f"HTTP {resp.status_code} en segmento DASH")
            content_type = resp.headers.get("Content-Type", content_type)
            cl = (resp.headers.get("Content-Length") or "").strip()
            if cl.isdigit() and int(cl) > max_bytes:
                return None
            for chunk in resp.iter_content(chunk_size=DEFAULT_CHUNK_SIZE):
                if self._is_cancelled(gen, cancel_ev):
                    return None
                if not chunk:
                    continue
                if len(data) + len(chunk) > max_bytes:
                    return None
                data.extend(chunk)
        return (bytes(data), content_type) if data else None

    def _download_dash_segments_ram(
        self,
        manifest_xml: str,
        *,
        gen: int,
        cancel_ev: threading.Event,
    ) -> tuple[Optional[_DashPlan], Optional[dict[str, tuple[bytes, str]]]]:
        """Parsea `.mpd` y precarga `init` + primeros segmentos media en RAM (<= `_max_bytes`)."""
        try:
            plan = parse_dash_manifest(manifest_xml, target_seconds=self._target_seconds)
            if plan is None:
                return None, None

            segments: dict[str, tuple[bytes, str]] = {}
            used_bytes = 0

            # 1. Descargar segmento init primero (obligatorio para reescribir el MPD)
            init_res = self._download_segment_ram(
                plan.init_url,
                max_bytes=self._max_bytes - used_bytes,
                gen=gen,
                cancel_ev=cancel_ev,
            )
            if init_res is None or self._is_cancelled(gen, cancel_ev):
                return None, None
            segments["init"] = init_res
            used_bytes += len(init_res[0])

            # 2. Descargar los primeros segmentos media que quepan completos dentro de `_max_bytes`
            for idx in range(min(plan.preload_count, len(plan.all_media_urls))):
                if self._is_cancelled(gen, cancel_ev):
                    segments.clear()
                    return None, None
                remaining = self._max_bytes - used_bytes
                if remaining <= 0:
                    break
                try:
                    seg_res = self._download_segment_ram(
                        plan.all_media_urls[idx],
                        max_bytes=remaining,
                        gen=gen,
                        cancel_ev=cancel_ev,
                    )
                except Exception as exc:
                    logger.debug("Segmento DASH #%d omitido (%s); conservando segmentos previos.", idx, exc)
                    break
                if seg_res is None:
                    # Segmento no cupo en el tope RAM o fue cancelado
                    break
                segments[f"seg_{idx}"] = seg_res
                used_bytes += len(seg_res[0])

            if self._is_cancelled(gen, cancel_ev):
                segments.clear()
                return None, None
            return plan, segments
        except Exception as exc:
            logger.debug("Fallback al manifiesto DASH original (precarga omitida): %s", exc)
            return None, None

    def consume(self, track_id: int, quality: Optional[str] = None) -> Optional[PreloadedTrackBuffer]:
        """Consume y devuelve el buffer en RAM si coincide `track_id`, calidad y vigencia."""
        desired_q = ((quality if quality is not None else self._get_quality()) or "").strip().upper()
        with self._lock:
            entry = self._entry
            if entry is None:
                return None
            if entry.track_id != track_id:
                return None
            if desired_q and entry.quality and entry.quality != desired_q:
                self._entry = None
                entry.clear_payload()
                return None
            if entry.is_expired():
                self._entry = None
                entry.clear_payload()
                return None
            self._entry = None
            return entry

    def cancel_and_clear(self) -> int:
        """Cancela cualquier precarga en curso y libera inmediatamente el buffer de RAM."""
        with self._lock:
            old_entry = self._entry
            freed = old_entry.size_bytes if old_entry is not None else 0
            self._cancel_event.set()
            self._generation += 1
            self._cancel_event = threading.Event()
            self._entry = None
            self._loading_track_id = None
            self._loading_title = ""
        if old_entry is not None:
            old_entry.clear_payload()
        return freed

    def get_stats(self) -> dict[str, Any]:
        """Devuelve estado y uso actual del buffer volátil de precarga en RAM."""
        with self._lock:
            if self._entry is not None and not self._entry.is_expired():
                return {
                    "state": "ready",
                    "size_bytes": self._entry.size_bytes,
                    "track_id": self._entry.track_id,
                    "title": self._entry.title,
                    "artist": self._entry.artist,
                }
            if self._loading_track_id is not None:
                return {
                    "state": "loading",
                    "size_bytes": 0,
                    "track_id": self._loading_track_id,
                    "title": self._loading_title,
                    "artist": "",
                }
            return {
                "state": "idle",
                "size_bytes": 0,
                "track_id": None,
                "title": "",
                "artist": "",
            }

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.cancel_and_clear()
