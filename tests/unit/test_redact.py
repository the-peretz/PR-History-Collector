import time

import pytest

from collector.redact import PLACEHOLDER, redact


def test_redacts_aws_key():
    text = "key = AKIA" "IOSFODNN7EXAMPLE done"
    out, n = redact(text)
    assert "AKIA" "IOSFODNN7EXAMPLE" not in out
    assert "***REDACTED***" in out
    assert n == 1


def test_redacts_github_token_and_private_key():
    text = (
        "token ghp_" "abcdefghijklmnopqrstuvwxyz0123456789\n"
        "-----BE" "GIN RSA PRIVATE KEY-----\nXXX\n-----END RSA PRIVATE KEY-----"
    )
    out, n = redact(text)
    assert "ghp_" not in out
    assert "BEGIN RSA PRIVATE KEY" not in out
    assert n == 2


def test_clean_text_unchanged():
    text = "def add(a, b):\n    return a + b\n"
    out, n = redact(text)
    assert out == text
    assert n == 0


def test_redacts_slack_token():
    text = "slack token xoxb-" "1234567890-abcdefghijklmnop is here"
    out, n = redact(text)
    assert "xoxb-" "1234567890-abcdefghijklmnop" not in out
    assert "***REDACTED***" in out
    assert n == 1


def test_redacts_password_and_secret_assignments():
    text = "password=hunter2supersecret and secret=topsecretvalue123"
    out, n = redact(text)
    assert "hunter2supersecret" not in out
    assert "topsecretvalue123" not in out
    assert n == 2


def test_redacts_github_fine_grained_pat():
    text = "token = github_" "pat_11ABCDEFG0123456789012345678_xyz"
    out, n = redact(text)
    assert "github_" "pat_11ABCDEFG0123456789012345678_xyz" not in out
    assert "***REDACTED***" in out
    assert n == 1


def test_redacts_aws_temporary_key():
    text = "key = ASIA" "IOSFODNN7EXAMPLE done"
    out, n = redact(text)
    assert "ASIA" "IOSFODNN7EXAMPLE" not in out
    assert "***REDACTED***" in out
    assert n == 1


def test_redacts_google_api_key():
    text = "key = AIza" "SyDummyKeyXXXXXXXXXXXXXXXXXXXXXXXXX"
    out, n = redact(text)
    assert "AIza" "SyDummyKeyXXXXXXXXXXXXXXXXXXXXXXXXX" not in out
    assert "***REDACTED***" in out
    assert n == 1


def test_redacts_stripe_live_key():
    text = "key = sk_" "live_AbCdEfGhIjKlMnOpQrStUvWx"
    out, n = redact(text)
    assert "sk_" "live_AbCdEfGhIjKlMnOpQrStUvWx" not in out
    assert "***REDACTED***" in out
    assert n == 1


def test_redacts_jwt():
    text = "auth = eyJ" "hbGciOiJub25lIn0.eyJ0ZXN0IjoidHJ1ZSJ9.FAKESIGNATUREFORTESTINGONLY"
    out, n = redact(text)
    assert "eyJ" "hbGciOiJub25lIn0" not in out
    assert "***REDACTED***" in out
    assert n == 1


def test_redacts_url_credentials():
    text = "url = https://admin:s3cr3t@db.example.com/mydb"
    out, n = redact(text)
    assert "admin:s3cr3t" not in out
    assert "***REDACTED***" in out
    assert n == 1


def test_clean_url_unaffected():
    text = "url = https://example.com/path"
    out, n = redact(text)
    assert out == text
    assert n == 0


def test_redacts_broadened_assignment():
    text = "token: Bearer abc123xyz and api_key='mysecretapikey'"
    out, n = redact(text)
    assert "abc123xyz" not in out
    assert "mysecretapikey" not in out
    assert n == 2


def test_redacts_authorization_header():
    text = "Authorization: Bearer eyJ" "hbGciOiJub25lIn0"
    out, n = redact(text)
    assert "eyJ" "hbGciOiJub25lIn0" not in out
    assert "***REDACTED***" in out


SAMPLE_KEY = "wJal" "rXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"

