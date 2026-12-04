"""
Tests for the AI client fallback chain and GitHub service functions.
"""
from unittest.mock import patch
from django.test import TestCase, override_settings


@override_settings(
    NVIDIA_API_KEY='test-nvidia-key',
    GEMINI_API_KEY='test-gemini-key',
    GROQ_API_KEY='test-groq-key',
)
class AiClientFallbackTests(TestCase):
    """Test the AI fallback chain: NVIDIA → Gemini → Groq."""

    def setUp(self):
        from apps.ai.ai_client import reset_all_circuits
        reset_all_circuits()

    @patch('apps.ai.ai_client._call_nvidia')
    def test_nvidia_primary_success(self, mock_nvidia):
        """Test that NVIDIA is tried first and returns on success."""
        mock_nvidia.return_value = "NVIDIA response"

        from apps.ai.ai_client import generate
        result = generate("test prompt")

        self.assertEqual(result['content'], "NVIDIA response")
        self.assertEqual(result['provider'], "nvidia")
        mock_nvidia.assert_called_once()

    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_fallback_to_gemini(self, mock_nvidia, mock_gemini):
        """Test fallback to Gemini when NVIDIA fails."""
        mock_nvidia.side_effect = Exception("NVIDIA timeout")
        mock_gemini.return_value = "Gemini response"

        from apps.ai.ai_client import generate
        result = generate("test prompt")

        self.assertEqual(result['content'], "Gemini response")
        self.assertEqual(result['provider'], "gemini")
        mock_nvidia.assert_called_once()
        mock_gemini.assert_called_once()

    @patch('apps.ai.ai_client._call_groq')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_fallback_to_groq(self, mock_nvidia, mock_gemini, mock_groq):
        """Test fallback to Groq when both NVIDIA and Gemini fail."""
        mock_nvidia.side_effect = Exception("NVIDIA error")
        mock_gemini.side_effect = Exception("Gemini error")
        mock_groq.return_value = "Groq response"

        from apps.ai.ai_client import generate
        result = generate("test prompt")

        self.assertEqual(result['content'], "Groq response")
        self.assertEqual(result['provider'], "groq")

    @patch('apps.ai.ai_client._call_groq')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_all_providers_fail(self, mock_nvidia, mock_gemini, mock_groq):
        """Test RuntimeError when all providers fail."""
        mock_nvidia.side_effect = Exception("NVIDIA error")
        mock_gemini.side_effect = Exception("Gemini error")
        mock_groq.side_effect = Exception("Groq error")

        from apps.ai.ai_client import generate
        with self.assertRaises(RuntimeError) as ctx:
            generate("test prompt")

        self.assertIn("All AI providers failed", str(ctx.exception))

    @patch('apps.ai.ai_client._call_nvidia')
    def test_system_prompt_passed(self, mock_nvidia):
        """Test that system prompt is forwarded to the provider."""
        mock_nvidia.return_value = "response"

        from apps.ai.ai_client import generate
        generate("prompt", system="You are a reviewer")

        mock_nvidia.assert_called_once_with(
            "prompt", system="You are a reviewer", json_mode=False
        )

    @patch('apps.ai.ai_client._call_nvidia')
    def test_json_mode(self, mock_nvidia):
        """Test JSON mode is forwarded to the provider."""
        mock_nvidia.return_value = '{"key": "value"}'

        from apps.ai.ai_client import generate_json
        result = generate_json("prompt")

        self.assertEqual(result['data'], {"key": "value"})
        mock_nvidia.assert_called_once_with(
            "prompt", system=None, json_mode=True
        )


class GithubDiffSummarizerSkillTests(TestCase):
    """Test the github-diff-summarizer skill."""

    @patch('apps.ai.skills.github_diff_summarizer.generate_json')
    def test_summarize_diff_success(self, mock_generate):
        """Test successful diff summarization."""
        mock_generate.return_value = {
            'data': {
                'summary': 'Added new feature',
                'files_changed': ['app.py'],
                'change_type': 'feature',
                'risk_level': 'low',
                'key_changes': ['Added endpoint'],
            },
            'provider': 'nvidia',
        }

        from apps.ai.skills.github_diff_summarizer import summarize_diff
        result = summarize_diff("diff --git a/app.py b/app.py\n+new line")

        self.assertEqual(result['data']['change_type'], 'feature')
        self.assertEqual(result['provider'], 'nvidia')

    @patch('apps.ai.skills.github_diff_summarizer.generate_json')
    def test_summarize_diff_with_context(self, mock_generate):
        """Test diff summarization with additional context."""
        mock_generate.return_value = {
            'data': {'summary': 'test'},
            'provider': 'gemini',
        }

        from apps.ai.skills.github_diff_summarizer import summarize_diff
        result = summarize_diff("diff content", context="PR #42: Fix bug")

        # Verify context was included in the prompt
        self.assertEqual(result['provider'], 'gemini')
        call_args = mock_generate.call_args
        self.assertIn("PR #42", call_args[0][0])


