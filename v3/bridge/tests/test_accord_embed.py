"""accord_embed: the vendored script's similarity backed by an embedding endpoint (fake here), with a safe fallback. No network."""
import importlib.util
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import accord_embed  # noqa: E402

SCRIPT = os.path.join(HERE, "..", "..", "vendor", "accord", "accord_initiator.py")
os.environ["ACCORD_EMBEDDING"] = "litellm"   # what the runner sets when it launches accord_embed


def load():
    spec = importlib.util.spec_from_file_location("acc_embed_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeEmbedder:
    """Same fact -> same direction, whatever the wording."""
    def encode(self, texts):
        return [[1.0, 0.0] if "scholarship" in t else [0.0, 1.0] for t in texts]


class Broken:
    def encode(self, texts):
        raise OSError("endpoint down")


class EmbedTests(unittest.TestCase):
    A = "The $25,000/year scholarship at ASU is renewable with a 3.0 GPA."
    B = "ASU offers a $25,000/yr scholarship, renewable with a 3.0 GPA."

    def test_embeddings_merge_reworded_facts(self):
        mod = load()
        os.environ["ACCORD_EMBEDDING"] = "off"
        before = mod.sim("scholarship renewable at ASU with 3.0 GPA!", "Arizona State grant, 3.0 GPA needed to keep it")
        os.environ["ACCORD_EMBEDDING"] = "litellm"
        accord_embed.install(mod, FakeEmbedder())
        self.assertLess(before, mod.GROUP_THRESHOLD)
        self.assertGreaterEqual(mod.sim(self.A, "Arizona State grant: scholarship is kept at a 3.0 GPA"), mod.GROUP_THRESHOLD)
        self.assertLess(mod.sim(self.A, "ASU has a large, friendly campus."), 0.5)

    def test_endpoint_failure_falls_back_to_text_matching(self):
        mod = load()
        accord_embed.install(mod, Broken())
        self.assertGreater(mod.sim(self.A, self.B), 0.5)       # text matching still answers (no exception)
        self.assertEqual(mod.sim("same", "same"), 1.0)

    def test_url_from_chat_completions_url(self):
        old = {k: os.environ.pop(k, None) for k in ("ACCORD_EMBEDDING_URL",)}
        os.environ["LITELLM_URL"] = "https://proxy.example/v1/chat/completions"
        try:
            self.assertEqual(accord_embed.embeddings_url(), "https://proxy.example/v1/embeddings")
            for given in ("https://proxy.example", "https://proxy.example/v1", "https://proxy.example/v1/"):
                os.environ["LITELLM_URL"] = given
                self.assertEqual(accord_embed.embeddings_url(), "https://proxy.example/v1/embeddings", given)
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main(verbosity=2)
