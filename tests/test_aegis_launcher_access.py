import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import web_app


class LauncherAccessTest(unittest.TestCase):
    def test_html_does_not_contain_server_value(self):
        value = uuid4().hex
        with patch.dict(os.environ, {"AEGIS_GENERATE_TOKEN": value}):
            for local in (True, False):
                studio = web_app.make_index_html(local=local)
                svg, _ = web_app.load_instant_svg_asset("index.html", local=local)
                for html in (studio, svg.decode()):
                    self.assertNotIn(value, html)
                    self.assertIn("window.aegisHeaders", html)
                    self.assertEqual("X-Aegis-Local" in html, local)

    def test_disabled_trial_rejected_before_dispatch(self):
        handler = web_app.AegisWebHandler.__new__(web_app.AegisWebHandler)
        handler._read_json_body = lambda **_: {"provider": "trial-minimax-direct"}
        with patch.dict(os.environ, {"AEGIS_ALLOW_TRIAL": "0", "MINIMAX_API_KEY": uuid4().hex}):
            with self.assertRaises(ValueError):
                handler._generation_body()
        with patch.dict(os.environ, {"AEGIS_ALLOW_TRIAL": "1", "MINIMAX_API_KEY": uuid4().hex}):
            self.assertEqual(handler._generation_body()["provider"], "trial-minimax-direct")

    def test_public_mode_has_no_authorization_dialog(self):
        self.assertNotIn("生成服务访问口令", web_app.make_index_html(public=True))
        self.assertNotIn("生成服务访问口令", web_app.load_instant_svg_asset("", public=True)[0].decode())
        self.assertEqual(web_app.make_index_html().count("...await window.aegisHeaders()"), 4)

    def test_proxy_uses_cloud_credentials_only_when_trial_enabled(self):
        handler = web_app.AegisWebHandler.__new__(web_app.AegisWebHandler)
        handler._read_json_body = lambda **_: {"provider": "trial-minimax-direct"}
        with patch.dict(os.environ, {"AEGIS_ALLOW_TRIAL": "1", "MINIMAX_API_KEY": ""}):
            self.assertEqual(handler._generation_body(cloud=True)["provider"], "trial-minimax-direct")
            with self.assertRaises(ValueError):
                handler._generation_body()
        with patch.dict(os.environ, {"AEGIS_ALLOW_TRIAL": "0"}):
            with self.assertRaises(ValueError):
                handler._generation_body(cloud=True)
