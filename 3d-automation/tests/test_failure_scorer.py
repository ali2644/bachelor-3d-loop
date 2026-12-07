import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from qs.failure_scorer import FdmScorer, create_scorer


class ScorerAdapterTests(unittest.TestCase):
    def test_mobilevit_directory_and_roi_conversion(self):
        factory = Mock()
        factory.return_value.score.return_value = 0.75
        with tempfile.TemporaryDirectory() as directory, patch.dict("sys.modules", {
            "fdm_failure_detector": types.SimpleNamespace(FailureScorer=factory)
        }):
            model = Path(directory)
            (model / "model.onnx").touch()
            scorer = FdmScorer("mobilevit", model)
            factory.assert_called_once_with(backend="mobilevit", model_dir=model)
            self.assertEqual(scorer.score(Path("frame.jpg"), (10, 20, 100, 80)), 0.75)
            factory.return_value.score.assert_called_once_with(
                image_path=Path("frame.jpg"), roi_xyxy=(10, 20, 110, 100))

    def test_yolo_uses_only_spaghetti_and_no_crop_by_default(self):
        factory = Mock()
        factory.return_value.score.return_value = 0.0
        with tempfile.NamedTemporaryFile() as file, patch.dict("sys.modules", {
            "fdm_failure_detector": types.SimpleNamespace(FailureScorer=factory)
        }):
            scorer = FdmScorer("yolo", Path(file.name))
            factory.assert_called_once_with(backend="yolo", model_path=Path(file.name), abort_class="spaghetti")
            scorer.score(Path("frame.jpg"))
            self.assertIsNone(factory.return_value.score.call_args.kwargs["roi_xyxy"])

    def test_missing_model_does_not_trigger_download(self):
        factory = Mock()
        with patch.dict("sys.modules", {"fdm_failure_detector": types.SimpleNamespace(FailureScorer=factory)}):
            with self.assertRaises(ValueError):
                FdmScorer("yolo", Path("/nonexistent-model.pt"))
        factory.assert_not_called()

    def test_environment_requires_model_path(self):
        with patch.dict("os.environ", {"FAILURE_MODEL_PATH": ""}):
            with self.assertRaisesRegex(ValueError, "FAILURE_MODEL_PATH"):
                create_scorer()
