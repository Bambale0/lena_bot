from types import SimpleNamespace

from api.miniapp_routes import SunoVoiceOut


def test_voice_view_does_not_disclose_upstream_error():
    voice = SimpleNamespace(
        status="failed", error_msg="KIE raw error from https://api.kie.ai",
    )
    public = SunoVoiceOut.from_voice(voice)
    assert public.error == "Не удалось подготовить голос. Попробуй ещё раз."
    assert "kie" not in public.model_dump_json().lower()
    assert voice.error_msg.startswith("KIE")


def test_voice_view_omits_stale_errors_during_processing():
    voice = SimpleNamespace(status="processing", error_msg="internal")
    assert SunoVoiceOut.from_voice(voice).error is None
