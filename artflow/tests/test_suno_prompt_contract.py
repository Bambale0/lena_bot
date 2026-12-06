from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_studio_suno_prompt_limit_and_balance_preflight_are_present():
    parity = (ROOT / "landing/js/generation-parity.js").read_text()
    premium = (ROOT / "landing/js/prototype-premium.js").read_text()

    assert "SIMPLE_SUNO_PROMPT_LIMIT = 500" in parity
    assert "CUSTOM_SUNO_PROMPT_LIMIT = 5000" in parity
    assert "prompt.maxLength = limit" in parity
    assert "validateSunoGeneration(form)" in premium
    assert "musicBalanceShortfall(form)" in premium
    assert "не хватает" in premium.lower()
