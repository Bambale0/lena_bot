import json

from core.bridge_config import load_bridge_config
from core.config import Settings


def test_dedicated_bridge_file_only_affects_read_link_settings(tmp_path):
    p=tmp_path/"bridge.json"
    cfg={"enabled":True,"all_max":True,"subjects":[],"keys":{"test":"synthetic-hmac-secret-not-production-123"}}
    p.write_text(json.dumps(cfg))
    p.chmod(0o600)
    config=load_bridge_config(str(p))
    assert config.enabled and config.all_max and config.subjects==()
    assert "synthetic-hmac" not in repr(config)
    settings=Settings(_env_file=None, BOT_TOKEN="synthetic-bot-token", COMET_API_KEY="synthetic-comet", ENV="development",
                      APIX_INTERNAL_BRIDGE_CONFIG_FILE=str(p))
    assert settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_INTERNAL_LINK_ALL_MAX_ENABLED
    assert settings.BOT_TOKEN=="synthetic-bot-token"
    assert set(settings.APIX_INTERNAL_MAX_KEYS)=={"test"}
    p.unlink()
    off=Settings(_env_file=None, BOT_TOKEN="synthetic-bot-token", COMET_API_KEY="synthetic-comet", ENV="development",
                 APIX_INTERNAL_BRIDGE_CONFIG_FILE=str(p), APIX_INTERNAL_LINK_ENABLED=True)
    assert not off.APIX_INTERNAL_LINK_ENABLED and not off.APIX_INTERNAL_MAX_KEYS


def test_dedicated_bridge_file_fails_closed_on_extra_keys_or_permissions(tmp_path):
    p=tmp_path/"bridge.json"
    cfg={"enabled":True,"all_max":True,"subjects":[],"keys":{"test":"synthetic-hmac-secret-not-production-123"}}
    p.write_text(json.dumps({**cfg,"BOT_TOKEN":"do not override"}))
    p.chmod(0o600)
    assert load_bridge_config(str(p)) is None
    p.write_text(json.dumps(cfg))
    p.chmod(0o644)
    assert load_bridge_config(str(p)) is None
    p.chmod(0o600)
    link=tmp_path/"alias.json"
    link.symlink_to(p)
    assert load_bridge_config(str(link)) is None
