from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from steakscout.config import DEFAULT_LLM_MODEL, Config
from steakscout.crawl import crawl
from steakscout.extract import extract
from steakscout.llm import (
    AmbiguousClassification,
    LlmHttpResponse,
    LlmRequest,
    LlmTriage,
    ambiguous_classification_prompt,
    llm_cache_path,
    name_plausibility_prompt,
    prompt_hash,
    review_summary_prompt,
    workers_ai_url,
)
from steakscout.models import (
    AppCategory,
    CrawlResult,
    EvidenceStatus,
    Venue,
)
from steakscout.overture import discover
from steakscout.render import visible_text
from steakscout.state import read_venues, write_venues
from tests.test_discover import GLOBAL_BBOX, _base_row, _write_overture_rows

HOME = "https://www.taylorslakeshotel.com.au/"


def _envelope(response: object) -> dict:
    return {"success": True, "result": {"response": response}}


def _fixture_key(prompt: str, model: str = DEFAULT_LLM_MODEL) -> str:
    return f"{model}:{prompt_hash(prompt)}"


def _write_llm_fixture(workspace: Path, responses: dict) -> Path:
    path = workspace / "fixtures" / "llm" / "responses.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(responses), encoding="utf-8")
    return path


class _FakeTransport:
    is_live = True

    def __init__(
        self,
        responses: list[object] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.requests: list[LlmRequest] = []
        self._responses = list(responses or [])
        self._error = error

    def run(self, request: LlmRequest) -> LlmHttpResponse:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        response = self._responses.pop(0) if self._responses else _envelope({})
        if isinstance(response, LlmHttpResponse):
            return response
        return LlmHttpResponse(status=200, body=response)


def _configured_config(tmp_path: Path, **kwargs) -> Config:
    return Config(
        root=tmp_path,
        llm_account_id="account-123",
        llm_api_token="test-token",
        **kwargs,
    )


def test_llm_skips_when_unconfigured_or_tokenless_without_error(tmp_path: Path) -> None:
    for config in (
        Config(root=tmp_path),
        Config(root=tmp_path, llm_account_id="account-123"),
        Config(root=tmp_path, llm_api_token="test-token"),
    ):
        transport = _FakeTransport([_envelope({
            "classification": "steak_night",
            "confidence": 0.9,
            "reason": "ok",
        })])
        client = LlmTriage(
            config, offline=False, transport=transport, env={}
        )
        assert client.enabled is False
        assert client.classify_ambiguous_text("Steak night Tuesday") is None
        assert client.assess_name_plausibility("Corner Kitchen") is None
        assert client.summarise_review(name="Corner Kitchen") is None
        assert transport.requests == []
        assert not config.llm_cache_dir.exists()


def test_llm_offline_fixture_still_requires_credentials(tmp_path: Path) -> None:
    config = Config(root=tmp_path)
    prompt = ambiguous_classification_prompt("Steak night Tuesday")
    _write_llm_fixture(
        tmp_path,
        {
            _fixture_key(prompt): {
                "response": {
                    "classification": "steak_night",
                    "confidence": 0.9,
                    "reason": "fixture",
                }
            }
        },
    )
    client = LlmTriage(config, offline=True, env={})
    assert client.classify_ambiguous_text("Steak night Tuesday") is None
    assert client.calls_made == 0


def test_llm_uses_workers_ai_endpoint_and_validates_json_mode_response(
    tmp_path: Path,
) -> None:
    config = _configured_config(tmp_path)
    response = {
        "classification": "steak_night",
        "confidence": 0.88,
        "reason": "weekday steak offer",
    }
    transport = _FakeTransport([_envelope(json.dumps(response))])
    client = LlmTriage(config, offline=False, transport=transport, env={})

    result = client.classify_ambiguous_text(
        "Steak night every Tuesday", url=HOME, context="Home"
    )

    assert isinstance(result, AmbiguousClassification)
    assert result.classification == "steak_night"
    assert result.confidence == 0.88
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request.url == workers_ai_url(
        config.llm_base_url, "account-123", config.llm_model
    )
    assert request.headers["Authorization"] == "Bearer test-token"
    assert request.timeout_seconds == config.llm_timeout_seconds
    assert request.body["response_format"]["type"] == "json_schema"
    assert request.body["messages"][0]["content"] == (
        ambiguous_classification_prompt(
            "Steak night every Tuesday", url=HOME, context="Home"
        )
    )
    assert client.stats["calls"] == 1
    assert client.stats["cache_hits"] == 0


def test_llm_caches_by_prompt_hash_and_model_and_refresh_invalidates(
    tmp_path: Path,
) -> None:
    config = _configured_config(tmp_path, llm_model="model-a")
    prompt = ambiguous_classification_prompt("Classification prompt")
    cache_path = llm_cache_path(
        config, model="model-a", prompt_hash_value=prompt_hash(prompt)
    )
    first_transport = _FakeTransport(
        [
            _envelope(
                {
                    "classification": "uncertain",
                    "confidence": 0.4,
                    "reason": "first",
                }
            ),
            _envelope(
                {
                    "classification": "steak_night",
                    "confidence": 0.9,
                    "reason": "second",
                }
            ),
        ]
    )
    first = LlmTriage(
        config, offline=False, transport=first_transport, env={}
    )
    assert (
        first.classify_ambiguous_text("Classification prompt").reason == "first"
    )
    assert cache_path.exists()

    cached = first.classify_ambiguous_text("Classification prompt")
    assert cached is not None and cached.reason == "first"
    assert len(first_transport.requests) == 1
    assert first.stats["cache_hits"] == 1

    # A different model has its own cache key and calls the endpoint again.
    other_config = _configured_config(tmp_path, llm_model="model-b")
    other_transport = _FakeTransport(
        [
            _envelope(
                {
                    "classification": "steak_general",
                    "confidence": 0.7,
                    "reason": "other model",
                }
            )
        ]
    )
    other = LlmTriage(
        other_config, offline=False, transport=other_transport, env={}
    )
    other_result = other.classify_ambiguous_text("Classification prompt")
    assert other_result is not None
    assert other_result.classification == "steak_general"
    assert len(other_transport.requests) == 1
    assert llm_cache_path(
        other_config, model="model-b", prompt_hash_value=prompt_hash(prompt)
    ).exists()
    assert len(first_transport.requests) == 1

    refreshed = LlmTriage(
        config,
        offline=False,
        refresh_llm=True,
        transport=first_transport,
        env={},
    )
    refreshed_result = refreshed.classify_ambiguous_text("Classification prompt")
    assert refreshed_result is not None and refreshed_result.reason == "second"
    assert len(first_transport.requests) == 2


def test_llm_rejects_invalid_or_authoritative_extra_fields_and_degrades(
    tmp_path: Path,
) -> None:
    config = _configured_config(tmp_path)
    invalid_payloads = [
        {"success": True, "result": {"response": "not json"}},
        _envelope({"classification": "maybe", "confidence": 0.5, "reason": "x"}),
        _envelope(
            {
                "classification": "steak_night",
                "confidence": 0.9,
                "reason": "tries to set facts",
                "days": ["wed"],
                "price_aud": 1.0,
                "cut": "rump",
            }
        ),
        _envelope({"classification": "steak_night", "confidence": 2.0, "reason": "x"}),
    ]
    transport = _FakeTransport(invalid_payloads)
    client = LlmTriage(config, offline=False, transport=transport, env={})
    for _ in invalid_payloads:
        assert client.classify_ambiguous_text("Ambiguous text") is None
    assert client.stats["failures"] == len(invalid_payloads)
    assert not config.llm_cache_dir.exists()


def test_llm_enforces_hard_per_run_cap_and_cache_hits_are_free(
    tmp_path: Path,
) -> None:
    config = _configured_config(tmp_path, llm_max_calls=1)
    transport = _FakeTransport(
        [
            _envelope(
                {
                    "classification": "steak_general",
                    "confidence": 0.8,
                    "reason": "ok",
                }
            )
        ]
    )
    client = LlmTriage(config, offline=False, transport=transport, env={})
    first = client.classify_ambiguous_text("First ambiguous prompt")
    assert first is not None
    assert client.calls_made == 1
    cached = client.classify_ambiguous_text("First ambiguous prompt")
    assert cached is not None
    assert client.calls_made == 1
    assert client.cache_hits == 1

    second = client.classify_ambiguous_text("Second ambiguous prompt")
    assert second is None
    assert client.calls_made == 1
    assert client.cap_hits == 1
    assert len(transport.requests) == 1


def test_llm_upstream_failure_and_timeout_fall_back_to_rules_only(
    tmp_path: Path,
) -> None:
    config = _configured_config(tmp_path)
    timeout_transport = _FakeTransport(error=TimeoutError("timed out"))
    timeout_client = LlmTriage(
        config, offline=False, transport=timeout_transport, env={}
    )
    assert timeout_client.classify_ambiguous_text("Ambiguous text") is None
    assert timeout_client.stats["failures"] == 1

    error_transport = _FakeTransport(
        [LlmHttpResponse(status=500, body={"success": False})]
    )
    error_client = LlmTriage(
        config, offline=False, transport=error_transport, env={}
    )
    assert error_client.classify_ambiguous_text("Ambiguous text") is None
    assert error_client.stats["failures"] == 1
    assert not config.llm_cache_dir.exists()


def test_llm_credentials_can_come_from_environment(tmp_path: Path) -> None:
    config = Config(root=tmp_path)
    transport = _FakeTransport(
        [
            _envelope(
                {
                    "classification": "uncertain",
                    "confidence": 0.2,
                    "reason": "env",
                }
            )
        ]
    )
    client = LlmTriage(
        config,
        offline=False,
        transport=transport,
        env={
            "CLOUDFLARE_ACCOUNT_ID": "env-account",
            "CLOUDFLARE_AI_TOKEN": "env-token",
        },
    )
    assert client.enabled is True
    assert client.classify_ambiguous_text("Ambiguous text") is not None
    assert transport.requests[0].url == workers_ai_url(
        config.llm_base_url, "env-account", config.llm_model
    )


def _ambiguous_workspace(
    workspace: Path,
    *,
    llm_response: dict | None = None,
    config_kwargs: dict | None = None,
) -> tuple[Config, dict]:
    home_html = (
        "<html><head><title>Home</title></head><body>"
        "<h1>Steak Night</h1><p>Ask our team for details.</p>"
        "</body></html>"
    )
    rendered_html = (
        "<html><body><p>Every Tuesday night, 250g rump steak with chips "
        "for $25.</p></body></html>"
    )
    http_dir = workspace / "fixtures" / "http"
    http_dir.mkdir(parents=True, exist_ok=True)
    (http_dir / "home.html").write_text(home_html, encoding="utf-8")
    (http_dir / "responses.json").write_text(
        json.dumps(
            {
                f"{HOME}robots.txt": {
                    "status": 200,
                    "headers": {"content-type": "text/plain"},
                    "body": "User-agent: *\nAllow: /\n",
                },
                HOME: {
                    "status": 200,
                    "headers": {"content-type": "text/html; charset=utf-8"},
                    "body_file": "home.html",
                },
            }
        ),
        encoding="utf-8",
    )
    render_dir = workspace / "fixtures" / "render"
    render_dir.mkdir(parents=True, exist_ok=True)
    (render_dir / "responses.json").write_text(
        json.dumps({HOME: {"status": 200, "html": rendered_html}}),
        encoding="utf-8",
    )
    prompt = ambiguous_classification_prompt(
        visible_text(home_html), url=HOME, context="Home"
    )
    fixtures: dict = {}
    if llm_response is not None:
        fixtures[_fixture_key(prompt)] = {"response": llm_response}
        _write_llm_fixture(workspace, fixtures)

    config = Config(
        root=workspace,
        min_domain_delay_seconds=0.0,
        llm_account_id="account-123",
        llm_api_token="test-token",
        **(config_kwargs or {}),
    )
    venue = Venue(
        id="01J8Z6Q2M3N4P5R6S7T8V9W0A1",
        overture_id="ov-1",
        fingerprint="taylors-lakes-hotel|taylors-lakes|3038",
        name="Taylors Lakes Hotel",
        category=AppCategory.PUB,
        lat=-37.7017638,
        lon=144.7986194,
        suburb="Taylors Lakes",
        postcode="3038",
        state="VIC",
        website=HOME,
        first_seen_at=date(2026, 12, 21),
    )
    write_venues(config, [venue])
    config.plan_queue_path.parent.mkdir(parents=True, exist_ok=True)
    config.plan_queue_path.write_text(
        json.dumps({"as_of": "2026-12-21", "venue_ids": [venue.id]}),
        encoding="utf-8",
    )
    return config, {"prompt": prompt, "fixtures": fixtures}


def test_crawl_uses_cached_llm_triage_and_refresh_llm_invalidates(
    workspace: Path,
) -> None:
    config, info = _ambiguous_workspace(
        workspace,
        llm_response={
            "classification": "not_steak",
            "confidence": 0.95,
            "reason": "generic promotion",
        },
    )

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = next(iter(read_venues(config).values()))
    assert venue.crawl_result == CrawlResult.COMPLETE
    assert venue.llm_classification == "not_steak"
    # Confident not_steak triage avoided the expensive browser escalation.
    assert not config.render_cache_dir.exists()
    assert list(config.llm_cache_dir.rglob("*.json"))

    # Refresh with a different recorded answer: cached first, then invalidated.
    _write_llm_fixture(
        workspace,
        {
            _fixture_key(info["prompt"]): {
                "response": {
                    "classification": "steak_night",
                    "confidence": 0.9,
                    "reason": "weekday steak offer",
                }
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    assert next(iter(read_venues(config).values())).crawl_result == CrawlResult.COMPLETE

    crawl(
        config,
        offline=True,
        refresh=False,
        refresh_llm=True,
        as_of=date(2026, 12, 21),
    )
    venue = next(iter(read_venues(config).values()))
    assert venue.crawl_result == CrawlResult.FOUND
    assert venue.llm_classification == "steak_night"
    assert config.render_cache_dir.exists()

    extract(config, as_of=date(2026, 12, 21))
    venue = next(iter(read_venues(config).values()))
    assert venue.evidence_status == EvidenceStatus.STEAK_NIGHT
    # Deterministic extraction remains the source of truth for day/price.
    assert [special.days for special in venue.specials] == [["tue"]]
    assert venue.specials[0].price_aud == 25.0


def test_crawl_refresh_llm_flag_invalidates_via_cli(
    workspace: Path, run_cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-123")
    monkeypatch.setenv("CLOUDFLARE_AI_TOKEN", "test-token")
    _config, info = _ambiguous_workspace(
        workspace,
        llm_response={
            "classification": "not_steak",
            "confidence": 0.95,
            "reason": "generic promotion",
        },
    )
    first = run_cli("crawl", "--offline", "--as-of", "2026-12-21")
    assert first.returncode == 0, first.stderr
    records = list(read_venues(Config(root=workspace)).values())
    assert records[0].crawl_result == CrawlResult.COMPLETE

    _write_llm_fixture(
        workspace,
        {
            _fixture_key(info["prompt"]): {
                "response": {
                    "classification": "steak_night",
                    "confidence": 0.9,
                    "reason": "weekday steak offer",
                }
            }
        },
    )
    refreshed = run_cli(
        "crawl",
        "--offline",
        "--refresh-llm",
        "--as-of",
        "2026-12-21",
    )
    assert refreshed.returncode == 0, refreshed.stderr
    records = list(read_venues(Config(root=workspace)).values())
    assert records[0].crawl_result == CrawlResult.FOUND


def test_crawl_falls_back_to_rules_only_when_llm_fails(workspace: Path) -> None:
    config, info = _ambiguous_workspace(workspace, llm_response=None)
    fixture_key = _fixture_key(info["prompt"])
    _write_llm_fixture(
        workspace,
        {fixture_key: {"status": 500, "body": {"success": False}}},
    )

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = next(iter(read_venues(config).values()))
    assert venue.crawl_result == CrawlResult.FOUND
    assert venue.llm_classification is None
    assert config.render_cache_dir.exists()
    assert not config.llm_cache_dir.exists()

    extract(config, as_of=date(2026, 12, 21))
    venue = next(iter(read_venues(config).values()))
    assert venue.evidence_status == EvidenceStatus.STEAK_NIGHT
    assert venue.specials[0].days == ["tue"]


def test_discover_uses_llm_name_plausibility_for_ambiguous_candidates(
    workspace: Path,
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000201",
                name="Corner Kitchen",
                basic_category="restaurant",
                category_primary="restaurant",
                category_path=["food_and_drink", "restaurant"],
            )
        ],
    )
    prompt = name_plausibility_prompt(
        "Corner Kitchen",
        category="restaurant",
        basic_category="restaurant",
        category_primary="restaurant",
        category_path="food_and_drink, restaurant",
    )
    _write_llm_fixture(
        workspace,
        {
            _fixture_key(prompt): {
                "response": {
                    "plausible": True,
                    "confidence": 0.9,
                    "reason": "bistro menu likely includes steak",
                }
            }
        },
    )
    config = Config(
        root=workspace,
        llm_account_id="account-123",
        llm_api_token="test-token",
    )
    discover(
        config,
        bbox=GLOBAL_BBOX,
        as_of=date(2026, 12, 21),
        offline=True,
    )
    venue = next(iter(read_venues(config).values()))
    assert venue.exclusion_reason is None
    assert venue.llm_name_plausible is True
    assert venue.publication_state.value == "draft"


def test_discover_tokenless_run_skips_llm_and_keeps_rules_only_exclusion(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_AI_TOKEN", raising=False)
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000202",
                name="Corner Kitchen",
                basic_category="restaurant",
                category_primary="restaurant",
                category_path=["food_and_drink", "restaurant"],
            )
        ],
    )
    prompt = name_plausibility_prompt(
        "Corner Kitchen",
        category="restaurant",
        basic_category="restaurant",
        category_primary="restaurant",
        category_path="food_and_drink, restaurant",
    )
    _write_llm_fixture(
        workspace,
        {
            _fixture_key(prompt): {
                "response": {
                    "plausible": True,
                    "confidence": 0.9,
                    "reason": "would be plausible if configured",
                }
            }
        },
    )
    config = Config(root=workspace)
    discover(
        config,
        bbox=GLOBAL_BBOX,
        as_of=date(2026, 12, 21),
        offline=True,
    )
    venue = next(iter(read_venues(config).values()))
    assert venue.exclusion_reason is not None
    assert venue.exclusion_reason.value == "name_no_signal"
    assert venue.llm_name_plausible is None
    assert not config.llm_cache_dir.exists()


def test_llm_refresh_failure_preserves_previous_cached_result(
    tmp_path: Path,
) -> None:
    config = _configured_config(tmp_path)
    first = LlmTriage(
        config,
        offline=False,
        transport=_FakeTransport(
            [
                _envelope(
                    {
                        "classification": "uncertain",
                        "confidence": 0.4,
                        "reason": "cached",
                    }
                )
            ]
        ),
        env={},
    )
    result = first.classify_ambiguous_text("Cache me")
    assert result is not None and result.reason == "cached"

    refreshed = LlmTriage(
        config,
        offline=False,
        refresh_llm=True,
        transport=_FakeTransport(error=TimeoutError("timed out")),
        env={},
    )
    assert refreshed.classify_ambiguous_text("Cache me") is None

    cached = LlmTriage(
        config,
        offline=False,
        transport=_FakeTransport(error=AssertionError("must use cache")),
        env={},
    )
    reused = cached.classify_ambiguous_text("Cache me")
    assert reused is not None and reused.reason == "cached"
    assert cached.calls_made == 0
    assert cached.cache_hits == 1


def test_discover_llm_admitted_name_stays_admitted_when_tokenless(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_AI_TOKEN", raising=False)
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000203",
                name="Corner Kitchen",
                basic_category="restaurant",
                category_primary="restaurant",
                category_path=["food_and_drink", "restaurant"],
            )
        ],
    )
    prompt = name_plausibility_prompt(
        "Corner Kitchen",
        category="restaurant",
        basic_category="restaurant",
        category_primary="restaurant",
        category_path="food_and_drink, restaurant",
    )
    _write_llm_fixture(
        workspace,
        {
            _fixture_key(prompt): {
                "response": {
                    "plausible": True,
                    "confidence": 0.9,
                    "reason": "bistro menu likely includes steak",
                }
            }
        },
    )
    configured = Config(
        root=workspace,
        llm_account_id="account-123",
        llm_api_token="test-token",
    )
    discover(
        configured,
        bbox=GLOBAL_BBOX,
        as_of=date(2026, 12, 21),
        offline=True,
    )
    admitted = next(iter(read_venues(configured).values()))
    assert admitted.exclusion_reason is None
    assert admitted.llm_name_plausible is True

    tokenless = Config(root=workspace)
    discover(
        tokenless,
        bbox=GLOBAL_BBOX,
        as_of=date(2026, 12, 21),
        offline=True,
    )
    still_admitted = next(iter(read_venues(tokenless).values()))
    assert still_admitted.exclusion_reason is None
    assert still_admitted.llm_name_plausible is True
    assert still_admitted.publication_state.value == "draft"


