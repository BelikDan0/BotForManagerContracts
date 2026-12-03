import asyncio
import json

import httpx
import pytest
from docx import Document
from openai import AsyncOpenAI
from pydantic import ValidationError
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from src.integrations.company_card import (
    CompanyCardError, CompanyCardExtractor, CompanyDetails, LLMSettings, read_company_card,
)


def settings(**kwargs):
    return LLMSettings(_env_file=None, provider="lmstudio", model="test-model", **kwargs)


@pytest.mark.parametrize("provider,url", [
    ("deepseek", "https://api.deepseek.com"),
    ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/"),
    ("lmstudio", "http://localhost:1234/v1"),
])
def test_provider_defaults(provider, url, monkeypatch):
    for key in ("LLM_BASE_URL", "LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    config = LLMSettings(_env_file=None, provider=provider, model="model-id", api_key="test-token")
    assert config.base_url == url
    assert "test-token" not in repr(config)


def test_environment_configuration(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "custom")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("LLM_MODEL", "other-model")
    monkeypatch.setenv("LLM_API_KEY", "synthetic-key")
    monkeypatch.setenv("LLM_JSON_MODE", "false")
    config = LLMSettings(_env_file=None)
    assert config.model == "other-model"
    assert config.base_url == "https://example.test/v1"
    assert config.json_mode is False


def test_custom_endpoint_and_remote_key_required():
    with pytest.raises(ValidationError):
        LLMSettings(_env_file=None, provider="custom", model="model", api_key="test")
    with pytest.raises(ValidationError):
        LLMSettings(_env_file=None, provider="gemini", model="model", api_key="")


def test_docx_tables_headers_and_limits(tmp_path):
    document = Document()
    document.add_paragraph("Учебная карточка")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "ИНН 7707083893"
    document.sections[0].header.paragraphs[0].text = "Реквизиты"
    path = tmp_path / "card.docx"
    document.save(path)
    text = read_company_card(path, settings())
    assert "ИНН 7707083893" in text and "Реквизиты" in text
    with pytest.raises(CompanyCardError, match="размер"):
        read_company_card(path, settings(max_file_bytes=1))
    with pytest.raises(CompanyCardError, match="много текста"):
        read_company_card(path, settings(max_text_chars=5))


def test_blank_pdf_and_page_limit(tmp_path):
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_blank_page(width=100, height=100)
    path = tmp_path / "scan.pdf"
    writer.write(path)
    with pytest.raises(CompanyCardError, match="OCR"):
        read_company_card(path, settings())
    with pytest.raises(CompanyCardError, match="страниц"):
        read_company_card(path, settings(max_pdf_pages=1))


def test_pdf_text_and_password_protection(tmp_path):
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 10 100 Td (INN 7707083893) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    path = tmp_path / "card.pdf"
    writer.write(path)
    assert "7707083893" in read_company_card(path, settings())
    writer.encrypt("synthetic-password")
    writer.write(path)
    with pytest.raises(CompanyCardError, match="паролем"):
        read_company_card(path, settings())


def test_unsupported_and_damaged_documents(tmp_path):
    with pytest.raises(CompanyCardError, match="DOCX и PDF"):
        read_company_card(tmp_path / "card.exe", settings())
    path = tmp_path / "damaged.docx"
    path.write_bytes(b"synthetic damaged document")
    with pytest.raises(CompanyCardError, match="Не удалось прочитать"):
        read_company_card(path, settings())


def test_identifier_validation_and_normalization():
    details = CompanyDetails(inn="7707 083893", bank_details={"bik": "044 525 225"})
    assert details.inn == "7707083893"
    assert details.bank_details.bik == "044525225"
    for payload in ({"inn": "7707083894"}, {"inn": 7707083893}, {"role": "owner"},
                    {"ogrn": "1234567890123"}, {"bank_details": {"account": "123"}}):
        with pytest.raises(ValidationError):
            CompanyDetails.model_validate(payload)


def test_screenshot_inn_is_valid_but_changed_check_digit_is_not():
    assert CompanyDetails(inn="0012345673").inn == "0012345673"
    with pytest.raises(ValidationError):
        CompanyDetails(inn="0012345674")


@pytest.mark.parametrize("json_mode", [True, False])
@pytest.mark.parametrize("party", ["company", "customer", "contractor"])
def test_api_request_and_parsed_result(json_mode, party):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 0, "model": "test-model",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps({"legal_entity_name": "Учебная компания", "inn": "7707083893"}),
            }}],
        })

    async def run():
        async with CompanyCardExtractor(settings(json_mode=json_mode)) as extractor:
            await extractor.client.close()
            extractor.client = AsyncOpenAI(
                api_key="test", base_url="http://localhost:1234/v1", max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
            )
            details = await extractor.extract_text("Учебная компания, ИНН 7707083893", party=party)
            assert details.inn == "7707083893"

    asyncio.run(run())
    payload = json.loads(requests[0].content)
    assert requests[0].url.path == "/v1/chat/completions"
    assert payload["model"] == "test-model"
    assert ("response_format" in payload) is json_mode
    if party != "company":
        assert ("Заказчик" if party == "customer" else "Исполнитель") in payload["messages"][0]["content"]