CASES = [
    (f"aws_secret_access_key = {SAMPLE_KEY}", "aws_secret_access_key = ***REDACTED***", 1),
    (f"AWS_SECRET_ACCESS_KEY: {SAMPLE_KEY}", "AWS_SECRET_ACCESS_KEY: ***REDACTED***", 1),
    ('SECRET_KEY = "django-insecure-abc123def456"', 'SECRET_KEY = "***REDACTED***"', 1),
    ("private_key: MIIE" "vQIBADANBgkqhkiG9w0BAQEFAASC", "private_key: ***REDACTED***", 1),
    ("https://hooks.slack.com/" "services/T00000000/B00000000/XXXXXXXXXXXXXXXXXXXXXXXX", "https://***REDACTED***", 1),
    ('password="hunter2.secret"', 'password="***REDACTED***"', 1),
    ("postgres://user:p@ss@host/db", "postgres://***REDACTED***@host/db", 1),
    ('"client_secret": "abcd1234' 'efgh5678"', '"client_secret": "***REDACTED***"', 1),
    ("DB_PASSWORD=hunter2.secret", "DB_PASSWORD=***REDACTED***", 1),
    ("x-api-key: 01234567" "89abcdef", "x-api-key: ***REDACTED***", 1),
    ("key: sk-ant-" "api03-AbCdEfGhIjKlMnOpQrStUv", "key: ***REDACTED***", 1),
    ("Authorization: Bearer eyJ" "hbGciOiJub25lIn0", "Authorization: Bearer ***REDACTED***", 1),
    (
        "token: Bearer abc123xyz and api_key='mysecretapikey'",
        "token: Bearer ***REDACTED*** and api_key='***REDACTED***'",
        2,
    ),
    ("token = get_token()", "token = get_token()", 0),
    ("def check(password: str):", "def check(password: str):", 0),
    ("self.token = config.token_value", "self.token = config.token_value", 0),
    ('password = os.environ["DB_PASSWORD"]', 'password = ***REDACTED***"DB_PASSWORD"]', 1),
    ("secret: ${{ secrets.API_KEY }}", "secret: ***REDACTED*** secrets.API_KEY }}", 1),
    ("GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}", "GITHUB_TOKEN: ***REDACTED*** secrets.GITHUB_TOKEN }}", 1),
    ("api_key: <your-api-key>", "api_key: ***REDACTED***", 1),
    ("if token == expected_token_value:", "if token == expected_token_value:", 0),
]


HEADER_AND_PASSWORD_CASES = [
    ('{"Authorization": "Bearer abc123def456ghi789"}', '{"Authorization": "Bearer ***REDACTED***"}', 1),
    (
        "headers = {'Authorization': 'Basic dXNlcjpwYXNzd29yZA=='}",
        "headers = {'Authorization': 'Basic ***REDACTED***'}",
        1,
    ),
    ('"bearer": "abc123def456ghi789"', '"bearer": "***REDACTED***"', 1),
    (
        "headers['Authorization'] = 'token ghp_" "xxxxxxxxxxxxxxxxxxxx'",
        "headers['Authorization'] = 'token ***REDACTED***'",
        1,
    ),
    ("headers['Authorization'] = 'Bearer abc123def456ghi789'", "headers['Authorization'] = 'Bearer ***REDACTED***'", 1),
    ("redis://:s3cr3tpass@host:6379", "redis://***REDACTED***@host:6379", 1),
    ("REDIS_URL=redis://:prodpass@cache:6379", "REDIS_URL=redis://***REDACTED***@cache:6379", 1),
    ("Authorization: Bearer ghp_" "abcdefghijklmnopqrstuvwxyz0123456789", "Authorization: Bearer ***REDACTED***", 1),
    ('token="Bearer ghp_' 'abcdefghijklmnopqrstuvwxyz0123456789"', 'token="Bearer ***REDACTED***"', 1),
    ("https://user:ghp_" "abcdefghijklmnopqrstuvwxyz0123456789@host/x", "https://user:***REDACTED***@host/x", 1),
    (
        "Authorization: Bearer eyJ" "hbGciOiJub25lIn0.eyJ0ZXN0IjoidHJ1ZSJ9.FAKESIGNATUREFORTESTINGONLY",
        "Authorization: Bearer ***REDACTED***",
        1,
    ),
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "Authorization: Basic ***REDACTED***", 1),
    ('password="it\'s-a-secret-with-apostrophe"', 'password="***REDACTED***"', 1),
    ("password='say \"hi\" secret1234'", "password='***REDACTED***'", 1),
    ("password=hunter2", "password=***REDACTED***", 1),
    ("password: Pa55w0r", "password: ***REDACTED***", 1),
    ("SMTP_PASSWORD=Summer.Breeze", "SMTP_PASSWORD=***REDACTED***", 1),
    ("password=abc.def.ghi", "password=***REDACTED***", 1),
    ("password=abc(123)xyz99", "password=***REDACTED***", 1),
    ("password=p@ss[word]123", "password=***REDACTED***", 1),
    ("password=s3cr3tvalue<", "password=***REDACTED***", 1),
    ('token = os.environ.get("X")', 'token = os.environ.get("X")', 0),
    ("token = self.token", "token = self.token", 0),
    ("password = config.password", "password = config.password", 0),
]