class FirestoreClientTests(TestCase):
    """Test Firestore client helper functions."""

    def test_encrypt_decrypt_github_token_no_key(self):
        """Test that without encryption key, token is returned as-is."""
        from apps.core.firestore_client import encrypt_github_token
        with self.settings(FIELD_ENCRYPTION_KEY=''):
            result = encrypt_github_token('my-github-token')
            self.assertEqual(result, 'my-github-token')

    def test_encrypt_decrypt_github_token_with_key(self):
        """Test encryption/decryption with a Fernet key."""
        from cryptography.fernet import Fernet
        key = Fernet.generate_key().decode()

        from apps.core.firestore_client import encrypt_github_token
        with self.settings(FIELD_ENCRYPTION_KEY=key):
            encrypted = encrypt_github_token('my-github-token')
            self.assertNotEqual(encrypted, 'my-github-token')

            # Verify we can decrypt
            f = Fernet(key.encode())
            decrypted = f.decrypt(encrypted.encode()).decode()
            self.assertEqual(decrypted, 'my-github-token')


class DiffUtilsAndCircuitBreakerTests(TestCase):
    """Test diff filtering/capping, circuit breaker, PR review cache, and SSE stream."""

    def test_filter_and_cap_diff_skips_lockfiles_binaries_minified(self):
        from apps.ai.diff_utils import filter_and_cap_diff
        sample_diff = "\n".join([
            "diff --git a/package-lock.json b/package-lock.json",
            "+lockfile content",
            "diff --git a/assets/logo.png b/assets/logo.png",
            "Binary files a/assets/logo.png and b/assets/logo.png differ",
            "diff --git a/dist/app.min.js b/dist/app.min.js",
            "+minified",
            "diff --git a/src/app.py b/src/app.py",
            "+" + ("x" * 200),
        ])
        capped, kept, skipped = filter_and_cap_diff(sample_diff, max_total_chars=500, max_file_chars=80)
        self.assertEqual([p for p, _ in kept], ['src/app.py'])
        self.assertEqual(set(skipped), {'package-lock.json', 'assets/logo.png', 'dist/app.min.js'})
        self.assertIn('[truncated', capped)

    @override_settings(NVIDIA_API_KEY='k1', GEMINI_API_KEY='k2', GROQ_API_KEY='k3')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_circuit_breaker_skips_failing_provider(self, mock_nvidia, mock_gemini):
        from apps.ai.ai_client import generate, reset_all_circuits
        reset_all_circuits()
        mock_nvidia.side_effect = TimeoutError("timed out")
        mock_gemini.return_value = "ok-from-gemini"

        r1 = generate("p1")
        r2 = generate("p2")
        self.assertEqual(r1['provider'], 'gemini')
        self.assertEqual(r2['provider'], 'gemini')
        # Second call skipped NVIDIA because its circuit breaker opened
        mock_nvidia.assert_called_once()
        reset_all_circuits()

    def test_pr_review_cached_by_head_sha(self):
        from apps.pr_review import services
        cached_report = {'summary': 'cached', 'riskScore': 0, 'comments': []}
        pr_payload = {'head': {'sha': 'sha123'}, 'title': 't'}
        with patch('apps.pr_review.services.gh.get_pull_request', return_value=pr_payload), \
             patch('apps.pr_review.services.gh.get_pr_diff', return_value='diff'), \
             patch('apps.pr_review.services.cache_get_json', return_value=cached_report) as mock_get, \
             patch('apps.pr_review.services.summarize_diff') as mock_sum:
            report = services.analyze_pr('tok', 'octo', 'repo', 7, 'octo_repo', uid='user-42')
        self.assertEqual(report['summary'], 'cached')
        mock_get.assert_called_once_with('ai_cache:pr_review:user-42:octo/repo:7:sha123')
        mock_sum.assert_not_called()

    def test_sse_job_response_streams_events(self):
        from apps.core.streaming import sse_job_response

        def _worker(emit):
            emit('progress', {'percent': 50})
            emit('result', {'ok': True})

        resp = sse_job_response(_worker)
        body = b''.join(resp.streaming_content).decode('utf-8')
        self.assertIn('event: progress', body)
        self.assertIn('event: result', body)
        self.assertIn('"ok": true', body)
