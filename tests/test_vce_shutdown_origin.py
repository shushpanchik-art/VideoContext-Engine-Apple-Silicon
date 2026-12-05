import ast
from pathlib import Path
from types import SimpleNamespace
import unittest


class Rejected(Exception):
    def __init__(self, *, status_code, detail):
        self.status_code = status_code


class ShutdownOriginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "VideoContextEngine_v3.19.py"
        handler = next(n for n in ast.parse(path.read_text()).body
                       if isinstance(n, ast.AsyncFunctionDef) and n.name == "_vce_shutdown_server")
        handler.decorator_list = []
        self.scheduled = 0

        def record(coroutine):
            self.scheduled += 1
            coroutine.close()

        scope = {"Request": object, "HTTPException": Rejected,
                 "asyncio": SimpleNamespace(create_task=record)}
        exec(compile(ast.Module(body=[handler], type_ignores=[]), str(path), "exec"), scope)
        self.handler = scope[handler.name]

    @staticmethod
    def request(host, origin):
        return SimpleNamespace(client=SimpleNamespace(host=host),
                               headers={} if origin is None else {"origin": origin})

    async def test_supported_local_forms_and_cli_remain_supported(self):
        for host, origin in (
            ("127.0.0.1", "http://127.0.0.1:7555"),
            ("127.0.0.1", "http://localhost:7555"),
            ("::1", "http://[::1]:7555"),
            ("127.0.0.1", None),
        ):
            response = await self.handler(self.request(host, origin))
            self.assertEqual(response["status"], "stopping")
        self.assertEqual(self.scheduled, 4)

    async def test_other_origins_and_nonlocal_clients_do_not_schedule_shutdown(self):
        for host, origin in (("127.0.0.1", "https://example.com"),
                             ("192.0.2.10", "http://localhost:7555")):
            with self.assertRaises(Rejected) as result:
                await self.handler(self.request(host, origin))
            self.assertEqual(result.exception.status_code, 403)
        self.assertEqual(self.scheduled, 0)
