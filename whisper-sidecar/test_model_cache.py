import importlib
import sys
import types
import unittest
from pathlib import Path


class FakeWhisperModel:
    def __init__(self, model_name, **kwargs):
        self.model_name = model_name
        self.closed = False

    def close(self):
        self.closed = True


class ModelCacheTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).parent))
        fake_fastapi = types.ModuleType("fastapi")

        class FakeFastAPI:
            def __init__(self, *args, **kwargs):
                pass

            def get(self, *args, **kwargs):
                return lambda func: func

            def post(self, *args, **kwargs):
                return lambda func: func

        fake_fastapi.FastAPI = FakeFastAPI
        fake_fastapi.File = lambda *args, **kwargs: None
        fake_fastapi.Form = lambda *args, **kwargs: None
        fake_fastapi.HTTPException = type("HTTPException", (Exception,), {"__init__": lambda self, **kwargs: self.__dict__.update(kwargs)})
        fake_fastapi.UploadFile = object
        sys.modules["fastapi"] = fake_fastapi

        fake_faster_whisper = types.ModuleType("faster_whisper")
        fake_faster_whisper.WhisperModel = FakeWhisperModel
        sys.modules["faster_whisper"] = fake_faster_whisper
        sys.modules.pop("app", None)
        self.app = importlib.import_module("app")
        self.app._models.clear()
        self.app._in_use.clear()

    def tearDown(self):
        self.app._models.clear()
        self.app._in_use.clear()

    def test_two_models_stay_loaded_and_a_third_evicts_the_least_recently_used(self):
        base = self.app.acquire_model("base")
        self.app.release_model("base")
        distil = self.app.acquire_model("distil-small.en")
        self.app.release_model("distil-small.en")
        self.assertFalse(base.closed)

        small = self.app.acquire_model("small")
        self.app.release_model("small")

        self.assertTrue(base.closed)
        self.assertFalse(distil.closed)
        self.assertEqual(sorted(self.app._models), ["distil-small.en", "small"])
        self.assertIs(small, self.app._models["small"])

    def test_a_model_in_use_is_never_unloaded(self):
        base = self.app.acquire_model("base")
        self.app.acquire_model("large-v3-turbo")
        self.app.release_model("large-v3-turbo")

        self.app.acquire_model("small")

        self.assertFalse(base.closed)
        self.assertNotIn("large-v3-turbo", self.app._models)

    def test_the_large_model_never_stays_loaded_beside_a_middle_one(self):
        large = "/models/large-v3-turbo-int8"
        first = self.app.acquire_model(large)
        self.app.release_model(large)
        self.app.acquire_model("base")
        self.app.release_model("base")
        self.assertEqual(sorted(self.app._models), [large, "base"])
        self.app.acquire_model("small")
        self.app.release_model("small")
        self.assertTrue(first.closed)
        self.app.acquire_model(large)
        self.assertNotIn("small", self.app._models)


if __name__ == "__main__":
    unittest.main()