def test_crawl_generates_cached_review_summary_with_refresh(
    workspace: Path,
) -> None:
    home_html = (
        "<html><body><h1>Taylors Lakes Hotel</h1>"
        "<p>Your local pub in Taylors Lakes.</p></body></html>"
    )
    http_dir = workspace / "fixtures" / "http"
    http_dir.mkdir(parents=True, exist_ok=True)
    (http_dir / "home.html").write_text(home_html, encoding="utf-8")
    (http_dir / "responses.json").write_text(
        json.dumps(
            {
                f"{HOME}robots.txt": {
                    "status": 200,
                    "headers": {"content-type": "text/plain"},
                    "body": "User-agent: *\nAllow: /\n",
                },
                HOME: {
                    "status": 200,
                    "headers": {"content-type": "text/html; charset=utf-8"},
                    "body_file": "home.html",
                },
            }
        ),
        encoding="utf-8",
    )
    config = Config(
        root=workspace,
        min_domain_delay_seconds=0.0,
        llm_account_id="account-123",
        llm_api_token="test-token",
    )
    venue = Venue(
        id="01J8Z6Q2M3N4P5R6S7T8V9W0A1",
        overture_id="ov-1",
        fingerprint="taylors-lakes-hotel|taylors-lakes|3038",
        name="Taylors Lakes Hotel",
        category=AppCategory.PUB,
        lat=-37.7017638,
        lon=144.7986194,
        suburb="Taylors Lakes",
        postcode="3038",
        state="VIC",
        website=HOME,
        evidence_status=EvidenceStatus.UNKNOWN,
        review_reasons=["manual_check_requested"],
        first_seen_at=date(2026, 12, 21),
    )
    write_venues(config, [venue])
    config.plan_queue_path.parent.mkdir(parents=True, exist_ok=True)
    config.plan_queue_path.write_text(
        json.dumps({"as_of": "2026-12-21", "venue_ids": [venue.id]}),
        encoding="utf-8",
    )
    prompt = review_summary_prompt(
        name="Taylors Lakes Hotel",
        website=HOME,
        evidence_status="unknown",
        review_reasons=["manual_check_requested"],
        evidence_urls=[HOME],
    )
    _write_llm_fixture(
        workspace,
        {
            _fixture_key(prompt): {
                "response": {"summary": "Manual review requested for venue."}
            }
        },
    )

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    updated = read_venues(config)[venue.id]
    assert updated.review_summary == "Manual review requested for venue."
    assert updated.publication_state.value == "draft"

    _write_llm_fixture(
        workspace,
        {
            _fixture_key(prompt): {
                "response": {"summary": "Updated one-line review summary."}
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    assert read_venues(config)[venue.id].review_summary == (
        "Manual review requested for venue."
    )

    crawl(
        config,
        offline=True,
        refresh=False,
        refresh_llm=True,
        as_of=date(2026, 12, 21),
    )
    assert read_venues(config)[venue.id].review_summary == (
        "Updated one-line review summary."
    )
