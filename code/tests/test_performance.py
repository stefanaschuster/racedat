"""Static regression checks for upload admission and bounded reads."""
import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

class PerformanceTests(unittest.TestCase):
    def test_uploads_have_admission_before_streaming(self):
        for file, function, limiter in (
            ("app.py", "dispatch_request", "_BODY_LIMITER"),
            ("mobile.py", "upload", "_UPLOAD_BODY_LIMITER"),
        ):
            tree = ast.parse((ROOT / file).read_text())
            fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == function)
            gate = next(n for n in fn.body if isinstance(n, ast.AsyncWith))
            self.assertEqual(gate.items[0].context_expr.id, limiter)
            self.assertTrue(any(isinstance(n, ast.AsyncFor) for n in ast.walk(gate)))

if __name__ == "__main__":
    unittest.main()
