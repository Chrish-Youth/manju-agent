"""CPU audio math in the actual Comfy torch runtime; no AI/GPU inference."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch
try:
    import torch
except ImportError:
    torch = None

spec = importlib.util.spec_from_file_location("manju_voice", Path(__file__).resolve().parents[1] / "comfy_nodes/manju_voice/__init__.py")
nodes = importlib.util.module_from_spec(spec); spec.loader.exec_module(nodes)

def audio(value=0.1, seconds=1, rate=24000, channels=1):
    return {"waveform": torch.full((1, channels, round(seconds * rate)), value), "sample_rate": rate}

@unittest.skipIf(torch is None, "Run audio node checks in ComfyUI's torch runtime")
class VoiceNodeTests(unittest.TestCase):
    def test_disabled_tts_never_starts_service(self):
        with patch.object(nodes, "ensure_service", side_effect=AssertionError("must not start")):
            track, duration, enabled = nodes.ManjuCosyVoice().synthesize(False, "", "hero")
        self.assertFalse(enabled); self.assertEqual(duration, 0); self.assertEqual(track["waveform"].abs().max().item(), 0)

    def test_duration_aligns_to_actual_voice_and_rejects_overflow(self):
        calculate = nodes.ManjuShotDuration().calculate
        self.assertEqual(calculate(2, 3, True), (3.55,))
        self.assertEqual(calculate(2, 3, False), (2,))
        with self.assertRaisesRegex(RuntimeError, "拆分镜头"):
            calculate(5, 9, True)
        with self.assertRaises(RuntimeError):
            calculate(float("nan"), 1, True)

    def test_mixing_keeps_video_length_and_places_voice_after_lead(self):
        mixed = nodes.ManjuMixAudio().mix(torch.zeros(48, 1, 1, 3), 24, True, dialogue=audio())[0]
        waveform = mixed["waveform"]
        self.assertEqual(tuple(waveform.shape), (1, 2, 96000)); self.assertEqual(mixed["sample_rate"], 48000)
        self.assertEqual(waveform[:, :, :12000].abs().max().item(), 0)
        self.assertAlmostEqual(waveform[:, :, 12000:60000].mean().item(), 0.1, places=5)

    def test_no_voice_truncation_and_duplicate_dialogue_requires_opt_in(self):
        mix = nodes.ManjuMixAudio().mix
        images = torch.zeros(24, 1, 1, 3)
        with self.assertRaisesRegex(RuntimeError, "不能直接截断"):
            mix(images, 24, True, dialogue=audio(seconds=2))
        with self.assertRaisesRegex(RuntimeError, "重复对白"):
            mix(images, 24, True, dialogue=audio(seconds=0.5), native_audio=audio(), native_mode="保留")

    def test_native_mute_duck_music_loop_and_peak_limit(self):
        images = torch.zeros(48, 1, 1, 3)
        mix = nodes.ManjuMixAudio().mix
        muted = mix(images, 24, True, dialogue=audio(), native_audio=audio(value=0.8))[0]["waveform"]
        self.assertAlmostEqual(muted.max().item(), 0.1, places=5)
        ducked = mix(images, 24, True, dialogue=audio(value=0), native_audio=audio(value=0.5, seconds=2),
                     native_mode="对白时降低", native_gain=1, allow_native_dialogue=True)[0]["waveform"]
        self.assertAlmostEqual(ducked[0, 0, 100].item(), 0.5, places=5)
        self.assertAlmostEqual(ducked[0, 0, 20000].item(), 0.075, places=5)
        loud = mix(images, 24, True, dialogue=audio(value=1), music=audio(value=1, seconds=0.5), music_gain=2)[0]["waveform"]
        self.assertLessEqual(loud.abs().max().item(), 0.98001)
        self.assertGreater(loud[0, 0, -1].item(), 0)

if __name__ == "__main__":
    unittest.main()