_AK = "AKIA" "IOSFODNN7EXAMPLE"
_SK = "wJal" "rXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"
_GH = "ghp_" "abcdefghijklmnopqrstuvwxyz0123456789"
ASSIGNMENT_CASES = [
    (f"api_key={_AK}&secret={_SK}", "api_key=***REDACTED***", 2),
    (f"https://x/y?access_token={_GH}&client_secret=s3cr3tvalue", "https://x/y?access_token=***REDACTED***", 2),
    (f"token={_GH},password=hunter2", "token=***REDACTED***", 2),
    (f"?token={_GH}&password=hunter2", "?token=***REDACTED***", 2),
    (f"GITHUB_TOKEN={_GH},DB_PASSWORD=hunter2", "GITHUB_TOKEN=***REDACTED***", 2),
    (f"password=hunter2,token={_GH}", "password=***REDACTED***", 2),
    (f'secret="{_SK} {_AK}"', 'secret="***REDACTED***"', 2),
    (f'password="hunter2 {_GH}"', 'password="***REDACTED***"', 2),
    (f"password=mysecret_{_GH}", "password=***REDACTED***", 2),
    (f"aws_secret={_SK}:{_AK}", "aws_secret=***REDACTED***", 2),
    (f'"secrets": "{_AK} {_SK}"', '"secrets": "***REDACTED***"', 2),
    (f"credentials={_AK}:{_SK}", "credentials=***REDACTED***", 2),
    (f"token={_GH}-tail", "token=***REDACTED***", 2),
    (f"https://user:{_GH}@host/x", "https://user:***REDACTED***@host/x", 1),
    ("'password' => 'hunter2'", "'password' => '***REDACTED***'", 1),
    (':password => "hunter2"', ':password => "***REDACTED***"', 1),
    ("'Authorization' => 'Bearer abc123def456ghi789'", "'Authorization' => 'Bearer ***REDACTED***'", 1),
    ("password=>hunter2", "password=>***REDACTED***", 1),
    ("token => abc123", "token => ***REDACTED***", 1),
    ("x=eyJ" "hbGciOiJub25lIn0.eyJ0ZXN0IjoidHJ1ZSJ9.FAKESIGNATUREFORTESTINGONLY", "x=***REDACTED***", 1),
    ("secret_key = b'hunter2xyz'", "secret_key = b'***REDACTED***'", 1),
    ('password=b"hunter2"', 'password=b"***REDACTED***"', 1),
    ('password=f"hunter2"', 'password=f"***REDACTED***"', 1),
    ("password=r'hunter2'", "password=r'***REDACTED***'", 1),
    ('password=u"hunter2"', 'password=u"***REDACTED***"', 1),
    ('password=rb"hunter2"', 'password=rb"***REDACTED***"', 1),
    ("app.secret_key = b'supersecretkey'", "app.secret_key = b'***REDACTED***'", 1),
    ("SECRET_KEY = b'_5#y2L\"F4Q8z'", "SECRET_KEY = b'***REDACTED***'", 1),
    ("password=None", "password=None", 0),
    ("token: null", "token: null", 0),
    ("token = true,", "token = true,", 0),
    ("password = undefined", "password = undefined", 0),
    ("password: str,", "password: str,", 0),
    ("password: Optional[str] = None", "password: Optional[str] = None", 0),
    ("token: int)", "token: int)", 0),
    ("password: str = field(default='')", "password: str = field(default='')", 0),
    ("password='hunter2", "password='***REDACTED***", 1),
    ("password=b'hunter2", "password=b'***REDACTED***", 1),
    ('token: "abc123' 'def456ghi', 'token: "***REDACTED***', 1),
    ("password=b'", "password=b'", 0),
    ("password: strx", "password: ***REDACTED***", 1),
    ("password=Nonexistent9", "password=***REDACTED***", 1),
    ("password=Optional[hunter2abc]", "password=***REDACTED***", 1),
]


_JWT = "eyJ" "hbGciOiJub25lIn0.eyJ0ZXN0IjoidHJ1ZSJ9.FAKESIGNATUREFORTESTINGONLY"
JWT_CASES = [
    (f"token%3D{_JWT}", "token%3D***REDACTED***", 1),
    (f"x%20{_JWT}", "x%20***REDACTED***", 1),
    (f"_{_JWT}", "_***REDACTED***", 1),
    (f"x{_JWT}", "x***REDACTED***", 1),
    (_JWT, "***REDACTED***", 1),
    ("eyJ" f"hbGciOiJub25lIn0.{'a' * 2000}.FAKESIGNATUREFORTESTINGONLY", "***REDACTED***", 1),
]


