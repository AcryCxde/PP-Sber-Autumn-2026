"""The configured research gateway is an external boundary; no real calls here."""

import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.config import Settings
from backend.product_research import ApprovedPublicQuery, ResearchError, collect_research
from backend.product_research_gateway import ResearchGateway
from backend.tests.test_history_api import make_app


ORIGIN = 'https://research.example.org'
PAGE = 'https://publisher.example.org/pricing'
QUERY = ApprovedPublicQuery(key='pricing', version=1, public_query='Published generic pricing')


def settings(catalog=None) -> Settings:
    return Settings(
        _env_file=None, product_research_enabled=True,
        product_research_gateway_origin=ORIGIN, product_research_gateway_token='fixture-token',
        product_research_public_queries=catalog or {},
    )


def test_configuration_reports_gateway_without_network_and_parses_catalog(tmp_path, monkeypatch):
    project = uuid4()
    monkeypatch.setenv('PRODUCT_RESEARCH_ENABLED', 'true')
    monkeypatch.setenv('PRODUCT_RESEARCH_GATEWAY_ORIGIN', ORIGIN)
    monkeypatch.setenv('PRODUCT_RESEARCH_GATEWAY_TOKEN', 'fixture-token')
    monkeypatch.setenv('PRODUCT_RESEARCH_PUBLIC_QUERIES', json.dumps({str(project): [QUERY.model_dump()]}))
    app = make_app(tmp_path)
    with TestClient(app) as client:
        data = client.get('/api/v2/capabilities').json()
    assert data['research'] == {'search': 'configured', 'read': 'configured'}
    assert app.state.product_research_queries[str(project)] == (QUERY,)
    assert 'fixture-token' not in str(app.state.settings)
    assert ORIGIN not in str(data) and QUERY.public_query not in str(data)


@pytest.mark.parametrize('bad', ['http://research.example.org', 'https://user@research.example.org',
                                 ORIGIN + '/path', ORIGIN + '?q=secret', 'https://127.0.0.1'])
def test_gateway_origin_rejects_noncanonical_configuration(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, product_research_gateway_origin=bad)


async def test_gateway_reads_only_issued_references_and_never_uses_search_text():
    seen = []

    def serve(request):
        assert request.url.host == 'research.example.org'
        assert request.headers['Authorization'] == 'Bearer fixture-token'
        payload = json.loads(request.content)
        seen.append((request.url.path, payload))
        if request.url.path == '/search':
            return httpx.Response(200, json={'hits': [{'reference': 'provider-id', 'url': PAGE}]})
        return httpx.Response(200, json={'url': PAGE, 'title': 'Published pricing', 'excerpt': '120 units per year.'})

    gateway = ResearchGateway(settings().product_research_gateway_origin,
                              settings().product_research_gateway_token, transport=httpx.MockTransport(serve))
    with pytest.raises(ResearchError, match='access_denied'):
        await gateway.read(PAGE, max_bytes=100)
    assert not seen
    result = await collect_research(policy='public_allowed', enabled=True, adapter=gateway, queries=(QUERY,),
                                    attempt_id='attempt', stage_id='facilitation')
    assert seen == [('/search', {'query': QUERY.public_query, 'limit': 3}),
                    ('/read', {'reference': 'provider-id', 'maxBytes': 16000})]
    assert result.sources[0].excerpt == '120 units per year.'
    assert 'provider-id' not in result.model_dump_json()
    previous_calls = list(seen)
    denied = await collect_research(policy='materials_only', enabled=True, adapter=gateway, queries=(QUERY,),
                                    attempt_id='closed', stage_id='facilitation')
    assert not denied.sources and seen == previous_calls


@pytest.mark.parametrize('response,reason', [
    (httpx.Response(307, headers={'Location': 'https://other.example.org/leak'}), 'access_denied'),
    (httpx.Response(403), 'access_denied'),
    (httpx.Response(500), 'provider_error'),
    (httpx.Response(200, json={'hits': [{'reference': 'a', 'url': PAGE, 'snippet': 'untrusted'}]}), 'provider_error'),
    (httpx.Response(200, content=b'x' * 50_000), 'provider_error'),
])
async def test_gateway_fails_closed_without_following_redirects(response, reason):
    calls = []

    def serve(request):
        calls.append(request.url.host)
        return response

    configuration = settings()
    gateway = ResearchGateway(configuration.product_research_gateway_origin,
                              configuration.product_research_gateway_token, transport=httpx.MockTransport(serve))
    with pytest.raises(ResearchError, match=reason):
        await gateway.search(QUERY.public_query, limit=1)
    assert calls == ['research.example.org']
