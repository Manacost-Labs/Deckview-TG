"""Unittest suite for unified archetype translations backed by api.kolodahearthstone.com."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from deckview.integrations import hs_data_api, hsguru_fetch
from deckview.web import application


class _FakeHTTPResponse:
    def __init__(self, payload: dict, headers: dict[str, str] | None = None) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *_args) -> bool:
        return False


class UnifiedArchetypeTranslationsTest(unittest.TestCase):
    def setUp(self) -> None:
        hs_data_api.invalidate_archetype_dictionary_cache()

    def tearDown(self) -> None:
        hs_data_api.invalidate_archetype_dictionary_cache()

    def test_fetch_archetype_dictionary_caches_handles_304_and_respects_use_cache(self) -> None:
        payload = {
            "success": True,
            "revision": 7,
            "items": [{"id": 1, "name_en": "Dragon Warrior", "name_ru": "Воин на драконах", "source": "manual"}],
            "layered_map": {"dragon warrior": "Воин на драконах"},
        }
        with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(payload, {"ETag": '"r7"'})):
            first = hs_data_api.fetch_archetype_dictionary(use_cache=True)
        self.assertEqual(first["layered_map"]["dragon warrior"], "Воин на драконах")

        # Expire TTL and verify If-None-Match 304 keeps cached payload
        hs_data_api._archetype_dict_cache = (0.0, '"r7"', payload)
        err_304 = urllib.error.HTTPError(
            "https://api.kolodahearthstone.com/translate/archetype/dictionary",
            304, "Not Modified", {}, io.BytesIO(b""),
        )
        with patch("urllib.request.urlopen", side_effect=err_304) as mocked:
            second = hs_data_api.fetch_archetype_dictionary(use_cache=True)
        self.assertEqual(second, payload)
        sent_req = mocked.call_args.args[0]
        self.assertEqual(sent_req.headers.get("If-none-match"), '"r7"')

        # use_cache=False must raise on error rather than silently returning stale cache
        with patch("urllib.request.urlopen", side_effect=OSError("boom")):
            with self.assertRaises(hs_data_api.HSDataAPIError):
                hs_data_api.fetch_archetype_dictionary(use_cache=False)

        # Disabled flag raises cleanly
        with patch.object(hs_data_api, "HS_DATA_API_ENABLED", False):
            with self.assertRaises(hs_data_api.HSDataAPIError):
                hs_data_api.fetch_archetype_dictionary()

    def test_translate_archetype_batch_and_308_redirect_handler(self) -> None:
        handler = hs_data_api._PreserveMethodRedirectHandler()
        orig = urllib.request.Request(
            "https://api.hs-manacost.ru/translate/archetype/batch",
            data=b'{"names":["Dragon Warrior"]}',
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        redirected = handler.redirect_request(
            orig, None, 308, "Permanent Redirect", {}, "https://api.kolodahearthstone.com/translate/archetype/batch"
        )
        self.assertEqual(redirected.get_method(), "POST")
        self.assertEqual(redirected.data, b'{"names":["Dragon Warrior"]}')
        self.assertEqual(redirected.headers.get("Content-type"), "application/json")

        batch_resp = {"success": True, "items": [{"source": "Dragon Warrior", "translated": "Воин на драконах"}]}
        with patch.object(hs_data_api._redirect_opener, "open", return_value=_FakeHTTPResponse(batch_resp)):
            out = hs_data_api.translate_archetype_batch(["Dragon Warrior"])
        self.assertEqual(out, [{"source": "Dragon Warrior", "translated": "Воин на драконах"}])

        with self.assertRaises(hs_data_api.HSDataAPIError):
            hs_data_api.translate_archetype_batch(["A" * 200])

    def test_load_archetypes_prefers_unified_api_and_falls_back_to_db(self) -> None:
        payload = {
            "layered_map": {"dragon warrior": "Воин на драконах", "control priest": "Контроль Жрец"},
            "items": [],
        }
        with patch.object(hs_data_api, "fetch_archetype_dictionary", return_value=payload):
            result = hsguru_fetch.load_archetypes()
        self.assertEqual(result, {"dragon warrior": "Воин на драконах", "control priest": "Контроль Жрец"})

        with (
            patch.object(hs_data_api, "fetch_archetype_dictionary", side_effect=hs_data_api.HSDataAPIError("down")),
            patch("deckview.repositories.web.get_all_archetypes", return_value=[{"name_en": "Zoo", "name_ru": "Зоолок"}]),
        ):
            fallback = hsguru_fetch.load_archetypes()
        self.assertEqual(fallback, {"zoo": "Зоолок"})

    def test_deckview_api_translate_validation_success_and_fallback(self) -> None:
        client = application.app.test_client()

        # Validation: non-list names, non-string element, overlong name, >1000 names -> 400 (never 500!)
        self.assertEqual(client.post("/deckview-api/v1/translate", json={"names": 123}).status_code, 400)
        self.assertEqual(client.post("/deckview-api/v1/translate", json={"names": {"a": 1}}).status_code, 400)
        self.assertEqual(client.post("/deckview-api/v1/translate", json={"names": ["A" * 200]}).status_code, 400)
        self.assertEqual(client.post("/deckview-api/v1/translate", json={"names": ["a"] * 1001}).status_code, 400)

        # Primary Koloda API path
        with patch.object(
            hs_data_api,
            "translate_archetype_batch",
            return_value=[{"source": "Dragon Warrior", "translated": "Воин на драконах"}],
        ):
            resp = client.get("/deckview-api/v1/translate?name=Dragon+Warrior")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.get_json(),
            {
                "success": True,
                "count": 1,
                "translated": "Воин на драконах",
                "items": [{"source": "Dragon Warrior", "translated": "Воин на драконах"}],
            },
        )

        # Fallback path when upstream fails
        with (
            patch.object(hs_data_api, "translate_archetype_batch", side_effect=hs_data_api.HSDataAPIError("down")),
            patch.object(application, "load_archetypes", return_value={"zoo": "Зоолок"}),
        ):
            fb = client.get("/deckview-api/v1/translate?name=Zoo")
        self.assertEqual(fb.status_code, 200)
        self.assertEqual(fb.get_json()["translated"], "Зоолок")

    def test_deckview_api_archetypes_preserves_timestamps_and_falls_back_when_empty(self) -> None:
        client = application.app.test_client()
        dict_payload = {
            "items": [
                {
                    "id": 1, "name_en": "Dragon Warrior", "name_ru": "Воин на драконах",
                    "source": "manual", "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-05T00:00:00Z",
                },
                {
                    "id": 2, "name_en": "Control Priest", "name_ru": "Контроль Жрец",
                    "source": "blizzcore", "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-05T00:00:00Z",
                },
            ]
        }
        with patch.object(hs_data_api, "fetch_archetype_dictionary", return_value=dict_payload):
            arch_resp = client.get("/deckview-api/v1/archetypes?search=dragon&limit=10")
        self.assertEqual(arch_resp.status_code, 200)
        body = arch_resp.get_json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["items"][0]["created_at"], "2026-12-01T00:00:00Z")
        self.assertEqual(body["items"][0]["updated_at"], "2026-12-05T00:00:00Z")

        # Empty upstream falls back to local DB
        with (
            patch.object(hs_data_api, "fetch_archetype_dictionary", return_value={"items": []}),
            patch.object(application, "get_all_archetypes", return_value=[{"id": 9, "name_en": "Zoo", "name_ru": "Зоолок"}]),
        ):
            empty_fb = client.get("/deckview-api/v1/archetypes")
        self.assertEqual(empty_fb.status_code, 200)
        self.assertEqual(empty_fb.get_json()["items"][0]["name_en"], "Zoo")


if __name__ == "__main__":
    unittest.main()
