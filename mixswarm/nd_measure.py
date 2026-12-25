from mixswarm.nd_rules import ENDINGS, TOKENS

TEST_OPTION, SAVED_START = "test_", "first_message"


def tokens_problem(tokens: dict) -> str | None:
    whole = all(isinstance(tokens.get(key), int) for key in TOKENS)
    return None if whole else "a token count is absent"


def tokens_fit(tokens: dict) -> bool:
    assert tokens_problem(tokens) is None
    return 0 <= tokens["cached_tokens"] <= tokens["input_tokens"] and tokens["output_tokens"] >= 0


def run_problem(
    options: dict, failed_seats: list, seat: dict, verdict: dict | None, asks_a_model: bool
) -> str | None:
    if verdict is None:
        return "no eval.json"
    if verdict.get("error") is not None:
        return "the grader has an error"
    if failed_seats:
        return "the seat failed"
    if any(key.startswith(TEST_OPTION) for key in options):
        return "a test option is on"
    if SAVED_START in options:
        return "the chat starts from a saved reply"
    if seat["ending"] not in ENDINGS:
        return f"the chat ended as {seat['ending']}"
    if (seat.get("models_seen") or [seat["model"]]) != [seat["model"]]:
        return "the service answered with another model"
    if verdict.get("agent_patch_applied") is not True:
        return "the grader could not apply the patch"
    return tokens_problem(seat["tokens"]) if asks_a_model else None
