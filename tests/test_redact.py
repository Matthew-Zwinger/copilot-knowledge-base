import pytest

from kb.redact import REDACTED, is_sensitive_path, mentions_sensitive_file, redact, redact_json


@pytest.mark.parametrize(
    "text",
    [
        'password = "hunter2hunter2"',
        '"ApiKey": "0123456789abcdef0123456789abcdef"',
        "client_secret=s3cr3tValue123",
        "Authorization: Bearer abcdefghijklmnop.qrstuvwxyz",
        "token: ghp_" + "a" * 36,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "VAULT_TOKEN hvs.CAESIabcdefghijklmnopqrstuvwxyz",
        "DefaultEndpointsProtocol=https;AccountName=x;AccountKey=abc123==;EndpointSuffix=core.windows.net",
        "postgresql://kb:supersecret@db:5432/copilot_kb",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----",
    ],
)
def test_redacts_secrets(text):
    out = redact(text)
    assert REDACTED in out
    for secret in ("hunter2hunter2", "0123456789abcdef", "s3cr3tValue123", "supersecret", "MIIE", "abc123=="):
        assert secret not in out


@pytest.mark.parametrize(
    "text",
    [
        "token = get_token()",
        "password = os.environ['DB_PASSWORD']",
        "api_key: ${DATADOG_API_KEY}",
        "secret = settings.vault_secret",
        "def refresh_token(self): pass",
    ],
)
def test_leaves_code_alone(text):
    assert redact(text) == text


# Synthetic, random-looking values (not real credentials).
_FAKE_B64 = "Qm9vVhk3ZXJ0Zz5aW8pLm2Nb7Tq1XyR4uIoPaSdFgH0="


@pytest.mark.parametrize(
    "text",
    [
        '"REDIS_AUTH": "' + _FAKE_B64 + '"',
        "export DD_APP_KEY=" + _FAKE_B64,
        "key copied from portal: " + _FAKE_B64,
        "x-auth=" + _FAKE_B64,
    ],
)
def test_redacts_keyless_and_auth_values(text):
    out = redact(text)
    assert _FAKE_B64[:20] not in out
    assert REDACTED in out


def test_redacts_hook_token_path():
    out = redact("http://127.0.0.1:8765/hook/AbCdEfGhIjKlMnOpQrStUvWx/postToolUse")
    assert out == "http://127.0.0.1:8765/hook/" + REDACTED + "/postToolUse"


@pytest.mark.parametrize(
    "text",
    [
        "commit 1c51683a9f2e4b7d8c0e5f6a7b8c9d0e1f2a3b4c",
        "id 6140cb0c-3f1e-4c2a-9b8d-7e6f5a4b3c2d",
        "pod bots-web-automation-agent-844db4dc94-pr274",
        "class TestAgentCallbackRouterIntegration2",
        '"OKTA_AUDIENCE": "auth://chrobinson.example"',
        "- Auth: `start` uses OAuth unless -NoAuth",
        r"C:\Temp\copilot-tool-result-call_VzdSogv3fQqcE2qUzDPGfxAbc12.txt",
        "src/kb/copilot-knowledge-base/Documents/Workspace/x1Y2",
    ],
)
def test_entropy_fallback_spares_identifiers(text):
    assert redact(text) == text


def test_sensitive_paths():
    assert is_sensitive_path(r"C:\repo\vault\secrets\secrets.json")
    assert is_sensitive_path(r"C:\repo\vault\vault.env")
    assert is_sensitive_path(r"C:\repo\.env.local")
    assert is_sensitive_path(r"C:\certs\ca-bundle-corp.pem")
    assert not is_sensitive_path(r"C:\repo\src\secrets_loader.py")
    assert mentions_sensitive_file(r"Get-Content C:\repo\vault\secrets\secrets.json | ConvertFrom-Json")
    assert not mentions_sensitive_file("Get-Content README.md")


@pytest.mark.parametrize(
    "secret",
    [
        "sk-proj-Ab3dE9fGh1Jk2Lm3No4Pq5Rs6Tu7",
        "sk_" + "live_4eC39HqLyjWDarjtT1zdp7dc",  # split so push protection doesn't flag the fixture
        "password=envHunter2Secret",
        "password=Pa55(word12",
        'password: "correct horse battery"',
        "myprefix_Ab3dE9fGh1Jk2Lm3No4Pq5Rs6Tu7Vw8Xy9Zz0Aa1Bb",
        'password="hunter2\'Zz9Qq8Ww"',
        "password='a\"Zz9Qq8Ww'",
    ],
)
def test_provider_keys_and_odd_passwords_are_redacted(secret):
    out = redact(secret)
    assert "Ab3dE9" not in out and "4eC39" not in out and "Hunter2" not in out
    assert "Pa55" not in out and "correct horse" not in out


@pytest.mark.parametrize("text", ['password=os.environ["X"]', "token = get_token()", "api_key=self.key_value", "x=1"])
def test_code_like_values_survive(text):
    assert redact(text) == text


def test_json_values_under_secret_keys_are_redacted():
    out = redact_json({"password": "hunter2hunter2", "n": {"client_secret": "abcdef12"}, "ok": "fine"})
    assert out == {"password": "[REDACTED]", "n": {"client_secret": "[REDACTED]"}, "ok": "fine"}