QUOTE_CASES = [
    ("password=\"hunter2 and 'quoted'", 'password="***REDACTED***', 1),
    ('password=\'hunter2 and "quoted"', "password='***REDACTED***", 1),
    ("password=\"abc'def", 'password="***REDACTED***', 1),
    ('password="abc def, token="xyz"', 'password="***REDACTED***', 1),
    ('password="hunter2"', 'password="***REDACTED***"', 1),
    ("password='hunter2'", "password='***REDACTED***'", 1),
    ('password="", token="abc123' 'def456"', 'password="", token="***REDACTED***"', 1),
    ('password="a=b"', 'password="***REDACTED***"', 1),
    ('password="it\'s-a-secret-with-apostrophe"', 'password="***REDACTED***"', 1),
    ("password='hunter2' and token=abc123" "def456", "password='***REDACTED***' and token=***REDACTED***", 2),
    ('password="x" and token="abc123' 'def456"', 'password="***REDACTED***" and token="***REDACTED***"', 2),
    ("password='it's-a-secret'", "password='***REDACTED***", 2),
]


@pytest.mark.parametrize(
    "text,expected,count", CASES + HEADER_AND_PASSWORD_CASES + ASSIGNMENT_CASES + JWT_CASES + QUOTE_CASES
)
def test_redact_table(text, expected, count):
    assert redact(text) == (expected, count)


SCALING_MAX_RATIO = 6
SCALING_FLOOR_S = 0.02
ABSOLUTE_CEILING_S = 20.0


def _shape(prefix: str, unit: str, count: int, suffix: str) -> str:
    return prefix + unit * count + suffix


def _timed(blob: str) -> float:
    # Compare CPU work across input sizes so scheduling delays cannot inflate the ratio.
    wall_start = time.perf_counter()
    cpu_start = time.thread_time()
    redact(blob)
    cpu_elapsed = time.thread_time() - cpu_start
    elapsed = time.perf_counter() - wall_start
    assert elapsed < ABSOLUTE_CEILING_S, f"redact took {elapsed:.1f}s on {len(blob)} chars"
    return cpu_elapsed


