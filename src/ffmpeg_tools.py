from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from .utils import resolve_command, run_command

logger = logging.getLogger("videoforge.ffmpeg")

_NVENC_SUPPORT_CACHE: bool | None = None
_VIDEO_TRACK_TIMESCALE = "90000"


def _subprocess_kwargs() -> dict:
    kwargs: dict = {"capture_output": True, "text": True}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kwargs


def _mp4_video_compat_args() -> list[str]:
    # Keep outputs broadly playable across embedded web engines and desktop browsers.
    return ["-pix_fmt", "yuv420p", "-video_track_timescale", _VIDEO_TRACK_TIMESCALE, "-movflags", "+faststart"]


def _mp4_container_flags() -> list[str]:
    return ["-movflags", "+faststart"]


def detect_nvenc_support(force_refresh: bool = False) -> bool:
    """Probe whether h264_nvenc actually initializes and encodes on this host (cached)."""
    global _NVENC_SUPPORT_CACHE
    if _NVENC_SUPPORT_CACHE is not None and not force_refresh:
        return _NVENC_SUPPORT_CACHE

    cmd = [
        resolve_command("ffmpeg"),
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=64x64:d=0.1:r=30",
        "-frames:v",
        "1",
        "-c:v",
        "h264_nvenc",
        "-pix_fmt",
        "yuv420p",
        "-f",
        "null",
        "-",
    ]
    try:
        result = subprocess.run(cmd, timeout=12, **_subprocess_kwargs())
        _NVENC_SUPPORT_CACHE = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        _NVENC_SUPPORT_CACHE = False

    logger.info("NVENC h264_nvenc hardware probe: %s", "available" if _NVENC_SUPPORT_CACHE else "unavailable (CPU fallback)")
    return _NVENC_SUPPORT_CACHE


def reset_nvenc_cache() -> None:
    global _NVENC_SUPPORT_CACHE
    _NVENC_SUPPORT_CACHE = None


