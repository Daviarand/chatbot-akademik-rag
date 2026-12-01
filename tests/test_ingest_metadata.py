import unittest

from ingest import build_metadata


class ProgramScopeMetadataTests(unittest.TestCase):
    def test_detects_ip_as_a_standalone_program_label(self):
        metadata = build_metadata(
            "KnowledgeBaseKeyInTalk",
            "keyin_ganjil2627.json",
            "What is the Key-In process for IP students?",
        )

        self.assertEqual(metadata["program_scope"], "ip")

    def test_does_not_misclassify_words_containing_ip(self):
        questions = (
            "How do I write my skripsi?",
            "What is the current IPK requirement?",
            "How do I apply for KIP Kuliah?",
            "What are the discipline rules?",
            "What is the correct file type?",
        )

        for question in questions:
            with self.subTest(question=question):
                metadata = build_metadata(
                    "KnowledgeBaseKeyInTalk",
                    "general.json",
                    question,
                )
                self.assertEqual(metadata["program_scope"], "all")

    def test_detects_regular_and_international_program_labels(self):
        examples = (
            ("Panduan mahasiswa Reguler", "regular"),
            ("Guidance for regular students", "regular"),
            ("Guidance for the International Program", "ip"),
        )

        for question, expected_scope in examples:
            with self.subTest(question=question):
                metadata = build_metadata(
                    "KnowledgeBaseKeyInTalk",
                    "general.json",
                    question,
                )
                self.assertEqual(metadata["program_scope"], expected_scope)


if __name__ == "__main__":
    unittest.main()