def _assert_scales_linearly(prefix: str, unit: str, count: int, suffix: str) -> None:
    small = _shape(prefix, unit, count // 4, suffix)
    big = _shape(prefix, unit, count, suffix)
    # a busy machine can skew one measurement, so only fail when every round is over the limit
    for _ in range(3):
        best_small = best_big = float("inf")
        for _ in range(3):
            best_small = min(best_small, _timed(small))
            best_big = min(best_big, _timed(big))
        if best_big <= SCALING_MAX_RATIO * max(best_small, SCALING_FLOOR_S):
            return
    pytest.fail(f"CPU time for 4x input was {best_big:.3f}s, 1x input was {best_small:.3f}s (length {len(big)})")


@pytest.mark.parametrize(
    "prefix,unit,count,suffix",
    [
        pytest.param("", "a-", 200_000, "", id="a-dash-400KB"),
        pytest.param("", "x", 1_000_000, "", id="x-run-1MB"),
        pytest.param("", "password=", 50_000, "", id="password-eq-450KB"),
        pytest.param("", "http-", 100_000, "", id="http-dash-500KB"),
    ],
)
def test_redact_linear_on_pathological_input(prefix, unit, count, suffix):
    _assert_scales_linearly(prefix, unit, count, suffix)


TIMING_BLOBS = [
    pytest.param("", "password=", 50_000, "(", id="password-eq-then-paren-450KB"),
    pytest.param("password=", "x", 450_000, "", id="password-eq-then-run-450KB"),
    pytest.param("", "a_", 225_000, "", id="a-underscore-450KB"),
    pytest.param("", "a-", 225_000, "token=", id="a-dash-then-token-450KB"),
    pytest.param("", "a&token=x", 3_000, "[", id="query-token-then-bracket-27KB"),
    pytest.param("", "A_B_C_", 16_667, "", id="A_B_C-words-100KB"),
    pytest.param("", "password-", 50_000, "", id="password-dash-450KB"),
    pytest.param("", "password_", 50_000, "", id="password-underscore-450KB"),
    pytest.param("", "eyJ", 150_000, "", id="jwt-eyJ-repeated-450KB"),
    pytest.param("", "eyJ.", 112_500, "", id="jwt-eyJ-dot-repeated-450KB"),
    pytest.param("", "eyJ-", 112_500, "", id="jwt-eyJ-dash-repeated-450KB"),
    pytest.param('password="', "a", 450_000, "'", id="mismatch-dq-run-then-sq-450KB"),
    pytest.param("password=b'", "x", 450_000, '"', id="mismatch-prefixed-sq-run-then-dq-450KB"),
    pytest.param('password="', "a", 450_000, "", id="unclosed-dq-run-eol-450KB"),
    pytest.param('password="', "a ", 225_000, "", id="unclosed-dq-spaces-450KB"),
    pytest.param("", 'password="', 56_250, "", id="many-dq-starts-450KB"),
    pytest.param("", 'password="x" ', 37_500, "", id="many-closed-pairs-450KB"),
    pytest.param("", "password='", 50_000, "", id="unclosed-single-quote-450KB"),
    pytest.param("", "password=b'x ", 32_000, "", id="unclosed-prefixed-quote-spaces-450KB"),
    pytest.param("", 'token: "x ', 45_000, "", id="unclosed-double-quote-spaces-450KB"),
    pytest.param("", '\\"', 225_000, "", id="escaped-quote-repeated-450KB"),
    pytest.param('password=\\"', "a", 450_000, "", id="escaped-opener-run-eol-450KB"),
    pytest.param("", '\\\\"', 150_000, "", id="alternating-double-backslash-quote-450KB"),
    pytest.param("password=", "\\", 450_000, "", id="keyword-then-backslash-run-450KB"),
    pytest.param("password=", "\\", 450_000, '"x"', id="keyword-then-backslash-run-then-quote-450KB"),
    pytest.param("", 'password=\\"x\\" ', 30_000, "", id="many-escaped-pairs-450KB"),
    pytest.param("", 'password=\\"x\\"', 40_000, "", id="many-escaped-pairs-no-space-450KB"),
    pytest.param("", 'password=\\"', 45_000, "", id="many-escaped-openers-450KB"),
    pytest.param("", 'token="a\\" ', 45_000, "", id="many-plain-openers-with-escaped-inner-quote-450KB"),
    pytest.param('"password": "a', '\\"', 225_000, "", id="plain-opener-with-escaped-quotes-run-450KB"),
]


@pytest.mark.parametrize("prefix,unit,count,suffix", TIMING_BLOBS)
def test_redact_timing_on_hostile_inputs(prefix, unit, count, suffix):
    _assert_scales_linearly(prefix, unit, count, suffix)


def _best_of_two(blob: str) -> float:
    return min(_timed(blob), _timed(blob))


def test_redact_mismatched_quote_scales_linearly():
    t1 = _best_of_two('password="' + "a" * 25_000 + "'")
    t2 = _best_of_two('password="' + "a" * 50_000 + "'")
    t4 = _best_of_two('password="' + "a" * 100_000 + "'")
    assert t2 < 3 * t1 + 0.05
    assert t4 < 3 * t2 + 0.05


def test_redact_jwt_scales_linearly():
    t1 = _best_of_two("eyJ" * 12_500)
    t2 = _best_of_two("eyJ" * 25_000)
    t4 = _best_of_two("eyJ" * 50_000)
    assert t2 < 3 * t1 + 0.05
    assert t4 < 3 * t2 + 0.05


_JWT_HEADER = "eyJ" "hbGciOiJSUzI1NiJ9"
_JWT_CONTEXTS = [
    "<JWT>",
    "log: got <JWT> from idp",
    '{"jwt": "<JWT>"}',
    "cookie: session=<JWT>",
    "https://idp.example/cb?assertion=<JWT>&state=1",
    "JWT=<JWT>",
    "x-auth: <JWT>",
    "token%3D<JWT>",
    "x<JWT>",
]


def _long_jwt(segment_len: int) -> str:
    return f"{_JWT_HEADER}.eyJ{'p' * segment_len}.FAKESIGNATUREFORTESTINGONLY"


@pytest.mark.parametrize("template", _JWT_CONTEXTS)
@pytest.mark.parametrize("segment_len", [5_000, 12_000])
def test_redact_long_jwt_in_every_context(template, segment_len):
    jwt = _long_jwt(segment_len)
    expected = template.replace("<JWT>", PLACEHOLDER)
    assert redact(template.replace("<JWT>", jwt)) == (expected, 1)


def test_redact_x5c_sized_jwt_header():
    jwt = "eyJ" + "h" * 7_000 + ".eyJ0ZXN0IjoidHJ1ZSJ9.FAKESIGNATUREFORTESTINGONLY"
    assert redact(f"Authorization-log: {jwt}") == (f"Authorization-log: {PLACEHOLDER}", 1)
    assert redact(f'{{"x5c": "{jwt}"}}') == (f'{{"x5c": "{PLACEHOLDER}"}}', 1)
    assert redact(f"log: got {jwt} from idp") == (f"log: got {PLACEHOLDER} from idp", 1)


PEM_CASES = [
    ("-----BE" "GIN PRIVATE KEY-----\nMIIE\n", PLACEHOLDER, 1),
    (
        "a\n-----BE" "GIN RSA PRIVATE KEY-----\nK1\n-----END RSA PRIVATE KEY-----\nb\n"
        "-----BE" "GIN PRIVATE KEY-----\nK2\n-----END PRIVATE KEY-----\nc",
        f"a\n{PLACEHOLDER}\nb\n{PLACEHOLDER}\nc",
        2,
    ),
    (
        "-----BE" "GIN RSA PRIVATE KEY-----\nK\n-----END RSA PRIVATE KEY-----\nx\n-----BE" "GIN PRIVATE KEY-----\nK2",
        f"{PLACEHOLDER}\nx\n{PLACEHOLDER}",
        2,
    ),
    (
        "-----BE" "GIN A PRIVATE KEY-----\n-----BE" "GIN B PRIVATE KEY-----\nK\n-----END B PRIVATE KEY-----",
        PLACEHOLDER,
        1,
    ),
]


@pytest.mark.parametrize("text,expected,count", PEM_CASES)
def test_redact_pem_rule(text, expected, count):
    assert redact(text) == (expected, count)


DOTTED_AND_PEM_BLOBS = [
    pytest.param("", "eyJ", 160_000, "", id="jwt-eyJ-480KB"),
    pytest.param("", "eyJ.", 120_000, "", id="jwt-eyJ-dot-480KB"),
    pytest.param("", "a.", 240_000, "", id="dotted-a-480KB"),
    pytest.param("", "a", 450_000, ".b", id="long-segment-then-dot-450KB"),
    pytest.param("", "a.b ", 112_500, "", id="dotted-words-450KB"),
    pytest.param("", "-----BE" "GIN RSA PRIVATE KEY-----", 13_000, "", id="pem-begin-no-end-400KB"),
    pytest.param(
        "",
        "-----BE" "GIN RSA PRIVATE KEY-----\n" + "A" * 60 + "\n-----END RSA PRIVATE KEY-----\n",
        3_300,
        "",
        id="pem-keys-with-end-400KB",
    ),
]


@pytest.mark.parametrize("prefix,unit,count,suffix", DOTTED_AND_PEM_BLOBS)
def test_redact_timing_on_dotted_and_pem_inputs(prefix, unit, count, suffix):
    _assert_scales_linearly(prefix, unit, count, suffix)


def test_redact_dotted_jwt_scales_linearly():
    t1 = _best_of_two("eyJ." * 30_000)
    t2 = _best_of_two("eyJ." * 60_000)
    t4 = _best_of_two("eyJ." * 120_000)
    assert t2 < 3 * t1 + 0.05
    assert t4 < 3 * t2 + 0.05


def test_redact_dotted_words_scale_linearly():
    t1 = _best_of_two("a." * 60_000)
    t2 = _best_of_two("a." * 120_000)
    t4 = _best_of_two("a." * 240_000)
    assert t2 < 3 * t1 + 0.05
    assert t4 < 3 * t2 + 0.05


def test_redact_pem_begin_no_end_scales_linearly():
    t1 = _best_of_two("-----BE" "GIN RSA PRIVATE KEY-----" * 3_250)
    t2 = _best_of_two("-----BE" "GIN RSA PRIVATE KEY-----" * 6_500)
    t4 = _best_of_two("-----BE" "GIN RSA PRIVATE KEY-----" * 13_000)
    assert t2 < 3 * t1 + 0.05
    assert t4 < 3 * t2 + 0.05


@pytest.mark.parametrize(
    "text,expected,count",
    [
        ("from pkg.mod.func import x", "from pkg.mod.func import x", 0),
        ("eyJa.b", "eyJa.b", 0),
        ("see config.eyJ.txt", "see config.eyJ.txt", 0),
    ],
)
def test_redact_dotted_non_jwt_unchanged(text, expected, count):
    assert redact(text) == (expected, count)


ESCAPED_QUOTE_CASES = [
    ('"{\\"password\\": \\"hunter2SECRET\\"}"', '"{\\"password\\": \\"***REDACTED***\\"}"'),
    ('body = "{\\"api_key\\":\\"k3ySECRET\\"}"', 'body = "{\\"api_key\\":\\"***REDACTED***\\"}"'),
    ('export DB_PASSWORD=\\"hunter2SECRET\\"', 'export DB_PASSWORD=\\"***REDACTED***\\"'),
    ('token=\\"abcSECRET\\"', 'token=\\"***REDACTED***\\"'),
    ("secret=\\'abcSECRET\\'", "secret=\\'***REDACTED***\\'"),
    ("'password': \\'hunter2SECRET\\'", "'password': \\'***REDACTED***\\'"),
    ('\\"api_key\\": \\"k3ySECRET\\"', '\\"api_key\\": \\"***REDACTED***\\"'),
    ('{\\"Authorization\\": \\"Bearer abc123def456\\"}', '{\\"Authorization\\": \\"Bearer ***REDACTED***\\"}'),
    ('"args": "--token=\\"abcSECRET\\""', '"args": "--token=\\"***REDACTED***\\""'),
    ('password=\\"hunter2SECRET\\" more text', 'password=\\"***REDACTED***\\" more text'),
    (
        '"{\\\\\\"password\\\\\\": \\\\\\"hunter2SECRET\\\\\\"}"',
        '"{\\\\\\"password\\\\\\": \\\\\\"***REDACTED***\\\\\\"}"',
    ),
]


@pytest.mark.parametrize("text,expected", ESCAPED_QUOTE_CASES)
def test_redacts_value_inside_escaped_quotes(text, expected):
    out, n = redact(text)
    assert "SECRET" not in out and "abc123def456" not in out
    assert (out, n) == (expected, 1)


@pytest.mark.parametrize(
    "text,expected",
    [
        ('password="hunter2' 'SECRET" and more', 'password="***REDACTED***" and more'),
        ("password='hunter2" "SECRET' and more", "password='***REDACTED***' and more"),
        ('{"password": "hunter2' 'SECRET"}', '{"password": "***REDACTED***"}'),
        ("{'Authorization': 'Bearer abc123def456'}", "{'Authorization': 'Bearer ***REDACTED***'}"),
    ],
)
def test_unescaped_quotes_still_redact_value_only(text, expected):
    assert redact(text) == (expected, 1)


@pytest.mark.parametrize(
    "text",
    [
        'password=\\"\\"',
        'token=\\"\\" more',
        'password=\\"***REDACTED***\\"',
    ],
)
def test_empty_or_already_redacted_escaped_value_is_left_alone(text):
    assert redact(text) == (text, 0)


@pytest.mark.parametrize(
    "text,expected",
    [
        ('password="va\\" lueSECRETtail"', 'password="***REDACTED***"'),
        ('{"password": "va\\"lueSECRETtail"}', '{"password": "***REDACTED***"}'),
        ("token='va\\' lueSECRETtail'", "token='***REDACTED***'"),
    ],
)
def test_escaped_inner_quote_does_not_leak_the_tail(text, expected):
    out, n = redact(text)
    assert "lueSECRETtail" not in out and "lue" not in out
    assert (out, n) == (expected, 1)


def test_quoted_json_document_holding_an_escaped_password_is_redacted_to_end_of_line():
    out, n = redact('secret = "{\\"password\\": \\"hunter2SECRET\\"}"')
    assert (out, n) == ('secret = "***REDACTED***', 2)


def test_unterminated_escaped_opener_redacts_to_end_of_line():
    out, n = redact('x = \\"{\\"password\\": \\"hunter2SECRET\nnext line')
    assert "hunter2SECRET" not in out
    assert out.endswith("\nnext line")
    assert n >= 1


@pytest.mark.parametrize("backslashes", [1, 2, 3, 9, 20])
def test_any_number_of_backslashes_before_the_quote_redacts_the_value(backslashes):
    bs = "\\" * backslashes
    out, n = redact(f'password={bs}"hunter2SECRET{bs}"')
    assert "hunter2SECRET" not in out
    assert n == 1


INNER_QUOTE_CASES = [
    ("password = 'it''sSECRET'", "password = '***REDACTED***'", 1),
    ("password = 'a''b''c'", "password = '***REDACTED***'", 1),
    ('password = "a""bSECRET"', 'password = "***REDACTED***"', 1),
    (r'"{\"password\": \"ab\\\" cdSECRET\"}"', r'"{\"password\": \"***REDACTED***\"}"', 1),
    (r'"password": "xSECRET\"ySECRET2"', '"password": "***REDACTED***"', 1),
    (
        r'\\\"password\\\": \\\"abSECRET\" cd\\" eSECRET\\\"',
        r"\\\"password\\\": \\\"***REDACTED***\\\"",
        1,
    ),
    (
        "password='a''b', token='ghp_" "abcdefghijklmnopqrstuvwxyz0123456789'",
        "password='***REDACTED***', token='***REDACTED***'",
        2,
    ),
    ("password='a\"b'", "password='***REDACTED***'", 1),
]


@pytest.mark.parametrize("text,expected,count", INNER_QUOTE_CASES)
def test_inner_quotes_do_not_end_the_value(text, expected, count):
    out, n = redact(text)
    assert "SECRET" not in out and "abcdef" not in out
    assert (out, n) == (expected, count)


@pytest.mark.parametrize("text", ["password=''", "password = ''''", 'password=""', "password='' and more"])
def test_empty_or_only_quote_values_are_left_alone(text):
    assert redact(text) == (text, 0)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("password='ab''cdSECRET", "password='***REDACTED***"),
        (r'password="abSECRET\" more', 'password="***REDACTED***'),
        (r"\"password\": \"abSECRET\\\" cd", r"\"password\": \"***REDACTED***"),
    ],
)
def test_unterminated_value_redacts_to_end_of_line(text, expected):
    out, n = redact(text + "\nnext line")
    assert (out, n) == (expected + "\nnext line", 1)