def _env_prefers_gpu() -> bool:
    raw = os.environ.get("VIDEOFORGE_PREFER_GPU", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def video_encode_args(prefer_gpu: bool = True) -> list[str]:
    """Select h264_nvenc HQ VBR when available, falling back to libx264 fast CRF 20."""
    if prefer_gpu and _env_prefers_gpu() and detect_nvenc_support():
        return [
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p5",
            "-tune",
            "hq",
            "-rc",
            "vbr",
            "-cq",
            "20",
            "-b:v",
            "0",
        ]
    return [
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "20",
    ]


def _run_with_nvenc_fallback(
    build_cmd: Callable[[bool], list[str]],
    description: str,
    prefer_gpu: bool = True,
) -> None:
    use_gpu = bool(prefer_gpu and _env_prefers_gpu() and detect_nvenc_support())
    try:
        run_command(build_cmd(use_gpu), description)
    except RuntimeError as exc:
        if not use_gpu:
            raise
        logger.warning("%s failed with h264_nvenc; retrying with libx264 CPU fallback: %s", description, exc)
        run_command(build_cmd(False), f"{description} (CPU fallback)")


def has_audio_stream(media_path: Path) -> bool:
    cmd = [
        resolve_command("ffprobe"),
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=index",
        "-of",
        "csv=p=0",
        str(media_path),
    ]
    try:
        result = subprocess.run(cmd, timeout=15, **_subprocess_kwargs())
        return result.returncode == 0 and bool(result.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _probe_segment_spec(segment_path: Path) -> dict | None:
    cmd = [
        resolve_command("ffprobe"),
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate,sample_rate,channels",
        "-of",
        "json",
        str(segment_path),
    ]
    try:
        result = subprocess.run(cmd, timeout=15, **_subprocess_kwargs())
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout or "{}")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None

    streams = data.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v_stream or not a_stream:
        return None

    return {
        "v_codec": v_stream.get("codec_name"),
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "pix_fmt": v_stream.get("pix_fmt"),
        "r_frame_rate": v_stream.get("r_frame_rate"),
        "a_codec": a_stream.get("codec_name"),
        "sample_rate": str(a_stream.get("sample_rate") or ""),
        "channels": int(a_stream.get("channels") or 0),
    }


def _parse_fps_ratio(ratio: str | None) -> float:
    if not ratio:
        return 0.0
    if "/" in ratio:
        num, den = ratio.split("/", 1)
        try:
            d = float(den)
            return float(num) / d if d else 0.0
        except ValueError:
            return 0.0
    try:
        return float(ratio)
    except ValueError:
        return 0.0


def _segments_match_spec(segments: list[Path], width: int, height: int, fps: int) -> bool:
    if not segments:
        return False
    first_spec: dict | None = None
    for seg in segments:
        spec = _probe_segment_spec(seg)
        if not spec:
            return False
        if spec["v_codec"] != "h264" or spec["pix_fmt"] != "yuv420p":
            return False
        if spec["width"] != width or spec["height"] != height:
            return False
        if abs(_parse_fps_ratio(spec["r_frame_rate"]) - float(fps)) > 0.15:
            return False
        if spec["a_codec"] != "aac" or spec["channels"] != 2 or spec["sample_rate"] != "44100":
            return False
        if first_spec is None:
            first_spec = spec
    return True


def render_clip_composite(
    input_path: Path,
    output_path: Path,
    width: int,
    height: int,
    fps: int,
    *,
    title_frames_pattern: str | None = None,
    numbers_overlay_png: Path | None = None,
    caption_frames_pattern: str | None = None,
    narration_mp3: Path | None = None,
    prefer_gpu: bool = True,
) -> None:
    """Single-pass FFmpeg composite: normalize + optional captions + animated title + static overlay + narration mix."""
    clip_has_audio = has_audio_stream(input_path)
    inputs: list[str] = ["-i", str(input_path)]
    next_idx = 1

    cap_idx: int | None = None
    if caption_frames_pattern:
        inputs.extend(["-framerate", str(fps), "-i", caption_frames_pattern])
        cap_idx = next_idx
        next_idx += 1

    title_idx: int | None = None
    if title_frames_pattern:
        inputs.extend(["-framerate", str(fps), "-i", title_frames_pattern])
        title_idx = next_idx
        next_idx += 1

    num_idx: int | None = None
    if numbers_overlay_png is not None:
        inputs.extend(["-i", str(numbers_overlay_png)])
        num_idx = next_idx
        next_idx += 1

    nar_idx: int | None = None
    if narration_mp3 is not None:
        inputs.extend(["-i", str(narration_mp3)])
        nar_idx = next_idx
        next_idx += 1

    null_audio_idx: int | None = None
    if not clip_has_audio and nar_idx is None:
        inputs.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])
        null_audio_idx = next_idx
        next_idx += 1

    filter_parts: list[str] = [
        (
            f"[0:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
            f"fps={fps},setsar=1,format=rgba[vbase]"
        )
    ]
    current_v = "vbase"

    if cap_idx is not None:
        filter_parts.append(f"[{cap_idx}:v]format=rgba[vcap_ov]")
        filter_parts.append(f"[{current_v}][vcap_ov]overlay=0:0:eof_action=pass[vcap]")
        current_v = "vcap"

    if title_idx is not None:
        filter_parts.append(f"[{title_idx}:v]format=rgba[vtitle_ov]")
        filter_parts.append(f"[{current_v}][vtitle_ov]overlay=0:0:eof_action=repeat[vtitle]")
        current_v = "vtitle"

    if num_idx is not None:
        filter_parts.append(f"[{num_idx}:v]format=rgba[vnum_ov]")
        filter_parts.append(f"[{current_v}][vnum_ov]overlay=0:0[vnum]")
        current_v = "vnum"

    filter_parts.append(f"[{current_v}]format=yuv420p[vout]")

    use_shortest = False
    if nar_idx is not None and clip_has_audio:
        filter_parts.append("[0:a:0]aformat=sample_rates=44100:channel_layouts=stereo,volume=0.7[a0]")
        filter_parts.append(f"[{nar_idx}:a:0]aformat=sample_rates=44100:channel_layouts=stereo,volume=0.9[a1]")
        filter_parts.append("[a0][a1]amix=inputs=2:duration=first[aout]")
    elif nar_idx is not None:
        filter_parts.append(f"[{nar_idx}:a:0]aformat=sample_rates=44100:channel_layouts=stereo,volume=0.9,apad[aout]")
        use_shortest = True
    elif clip_has_audio:
        filter_parts.append("[0:a:0]aformat=sample_rates=44100:channel_layouts=stereo[aout]")
    else:
        assert null_audio_idx is not None
        filter_parts.append(f"[{null_audio_idx}:a:0]aformat=sample_rates=44100:channel_layouts=stereo[aout]")
        use_shortest = True

    filter_complex = ";".join(filter_parts)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    def _build_cmd(use_gpu: bool) -> list[str]:
        cmd = [
            resolve_command("ffmpeg"),
            "-y",
            *inputs,
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-r",
            str(fps),
            *video_encode_args(prefer_gpu=use_gpu),
            *_mp4_video_compat_args(),
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "192k",
        ]
        if use_shortest:
            cmd.append("-shortest")
        cmd.append(str(output_path))
        return cmd

    _run_with_nvenc_fallback(_build_cmd, f"Composite clip {input_path.name}", prefer_gpu=prefer_gpu)


