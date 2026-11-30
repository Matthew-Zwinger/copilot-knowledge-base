import pytest

from kb.redact import REDACTED, is_sensitive_path, mentions_sensitive_file, redact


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


def test_sensitive_paths():
    assert is_sensitive_path(r"C:\repo\vault\secrets\secrets.json")
    assert is_sensitive_path(r"C:\repo\vault\vault.env")
    assert is_sensitive_path(r"C:\repo\.env.local")
    assert is_sensitive_path(r"C:\certs\ca-bundle-corp.pem")
    assert not is_sensitive_path(r"C:\repo\src\secrets_loader.py")
    assert mentions_sensitive_file(r"Get-Content C:\repo\vault\secrets\secrets.json | ConvertFrom-Json")
    assert not mentions_sensitive_file("Get-Content README.md")
