from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from src import ffmpeg_tools
from src.models import ClipInput, RenderSettings
from src.pipeline_engine import run_render_pipeline
from src.utils import get_media_duration_seconds, resolve_command, run_command


def _make_synthetic_clip(path: Path, color: str, freq: int, duration: float = 2.0, width: int = 1080, height: int = 1920, fps: int = 30) -> None:
    cmd = [
        resolve_command("ffmpeg"),
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s={width}x{height}:d={duration}:r={fps}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq}:sample_rate=44100:duration={duration}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-ar",
        "44100",
        "-shortest",
        str(path),
    ]
    run_command(cmd, f"Create synthetic clip {path.name}")


def _probe_streams(path: Path) -> dict:
    cmd = [
        resolve_command("ffprobe"),
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name,width,height,pix_fmt",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_detect_nvenc_support_and_encode_args():
    ffmpeg_tools.reset_nvenc_cache()
    has_nvenc = ffmpeg_tools.detect_nvenc_support()
    assert isinstance(has_nvenc, bool)

    cpu_args = ffmpeg_tools.video_encode_args(prefer_gpu=False)
    assert cpu_args[:2] == ["-c:v", "libx264"]
    assert "-crf" in cpu_args

    if has_nvenc:
        gpu_args = ffmpeg_tools.video_encode_args(prefer_gpu=True)
        assert gpu_args[:2] == ["-c:v", "h264_nvenc"]
        assert "-preset" in gpu_args and "p5" in gpu_args
        assert "-tune" in gpu_args and "hq" in gpu_args
        assert "-cq" in gpu_args and "20" in gpu_args

    with patch("src.ffmpeg_tools.detect_nvenc_support", return_value=False):
        fallback_args = ffmpeg_tools.video_encode_args(prefer_gpu=True)
        assert fallback_args[:2] == ["-c:v", "libx264"]


def test_nvenc_failure_automatically_falls_back_to_cpu(tmp_path: Path):
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], desc: str) -> None:
        calls.append(cmd)
        if "h264_nvenc" in cmd:
            raise RuntimeError("Simulated NVENC driver failure")

    with (
        patch("src.ffmpeg_tools.detect_nvenc_support", return_value=True),
        patch("src.ffmpeg_tools.has_audio_stream", return_value=True),
        patch("src.ffmpeg_tools.run_command", side_effect=fake_run),
    ):
        ffmpeg_tools.normalize_clip(tmp_path / "in.mp4", tmp_path / "out.mp4", 640, 360, 30, prefer_gpu=True)

    assert len(calls) == 2
    assert "h264_nvenc" in calls[0]
    assert "libx264" in calls[1]


