from __future__ import annotations

import base64
from pathlib import Path
from unittest.mock import MagicMock, patch

from src import narration


def test_generate_speech_single_call_with_timestamps(tmp_path: Path):
    fake_mp3 = b"ID3\x03\x00\x00\x00\x00\x00\x00FAKE_MP3_PAYLOAD"
    text = "Hello world"
    chars = list(text)
    starts = [i * 0.1 for i in range(len(chars))]
    ends = [(i + 1) * 0.1 for i in range(len(chars))]

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "audio_base64": base64.b64encode(fake_mp3).decode("ascii"),
        "alignment": {
            "characters": chars,
            "character_start_times_seconds": starts,
            "character_end_times_seconds": ends,
        },
    }

    out_path = tmp_path / "narration.mp3"
    with patch("src.narration.requests.post", return_value=mock_resp) as mock_post:
        result = narration.generate_speech_hq_with_timestamps(
            text=text,
            output_path=out_path,
            voice_id="voice_test_123",
            audio_model_id="eleven_v3",
            timestamp_model_id="eleven_flash_v2_5",
            voice_settings={"stability": 0.5},
            api_key="test_key_mock_only",
        )

    assert mock_post.call_count == 1
    called_url = mock_post.call_args.args[0]
    assert called_url.endswith("/text-to-speech/voice_test_123/with-timestamps")
    assert out_path.exists()
    assert out_path.read_bytes() == fake_mp3
    assert len(result["word_timings"]) == 2
    assert result["word_timings"][0][0] == "Hello"
    assert result["word_timings"][1][0] == "world"
    assert result["duration"] > 0.0


def test_generate_voice_preview_uses_multilingual_v2_and_no_deprecated_model():
    src_text = Path(narration.__file__).read_text(encoding="utf-8")
    assert "eleven_monolingual_v1" not in src_text

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = b"ID3PREVIEWBYTES"

    with patch("src.narration.requests.post", return_value=mock_resp) as mock_post:
        audio_bytes, content_type = narration.generate_voice_preview(
            text="Sample preview line",
            voice_id="voice_preview_1",
            api_key="test_key_mock_only",
        )

    assert mock_post.call_count == 1
    payload = mock_post.call_args.kwargs["json"]
    assert payload["model_id"] == "eleven_multilingual_v2"
    assert audio_bytes == b"ID3PREVIEWBYTES"
    assert content_type == "audio/mpeg"
