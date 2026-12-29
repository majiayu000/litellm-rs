"""Offline tests for converting OpenRouter audio capabilities into catalog flags."""

import importlib.util
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "sync_models.py"
SPEC = importlib.util.spec_from_file_location("sync_models", SCRIPT)
sync_models = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync_models)


class ModelAudioCapabilitiesTests(unittest.TestCase):
    def test_audio_directions(self):
        cases = [
            ({"modality": "text+audio->text"}, True, False),
            ({"modality": "text->text+audio"}, False, True),
            ({"modality": "text+audio->text+audio"}, True, True),
            ({"modality": "text->text"}, False, False),
            ({"input_modalities": ["audio"], "output_modalities": ["text"]}, True, False),
            ({"input_modalities": ["text"], "output_modalities": ["audio"]}, False, True),
            ({"modality": "audio->audio", "input_modalities": []}, False, True),
            ({"modality": "audio->audio", "output_modalities": []}, True, False),
            ({"modality": "text+audio"}, True, True),
            ({"modality": "text+audio", "output_modalities": []}, True, False),
            ({"modality": "text+audio", "input_modalities": []}, False, True),
            ({"modality": "audiobook"}, False, False),
            ({}, False, False),
        ]
        for architecture, audio_input, audio_output in cases:
            with self.subTest(architecture=architecture):
                parsed = sync_models.parse_model_info(
                    {"id": "openai/fixture", "architecture": architecture}
                )
                converted = sync_models.convert_to_litellm_format(parsed)
                self.assertEqual("supports_audio_input" in converted, audio_input)
                self.assertEqual("supports_audio_output" in converted, audio_output)
                self.assertEqual(parsed["supports_audio"], audio_input or audio_output)


if __name__ == "__main__":
    unittest.main()
