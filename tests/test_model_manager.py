import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from omniscience import model_manager


class ModelManagerTests(unittest.TestCase):
    def _comfyui(self, directory: str) -> Path:
        root = Path(directory) / "ComfyUI"
        (root / "models" / "checkpoints").mkdir(parents=True)
        (root / "models" / "vae").mkdir(parents=True)
        return root

    def test_list_models_uses_configured_comfyui_model_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._comfyui(directory)
            gguf = root / "models" / "vae" / "demo.gguf"
            safetensors = root / "models" / "checkpoints" / "demo.safetensors"
            ignored = root / "models" / "checkpoints" / "notes.txt"
            gguf.write_bytes(b"not a valid GGUF")
            safetensors.write_bytes(b"weights")
            ignored.write_text("ignore", encoding="utf-8")

            result = model_manager.list_models({"comfyui_directory": str(root)})

        self.assertEqual(result["count"], 2)
        self.assertEqual(result["models"][0]["name"], "demo.gguf")
        by_name = {item["name"]: item for item in result["models"]}
        self.assertTrue(by_name["demo.gguf"]["security_supported"])
        self.assertFalse(by_name["demo.safetensors"]["security_supported"])
        self.assertEqual(by_name["demo.gguf"]["display_path"], "vae/demo.gguf")

    def test_non_gguf_is_rejected_before_radar_install(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._comfyui(directory)
            model = root / "models" / "vae" / "demo.safetensors"
            model.write_bytes(b"weights")
            with patch.object(model_manager, "_install_radar") as install:
                with self.assertRaisesRegex(ValueError, "只支持 .gguf"):
                    model_manager.scan_model({"comfyui_directory": str(root)}, str(model))
            install.assert_not_called()

    def test_scan_converts_gguf_radar_result_to_json_safe_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._comfyui(directory)
            model = root / "models" / "checkpoints" / "demo.gguf"
            model.write_bytes(b"GGUF")
            state_directory = Path(directory) / "state"
            scanner = types.ModuleType("gguf_radar.hf_scanner")
            scanner.scan_local_gguf = lambda path: {
                "target": path,
                "verdict": "CLEAN",
                "template_findings": [],
            }
            radar = types.ModuleType("gguf_radar")
            radar.__version__ = "0.1.5"
            with patch.object(model_manager.paths, "STATE_DIRECTORY", state_directory), patch.object(
                model_manager, "_install_radar", return_value=radar
            ), patch.dict(sys.modules, {"gguf_radar": radar, "gguf_radar.hf_scanner": scanner}):
                result = model_manager.scan_model({"comfyui_directory": str(root)}, str(model))
                restored = model_manager.list_models({"comfyui_directory": str(root)})

        self.assertEqual(result["security"]["verdict"], "CLEAN")
        self.assertEqual(result["security"]["engine"], "gguf-radar")
        self.assertEqual(Path(result["model"]["security"]["target"]), model.resolve())
        self.assertIsInstance(result["security"]["checked_at"], float)
        self.assertEqual(restored["models"][0]["security"]["verdict"], "CLEAN")

    def test_changed_model_does_not_restore_old_security_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._comfyui(directory)
            model = root / "models" / "checkpoints" / "demo.gguf"
            model.write_bytes(b"GGUF")
            state_directory = Path(directory) / "state"
            security = {"verdict": "CLEAN", "engine": "gguf-radar"}
            with patch.object(model_manager.paths, "STATE_DIRECTORY", state_directory):
                record = model_manager.list_models({"comfyui_directory": str(root)})["models"][0]
                model_manager._save_security_cache(record, security)
                model.write_bytes(b"changed GGUF")
                restored = model_manager.list_models({"comfyui_directory": str(root)})

        self.assertIsNone(restored["models"][0]["security"])

    def test_missing_radar_uses_pinned_domestic_pip_command(self):
        radar = types.ModuleType("gguf_radar")
        radar.__version__ = "0.1.5"
        completed = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch.object(
            model_manager.importlib,
            "import_module",
            side_effect=[ModuleNotFoundError(), ModuleNotFoundError(), radar],
        ), patch.object(model_manager.subprocess, "run", return_value=completed) as run:
            result = model_manager._install_radar()

        self.assertIs(result, radar)
        command = run.call_args.args[0]
        self.assertEqual(command[0:4], [sys.executable, "-m", "pip", "install"])
        self.assertIn("--index-url", command)
        self.assertIn(model_manager.DEFAULT_PIP_INDEX_URL, command)
        self.assertIn("gguf-radar==0.1.5", command)


if __name__ == "__main__":
    unittest.main()