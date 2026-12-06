import tempfile,unittest
from pathlib import Path
from starlette.testclient import TestClient
from meowteam.protocol import Config
from meowteam.server import build_app
class ArchiveTests(unittest.TestCase):
    def test_archive_disables_all_writes_but_allows_history(self):
        with tempfile.TemporaryDirectory() as d:
            app=build_app(Path(d),Config(),port=8765,archive=True)
            with TestClient(app,base_url='http://127.0.0.1:8765') as c:
                self.assertEqual(c.get('/health').json()['read_only'],True)
                h={'Authorization':'Bearer '+app.state.tokens['leader']}
                self.assertEqual(c.get('/api/v1/tasks',headers=h).status_code,200)
                for route in ('/api/v1/tasks','/api/v1/agent/claim','/api/v1/tasks/a/verdict/review'):
                    self.assertEqual(c.post(route,headers=h,json={}).status_code,403)
