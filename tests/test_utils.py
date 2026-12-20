"""
Tests for utility modules: text_utils, file_utils
Pure-function tests — no external API mocking needed.
"""
import pytest
from unittest.mock import patch, MagicMock
import io

# ============================================================================
# text_utils tests
# ============================================================================
from app.utils.text_utils import (
    extract_keywords_from_text,
    clean_text,
    is_trivial_repo_name,
    calculate_text_similarity,
)


class TestExtractKeywordsFromText:
    def test_python_detected(self):
        result = extract_keywords_from_text("This project uses Python and Django")
        assert "Python" in result

    def test_javascript_detected(self):
        result = extract_keywords_from_text("Built with React and Node.js")
        assert "JavaScript" in result

    def test_multiple_languages(self):
        result = extract_keywords_from_text("Uses Python, React, and Java with Spring Boot")
        assert "Python" in result
        assert "JavaScript" in result
        assert "Java" in result

    def test_empty_text(self):
        assert extract_keywords_from_text("") == set()
        assert extract_keywords_from_text(None) == set()

    def test_no_matches(self):
        result = extract_keywords_from_text("This is about cooking recipes")
        assert len(result) == 0

    def test_case_insensitive(self):
        result = extract_keywords_from_text("PYTHON and REACT")
        assert "Python" in result
        assert "JavaScript" in result


class TestCleanText:
    def test_excessive_whitespace(self):
        result = clean_text("hello    world   test")
        assert result == "hello world test"

    def test_code_blocks_removed(self):
        result = clean_text("before ```python\ncode here\n``` after")
        assert "code here" not in result
        assert "before" in result
        assert "after" in result

    def test_empty_text(self):
        assert clean_text("") == ""
        assert clean_text(None) == ""


class TestIsTrivialRepoName:
    def test_trivial_names(self):
        from app.utils.constants import TRIVIAL_REPO_PATTERNS
        assert is_trivial_repo_name("todo-app", TRIVIAL_REPO_PATTERNS) is True
        assert is_trivial_repo_name("react-clone", TRIVIAL_REPO_PATTERNS) is True
        assert is_trivial_repo_name("calculator-v2", TRIVIAL_REPO_PATTERNS) is True
        assert is_trivial_repo_name("my-test-project", TRIVIAL_REPO_PATTERNS) is True

    def test_non_trivial_names(self):
        from app.utils.constants import TRIVIAL_REPO_PATTERNS
        assert is_trivial_repo_name("kubernetes-operator", TRIVIAL_REPO_PATTERNS) is False
        assert is_trivial_repo_name("resume-parser", TRIVIAL_REPO_PATTERNS) is False


class TestCalculateTextSimilarity:
    def test_identical_texts(self):
        result = calculate_text_similarity("hello world", "hello world")
        assert result == 1.0

    def test_no_overlap(self):
        result = calculate_text_similarity("hello world", "foo bar")
        assert result == 0.0

    def test_partial_overlap(self):
        result = calculate_text_similarity("hello world foo", "hello bar baz")
        assert 0.0 < result < 1.0

    def test_empty_text(self):
        assert calculate_text_similarity("", "hello") == 0.0
        assert calculate_text_similarity("hello", "") == 0.0
        assert calculate_text_similarity(None, None) == 0.0


# ============================================================================
# file_utils tests
# ============================================================================
from app.utils.file_utils import read_file, read_pdf_bytes, read_docx_bytes


class TestReadFile:
    def test_txt_file(self):
        content = b"Hello, this is a text resume."
        result = read_file("resume.txt", content)
        assert result == "Hello, this is a text resume."

    @patch("app.utils.file_utils.pdfplumber")
    def test_pdf_file(self, mock_pdfplumber):
        mock_page = MagicMock()
        mock_page.extract_text.return_value = "PDF resume content"
        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page]
        mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
        mock_pdf.__exit__ = MagicMock(return_value=False)
        mock_pdfplumber.open.return_value = mock_pdf
        result = read_file("resume.pdf", b"fake-pdf-bytes")
        assert result == "PDF resume content"

    def test_docx_file(self):
        import io
        import docx
        doc = docx.Document()
        doc.add_paragraph("Line 1")
        doc.add_paragraph("Line 2")
        buf = io.BytesIO()
        doc.save(buf)
        result = read_file("resume.docx", buf.getvalue())
        assert "Line 1" in result
        assert "Line 2" in result

    def test_txt_with_unicode(self):
        content = "Résumé with spëcial chars".encode("utf-8")
        result = read_file("resume.txt", content)
        assert "Résumé" in result
