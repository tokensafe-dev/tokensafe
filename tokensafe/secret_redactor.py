"""
Secret Redactor: Intercepts and scrubs sensitive credentials and API keys
from prompts, context payloads, and agent tool responses before leaving the local machine.
Replaces detected secrets with mock anchors to prevent leaks and save tokens.
"""

import re
from typing import Tuple, Dict, Any, List, Optional

class SecretRedactor:
    """Detects and redacts high-risk secrets and credentials in text."""

    SAFE_PLACEHOLDERS = (
        "mock", "test", "dummy", "placeholder", "changeme", "example",
        "your_", "fake", "sample", "none", "null", "undefined",
        "localhost", "127.0.0.1", "0.0.0.0"
    )

    PATTERNS: List[Tuple[str, re.Pattern, str]] = [
        # Stripe API Keys (Secret, Restricted, Webhook)
        (
            "stripe_secret",
            re.compile(r"\b(sk|rk)_(live|test)_[0-9a-zA-Z]{24,}\b"),
            r"\1_\2_mock_tokensafe_anchor"
        ),
        (
            "stripe_webhook",
            re.compile(r"\bwhsec_[0-9a-zA-Z]{32,}\b"),
            "whsec_mock_tokensafe_anchor"
        ),

        # AWS Access Keys & Identifiers
        (
            "aws_access_key",
            re.compile(r"\b(AKIA|ASIA|AROA)[A-Z0-9]{16}\b"),
            r"\1_MOCK_AWS_KEY_ID"
        ),
        (
            "aws_secret_key",
            re.compile(r"""(?i)(['"]?(?:aws_secret_access_key|aws_secret_key)['"]?\s*[:=]\s*)(['"]?)([A-Za-z0-9/+=]{40})\2"""),
            r'\1\2[REDACTED_AWS_SECRET_KEY]\2'
        ),

        # JWT Tokens (Header.Payload.Signature format)
        (
            "jwt_token",
            re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
            "eyJ_MOCK_JWT_PAYLOAD_ANCHOR"
        ),

        # Database Connection Strings with Passwords
        (
            "db_connection_url",
            re.compile(r"(?i)\b((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss):\/\/)([^:\s\"'/@]*):(?!\[REDACTED_DB_PWD\])((?:(?!:\/\/)[^\s\"'@])+(?::\/\/(?:(?!:\/\/)[^\s\"'@])+){0,2})(@)([\w\.\-]+(?::\d+)?(?:/[^\s\"')]*)?)"),
            r"\1\2:[REDACTED_DB_PWD]\4\5"
        ),

        # AI Provider Keys
        (
            "openai_service_key",
            re.compile(r"\bsk-(?:svcacct|admin)-[A-Za-z0-9_-]{40,}\b"),
            "sk-svcacct-MOCK"
        ),
        (
            "google_api_key",
            re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
            "AIza_MOCK"
        ),
        (
            "openai_key",
            re.compile(r"\bsk-proj-[A-Za-z0-9_-]{40,}\b"),
            "sk-proj-MOCK_OPENAI_KEY_ANCHOR"
        ),
        (
            "openai_legacy_key",
            re.compile(r"\bsk-(?:[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}|[a-zA-Z0-9]{48,})\b"),
            "sk-MOCK_OPENAI_KEY_ANCHOR"
        ),
        (
            "anthropic_key",
            re.compile(r"\bsk-ant-[A-Za-z0-9_-]{40,}\b"),
            "sk-ant-MOCK_ANTHROPIC_KEY_ANCHOR"
        ),

        (
            "openrouter_key",
            re.compile(r"\bsk-or-v1-[0-9a-f]{64}\b"),
            "sk-or-v1-MOCK"
        ),

        # VCS & Platform Tokens
        (
            "github_token",
            re.compile(r"\b((?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,})\b"),
            "ghp_MOCK_GITHUB_TOKEN_ANCHOR"
        ),
        (
            "gitlab_token",
            re.compile(r"\bglpat-[0-9A-Za-z_-]{20,}\b"),
            "glpat-MOCK"
        ),
        (
            "slack_token",
            re.compile(r"\bxox[baprs]-[0-9a-zA-Z-]{24,}\b"),
            "xoxb-MOCK_SLACK_TOKEN_ANCHOR"
        ),

        # Private Keys (RSA / DSA / EC / OPENSSH / ENCRYPTED) — idempotent against our anchor
        (
            "private_key",
            re.compile(
                r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRI"
                r"VATE KEY-----(?!\s*\[REDACTED_PRIVATE_KEY_MOCK_ANCHOR\])"
                # Up to the END line; the scan stops at another BEGIN, so unclosed
                # headers cost linear time. A key cut off before END loses its body.
                r"(?:(?:(?!-----BEGIN )[\s\S])+?"
                r"-----END (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRI"
                r"VATE KEY-----"
                r"|(?:(?:\\[nr]|\s)*[A-Za-z0-9+/=]{40,})+)"
            ),
            "-----BEGIN PRI" "VATE KEY-----\n[REDACTED_PRIVATE_KEY_MOCK_ANCHOR]\n-----END PRI" "VATE KEY-----"
        ),

        # Package registries, model hubs and chat webhooks: all bearer credentials
        # that a copied CI snippet or .env line leaks as easily as an API key.
        (
            "npm_token",
            re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
            "npm_MOCK_TOKENSafe_ANCHOR"
        ),
        (
            "huggingface_token",
            re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"),
            "hf_MOCK_TOKENSafe_ANCHOR"
        ),
        (
            "sendgrid_key",
            re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b"),
            "SG.MOCK_TOKENSafe_ANCHOR"
        ),
        (
            "slack_webhook",
            re.compile(r"https://hooks\.slack\.com/services/T[A-Z0-9]{8,}/B[A-Z0-9]{8,}/[A-Za-z0-9]{20,}"),
            "https://hooks.slack.com/services/[REDACTED_SLACK_WEBHOOK]"
        ),
        (
            "discord_webhook",
            re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d{10,}/[A-Za-z0-9_-]{30,}"),
            "https://discord.com/api/webhooks/[REDACTED_DISCORD_WEBHOOK]"
        ),
        (
            "context7_key",
            re.compile(r"\bctx7sk[-_][A-Za-z0-9]{16,}\b"),
            "ctx7sk-MOCK_TOKENSafe_ANCHOR"
        ),
        (
            "xai_key",
            re.compile(r"\bxai-[A-Za-z0-9]{20,}\b"),
            "xai-MOCK_TOKENSafe_ANCHOR"
        ),
        (
            "groq_key",
            re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),
            "gsk_MOCK_TOKENSafe_ANCHOR"
        ),
        (
            "perplexity_key",
            re.compile(r"\bpplx-[A-Za-z0-9]{20,}\b"),
            "pplx-MOCK_TOKENSafe_ANCHOR"
        ),
        (
            "bny_scoped_api_key",
            re.compile(r"\bbnyscpd_[A-Za-z0-9_-]{24,}\b"),
            "bnyscpd_MOCK_TOKENSafe_ANCHOR"
        ),
        (
            "telegram_bot_token",
            re.compile(r"\b(bot)?\d{8,12}:(?:AA[A-Za-z0-9_-]{32,33}|[A-Za-z0-9_-]{35})\b"),
            r"\g<1>1234567890:AA_MOCK_TELEGRAM_BOT_TOKEN"
        ),
        (
            "telegram_bot_secret",
            re.compile(
                r"(?<![A-Za-z0-9_+/-])"
                r"(?=AA[E-Z][A-Za-z0-9_-]{0,31}[a-z])"
                r"(?=AA[E-Z][A-Za-z0-9_-]{0,31}[A-Z0-9])"
                r"AA[E-Z][A-Za-z0-9_-]{31,32}"
                r"(?![A-Za-z0-9_+/=-])"
            ),
            "AA_MOCK_TELEGRAM_BOT_SECRET"
        ),
        (
            "bearer_token",
            re.compile(r"(?i)\b(Authorization\s*:\s*Bearer\s+)([A-Za-z0-9._\-]{20,})"),
            r"\1[REDACTED_BEARER_TOKEN]"
        ),
    ]

    _TEST_FILE_RE = re.compile(
        r"(?:^|/)(?:__tests__|__mocks__|tests?|specs?|mocks?|fixtures?)(?:/|$)"
        r"|(?:^|/)(?:test_[^/]+|mock_[^/]+|[^/]+_test\.[^/]+|[^/]+_spec\.[^/]+|[^/]+\.test\.[^/]+|[^/]+\.spec\.[^/]+|conftest\.py)$",
        re.IGNORECASE,
    )
    _SAFE_PH_RE = re.compile(
        r"(?:^|[_\-\s./:])(?:mock|test|dummy|placeholder|changeme|example|your|fake|sample|none|null|undefined|redacted|localhost|127\.0\.0\.1|0\.0\.0\.0)(?:$|[_\-\s./:])",
        re.IGNORECASE,
    )
    _SECRET_VAR_RE = re.compile(
        r"(?:^|_)(?:API_KEY|ACCESS_KEY|SECRET_KEY|PRIVATE_KEY|SIGNING_KEY|ENCRYPTION_KEY|MASTER_KEY|JWT_KEY|CLIENT_SECRET|WEBHOOK_SECRET|SECRET|TOKEN|PASSWORD|PASSWD|PWD|CREDENTIAL|CREDENTIALS|AUTH_TOKEN|AUTH_SECRET|PRIV_KEY)(?:$|_)",
        re.IGNORECASE,
    )
    _NON_SECRET_VAR_RE = re.compile(
        r"(?:PUBLIC|PUBKEY|PUB_KEY|_PUB\b|PUB_HEX|PRIVACY|AUTHOR|BYPASS|CACHE_KEY|SORT_KEY|STORAGE_KEY|LOCAL_STORAGE_KEY)",
        re.IGNORECASE,
    )
    # Client-bundled env vars: Next/Vite/Nuxt/Expo/SvelteKit/Astro/Gatsby inline
    # these into public JavaScript at build time. A secret-looking name under
    # one of these prefixes is a leak even when the value itself looks innocuous.
    _PUBLIC_ENV_PREFIX_RE = re.compile(
        r"\b(?:NEXT_PUBLIC_|NUXT_PUBLIC_|EXPO_PUBLIC_|REACT_APP_|GATSBY_|VITE_|PUBLIC_)([A-Za-z][A-Za-z0-9_]*)"
    )
    _PUBLIC_ENV_SENSITIVE_RE = re.compile(
        r"(?:^|_)(?:SECRETS?|PRIVATE|PASSWORDS?|PASSWD|CREDENTIALS?|SERVICE_ROLE|ADMIN_KEY|AUTH_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN|PRIV_KEY|SIGNING_KEY|ENCRYPTION_KEY|MASTER_KEY)(?:_|$)"
        r"|(?:^|_)KEY(?:_|$)",
        re.IGNORECASE,
    )
    # Safe names are matched by suffix, not by a loose substring: an allowlist
    # hit must not shadow a real SECRET/KEY word elsewhere in the name.
    _PUBLIC_ENV_SAFE_RE = re.compile(
        r"(?:PUBLISHABLE(?:_KEY)?|ANON_KEY|PUBLIC_KEY|APP_ID|CLIENT_ID|FIREBASE_API_KEY|SENTRY_DSN|MAPBOX_TOKEN)$",
        re.IGNORECASE,
    )
    _ENV_PY_CALL_RE = re.compile(
        r"""os\.(?:environ\.get|getenv)\s*\(\s*['"]([^'"]+)['"]\s*(?:,\s*(?:default\s*=\s*)?['"]([^'"]+)['"]\s*\)|\)\s*or\s*['"]([^'"]+)['"])""",
        re.IGNORECASE,
    )
    _ENV_JS_RE = re.compile(
        r"""process\.env(?:\.([A-Za-z0-9_]+)|\[\s*['"]([A-Za-z0-9_]+)['"]\s*\])\s*(?:\|\||\?\?)\s*['"`]([^'"`\n]+)['"`]""",
        re.IGNORECASE,
    )
    _HEX_PRIV_RE = re.compile(
        r"""(?:^|[\s;])(?:DEFAULT_)?(?:ED25519_|SECP256K1_|RSA_)?(?:PRIV|PRIVATE)_(?:KEY|HEX)\s*=\s*(?:os\.(?:environ\.get|getenv)\([^)]*\)\s*or\s*)?['"]([0-9a-fA-F]{64})['"]""",
        re.MULTILINE,
    )
    _LIVE_CHECKS = (
        (re.compile(r"\b(?:sk|rk)_live_[0-9a-zA-Z]{24,}\b"), "Detected live Stripe secret key hardcoded in code"),
        (re.compile(r"\bwhsec_[0-9a-zA-Z]{32,}\b"), "Detected Stripe webhook signing secret hardcoded in code"),
        (re.compile(r"\b(?:AKIA|ASIA|AROA)[A-Z0-9]{16}\b"), "Detected live AWS access key ID hardcoded in code"),
        (re.compile(r"\bsk-proj-[A-Za-z0-9_-]{40,}\b"), "Detected live OpenAI project API key hardcoded in code"),
        (re.compile(r"\bsk-(?:[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}|[a-zA-Z0-9]{48,})\b"), "Detected live OpenAI legacy API key hardcoded in code"),
        (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{40,}\b"), "Detected live Anthropic API key hardcoded in code"),
        (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b"), "Detected GitHub personal access token hardcoded in code"),
        (re.compile(r"\bxox[baprs]-[0-9a-zA-Z-]{24,}\b"), "Detected Slack API token hardcoded in code"),
        (re.compile(r"\bsk-(?:svcacct|admin)-[A-Za-z0-9_-]{40,}\b"), "Detected OpenAI service-account/admin key hardcoded in code"),
        (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "Detected Google API key hardcoded in code"),
        (re.compile(r"\bglpat-[0-9A-Za-z_-]{20,}\b"), "Detected GitLab personal access token hardcoded in code"),
        (
            re.compile(r"""(?i)['"]?(?:aws_secret_access_key|aws_secret_key)['"]?\s*[:=]\s*['"]?[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"""),
            "Detected AWS secret access key hardcoded in code",
        ),
        (re.compile(r"\bbnyscpd_[A-Za-z0-9_-]{24,}\b"), "Detected scoped CDN API key (bnyscpd_) hardcoded in code"),
        (
            re.compile(r"\b(?:bot)?\d{8,12}:(?:AA[A-Za-z0-9_-]{32,33}|[A-Za-z0-9_-]{35})\b"),
            "Detected Telegram bot token hardcoded in code",
        ),
        (
            re.compile(
                r"(?<![A-Za-z0-9_+/-])"
                r"(?=AA[E-Z][A-Za-z0-9_-]{0,31}[a-z])"
                r"(?=AA[E-Z][A-Za-z0-9_-]{0,31}[A-Z0-9])"
                r"AA[E-Z][A-Za-z0-9_-]{31,32}"
                r"(?![A-Za-z0-9_+/=-])"
            ),
            "Detected Telegram bot token secret hardcoded in code",
        ),
    )

    @classmethod
    def detect_secret_types(cls, text: str) -> List[str]:
        """Search-only variant of redact_text: names of matching secret patterns."""
        if not text or not isinstance(text, str):
            return []
        return [name for name, pattern, _ in cls.PATTERNS if pattern.search(text)]

    @classmethod
    def redact_text(cls, text: str) -> Tuple[str, int, List[str]]:
        """
        Redacts all recognized secrets in the given text.
        Returns (redacted_text, count_redacted, secret_types_detected).
        """
        if not text or not isinstance(text, str):
            return text, 0, []

        redacted = text
        total_redacted = 0
        detected_types: List[str] = []

        for name, pattern, repl in cls.PATTERNS:
            redacted, n_subs = pattern.subn(repl, redacted)
            if n_subs > 0:
                total_redacted += n_subs
                detected_types.append(name)

        return redacted, total_redacted, detected_types

    _PURE_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
    _FAST_SKIP_BLOCKER_RE = re.compile(
        r"(?:sk|rk)_(?:live|test)_|whsec_|(?:AKIA|ASIA|AROA)[A-Z0-9]{16}|eyJ|"
        r"sk-(?:proj-|ant-|or-v1-|svcacct-|admin-|[A-Za-z0-9]{48})|AIza|"
        r"(?:ghp|gho|ghu|ghs|ghr)_|github_pat_|glpat-|xox[baprs]-|"
        r"npm_|hf_|SG\.|ctx7sk|xai-|gsk_|pplx-|bnyscpd_|AA[E-Z]"
    )

    @classmethod
    def _redact_string(cls, text: str) -> Tuple[str, int, List[str]]:
        """Redact strings of any length without skipping >100 KB non-base64 text."""
        if len(text) <= 100_000:
            return cls.redact_text(text)
        # Fast skip only pure single-line base64/binary blobs with no secret prefixes.
        if (
            "\n" not in text
            and " " not in text
            and ":" not in text
            and "-" not in text
            and cls._PURE_BASE64_RE.match(text)
            and not cls._FAST_SKIP_BLOCKER_RE.search(text)
        ):
            return text, 0, []
        chunk_size = 90_000
        carry_len = 512
        out_parts: List[str] = []
        total = 0
        all_types: List[str] = []
        carry = ""
        pos = 0
        n = len(text)
        while pos < n:
            end = min(n, pos + chunk_size)
            chunk = carry + text[pos:end]
            if end < n:
                pem_begin = chunk.rfind("-----BEGIN ")
                if pem_begin != -1 and "-----END " not in chunk[pem_begin:]:
                    pem_end_marker = text.find("-----END ", end, min(n, end + 8192))
                    if pem_end_marker != -1:
                        line_end = text.find("-----", pem_end_marker + 9, min(n, pem_end_marker + 64))
                        end = (line_end + 5) if line_end != -1 else min(n, pem_end_marker + 32)
                        chunk = carry + text[pos:end]
            cleaned, cnt, types = cls.redact_text(chunk)
            total += cnt
            for t in types:
                if t not in all_types:
                    all_types.append(t)
            if end < n:
                keep = min(carry_len, len(cleaned))
                pem_open = cleaned.rfind("-----BEGIN ")
                if pem_open != -1 and "-----END " not in cleaned[pem_open:] and len(cleaned) - pem_open <= 4096:
                    keep = len(cleaned) - pem_open
                out_parts.append(cleaned[:-keep] if keep else cleaned)
                carry = cleaned[-keep:] if keep else ""
            else:
                out_parts.append(cleaned)
                carry = ""
            pos = end
        if total == 0:
            return text, 0, []
        return "".join(out_parts), total, all_types

    @classmethod
    def _redact_value(cls, value: Any, depth: int = 0, detected: Optional[List[str]] = None) -> int:
        """Redacts every string inside a message, block list or tool call.

        `redact_messages` used to walk only `content` strings and text blocks,
        so a secret in `tool_calls[].function.arguments` (a shell command, an
        env assignment) reached the provider in clear. Binary carriers inside
        media/image blocks are skipped; large non-binary strings are chunk-scanned.
        `detected`, when given, collects the names of the patterns that matched —
        never the secret values."""
        if depth > 12:
            return 0

        def _note(count: int, types: List[str]) -> None:
            if detected is not None and count > 0:
                for name in types:
                    if name not in detected:
                        detected.append(name)

        if isinstance(value, str):
            _, count, types = cls._redact_string(value)
            _note(count, types)
            return count
        if isinstance(value, list):
            total = 0
            for index, item in enumerate(value):
                if isinstance(item, str):
                    # A list of plain strings (content given as parts) has to be
                    # written back in place; counting a redaction that is then
                    # discarded would report a scrub that never happened.
                    cleaned, count, types = cls._redact_string(item)
                    if count > 0:
                        value[index] = cleaned
                        total += count
                        _note(count, types)
                else:
                    total += cls._redact_value(item, depth + 1, detected)
            return total
        if isinstance(value, dict):
            total = 0
            btype = str(value.get("type") or "").lower()
            is_media_dict = btype in ("image", "image_url", "input_image", "document") or (
                "media_type" in value and value.get("type") == "base64"
            )
            for key, item in value.items():
                if key == "b64_json" or (is_media_dict and key in ("data", "url", "image_url")):
                    continue
                if isinstance(item, str):
                    if key == "arguments" and item.lstrip().startswith(("{", "[")):
                        import json as _json
                        try:
                            parsed_args = _json.loads(item)
                            sub_cnt = cls._redact_value(parsed_args, depth + 1, detected)
                            if sub_cnt > 0:
                                value[key] = _json.dumps(parsed_args, ensure_ascii=False)
                                total += sub_cnt
                            continue
                        except Exception:
                            pass
                    cleaned, count, types = cls._redact_string(item)
                    if count > 0:
                        value[key] = cleaned
                        total += count
                        _note(count, types)
                else:
                    total += cls._redact_value(item, depth + 1, detected)
            return total
        return 0

    @classmethod
    def redact_payload_report(cls, payload: Dict[str, Any]) -> Tuple[int, List[str]]:
        """Redact the payload in place and report what matched.

        Returns (count_redacted, pattern_names). The names tell a real leak
        from a test fixture without ever logging the secret values."""
        if not isinstance(payload, dict):
            return 0, []
        total = 0
        detected: List[str] = []
        for key in ("messages", "system", "tools", "input", "instructions"):
            if key not in payload:
                continue
            val = payload[key]
            if isinstance(val, str):
                cleaned, count, types = cls._redact_string(val)
                if count > 0:
                    payload[key] = cleaned
                    total += count
                    for name in types:
                        if name not in detected:
                            detected.append(name)
            else:
                total += cls._redact_value(val, 0, detected)
        return total, detected

    @classmethod
    def redact_messages(cls, messages: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
        """Recursively scans and redacts chat message payloads in-place.
        Returns (messages, total_redactions)."""
        total = 0
        for msg in messages:
            total += cls._redact_value(msg)
        return messages, total

    @classmethod
    def _is_safe_placeholder(cls, val: str) -> bool:
        """Determines if a fallback value is an innocuous placeholder/mock rather than a real secret."""
        if not val or len(val.strip()) == 0:
            return True
        v = val.strip().lower()
        if v in cls.SAFE_PLACEHOLDERS or cls._SAFE_PH_RE.search(v):
            return True
        # Check all identical characters (e.g. "00000000000000000000000000000000...")
        if len(set(v)) <= 2:
            return True
        return False

    @classmethod
    def _is_secret_var_name(cls, name: str) -> bool:
        """Checks if variable name represents a sensitive credential while ignoring public/non-secret keys."""
        n = name.upper()
        if cls._NON_SECRET_VAR_RE.search(n):
            return False
        return bool(cls._SECRET_VAR_RE.search(n))

    @classmethod
    def check_secret_fallback(cls, code_snippet: str, file_path: str = "") -> Tuple[bool, Optional[str]]:
        """
        Inspects code edits and file writes to detect dangerous hardcoded secrets
        or private key fallbacks in environment variable loading.
        Returns: (is_dangerous, reason_message)
        """
        if not code_snippet or not isinstance(code_snippet, str):
            return False, None

        is_test = bool(file_path and cls._TEST_FILE_RE.search(file_path.replace("\\", "/")))

        # 1. Live provider keys (Stripe, AWS, OpenAI, Anthropic, GitHub, Slack) anywhere
        for pat, err_msg in cls._LIVE_CHECKS:
            if pat.search(code_snippet):
                return True, err_msg
        if re.search(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----", code_snippet):
            if not is_test:
                return True, "Detected raw PEM private key block hardcoded in non-test source code"

        # 1b. Secret-looking public env names: the prefix itself is the leak (skip prose docs).
        is_doc = bool(file_path and file_path.lower().endswith((".md", ".mdx", ".txt", ".rst", ".adoc")))
        for m in (() if is_doc else cls._PUBLIC_ENV_PREFIX_RE.finditer(code_snippet)):
            full_name = m.group(0)
            bare_name = m.group(1)
            if cls._PUBLIC_ENV_SAFE_RE.search(bare_name):
                continue
            if cls._PUBLIC_ENV_SENSITIVE_RE.search(bare_name):
                return True, (
                    f"Client-bundled environment variable '{full_name}' looks like a secret: "
                    "public prefixes (NEXT_PUBLIC_/VITE_/PUBLIC_) are compiled into the browser bundle"
                )

        # 2. Python environment variable fallback patterns: os.environ.get("...", "val") or os.getenv(...) or "val"
        for m in cls._ENV_PY_CALL_RE.finditer(code_snippet):
            var_name = m.group(1)
            fallback_val = m.group(2) if m.group(2) is not None else m.group(3)
            if fallback_val is not None and cls._is_secret_var_name(var_name) and not cls._is_safe_placeholder(fallback_val):
                return True, f"Dangerous hardcoded fallback for sensitive environment variable '{var_name}'"

        # 3. JS/TS: process.env.XYZ_KEY || "val" or process.env["XYZ_KEY"] ?? "val"
        for m in cls._ENV_JS_RE.finditer(code_snippet):
            var_name = m.group(1) or m.group(2) or ""
            fallback_val = m.group(3)
            if cls._is_secret_var_name(var_name) and not cls._is_safe_placeholder(fallback_val):
                return True, f"Dangerous hardcoded fallback for sensitive environment variable 'process.env.{var_name}'"

        # 4. Raw 64-character hexadecimal private key assignments in non-test code
        if not is_test:
            hex_priv_match = cls._HEX_PRIV_RE.search(code_snippet)
            if hex_priv_match:
                val = hex_priv_match.group(1)
                if not cls._is_safe_placeholder(val):
                    return True, "Detected raw 64-character hexadecimal private key assigned in source code"

        return False, None