def normalize_clip(
    input_path: Path,
    output_path: Path,
    width: int,
    height: int,
    fps: int,
    prefer_gpu: bool = True,
) -> None:
    filter_chain = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
        f"fps={fps},setsar=1"
    )
    clip_has_audio = has_audio_stream(input_path)

    def _build_cmd(use_gpu: bool) -> list[str]:
        cmd = [resolve_command("ffmpeg"), "-y", "-i", str(input_path)]
        if not clip_has_audio:
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])
        cmd.extend(
            [
                "-vf",
                filter_chain,
                "-map",
                "0:v:0",
                "-map",
                "0:a:0" if clip_has_audio else "1:a:0",
                "-r",
                str(fps),
                *video_encode_args(prefer_gpu=use_gpu),
                *_mp4_video_compat_args(),
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-b:a",
                "192k",
            ]
        )
        if not clip_has_audio:
            cmd.append("-shortest")
        cmd.append(str(output_path))
        return cmd

    _run_with_nvenc_fallback(_build_cmd, f"Normalize clip {input_path.name}", prefer_gpu=prefer_gpu)


def overlay_image(
    video_path: Path,
    overlay_png: Path,
    output_path: Path,
    prefer_gpu: bool = True,
) -> None:
    def _build_cmd(use_gpu: bool) -> list[str]:
        return [
            resolve_command("ffmpeg"),
            "-y",
            "-i",
            str(video_path),
            "-i",
            str(overlay_png),
            "-filter_complex",
            "[0:v][1:v]overlay=0:0",
            "-map",
            "0:a?",
            *video_encode_args(prefer_gpu=use_gpu),
            *_mp4_video_compat_args(),
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "192k",
            str(output_path),
        ]

    _run_with_nvenc_fallback(_build_cmd, f"Overlay image on {video_path.name}", prefer_gpu=prefer_gpu)


def overlay_frame_sequence(
    video_path: Path,
    frames_pattern: str,
    fps: int,
    output_path: Path,
    prefer_gpu: bool = True,
) -> None:
    def _build_cmd(use_gpu: bool) -> list[str]:
        return [
            resolve_command("ffmpeg"),
            "-y",
            "-i",
            str(video_path),
            "-framerate",
            str(fps),
            "-i",
            frames_pattern,
            "-filter_complex",
            "[1:v]format=rgba[ov];[0:v][ov]overlay=0:0:eof_action=repeat",
            "-map",
            "0:a?",
            *video_encode_args(prefer_gpu=use_gpu),
            *_mp4_video_compat_args(),
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "192k",
            str(output_path),
        ]

    _run_with_nvenc_fallback(_build_cmd, f"Overlay animation on {video_path.name}", prefer_gpu=prefer_gpu)


def mix_audio_tracks(video_path: Path, narration_mp3: Path, output_path: Path) -> None:
    cmd = [
        resolve_command("ffmpeg"),
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(narration_mp3),
        "-filter_complex",
        "[0:a]volume=0.7[a0];[1:a]volume=0.9[a1];[a0][a1]amix=inputs=2:duration=first[aout]",
        "-map",
        "0:v",
        "-map",
        "[aout]",
        "-c:v",
        "copy",
        *_mp4_container_flags(),
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "192k",
        str(output_path),
    ]
    run_command(cmd, f"Mix narration with {video_path.name}")


def overlay_caption_frames(
    video_path: Path,
    caption_frames_pattern: str,
    fps: int,
    output_path: Path,
    prefer_gpu: bool = True,
) -> None:
    def _build_cmd(use_gpu: bool) -> list[str]:
        return [
            resolve_command("ffmpeg"),
            "-y",
            "-i",
            str(video_path),
            "-framerate",
            str(fps),
            "-i",
            caption_frames_pattern,
            "-filter_complex",
            "[1:v]format=rgba[cv];[0:v][cv]overlay=0:0:eof_action=pass",
            "-map",
            "0:a?",
            *video_encode_args(prefer_gpu=use_gpu),
            *_mp4_video_compat_args(),
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "192k",
            str(output_path),
        ]

    _run_with_nvenc_fallback(_build_cmd, f"Overlay captions on {video_path.name}", prefer_gpu=prefer_gpu)


