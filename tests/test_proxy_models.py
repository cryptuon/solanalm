import pytest

from core.nodes.proxy.node import ProxyNode, load_proxy_models


def write_config(path, text):
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_load_proxy_models_from_file(tmp_path):
    config = write_config(
        tmp_path / "models.yaml",
        """
my-gpt:
  provider: openai
  model: gpt-5-mini
  api_key_env: OPENAI_API_KEY
  endpoint: https://api.openai.com/v1/chat/completions
  cost_per_token: 0.00001
my-claude:
  provider: anthropic
  model: claude-sonnet-4-5
  api_key_env: ANTHROPIC_API_KEY
  endpoint: https://api.anthropic.com/v1/messages
  cost_per_token: 0.000003
""",
    )

    models = load_proxy_models(config)

    assert set(models) == {"my-gpt", "my-claude"}
    assert models["my-gpt"]["provider"] == "openai"
    assert models["my-gpt"]["model"] == "gpt-5-mini"
    assert models["my-claude"]["endpoint"] == "https://api.anthropic.com/v1/messages"


def test_unknown_provider_fails(tmp_path):
    config = write_config(
        tmp_path / "models.yaml",
        """
bad-model:
  provider: cohere
  model: command-r
  api_key_env: COHERE_API_KEY
  endpoint: https://api.cohere.com/v2/chat
  cost_per_token: 0.000001
""",
    )

    with pytest.raises(ValueError, match="unknown provider 'cohere'"):
        load_proxy_models(config)


def test_missing_required_key_fails(tmp_path):
    config = write_config(
        tmp_path / "models.yaml",
        """
broken-model:
  provider: openai
  model: gpt-5-mini
  api_key_env: OPENAI_API_KEY
""",
    )

    with pytest.raises(ValueError, match="missing required keys: endpoint, cost_per_token"):
        load_proxy_models(config)


def test_proxy_node_uses_configured_models(tmp_path, monkeypatch):
    config = write_config(
        tmp_path / "models.yaml",
        """
my-gpt:
  provider: openai
  model: gpt-5-mini
  api_key_env: OPENAI_API_KEY
  endpoint: https://api.openai.com/v1/chat/completions
  cost_per_token: 0.00001
""",
    )
    monkeypatch.setenv("PROXY_MODELS_FILE", config)

    node = ProxyNode(
        node_id="proxy-1",
        wallet_address="proxy-wallet",
        gateway_url="http://gateway.invalid",
    )

    assert set(node.api_configs) == {"my-gpt"}
    assert node.api_configs["my-gpt"]["model"] == "gpt-5-mini"
