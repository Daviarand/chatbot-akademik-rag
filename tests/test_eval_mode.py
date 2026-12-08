import unittest
from unittest.mock import patch

import app as chatbot


class EvaluationModeTests(unittest.TestCase):
    def setUp(self):
        self.client = chatbot.app.test_client()

    @patch.object(chatbot, "get_groq_response", return_value="Jawaban.")
    @patch.object(
        chatbot.collection,
        "query",
        return_value={
            "ids": [["faq-1"]],
            "documents": [["Konteks akademik."]],
            "metadatas": [[{"file": "guide.json", "question": "FAQ"}]],
        },
    )
    def test_disabled_mode_ignores_eval_fields_and_preserves_response_schema(
        self, retrieve, generate
    ):
        with patch.object(chatbot, "EVAL_MODE", False):
            response = self.client.post(
                "/chat",
                json={
                    "query": "Apa jadwal Key-In?",
                    "mode": "regular",
                    "model": "invalid/model",
                    "no_retrieval": True,
                },
            )

        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(body),
            {"answer", "sources", "mode", "session_context"},
        )
        retrieve.assert_called_once()
        generate.assert_called_once_with(
            "Apa jadwal Key-In",
            "Konteks akademik.",
            [],
            mode="regular",
        )

    def test_eval_mode_rejects_models_outside_allowlist(self):
        with patch.object(chatbot, "EVAL_MODE", True):
            response = self.client.post(
                "/chat",
                json={"query": "Test", "model": "provider/unapproved"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("allow", response.get_json()["error"].lower())
        self.assertIn("eval_meta", response.get_json())

    @patch.object(chatbot, "get_groq_response", return_value=("Jawaban.", {}))
    @patch.object(chatbot.collection, "query", return_value={"documents": [[]], "metadatas": [[]]})
    def test_eval_mode_uses_configured_model_when_model_is_empty(
        self, retrieve, generate
    ):
        with patch.object(chatbot, "EVAL_MODE", True):
            response = self.client.post(
                "/chat",
                json={"query": "Apa informasi prodi?", "model": "   "},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["eval_meta"]["model_used"],
            chatbot.GROQ_MODEL,
        )
        generate.assert_called_once_with(
            "Apa informasi prodi",
            "",
            [],
            mode="regular",
            model=chatbot.GROQ_MODEL,
            return_metadata=True,
        )

    @patch.object(
        chatbot,
        "get_groq_response",
        return_value=(
            "Jawaban tanpa konteks.",
            {
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 6,
                    "total_tokens": 16,
                },
                "finish_reason": "stop",
            },
        ),
    )
    @patch.object(chatbot.collection, "query")
    def test_eval_no_retrieval_skips_vector_query_and_reports_llm_metadata(
        self, retrieve, generate
    ):
        with patch.object(chatbot, "EVAL_MODE", True):
            response = self.client.post(
                "/chat",
                json={
                    "query": "What information is available?",
                    "mode": "ip",
                    "model": "openai/gpt-oss-20b",
                    "no_retrieval": True,
                    "conversation_history": [],
                },
            )

        body = response.get_json()
        metadata = body["eval_meta"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["answer"], "Jawaban tanpa konteks.")
        self.assertEqual(metadata["path"], "llm")
        self.assertEqual(metadata["model_used"], "openai/gpt-oss-20b")
        self.assertEqual(metadata["retrieved"], [])
        self.assertTrue(metadata["no_retrieval"])
        self.assertEqual(metadata["usage"]["total_tokens"], 16)
        self.assertEqual(metadata["finish_reason"], "stop")
        retrieve.assert_not_called()
        generate.assert_called_once_with(
            "What information is available",
            "",
            [],
            mode="ip",
            model="openai/gpt-oss-20b",
            return_metadata=True,
        )

    @patch.object(chatbot, "resolve_course_package")
    @patch.object(
        chatbot,
        "get_groq_response",
        return_value=("Jawaban baseline.", {"usage": None, "finish_reason": "stop"}),
    )
    @patch.object(chatbot.collection, "query")
    def test_eval_baseline_bypasses_deterministic_package_lookup(
        self, retrieve, generate, package_lookup
    ):
        with patch.object(chatbot, "EVAL_MODE", True):
            response = self.client.post(
                "/chat",
                json={
                    "query": "What courses are in the semester 1 package for cohort 2026?",
                    "mode": "ip",
                    "no_retrieval": True,
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["answer"], "Jawaban baseline.")
        self.assertEqual(response.get_json()["eval_meta"]["path"], "llm")
        retrieve.assert_not_called()
        package_lookup.assert_not_called()
        generate.assert_called_once_with(
            "What courses are in the semester 1 package for cohort 2026",
            "",
            [],
            mode="ip",
            model=chatbot.GROQ_MODEL,
            return_metadata=True,
        )

    @patch.object(chatbot, "get_groq_response")
    @patch.object(chatbot.collection, "query")
    def test_eval_personal_record_guard_has_path_metadata_without_llm(
        self, retrieve, generate
    ):
        with patch.object(chatbot, "EVAL_MODE", True):
            response = self.client.post(
                "/chat",
                json={"query": "What is my current GPA?"},
            )

        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["eval_meta"]["path"], "guard")
        self.assertEqual(body["eval_meta"]["model_used"], chatbot.GROQ_MODEL)
        self.assertTrue(body["eval_meta"]["server_instance_id"])
        self.assertIsNone(body["eval_meta"]["llm_ms"])
        self.assertEqual(body["eval_meta"]["retrieved"], [])
        retrieve.assert_not_called()
        generate.assert_not_called()

    @patch.object(chatbot, "get_groq_response")
    @patch.object(
        chatbot.collection,
        "get",
        return_value={
            "ids": ["package-2026-semester-1"],
            "metadatas": [{
                "answer_regular": "Paket tersedia.",
                "answer_ip": "The package is available.",
                "source": "KnowledgeBasePanduanKeyIn",
                "file": "guide.json",
                "question": "Paket semester 1 angkatan 2026",
            }]
        },
    )
    def test_eval_package_path_reports_document_without_calling_llm(
        self, lookup, generate
    ):
        with patch.object(chatbot, "EVAL_MODE", True):
            response = self.client.post(
                "/chat",
                json={
                    "query": "Apa saja mata kuliah paket semester 1 angkatan 2026?",
                    "mode": "regular",
                },
            )

        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["eval_meta"]["path"], "package")
        self.assertEqual(body["eval_meta"]["retrieval_ms"] >= 0, True)
        self.assertEqual(
            body["eval_meta"]["retrieved"][0]["id"],
            "package-2026-semester-1",
        )
        lookup.assert_called_once()
        generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
