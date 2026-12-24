import base64
import json
import unittest

from resepika_pipeline.ai import (
    AIClient,
    AIClientError,
    AIResponseError,
    AITransportError,
    extract_json_object,
    normalize_categories,
    normalize_ingredients,
    validate_ai_result,
)

from _support import CATEGORIES_PATH
from resepika_pipeline.models import load_category_definitions


def ai_response(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


def capturing_transport(response_payload: dict, calls: list[dict]):
    def transport(url, headers, payload, timeout):
        calls.append(payload)
        return ai_response(json.dumps(response_payload))

    return transport


VALID_PAYLOAD = {
    "is_recipe": True,
    "confidence": 0.87,
    "reason": "Kapsyen ada bahan dan langkah.",
    "title": "Nasi Ayam",
    "meal_categories": ["main"],
    "ingredients": ["1 ekor ayam", "2 cawan beras"],
}


class JsonParsingTests(unittest.TestCase):
    def test_parses_plain_json(self):
        self.assertEqual(extract_json_object('{"a": 1}'), {"a": 1})

    def test_parses_fenced_json_with_prose(self):
        text = 'Berikut keputusan:\n```json\n{"is_recipe": true}\n```\nSelesai.'
        self.assertEqual(extract_json_object(text), {"is_recipe": True})

    def test_parses_prose_around_object(self):
        text = 'Keputusan: {"is_recipe": false, "confidence": 0.1} itu sahaja.'
        self.assertEqual(
            extract_json_object(text), {"is_recipe": False, "confidence": 0.1}
        )

    def test_parses_object_after_earlier_non_json_brace_group(self):
        text = 'Note {x}: {"is_recipe": true, "confidence": 0.9}'
        self.assertEqual(
            extract_json_object(text),
            {"is_recipe": True, "confidence": 0.9},
        )

    def test_repairs_trailing_commas_and_smart_quotes(self):
        text = '{“is_recipe”: true, “title”: “Kek”,}'
        self.assertEqual(
            extract_json_object(text), {"is_recipe": True, "title": "Kek"}
        )

    def test_single_quoted_dict_fallback(self):
        text = "{'is_recipe': False, 'reason': 'promo'}"
        self.assertEqual(
            extract_json_object(text), {"is_recipe": False, "reason": "promo"}
        )

    def test_invalid_or_empty_raises(self):
        with self.assertRaises(AIResponseError):
            extract_json_object("")
        with self.assertRaises(AIResponseError):
            extract_json_object("not json at all")
        with self.assertRaises(AIResponseError):
            extract_json_object("[1, 2, 3]")


class ValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.definitions = load_category_definitions(CATEGORIES_PATH)

    def test_category_validation_uses_controlled_ids_and_labels(self):
        categories = normalize_categories(
            ["Main", "Sarapan", "main", "unknown", "drink", "Minuman", 42, ""],
            self.definitions,
        )
        self.assertEqual(categories, ["main", "breakfast", "drink"])

    def test_normalize_categories_accepts_comma_string(self):
        self.assertEqual(
            normalize_categories("dessert, snack, nonsense", self.definitions),
            ["dessert", "snack"],
        )
        with self.assertRaises(AIResponseError):
            normalize_categories({"id": "main"}, self.definitions)

    def test_ingredient_normalization_strips_bullets_and_dedupes(self):
        ingredients = normalize_ingredients(
            ["- 1 ekor ayam", "1 ekor ayam", "2) cawan beras", "  ", "Garam  ", "garam"]
        )
        self.assertEqual(ingredients, ["1 ekor ayam", "cawan beras", "Garam"])
        self.assertEqual(normalize_ingredients("gula\n\ntelur"), ["gula", "telur"])
        with self.assertRaises(AIResponseError):
            normalize_ingredients(123)

    def test_decimal_quantities_are_not_stripped_as_list_numbers(self):
        self.assertEqual(
            normalize_ingredients(
                ["1.5 cawan tepung", "2.5 kg ayam", "3.5 sudu gula"]
            ),
            ["1.5 cawan tepung", "2.5 kg ayam", "3.5 sudu gula"],
        )
        self.assertEqual(
            normalize_ingredients(["1. 5 cawan tepung", "2) bawang", "3. telur"]),
            ["5 cawan tepung", "bawang", "telur"],
        )

    def test_validate_result_normalizes_and_clamps(self):
        payload = {
            "is_recipe": "true",
            "confidence": 1.8,
            "reason": "  ada\nbahan  ",
            "title": "  Nasi   Ayam ",
            "meal_categories": ["Main", "unknown", "main"],
            "ingredients": ["- 1 ekor ayam", "1 ekor ayam"],
        }
        result = validate_ai_result(payload, self.definitions)
        self.assertTrue(result.is_recipe)
        self.assertEqual(result.confidence, 1.0)
        self.assertEqual(result.reason, "ada bahan")
        self.assertEqual(result.title, "Nasi Ayam")
        self.assertEqual(result.meal_categories, ["main"])
        self.assertEqual(result.ingredients, ["1 ekor ayam"])

    def test_validate_rejects_invalid_structures(self):
        base = dict(VALID_PAYLOAD)
        with self.assertRaises(AIResponseError):
            validate_ai_result({k: v for k, v in base.items() if k != "is_recipe"}, self.definitions)
        with self.assertRaises(AIResponseError):
            validate_ai_result({**base, "is_recipe": "maybe"}, self.definitions)
        with self.assertRaises(AIResponseError):
            validate_ai_result({**base, "confidence": "high"}, self.definitions)
        with self.assertRaises(AIResponseError):
            validate_ai_result({**base, "title": "   "}, self.definitions)
        with self.assertRaises(AIResponseError):
            validate_ai_result([], self.definitions)

    def test_recipe_teaser_without_ingredients_is_valid(self):
        result = validate_ai_result(
            {
                "is_recipe": True,
                "confidence": 0.82,
                "reason": "Kapsyen mengumumkan resepi ayam bakar madu dalam video.",
                "title": "Ayam Bakar Madu",
                "meal_categories": ["main"],
                "ingredients": [],
            },
            self.definitions,
        )
        self.assertTrue(result.is_recipe)
        self.assertEqual(result.title, "Ayam Bakar Madu")
        self.assertEqual(result.meal_categories, ["main"])
        self.assertEqual(result.ingredients, [])

    def test_non_recipe_does_not_require_title(self):
        result = validate_ai_result(
            {
                "is_recipe": False,
                "confidence": 0.1,
                "reason": "promo",
                "title": "",
                "meal_categories": [],
                "ingredients": [],
            },
            self.definitions,
        )
        self.assertFalse(result.is_recipe)
        self.assertEqual(result.title, "")

    def test_non_finite_confidence_is_rejected(self):
        for bad in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(confidence=bad):
                with self.assertRaises(AIResponseError):
                    validate_ai_result(
                        {**VALID_PAYLOAD, "confidence": bad}, self.definitions
                    )
        with self.assertRaises(AIResponseError):
            validate_ai_result(
                {**VALID_PAYLOAD, "confidence": "Infinity"}, self.definitions
            )


class AIClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.definitions = load_category_definitions(CATEGORIES_PATH)

    def make_client(
        self,
        transport,
        *,
        model="deepseek-v4.1-flash",
        max_attempts=3,
        sleep_calls=None,
        backoff=0.5,
    ):
        return AIClient(
            base_url="https://ai.test/v1",
            api_key="test-key",
            model=model,
            category_definitions=self.definitions,
            max_attempts=max_attempts,
            backoff_base=backoff,
            transport=transport,
            sleep_fn=(sleep_calls.append if sleep_calls is not None else lambda _: None),
        )

    def test_endpoint_normalization_and_required_key(self):
        client = self.make_client(lambda *a: {})
        self.assertEqual(client.endpoint, "https://ai.test/v1/chat/completions")
        full = AIClient(
            base_url="https://ai.test/v1/chat/completions",
            api_key="k",
            model="m",
            category_definitions=self.definitions,
        )
        self.assertEqual(full.endpoint, "https://ai.test/v1/chat/completions")
        with self.assertRaises(AIClientError):
            AIClient(
                base_url="https://ai.test/v1",
                api_key="",
                model="m",
                category_definitions=self.definitions,
            )

    def test_full_caption_reaches_ai_prompt_without_truncation(self):
        caption = "Bahan: ayam\n" * 1000 + "SENTINEL_CAPTION_END"
        self.assertGreater(len(caption), 8000)
        calls = []

        def transport(url, headers, payload, timeout):
            calls.append(payload)
            return ai_response(json.dumps(VALID_PAYLOAD))

        result = self.make_client(transport).triage(caption, shortcode="LONG1")
        self.assertEqual(result.title, "Nasi Ayam")
        user_message = calls[0]["messages"][1]["content"]
        self.assertIn(caption, user_message)
        self.assertNotIn("caption truncated", user_message)
        self.assertNotIn("[...", user_message)

    def test_recipe_teaser_without_ingredients_or_steps_is_accepted(self):
        teaser_payload = {
            "is_recipe": True,
            "confidence": 0.86,
            "reason": "Kapsyen mengumumkan resepi ayam bakar madu dalam video.",
            "title": "Ayam Bakar Madu",
            "meal_categories": ["main"],
            "ingredients": [],
        }
        calls = []

        result = self.make_client(
            capturing_transport(teaser_payload, calls)
        ).triage(
            "Resepi Ayam Bakar Madu! Resepi penuh dalam video.",
            shortcode="TEASER1",
        )
        self.assertTrue(result.is_recipe)
        self.assertEqual(result.title, "Ayam Bakar Madu")
        self.assertEqual(result.meal_categories, ["main"])
        self.assertEqual(result.ingredients, [])
        self.assertEqual(result.confidence, 0.86)

        system_prompt = calls[0]["messages"][0]["content"].lower()
        self.assertNotIn("could cook from", system_prompt)
        self.assertIn("recipe video", system_prompt)
        self.assertIn("teased", system_prompt)
        self.assertIn(
            "does not need to contain full ingredients or cooking steps", system_prompt
        )
        self.assertIn("confidence that the post is a recipe", system_prompt)
        self.assertIn("concise dish/recipe title", system_prompt)
        self.assertIn("use the dish name if given", system_prompt)
        self.assertIn("concise title from the recipe/recipe-video announcement", system_prompt)
        self.assertIn("when identifiable", system_prompt)
        self.assertIn("empty array when the caption lists none", system_prompt)

    def test_recipe_video_announcement_without_dish_name_is_accepted(self):
        announcement_payload = {
            "is_recipe": True,
            "confidence": 0.7,
            "reason": "Kapsyen mengumumkan resepi video baharu.",
            "title": "Resepi Video Baharu",
            "meal_categories": [],
            "ingredients": [],
        }
        calls = []

        result = self.make_client(
            capturing_transport(announcement_payload, calls)
        ).triage(
            "Resepi video baharu akan datang malam ini! Nantikan.",
            shortcode="ANNOUNCE1",
        )
        self.assertTrue(result.is_recipe)
        self.assertEqual(result.title, "Resepi Video Baharu")
        self.assertEqual(result.meal_categories, [])
        self.assertEqual(result.ingredients, [])
        self.assertEqual(result.confidence, 0.7)

        system_prompt = calls[0]["messages"][0]["content"].lower()
        self.assertIn(
            "concise title from the recipe/recipe-video announcement", system_prompt
        )
        self.assertNotIn('if no dish or recipe is identifiable', system_prompt)

    def test_promo_and_personal_posts_are_rejected(self):
        cases = [
            (
                "GIVEAWAY! Dapatkan botol air premium dengan diskaun 50%! "
                "Klik link Shopee di bio.",
                {
                    "is_recipe": False,
                    "confidence": 0.1,
                    "reason": "Promosi produk dan giveaway Shopee, bukan resepi.",
                    "title": "",
                    "meal_categories": [],
                    "ingredients": [],
                },
            ),
            (
                "Selamat pagi semua! Vlog perjalanan kami ke Melaka minggu lepas. "
                "Terima kasih atas sokongan.",
                {
                    "is_recipe": False,
                    "confidence": 0.08,
                    "reason": "Kemas kini peribadi dan vlog perjalanan, bukan resepi.",
                    "title": "",
                    "meal_categories": [],
                    "ingredients": [],
                },
            ),
        ]
        for caption, response_payload in cases:
            with self.subTest(caption=caption):
                calls = []
                result = self.make_client(
                    capturing_transport(response_payload, calls)
                ).triage(caption)
                self.assertFalse(result.is_recipe)
                self.assertEqual(result.title, "")
                self.assertEqual(result.meal_categories, [])
                self.assertEqual(result.ingredients, [])
                self.assertEqual(result.confidence, response_payload["confidence"])

                system_prompt = calls[0]["messages"][0]["content"].lower()
                for exclusion in (
                    "product promotions",
                    "ads",
                    "giveaways",
                    "shopee links",
                    "event or cooking class announcements",
                    "store/restaurant operations",
                    "personal updates/vlogs/greetings",
                    "jokes/reflections",
                    "travel recaps",
                    "take priority even if a dish or ingredient is mentioned",
                ):
                    self.assertIn(exclusion, system_prompt)

    def test_class_store_and_promo_posts_naming_a_dish_are_rejected(self):
        cases = [
            (
                "Kelas memasak rendang ayam dibuka! Daftar sekarang, tempat terhad.",
                {
                    "is_recipe": False,
                    "confidence": 0.12,
                    "reason": "Pengumuman kelas memasak, bukan resepi.",
                    "title": "",
                    "meal_categories": [],
                    "ingredients": [],
                },
            ),
            (
                "Restoran kami buka cawangan baharu di Shah Alam! "
                "Jom singgah cuba ayam gepuk kami.",
                {
                    "is_recipe": False,
                    "confidence": 0.1,
                    "reason": "Kemas kini operasi restoran, bukan resepi.",
                    "title": "",
                    "meal_categories": [],
                    "ingredients": [],
                },
            ),
            (
                "Promosi periuk untuk masak rendang ayam! Guna kod Shopee diskaun 40%.",
                {
                    "is_recipe": False,
                    "confidence": 0.09,
                    "reason": "Promosi produk periuk, bukan resepi.",
                    "title": "",
                    "meal_categories": [],
                    "ingredients": [],
                },
            ),
        ]
        for caption, response_payload in cases:
            with self.subTest(caption=caption):
                calls = []
                result = self.make_client(
                    capturing_transport(response_payload, calls)
                ).triage(caption)
                self.assertFalse(result.is_recipe)
                self.assertEqual(result.title, "")
                self.assertEqual(result.meal_categories, [])
                self.assertEqual(result.ingredients, [])
                system_prompt = calls[0]["messages"][0]["content"].lower()
                self.assertIn(
                    "take priority even if a dish or ingredient is mentioned",
                    system_prompt,
                )

    def test_triage_with_images_sends_multimodal_user_content(self):
        images = [b"\xff\xd8\xffjpeg-one", b"\xff\xd8\xffjpeg-two"]
        calls = []

        result = self.make_client(
            capturing_transport(VALID_PAYLOAD, calls)
        ).triage(
            "Resepi dalam video, kapsyen pendek.",
            shortcode="VIDM1",
            images=images,
        )
        self.assertEqual(result.title, "Nasi Ayam")
        content = calls[0]["messages"][1]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(len(content), 1 + len(images))
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("Resepi dalam video, kapsyen pendek.", content[0]["text"])
        self.assertIn("VIDM1", content[0]["text"])
        for part, raw in zip(content[1:], images, strict=True):
            self.assertEqual(part["type"], "image_url")
            self.assertEqual(
                part["image_url"]["url"],
                "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii"),
            )

        system_prompt = calls[0]["messages"][0]["content"].lower()
        self.assertIn("video frames", system_prompt)
        self.assertIn("use both the caption and the video frames", system_prompt)
        self.assertIn("take priority", system_prompt)

    def test_empty_image_list_keeps_text_only_user_content(self):
        calls = []
        self.make_client(capturing_transport(VALID_PAYLOAD, calls)).triage(
            "Kapsyen", shortcode="NOTIMG", images=[]
        )
        self.assertIsInstance(calls[0]["messages"][1]["content"], str)

    def test_images_still_require_valid_structured_output_and_retry_with_images(self):
        responses = [
            ai_response("maaf bukan json"),
            ai_response(json.dumps(VALID_PAYLOAD)),
        ]
        calls = []

        def transport(url, headers, payload, timeout):
            calls.append(payload)
            return responses[len(calls) - 1]

        client = self.make_client(transport, backoff=0)
        result = client.triage(
            "Kapsyen video", shortcode="VIDRETRY", images=[b"\xff\xd8\xffimg"]
        )
        self.assertEqual(result.title, "Nasi Ayam")
        self.assertEqual(len(calls), 2)
        for call in calls:
            content = call["messages"][1]["content"]
            self.assertIsInstance(content, list)
            self.assertEqual(content[1]["type"], "image_url")
        retry_messages = calls[1]["messages"]
        self.assertEqual(len(retry_messages), 4)
        self.assertEqual(retry_messages[2]["role"], "assistant")
        self.assertIn("invalid", retry_messages[3]["content"])

        calls_exhaust = []

        def transport_always_invalid(url, headers, payload, timeout):
            calls_exhaust.append(payload)
            return ai_response("{}")

        with self.assertRaises(AIClientError):
            self.make_client(
                transport_always_invalid, max_attempts=2, backoff=0
            ).triage("Kapsyen", shortcode="VIDBAD", images=[b"\xff\xd8\xffimg"])
        self.assertEqual(len(calls_exhaust), 2)

    def test_system_prompt_tells_model_to_use_caption_and_video_frames(self):
        calls = []
        self.make_client(capturing_transport(VALID_PAYLOAD, calls)).triage(
            "Kapsyen", shortcode="PROMPT1"
        )
        system_prompt = calls[0]["messages"][0]["content"].lower()
        self.assertIn("use both the caption and the video frames", system_prompt)
        self.assertIn("recipe text, ingredients, and cooking steps often appear", system_prompt)
        self.assertIn("use them for title, meal_categories, and ingredients", system_prompt)
        self.assertIn("still not a recipe post", system_prompt)
        self.assertIn(
            "derived from the caption and/or attached video frames", system_prompt
        )
        self.assertIn(
            "from the caption and/or attached video frames", system_prompt
        )
        self.assertIn("no ingredients are legible in the frames", system_prompt)

    def test_retries_invalid_json_with_repair_prompt_and_backoff(self):
        responses = [
            ai_response("maaf, ini bukan json"),
            ai_response("```json\n" + json.dumps(VALID_PAYLOAD) + "\n```"),
        ]
        calls = []
        sleeps = []

        def transport(url, headers, payload, timeout):
            calls.append((url, headers, payload, timeout))
            return responses[len(calls) - 1]

        client = self.make_client(transport, sleep_calls=sleeps, backoff=0.5)
        result = client.triage("Resepi nasi ayam...", shortcode="SC1")
        self.assertEqual(result.title, "Nasi Ayam")
        self.assertEqual(result.meal_categories, ["main"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [0.5])
        url, headers, payload, timeout = calls[0]
        self.assertEqual(url, "https://ai.test/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer test-key")
        self.assertTrue(headers["x-opencode-session"])
        self.assertTrue(headers["User-Agent"].startswith("resepika-pipeline/"))
        self.assertEqual(payload["model"], "deepseek-v4.1-flash")
        self.assertEqual(payload["temperature"], 0)
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(len(payload["messages"]), 2)
        second_messages = calls[1][2]["messages"]
        self.assertEqual(len(second_messages), 4)
        self.assertEqual(second_messages[2]["role"], "assistant")
        self.assertIn("invalid", second_messages[3]["content"])
        self.assertEqual(timeout, 60.0)

    def test_session_header_is_stable_across_calls_on_same_client(self):
        seen_headers = []

        def transport(url, headers, payload, timeout):
            seen_headers.append(dict(headers))
            return ai_response(json.dumps(VALID_PAYLOAD))

        client = self.make_client(transport)
        client.triage("caption one", shortcode="SC1")
        client.triage("caption two", shortcode="SC2")
        self.assertEqual(len(seen_headers), 2)
        session_ids = [h["x-opencode-session"] for h in seen_headers]
        self.assertTrue(session_ids[0])
        self.assertEqual(session_ids[0], session_ids[1])

    def test_legacy_opencode_go_model_prefix_is_stripped(self):
        calls = []

        def transport(url, headers, payload, timeout):
            calls.append(payload)
            return ai_response(json.dumps(VALID_PAYLOAD))

        client = self.make_client(
            transport, model="opencode-go/deepseek-v4.1-flash"
        )
        client.triage("caption")
        self.assertEqual(calls[0]["model"], "deepseek-v4.1-flash")

    def test_retries_transient_http_error_then_succeeds(self):
        attempts = {"count": 0}
        sleeps = []

        def transport(url, headers, payload, timeout):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise AITransportError(503, "busy")
            return ai_response(json.dumps(VALID_PAYLOAD))

        client = self.make_client(transport, sleep_calls=sleeps, backoff=0.25)
        result = client.triage("caption")
        self.assertEqual(result.title, "Nasi Ayam")
        self.assertEqual(attempts["count"], 2)
        self.assertEqual(sleeps, [0.25])

    def test_non_retryable_http_error_fails_fast(self):
        calls = []
        sleeps = []

        def transport(url, headers, payload, timeout):
            calls.append(1)
            raise AITransportError(400, "bad request")

        client = self.make_client(transport, sleep_calls=sleeps, backoff=0.5)
        with self.assertRaises(AIClientError):
            client.triage("caption")
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

    def test_exhausts_validation_attempts(self):
        calls = []
        sleeps = []

        def transport(url, headers, payload, timeout):
            calls.append(1)
            return ai_response("{}")

        client = self.make_client(
            transport, max_attempts=2, sleep_calls=sleeps, backoff=0.25
        )
        with self.assertRaises(AIClientError):
            client.triage("caption")
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [0.25])

    def test_missing_choices_is_retryable(self):
        responses = [{"unexpected": True}, ai_response(json.dumps(VALID_PAYLOAD))]
        calls = []

        def transport(url, headers, payload, timeout):
            calls.append(1)
            return responses[len(calls) - 1]

        result = self.make_client(transport).triage("caption")
        self.assertEqual(result.title, "Nasi Ayam")
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
