"""Client for an operator-approved HTTPS search/read gateway.

Only this configured origin receives requests. The gateway must enforce public
address/redirect policy when it reads a publisher and must return real page text.
A publisher URL is never a request target of the backend.
"""

from collections import OrderedDict
from typing import Literal
from uuid import uuid4

import httpx
from pydantic import Field, SecretStr, ValidationError

from backend.product_research import ReadPage, ResearchError, SearchHit, StrictValue


MAX_RESPONSE_BYTES = 48_000
MAX_REFERENCES = 512


class SearchResponse(StrictValue):
    hits: list[SearchHit] = Field(max_length=3)


class ResearchGateway:
    egress_authorized = True

    def __init__(
        self, origin: str, token: SecretStr, *, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._origin = origin
        self._token = token
        self._transport = transport
        # One-use local tokens ensure /read is fed only an issued provider reference.
        self._references: OrderedDict[str, SearchHit] = OrderedDict()

    async def _post(self, path: Literal['/search', '/read'], payload: dict[str, str | int]) -> bytes:
        headers = {'Authorization': f'Bearer {self._token.get_secret_value()}', 'Accept-Encoding': 'identity'}
        try:
            async with httpx.AsyncClient(
                base_url=self._origin, headers=headers, transport=self._transport,
                follow_redirects=False, trust_env=False,
            ) as client, client.stream('POST', path, json=payload) as response:
                if response.status_code in {401, 403} or response.is_redirect:
                    raise ResearchError('access_denied')
                if response.status_code != 200 or response.headers.get('Content-Encoding', 'identity') != 'identity':
                    raise ResearchError('provider_error')
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=4096):
                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ResearchError('provider_error')
                    body.extend(chunk)
                return bytes(body)
        except (httpx.NetworkError, httpx.TimeoutException) as error:
            raise ResearchError('network_error') from error
        except httpx.RequestError as error:
            raise ResearchError('provider_error') from error

    async def search(self, public_query: str, *, limit: int) -> list[SearchHit]:
        if not 1 <= limit <= 3:
            raise ResearchError('access_denied')
        payload = await self._post('/search', {'query': public_query, 'limit': limit})
        try:
            response = SearchResponse.model_validate_json(payload)
        except ValidationError as error:
            raise ResearchError('provider_error') from error
        if len(response.hits) > limit:
            raise ResearchError('provider_error')
        hits: list[SearchHit] = []
        for hit in response.hits:
            token = uuid4().hex
            self._references[token] = hit
            if len(self._references) > MAX_REFERENCES:
                self._references.popitem(last=False)
            hits.append(SearchHit(reference=token, url=hit.url))
        return hits

    async def read(self, source_ref: str, *, max_bytes: int) -> ReadPage:
        hit = self._references.pop(source_ref, None)
        if hit is None or not 1 <= max_bytes <= 16_000:
            raise ResearchError('access_denied')
        payload = await self._post('/read', {'reference': hit.reference, 'maxBytes': max_bytes})
        try:
            page = ReadPage.model_validate_json(payload)
        except ValidationError as error:
            raise ResearchError('provider_error') from error
        if page.url != hit.url:
            raise ResearchError('access_denied')
        if len(page.excerpt.encode('utf-8')) > max_bytes:
            raise ResearchError('provider_error')
        return page
