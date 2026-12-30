from __future__ import annotations

# GraphQL logins are bare slugs without the REST "[bot]" suffix, so records carry the author type. This list
# only covers records saved before the type was collected.
BOT_LOGINS = frozenset({"github-actions", "dependabot", "renovate", "copilot-pull-request-reviewer"})


def is_bot(login: str | None, author_is_bot: bool | None = None) -> bool:
    if author_is_bot:
        return True
    if not login:
        return False
    lowered = login.lower()
    return lowered.endswith("[bot]") or lowered in BOT_LOGINS
