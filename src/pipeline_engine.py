from __future__ import annotations

import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from .captions import generate_caption_frames
from .ffmpeg_tools import (
    concatenate_segments,
    create_intermission,
    mix_background_music,
    render_clip_composite,
)
from .models import RenderSettings
from .narration import generate_speech_hq_with_timestamps, sanitize_tts_text
from .overlays import generate_numbers_overlay, generate_title_animation_frames
from .utils import get_media_duration_seconds

ProgressCallback = Callable[[str, int], None]


def _caption_from_text(text: str) -> str:
    return " ".join(text.replace("_", " ").strip().split())


def run_render_pipeline(
    settings: RenderSettings,
    job_dir: Path,
    output_dir: Path,
    progress_callback: Optional[ProgressCallback] = None,
) -> Path:
    def emit(message: str, percent: int) -> None:
        if progress_callback:
            progress_callback(message, percent)

    emit("Preparing workspace", 2)
    temp_dir = job_dir / "temp"
    overlays_dir = job_dir / "overlays"
    title_frames_root = overlays_dir / "animated_titles"
    temp_dir.mkdir(parents=True, exist_ok=True)
    overlays_dir.mkdir(parents=True, exist_ok=True)

    clip_labels = [_caption_from_text(c.caption) for c in settings.clips]

    emit("Generating visual overlays", 8)
    shared_title_dir = title_frames_root / "shared_title_frames"
    generate_title_animation_frames(
        output_dir=shared_title_dir,
        width=settings.output_width,
        height=settings.output_height,
        title_1=settings.title_line_1,
        title_2=settings.title_line_2,
        title_font_family=settings.title_font_family,
        title_font_size=settings.title_font_size,
        frame_count=120,
    )
    for index in range(1, len(settings.clips) + 1):
        generate_numbers_overlay(
            output_path=overlays_dir / f"overlay_{index}.png",
            width=settings.output_width,
            height=settings.output_height,
            title_1=settings.title_line_1,
            title_2=settings.title_line_2,
            clip_labels=clip_labels,
            reveal_count=index,
            title_font_family=settings.title_font_family,
            title_font_size=settings.title_font_size,
            list_font_family=settings.list_font_family,
            list_font_size=settings.list_font_size,
        )

    final_segments: list[Path] = []

    for index, clip_input in enumerate(settings.clips, start=1):
        narration_path: Path | None = None
        caption_frames_pattern: str | None = None

        is_first_clip = index == 1
        if settings.enable_narration and is_first_clip:
            emit("Generating clip 1 narration and captions", 22)
            narration_path = temp_dir / "clip_1_narration.mp3"
            narration_data = generate_speech_hq_with_timestamps(
                text=sanitize_tts_text(clip_input.caption),
                output_path=narration_path,
                voice_id=settings.elevenlabs_voice_id,
                audio_model_id=settings.audio_model_id,
                timestamp_model_id=settings.timestamp_model_id,
                voice_settings=settings.voice_settings,
                api_key=settings.elevenlabs_api_key,
            )

            caption_dir = temp_dir / "clip_1_caption_frames"
            clip_duration = get_media_duration_seconds(clip_input.file_path)
            generate_caption_frames(
                narration_data["word_timings"],
                caption_dir,
                settings.output_width,
                settings.output_height,
                settings.fps,
                clip_duration,
            )
            caption_frames_pattern = str(caption_dir / "frame_%04d.png")

        emit(f"Rendering clip {index}/{len(settings.clips)}", min(25 + (index * 10), 75))
        clip_output = temp_dir / f"clip_{index}_final.mp4"
        render_clip_composite(
            input_path=clip_input.file_path,
            output_path=clip_output,
            width=settings.output_width,
            height=settings.output_height,
            fps=settings.fps,
            title_frames_pattern=str(shared_title_dir / "frame_%04d.png"),
            numbers_overlay_png=overlays_dir / f"overlay_{index}.png",
            caption_frames_pattern=caption_frames_pattern,
            narration_mp3=narration_path,
        )
        final_segments.append(clip_output)

        # Intermission goes after clips 1..N-1 and introduces the next caption.
        if index < len(settings.clips) and settings.use_intermissions:
            emit(f"Creating intermission {index}", min(70 + (index * 4), 86))
            next_caption = sanitize_tts_text(settings.clips[index].caption)
            narration_audio = None
            intermission_duration = 1.2
            word_timings: list[tuple[str, float, float]] = []
            intermission_captions_pattern: str | None = None

            if settings.enable_narration:
                narration_audio = temp_dir / f"intermission_{index}.mp3"
                int_data = generate_speech_hq_with_timestamps(
                    text=next_caption,
                    output_path=narration_audio,
                    voice_id=settings.elevenlabs_voice_id,
                    audio_model_id=settings.audio_model_id,
                    timestamp_model_id=settings.timestamp_model_id,
                    voice_settings=settings.voice_settings,
                    api_key=settings.elevenlabs_api_key,
                )
                intermission_duration = max(1.0, float(int_data["duration"]))
                word_timings = int_data["word_timings"]

                if word_timings:
                    caption_frames_dir = temp_dir / f"intermission_{index}_caption_frames"
                    generate_caption_frames(
                        word_timings,
                        caption_frames_dir,
                        settings.output_width,
                        settings.output_height,
                        settings.fps,
                        intermission_duration,
                    )
                    intermission_captions_pattern = str(caption_frames_dir / "frame_%04d.png")

            intermission = temp_dir / f"intermission_{index}_final.mp4"
            create_intermission(
                intermission,
                settings.output_width,
                settings.output_height,
                intermission_duration,
                narration_audio,
                opacity=settings.intermission_opacity,
                fps=settings.fps,
                caption_frames_pattern=intermission_captions_pattern,
            )
            final_segments.append(intermission)

    emit("Concatenating final sequence", 90)
    concatenated = temp_dir / "final_concatenated.mp4"
    concatenate_segments(
        final_segments,
        concatenated,
        settings.output_width,
        settings.output_height,
        settings.fps,
    )

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_title = "_".join((settings.title_line_2 or "Top5").split())
    base_output = output_dir / f"Top5_{safe_title}_{timestamp}.mp4"

    if settings.include_music and settings.background_music and settings.background_music.exists():
        emit("Mixing background music", 96)
        mix_background_music(
            concatenated,
            settings.background_music,
            base_output,
            music_volume=settings.background_music_level,
        )
    else:
        base_output.parent.mkdir(parents=True, exist_ok=True)
        tmp_output = base_output.with_suffix(".mp4.tmp")
        shutil.copy2(concatenated, tmp_output)
        os.replace(tmp_output, base_output)

    emit("Render completed", 100)
    return base_output