def create_intermission(
    output_path: Path,
    width: int,
    height: int,
    duration: float,
    audio_path: Path | None,
    opacity: float = 100.0,
    fps: int = 30,
    caption_frames_pattern: str | None = None,
    prefer_gpu: bool = True,
) -> None:
    # Convert opacity (0-100) to alpha value (0-255)
    # opacity=100 means fully opaque (alpha=255), opacity=0 means fully transparent (alpha=0)
    alpha_value = int((max(0.0, min(100.0, opacity)) / 100.0) * 255)
    color_source = f"color=c=white@{alpha_value / 255:.2f}:s={width}x{height}:d={duration}:r={fps}"

    def _build_cmd(use_gpu: bool) -> list[str]:
        cmd = [
            resolve_command("ffmpeg"),
            "-y",
            "-f",
            "lavfi",
            "-i",
            color_source,
        ]
        if audio_path is None:
            cmd.extend(
                [
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=channel_layout=stereo:sample_rate=44100",
                ]
            )
        else:
            cmd.extend(["-i", str(audio_path)])

        if caption_frames_pattern:
            cmd.extend(["-framerate", str(fps), "-i", caption_frames_pattern])
            cmd.extend(
                [
                    "-filter_complex",
                    "[0:v]format=rgba[bg];[2:v]format=rgba[cv];[bg][cv]overlay=0:0:eof_action=pass,format=yuv420p[vout]",
                    "-map",
                    "[vout]",
                    "-map",
                    "1:a:0",
                ]
            )
        else:
            cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])

        cmd.extend(
            [
                "-r",
                str(fps),
                *video_encode_args(prefer_gpu=use_gpu),
                *_mp4_video_compat_args(),
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-b:a",
                "192k",
                "-shortest",
                str(output_path),
            ]
        )
        return cmd

    _run_with_nvenc_fallback(_build_cmd, "Create intermission", prefer_gpu=prefer_gpu)


def concatenate_segments(
    segments: list[Path],
    output_path: Path,
    width: int,
    height: int,
    fps: int,
    prefer_gpu: bool = True,
) -> None:
    if not segments:
        raise ValueError("concatenate_segments requires at least one segment")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Fast path: stream-copy concat when all segments already match the normalized H.264/AAC spec.
    if _segments_match_spec(segments, width, height, fps):
        list_file: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".txt",
                prefix="vf_concat_",
                dir=str(output_path.parent),
                delete=False,
                encoding="utf-8",
            ) as handle:
                for segment in segments:
                    escaped = str(segment.resolve()).replace("\\", "/").replace("'", "'\\''")
                    handle.write(f"file '{escaped}'\n")
                list_file = Path(handle.name)

            copy_cmd = [
                resolve_command("ffmpeg"),
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                "-c",
                "copy",
                *_mp4_container_flags(),
                str(output_path),
            ]
            run_command(copy_cmd, "Fast stream-copy concatenate segments")
            return
        except RuntimeError as exc:
            logger.warning("Fast stream-copy concat failed; falling back to single-pass re-encode: %s", exc)
        finally:
            if list_file and list_file.exists():
                try:
                    list_file.unlink()
                except OSError:
                    pass

    inputs: list[str] = []
    normalize_parts: list[str] = []
    concat_parts: list[str] = []

    for index, segment in enumerate(segments):
        inputs.extend(["-i", str(segment)])
        normalize_parts.append(
            f"[{index}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
            f"fps={fps},setsar=1[v{index}]"
        )
        concat_parts.append(f"[v{index}][{index}:a:0]")

    filter_complex = (
        ";".join(normalize_parts)
        + ";"
        + "".join(concat_parts)
        + f"concat=n={len(segments)}:v=1:a=1[outv][outa]"
    )

    def _build_cmd(use_gpu: bool) -> list[str]:
        return [
            resolve_command("ffmpeg"),
            "-y",
            *inputs,
            "-filter_complex",
            filter_complex,
            "-map",
            "[outv]",
            "-map",
            "[outa]",
            "-r",
            str(fps),
            *video_encode_args(prefer_gpu=use_gpu),
            *_mp4_video_compat_args(),
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "192k",
            str(output_path),
        ]

    _run_with_nvenc_fallback(_build_cmd, "Concatenate all segments", prefer_gpu=prefer_gpu)


def mix_background_music(video_path: Path, music_path: Path, output_path: Path, music_volume: float = 0.15) -> None:
    cmd = [
        resolve_command("ffmpeg"),
        "-y",
        "-stream_loop",
        "-1",
        "-i",
        str(music_path),
        "-i",
        str(video_path),
        "-filter_complex",
        f"[0:a]volume={music_volume}[music];[1:a]volume=1.0[main];[main][music]amix=inputs=2:duration=first[aout]",
        "-map",
        "1:v",
        "-map",
        "[aout]",
        "-c:v",
        "copy",
        *_mp4_container_flags(),
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-shortest",
        str(output_path),
    ]
    run_command(cmd, "Mix background music")