@pytest.mark.parametrize(
    "prefix,unit,count,suffix",
    [
        pytest.param("", "''", 225_000, "", id="doubled-single-quote-repeated-450KB"),
        pytest.param("password='", "''", 225_000, "", id="sq-opener-doubled-quotes-no-closer-450KB"),
        pytest.param('password="', '\\"', 225_000, "", id="dq-opener-escaped-quotes-no-closer-450KB"),
        pytest.param('password=\\"', '\\\\\\"', 112_500, "", id="escaped-opener-triple-escaped-quotes-450KB"),
        pytest.param("", '\\\\\\"', 112_500, "", id="triple-escaped-quote-repeated-450KB"),
        pytest.param("password='", "a''", 150_000, "", id="sq-opener-doubled-after-letters-450KB"),
        pytest.param("", "password='a''", 35_000, "", id="many-doubled-quote-values-450KB"),
        pytest.param("", 'password="a\\\\" ', 30_000, "", id="many-even-run-quotes-450KB"),
    ],
)
def test_redact_timing_on_closer_scan_shapes(prefix, unit, count, suffix):
    _assert_scales_linearly(prefix, unit, count, suffix)


_ESC = r'"k7\"SECRETone"'

SAME_LINE_CASES = [
    (
        r'{"token_type": "Bearer", "password": "k7\"SECRETone"}',
        '{"token_type": "***REDACTED***", "password": "***REDACTED***"}',
        2,
    ),
    (
        r'{"password": "k7\"SECRETone", "secret": "m2\"SECRETtwo"}',
        '{"password": "***REDACTED***", "secret": "***REDACTED***"}',
        2,
    ),
    ("password='a''SECRETone', secret='b''SECRETtwo'", "password='***REDACTED***', secret='***REDACTED***'", 2),
    (
        f"password={_ESC} token='c''SECRETtwo' secret={_ESC}",
        "password=\"***REDACTED***\" token='***REDACTED***' secret=\"***REDACTED***\"",
        3,
    ),
    (
        r"""token='d\'SECRETone', password="e""SECRETtwo" """,
        """token='***REDACTED***', password="***REDACTED***" """,
        2,
    ),
    (f'password="" secret={_ESC}', 'password="" secret="***REDACTED***"', 1),
    (
        r'{\"token_type\": \"Bearer\", \"password\": \"k7\\\"SECRETone\"}',
        r'{\"token_type\": \"***REDACTED***\", \"password\": \"***REDACTED***\"}',
        2,
    ),
    # Quoted and unquoted values mixed without spaces.
    (
        f"password={_ESC},token=abc123,secret={_ESC}",
        'password="***REDACTED***",token=***REDACTED***"***REDACTED***"',
        3,
    ),
    # An unterminated or nested value later on the line still takes the rest of that line only.
    (
        f"password={_ESC} secret='SECRETtwo and more\ntoken={_ESC} x",
        "password=\"***REDACTED***\" secret='***REDACTED***\ntoken=\"***REDACTED***\" x",
        3,
    ),
]


