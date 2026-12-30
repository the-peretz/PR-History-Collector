import pytest

from collector.bots import is_bot


@pytest.mark.parametrize(
    "login",
    [
        # Bare GraphQL login names
        "github-actions",
        "dependabot",
        "renovate",
        "copilot-pull-request-reviewer",
        # Mixed-case bare GraphQL login names
        "GitHub-Actions",
        "DEPENDABOT",
        "Renovate",
        "Copilot-Pull-Request-Reviewer",
        # REST login names with [bot] suffix (including mixed case)
        "automation[bot]",
        "github-actions[bot]",
        "dependabot[BOT]",
        "Renovate[Bot]",
        "custom-ci[bOt]",
    ],
)
def test_bot_logins_are_classified_as_bots(login: str):
    assert is_bot(login)


@pytest.mark.parametrize(
    "login",
    [
        # Human lookalike usernames containing bot keywords
        "renovate-guide",
        "dependabot-fan",
        "github-actions-helper",
        "my-copilot-pull-request-reviewer",
        "copilot-pull-request-reviewer-2",
        # Substrings and non-suffix occurrences of [bot]
        "bot",
        "not-a-[bot]-user",
        "[bot]prefix",
        # Regular human login and empty/missing values
        "example-user",
        "",
        "   ",
        None,
    ],
)
def test_human_lookalike_and_empty_logins_are_not_bots(login: str | None):
    assert not is_bot(login)


def test_recorded_author_type_marks_an_unlisted_login_as_a_bot():
    assert is_bot("example-reviewer-app", True)
    assert not is_bot("example-reviewer-app", False)
    # Records saved before the type was collected have no flag.
    assert is_bot("dependabot", None)
