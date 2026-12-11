"""Production dependency wiring for SPEC-05 sensitive-data redaction."""

from types import SimpleNamespace

from src.modules.mod_chat import module as chat_module


def test_interpret_and_respond_wires_sensitive_data_filter(monkeypatch):
    settings = SimpleNamespace(
        assistant_name="Botleta", llm_timeout_seconds=15, domain_classifier_timeout_seconds=3
    )
    monkeypatch.setattr(chat_module, "get_settings", lambda: settings)
    monkeypatch.setattr(chat_module, "ConversationPostgresAdapter", lambda _: object())
    monkeypatch.setattr(chat_module, "MessagePostgresAdapter", lambda _: object())
    monkeypatch.setattr(chat_module, "SqlAlchemyUnitOfWork", lambda _: object())
    monkeypatch.setattr(chat_module, "provide_llm_provider", lambda _: object())
    monkeypatch.setattr(chat_module, "provide_domain_classifier", lambda _: None)
    monkeypatch.setattr(chat_module, "provide_tool_executor", lambda _: object())
    monkeypatch.setattr(chat_module, "provide_attachment_service", lambda _: object())

    use_case = chat_module.build_interpret_and_respond(object())

    assert use_case._sanitize("mi contraseña es Secreta123!") == "mi contraseña es [contraseña oculta]!"
    assert use_case._classifier_timeout == 3
    assert use_case._timeout == 15