def test_synthetic_3clip_pipeline_valid_mp4_and_rtx5070ti_benchmark(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    clips_dir = tmp_path / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    width, height, fps = 1080, 1920, 30
    specs = [
        ("clip1.mp4", "red", 440, "First Highlight Clip"),
        ("clip2.mp4", "green", 554, "Second Highlight Clip"),
        ("clip3.mp4", "blue", 659, "Third Highlight Clip"),
    ]
    clip_inputs: list[ClipInput] = []
    for fname, color, freq, caption in specs:
        p = clips_dir / fname
        _make_synthetic_clip(p, color=color, freq=freq, duration=3.0, width=width, height=height, fps=fps)
        clip_inputs.append(ClipInput(file_path=p, caption=caption))

    settings = RenderSettings(
        title_line_1="Top 3",
        title_line_2="Benchmark Clips",
        clips=clip_inputs,
        output_width=width,
        output_height=height,
        fps=fps,
        enable_narration=False,
        use_intermissions=True,
        include_music=False,
    )

    # Full end-to-end run_render_pipeline (includes overlay generation + NVENC single-pass + stream-copy concat)
    job_gpu = tmp_path / "job_gpu"
    out_gpu = tmp_path / "out_gpu"
    t_full0 = time.perf_counter()
    output_mp4 = run_render_pipeline(settings, job_gpu, out_gpu)
    full_gpu_elapsed = time.perf_counter() - t_full0

    assert output_mp4.exists()
    assert output_mp4.stat().st_size > 10_000
    duration = get_media_duration_seconds(output_mp4)
    assert duration >= 10.5  # 3x 3s clips + 2x 1.2s intermissions

    probe = _probe_streams(output_mp4)
    streams = probe.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    assert v_stream is not None and v_stream["codec_name"] == "h264"
    assert v_stream["width"] == width and v_stream["height"] == height
    assert v_stream["pix_fmt"] == "yuv420p"
    assert a_stream is not None and a_stream["codec_name"] == "aac"

    # Apples-to-apples FFmpeg render benchmark on the exact same 3 clips & pre-rendered overlays:
    overlays_dir = job_gpu / "overlays"
    shared_title_pattern = str(overlays_dir / "animated_titles" / "shared_title_frames" / "frame_%04d.png")

    # (A) New single-pass NVENC GPU + stream-copy concat
    gpu_tmp = tmp_path / "gpu_bench"
    gpu_tmp.mkdir(parents=True, exist_ok=True)
    t_gpu0 = time.perf_counter()
    gpu_segments: list[Path] = []
    for idx, clip_in in enumerate(clip_inputs, start=1):
        seg = gpu_tmp / f"c{idx}_final.mp4"
        ffmpeg_tools.render_clip_composite(
            clip_in.file_path,
            seg,
            width,
            height,
            fps,
            title_frames_pattern=shared_title_pattern,
            numbers_overlay_png=overlays_dir / f"overlay_{idx}.png",
            prefer_gpu=True,
        )
        gpu_segments.append(seg)
        if idx < len(clip_inputs):
            inter = gpu_tmp / f"int_{idx}.mp4"
            ffmpeg_tools.create_intermission(inter, width, height, 1.2, None, fps=fps, prefer_gpu=True)
            gpu_segments.append(inter)
    gpu_concat = gpu_tmp / "gpu_concat.mp4"
    ffmpeg_tools.concatenate_segments(gpu_segments, gpu_concat, width, height, fps, prefer_gpu=True)
    gpu_encode_elapsed = time.perf_counter() - t_gpu0

    # (B) Legacy multi-pass CPU libx264 (normalize -> title -> numbers -> filter_complex concat)
    cpu_tmp = tmp_path / "cpu_baseline"
    cpu_tmp.mkdir(parents=True, exist_ok=True)
    t_cpu0 = time.perf_counter()
    cpu_segments: list[Path] = []
    for idx, clip_in in enumerate(clip_inputs, start=1):
        norm = cpu_tmp / f"c{idx}_norm.mp4"
        with_t = cpu_tmp / f"c{idx}_title.mp4"
        with_n = cpu_tmp / f"c{idx}_final.mp4"
        ffmpeg_tools.normalize_clip(clip_in.file_path, norm, width, height, fps, prefer_gpu=False)
        ffmpeg_tools.overlay_frame_sequence(norm, shared_title_pattern, fps, with_t, prefer_gpu=False)
        ffmpeg_tools.overlay_image(with_t, overlays_dir / f"overlay_{idx}.png", with_n, prefer_gpu=False)
        cpu_segments.append(with_n)
        if idx < len(clip_inputs):
            inter = cpu_tmp / f"int_{idx}.mp4"
            ffmpeg_tools.create_intermission(inter, width, height, 1.2, None, fps=fps, prefer_gpu=False)
            cpu_segments.append(inter)
    cpu_concat = cpu_tmp / "cpu_concat.mp4"
    with patch("src.ffmpeg_tools._segments_match_spec", return_value=False):
        ffmpeg_tools.concatenate_segments(cpu_segments, cpu_concat, width, height, fps, prefer_gpu=False)
    cpu_encode_elapsed = time.perf_counter() - t_cpu0

    assert gpu_concat.exists() and gpu_concat.stat().st_size > 10_000
    assert cpu_concat.exists() and cpu_concat.stat().st_size > 10_000
    speedup = cpu_encode_elapsed / max(0.01, gpu_encode_elapsed)
    with capsys.disabled():
        print(
            f"\n[BENCHMARK] 3-clip {width}x{height}@{fps}fps (9s clips + 2.4s intermissions): "
            f"Legacy CPU multi-pass={cpu_encode_elapsed:.2f}s | "
            f"New NVENC single-pass={gpu_encode_elapsed:.2f}s | "
            f"Speedup={speedup:.2f}x | Full pipeline (incl. PNG gen)={full_gpu_elapsed:.2f}s"
        )