@pytest.mark.parametrize("content,finish,status", [
    ("not JSON", "stop", 200),
    ('{"legal_entity_name":"Учебная компания","inn":"7707083894"}', "stop", 200),
    ('{}', "stop", 200),
    ('{}', "length", 200),
    ("secret-document-token", "stop", 401),
])
def test_api_failures_do_not_leak_payload(content, finish, status):
    def handle(request):
        return httpx.Response(status, json={
            "error": {"message": "secret-document-token"},
            "id": "test", "object": "chat.completion", "created": 0, "model": "test",
            "choices": [{"index": 0, "finish_reason": finish,
                         "message": {"role": "assistant", "content": content}}],
        })

    async def run():
        async with CompanyCardExtractor(settings()) as extractor:
            await extractor.client.close()
            extractor.client = AsyncOpenAI(
                api_key="test", max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
            )
            with pytest.raises(CompanyCardError) as error:
                await extractor.extract_text("secret-document-token")
            assert "secret-document-token" not in str(error.value)
            assert error.value.__context__ is None or error.value.__suppress_context__

    asyncio.run(run())


def test_docx_keeps_interleaved_tables_and_party_columns(tmp_path):
    document = Document()
    document.add_paragraph("Преамбула")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Заказчик"
    table.cell(0, 1).text = "Исполнитель"
    table.cell(1, 0).text = "Учебный заказчик, ИНН 0012345673"
    table.cell(1, 1).text = "Учебный исполнитель, ИНН 7707083893"
    document.add_paragraph("Подписи")
    path = tmp_path / "contract.docx"
    document.save(path)
    text = read_company_card(path, settings())
    assert text.index("Преамбула") < text.index("Заказчик | Исполнитель") < text.index("Подписи")
    assert "ИНН 0012345673 | Учебный исполнитель" in text


def test_source_validation_rejects_fabricated_numbers_and_digit_substrings():
    from src.integrations.company_card import validate_source

    details = CompanyDetails(inn="0012345673", bank_details={"bik": "040000001"})
    validate_source(details, "ИНН 001 234 5673; БИК 040000001")
    for text in ("ИНН 0012345673", "ИНН 900123456739; БИК 040000001"):
        with pytest.raises(CompanyCardError, match="не найден"):
            validate_source(details, text)


def test_valid_llm_number_absent_from_source_is_rejected():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    async def run():
        async with CompanyCardExtractor(settings()) as extractor:
            response = SimpleNamespace(choices=[SimpleNamespace(
                finish_reason="stop", message=SimpleNamespace(content=json.dumps({
                    "legal_entity_name": "Учебная компания", "inn": "0012345673",
                })),
            )])
            extractor.client.chat.completions.create = AsyncMock(return_value=response)
            with pytest.raises(CompanyCardError, match="не найден"):
                await extractor.extract_text("Учебная компания, ИНН 7707083893", party="customer")

    asyncio.run(run())


def test_party_instruction_routes_two_party_contract_without_extra_llm_calls():
    requests = []
    source = "Заказчик: Учебный клиент, ИНН 0012345673 | Исполнитель: Учебное агентство, ИНН 7707083893"

    def handle(request):
        prompt = json.loads(request.content)["messages"][0]["content"]
        requests.append(prompt)
        customer = "ТОЛЬКО сторону договора: Заказчик" in prompt
        result = {"legal_entity_name": "Учебный клиент" if customer else "Учебное агентство",
                  "inn": "0012345673" if customer else "7707083893"}
        return httpx.Response(200, json={
            "id": "synthetic", "object": "chat.completion", "created": 0, "model": "test",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(result),
            }}],
        })

    async def run():
        async with CompanyCardExtractor(settings()) as extractor:
            await extractor.client.close()
            extractor.client = AsyncOpenAI(
                api_key="synthetic", max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
            )
            customer = await extractor.extract_text(source, party="customer")
            contractor = await extractor.extract_text(source, party="contractor")
            assert customer.inn == "0012345673"
            assert contractor.inn == "7707083893"

    asyncio.run(run())
    assert len(requests) == 2


@pytest.mark.parametrize("response", [
    '{"legal_entity_name":"Учебная компания","inn":"0012345673"}',
    '```json\n{"legal_entity_name":"Учебная компания","inn":"0012345673"}\n```',
    '{"company":{"legal_entity_name":"Учебная компания","inn":"0012345673"}}',
    '{"details":{"legal_entity_name":"Учебная компания","inn":"0012345673"}}',
])
def test_company_response_format_variants_still_validate(response):
    from src.integrations.company_card import parse_company_response
    assert parse_company_response(response, party="company").inn == "0012345673"


@pytest.mark.parametrize("response", ['null', '{}', '{"inn":null}', '{"company":null}',
                                      '[{"inn":"0012345673"},{"inn":"7707083893"}]'])
def test_ambiguous_card_suggests_party_selection_instead_of_json_error(response):
    from src.integrations.company_card import parse_company_response
    with pytest.raises(CompanyCardError, match="Заказчик.*Исполнитель"):
        parse_company_response(response, party="company")


def test_format_normalization_never_disables_checksum_validation():
    from src.integrations.company_card import parse_company_response
    with pytest.raises(CompanyCardError, match="ИНН"):
        parse_company_response('```json\n{"company":{"legal_entity_name":"Учебная компания","inn":"0012345674"}}\n```', party="company")
    with pytest.raises(CompanyCardError, match="повреждённый JSON"):
        parse_company_response('```json\n{"inn":\n```', party="company")


def test_contract_cannot_be_processed_as_single_card_before_llm_call():
    from unittest.mock import AsyncMock

    async def run():
        async with CompanyCardExtractor(settings()) as extractor:
            extractor.client.chat.completions.create = AsyncMock()
            with pytest.raises(CompanyCardError, match="Договор"):
                await extractor.extract_text(
                    "ДОГОВОР № ТЕСТ\nЗаказчик ИНН 0014000032\nИсполнитель ИНН 0012345673", party="company",
                )
            extractor.client.chat.completions.create.assert_not_awaited()

    asyncio.run(run())