@pytest.mark.parametrize("text,expected,count", SAME_LINE_CASES)
def test_redaction_continues_after_a_quoted_value_on_the_same_line(text, expected, count):
    out, n = redact(text)
    assert "SECRET" not in out
    assert (out, n) == (expected, count)
    assert redact(out) == (out, 0)


@pytest.mark.parametrize(
    "text",
    [
        'password="a" secret="b password:\nSECRETnext',
        r'password="a" secret="x\"y, api_key" = SECRETafter',
    ],
)
def test_later_quoted_value_keeps_redaction_of_what_follows_it(text):
    out, _ = redact(text)
    assert "SECRET" not in out
    assert redact(out) == (out, 0)


@pytest.mark.parametrize(
    "prefix,unit,count,suffix",
    [
        pytest.param("", 'password="a\\"b" ', 28_000, "", id="many-escaped-inner-quote-values-450KB"),
        pytest.param("", "password='a''b' ", 28_000, "", id="many-doubled-quote-values-one-line-450KB"),
        pytest.param("", 'password="" ', 37_500, "", id="many-empty-values-450KB"),
        pytest.param("", 'password="a\\"b"\n', 28_000, "", id="many-escaped-inner-quote-lines-450KB"),
        pytest.param('password="a" ' * 10_000, 'password=\\"', 25_000, "", id="closed-values-then-openers-430KB"),
        pytest.param("", 'password="" password=\\\\"x ', 16_000, "", id="empty-values-and-openers-450KB"),
    ],
)
def test_redact_timing_on_many_values_per_line(prefix, unit, count, suffix):
    _assert_scales_linearly(prefix, unit, count, suffix)
