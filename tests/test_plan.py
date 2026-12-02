"""#90: `--plan` (i `--json`): co krok zrobi i szacowany koszt, bez wywołań API (FR-10, FR-17)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import ApiPricing, CostEstimate, ImageTokens, ModelPrice, load_config
from kdp_studio.models import PagePrompt
from kdp_studio.pipeline.aplus import FeatureWork
from kdp_studio.pipeline.book import ImagesPlan
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.plan import (
    Estimator,
    ImageCalls,
    PlanItem,
    StepPlan,
    aplus_items,
    cover_items,
    page_items,
)
from kdp_studio.pipeline.worker import PageJob
from kdp_studio.providers.fake import FakeTextProvider
from tests.test_aplus import GOOD
from tests.test_cli import (
    BOOK_DIR,
    fake_text_provider,  # noqa: F401  (autouse: fałszywi dostawcy)
)

ARG = str(BOOK_DIR)
IDEAS = ["ideas", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
GENERATE = ["generate", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]

PRICING = ApiPricing(
    models={
        "img": ModelPrice(input_per_1m=5.0, output_per_1m=30.0),
        "eye": ModelPrice(input_per_1m=0.1, output_per_1m=0.5),
        "txt": ModelPrice(input_per_1m=0.1, output_per_1m=0.5),
    }
)
ESTIMATOR = Estimator(PRICING, CostEstimate())
IMAGE_MEDIUM = 0.045  # (300 × 5 + 1450 × 30) / 1M
REFERENCE_MEDIUM = 0.052  # (1700 × 5 + 1450 × 30) / 1M
VISION = 0.00056  # (3800 × 0.1 + 360 × 0.5) / 1M


# --- Szacunek --------------------------------------------------------------------------------


def test_unit_costs_from_tokens_and_prices() -> None:
    assert ESTIMATOR.unit_cost("image", "img", "medium") == IMAGE_MEDIUM
    assert ESTIMATOR.unit_cost("image_reference", "img", "medium") == REFERENCE_MEDIUM
    assert ESTIMATOR.unit_cost("vision", "eye") == VISION
    assert ESTIMATOR.unit_cost("text", "txt") == 0.0028
    assert ESTIMATOR.unit_cost("image", "img", "low") < IMAGE_MEDIUM
    assert ESTIMATOR.unit_cost("image", "img", "high") > IMAGE_MEDIUM


def test_unknown_quality_counts_as_the_most_expensive() -> None:
    tokens = ImageTokens(output_tokens={"low": 100, "medium": 900})
    assert tokens.output_for("xhigh") == 900
    assert tokens.output_for("low") == 100


def test_repo_estimate_matches_the_measured_page_cost() -> None:
    """Grafika medium ok. $0.045 (CLAUDE.md, manifesty prawdziwych książek)."""
    settings = load_config().settings
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    assert estimator.unit_cost("image", settings.models.image, "medium") == pytest.approx(
        0.045, abs=0.001
    )


def _images_plan(pages: int, reserve: int) -> ImagesPlan:
    jobs = [
        PageJob(page=n, name=f"page_{n:02d}", idea_id=f"idea_{n:02d}", prompt="p")
        for n in range(1, pages + 1)
    ]
    return ImagesPlan(
        jobs=jobs,
        reasons={job.name: "brak grafiki" for job in jobs},
        reserve=[PagePrompt(idea_id=f"idea_{n:02d}", prompt="p") for n in range(50, 50 + reserve)],
    )


def test_page_items_without_qa_are_one_image_each() -> None:
    items = page_items(_images_plan(3, 5), ImageCalls(ESTIMATOR, "img", "medium"), 2, 2)
    assert [[(c.kind, c.count, c.max_count) for c in i.calls] for i in items] == [
        [("image", 1, 1)]
    ] * 3


def test_reserve_ideas_limit_the_upper_bound() -> None:
    """Z QA: 3 próby na pomysł, drugi pomysł z zapasu tylko dla dwóch pierwszych stron."""
    calls = ImageCalls(ESTIMATOR, "img", "medium", vision="eye")
    items = page_items(_images_plan(3, 2), calls, qa_max_retries=2, qa_max_ideas=2)
    assert [[(c.kind, c.count, c.max_count) for c in i.calls] for i in items] == [
        [("image", 1, 6), ("vision", 1, 6)],
        [("image", 1, 6), ("vision", 1, 6)],
        [("image", 1, 3), ("vision", 1, 3)],
    ]
    plan = StepPlan(step="images", book="b", items=items, book_cost_usd=0.0, limit_usd=5.0)
    assert plan.cost_usd == round(3 * (IMAGE_MEDIUM + VISION), 6)
    assert plan.max_cost_usd == round(15 * (IMAGE_MEDIUM + VISION), 6)


def test_limit_flags() -> None:
    item = PlanItem(name="x", reason="y", calls=[ESTIMATOR.call("image", "img", 1, 10, "medium")])
    plan = StepPlan(step="images", book="b", items=[item], book_cost_usd=0.1, limit_usd=0.2)
    assert plan.api_calls and plan.within_limit and not plan.max_within_limit
    assert not plan.limit_reached
    reached = plan.model_copy(update={"book_cost_usd": 0.2})
    assert reached.limit_reached and not reached.within_limit
    empty = StepPlan(step="images", book="b", book_cost_usd=0.0, limit_usd=1.0)
    assert not empty.api_calls and empty.cost_usd == 0.0


def test_cover_items_follow_the_options() -> None:
    def calls(**kwargs: Any) -> list[tuple[str, str, int, int]]:
        options: dict[str, Any] = dict(
            image="img", vision="eye", quality="medium", select=True, qa=True, outpaint=True
        )
        options.update(kwargs)
        items = cover_items(ESTIMATOR, max_retries=2, **options)
        return [(i.name, c.kind, c.count, c.max_count) for i in items for c in i.calls]

    assert calls() == [
        ("wybór stron", "vision", 1, 1),
        ("przód", "image_reference", 1, 3),
        ("tył i grzbiet", "image_reference", 1, 3),
        ("tył i grzbiet", "vision", 0, 1),  # ocena przodu tylko bez pasującej proporcji
        ("QA okładki", "vision", 1, 1),
    ]
    assert ("tył i grzbiet", "vision", 1, 1) in calls(outpaint=False)
    assert calls(image=None, vision=None, select=False, qa=False) == []


def test_aplus_items_for_new_and_checked_columns() -> None:
    features = [
        FeatureWork(1, "Pisaki", "page_02", "new", "low"),
        FeatureWork(2, "Spokój", "page_05", "check", "low"),
    ]
    items = aplus_items(
        ESTIMATOR,
        text=None,
        image="img",
        vision="eye",
        quality="medium",
        color_page="page_01",
        features=features,
        feature_tries=3,
    )
    assert [(i.name, c.kind, c.quality, c.count, c.max_count) for i in items for c in i.calls] == [
        ("pokolorowana strona page_01", "image_reference", "medium", 1, 1),
        ("kolumna 1 (Pisaki, page_02)", "image_reference", "low", 1, 3),
        ("kolumna 1 (Pisaki, page_02)", "vision", None, 1, 3),
        # Zapisana grafika: najpierw kontrola, po odrzuceniu nowe próby.
        ("kolumna 2 (Spokój, page_05)", "image_reference", "low", 0, 3),
        ("kolumna 2 (Spokój, page_05)", "vision", None, 1, 4),
    ]
    no_images = aplus_items(
        ESTIMATOR,
        text="txt",
        image=None,
        vision=None,
        quality="medium",
        color_page="page_01",
        features=features,
        feature_tries=3,
    )
    assert [i.name for i in no_images] == ["teksty A+"]


# --- CLI -------------------------------------------------------------------------------------


def _no_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Od teraz żaden dostawca nie może powstać: plan nie wywołuje API."""

    def refuse(name: str, model: str) -> None:
        raise AssertionError(f"--plan nie tworzy dostawców ({name}, {model})")

    for factory in ("create_text_provider", "create_image_provider", "create_vision_provider"):
        monkeypatch.setattr(cli, factory, refuse)


def _files(book: Path = BOOK_DIR) -> dict[str, bytes]:
    return {p.relative_to(book).as_posix(): p.read_bytes() for p in book.rglob("*") if p.is_file()}


def _plan(capsys: pytest.CaptureFixture[str], *args: str) -> dict[str, Any]:
    """`--plan --json` bez zmian w książce; stdout to sam JSON."""
    before = _files()
    capsys.readouterr()
    assert main([*args, "--plan", "--json"]) == ExitCode.OK
    out = capsys.readouterr().out
    assert _files() == before
    data = json.loads(out)
    assert isinstance(data, dict)
    return data


def _calls(plan: dict[str, Any]) -> list[tuple[str, str, int, int]]:
    return [
        (item["name"], call["kind"], call["count"], call["max_count"])
        for item in plan["items"]
        for call in item["calls"]
    ]


def _unit(kind: str, quality: str | None = "medium") -> float:
    settings = load_config().settings
    models = settings.models
    model = {"vision": models.vision, "text": models.text}.get(kind, models.image)
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    return estimator.unit_cost(kind, model, quality)  # type: ignore[arg-type]


def _manifest() -> dict[str, Any]:
    data = json.loads((BOOK_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_json_needs_plan(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["images", ARG, "--json"]) == ExitCode.VALIDATION_ERROR
    assert "--json działa tylko z --plan" in capsys.readouterr().err


def test_images_plan_after_ideas(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main([*IDEAS, "--pages", "3"]) == ExitCode.OK
    _no_api(monkeypatch)
    plan = _plan(capsys, "images", ARG)
    assert plan["step"] == "images" and plan["book"] == ARG
    assert [(i["name"], i["reason"]) for i in plan["items"]] == [
        (f"page_0{n}", "brak grafiki") for n in (1, 2, 3)
    ]
    assert {c["model"] for i in plan["items"] for c in i["calls"]} == {
        load_config().settings.models.image
    }
    assert plan["cost_usd"] == pytest.approx(3 * _unit("image"))
    assert plan["max_cost_usd"] == plan["cost_usd"]  # bez QA bez ponowień
    assert plan["book_cost_usd"] == _manifest()["cost_usd"]
    assert plan["limit_usd"] == 5.0
    assert plan["api_calls"] and plan["max_within_limit"] and not plan["limit_reached"]
    low = _plan(capsys, "images", ARG, "--image-quality", "low")
    assert low["cost_usd"] == pytest.approx(3 * _unit("image", "low"))


def test_images_plan_with_redo_and_qa(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main([*GENERATE, "--pages", "3"]) == ExitCode.OK  # zapas: 1 pomysł
    _no_api(monkeypatch)
    plan = _plan(capsys, "images", ARG, "--redo", "3,page_01", "--qa")
    assert _calls(plan) == [
        ("page_01", "image", 1, 6),  # 2 pomysły × 3 próby
        ("page_01", "vision", 1, 6),
        ("page_03", "image", 1, 3),  # zapas już przydzielony
        ("page_03", "vision", 1, 3),
    ]
    assert {i["reason"] for i in plan["items"]} == {"action: regenerate"}
    assert plan["notes"] == ["Zapasowe pomysły dla QA: 1."]
    assert plan["max_cost_usd"] == pytest.approx(9 * (_unit("image") + _unit("vision")))
    assert [p["action"] for p in _manifest()["pages"]] == [None, None, None]

    capsys.readouterr()
    assert main(["images", ARG, "--redo", "1", "--plan"]) == ExitCode.OK
    out = capsys.readouterr().out
    assert "Plan kroku images (bez wywołań API, książka bez zmian)" in out
    assert "page_01: action: regenerate; grafiki 1; $0.04" in out
    assert "Wywołania: grafiki 1, gpt-image-2.6-flare, jakość medium." in out
    assert "Szacowany koszt: $0.04" in out and "Limit kosztu książki: $5.00" in out


def test_images_plan_checks_like_the_step(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main([*GENERATE, "--pages", "3"]) == ExitCode.OK
    _no_api(monkeypatch)
    before = _files()
    assert main(["images", ARG, "--redo", "9", "--plan"]) == ExitCode.VALIDATION_ERROR
    assert "--redo: nie ma stron 9" in capsys.readouterr().err
    assert _files() == before


def test_finished_book_has_nothing_to_pay_for(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main([*GENERATE, "--pages", "3"]) == ExitCode.OK
    _no_api(monkeypatch)
    plan = _plan(capsys, "images", ARG)
    assert plan["items"] == [] and not plan["api_calls"] and plan["cost_usd"] == 0
    assert main(["images", ARG, "--plan"]) == ExitCode.OK
    assert "Bez wywołań API: krok nic nie kosztuje." in capsys.readouterr().out


def test_plan_reports_a_spent_limit_instead_of_failing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main([*GENERATE, "--pages", "3"]) == ExitCode.OK
    _no_api(monkeypatch)
    spent = str(_manifest()["cost_usd"])
    plan = _plan(capsys, "images", ARG, "--redo", "2", "--max-cost", spent)
    assert plan["limit_reached"] and not plan["within_limit"]
    assert main(["images", ARG, "--redo", "2", "--max-cost", spent, "--plan"]) == ExitCode.OK
    assert "książka wydała już limit: krok nie wystartuje (kod 3)" in capsys.readouterr().err


def test_belongs_to_plan(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main([*GENERATE, "--pages", "3"]) == ExitCode.OK
    plan = _plan(capsys, "belongs-to", ARG, "--qa")
    assert _calls(plan) == [
        ("front_belongs_to", "image", 1, 3),
        ("front_belongs_to", "vision", 1, 3),
    ]
    assert plan["items"][0]["reason"] == "brak grafiki"
    assert main(["belongs-to", ARG]) in (ExitCode.OK, ExitCode.PARTIAL)
    _no_api(monkeypatch)
    plan = _plan(capsys, "belongs-to", ARG)
    assert plan["items"] == []
    assert plan["notes"] == ["front_belongs_to: grafika aktualna, napis bez wywołań API"]
    assert main(["belongs-to", ARG, "--remove", "--plan"]) == ExitCode.VALIDATION_ERROR


def test_front_matter_plan(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main([*GENERATE, "--pages", "3"]) == ExitCode.OK
    _no_api(monkeypatch)
    plan = _plan(capsys, "front-matter", ARG, "--first-page", "title", "--instructions")
    assert [(i["name"], i["reason"]) for i in plan["items"]] == [
        ("front_title", "brak grafiki"),
        ("front_instructions", "brak grafiki"),
    ]
    assert _manifest()["front_matter"]["title"]["layout"] == "text_only"  # z finalize


def _cover_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    assert main([*GENERATE, "--pages", "10"]) == ExitCode.OK


def test_cover_plan(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    _cover_ready(monkeypatch)
    _no_api(monkeypatch)
    plan = _plan(capsys, "cover", ARG, "--qa")
    assert _calls(plan) == [
        ("wybór stron", "vision", 1, 1),
        ("przód", "image_reference", 1, 3),
        ("tył i grzbiet", "image_reference", 1, 3),
        ("tył i grzbiet", "vision", 0, 1),
        ("QA okładki", "vision", 1, 1),
    ]
    assert plan["notes"][0].startswith("Strony: przód page_01, miniatury ")
    sketch = _plan(capsys, "cover", ARG, "--no-color", "--no-select-pages")
    assert sketch["items"] == [] and not sketch["api_calls"]
    assert "Bez koloru: szkic okładki bez modelu obrazu." in sketch["notes"]
    assert not (BOOK_DIR / "cover").exists()


def test_aplus_plan(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fake_text_provider: FakeTextProvider,  # noqa: F811
) -> None:
    _cover_ready(monkeypatch)
    assert main(["cover", ARG, "--no-color", "--no-select-pages"]) == ExitCode.OK
    fake_text_provider.routes["_AplusTexts"] = GOOD
    plan = _plan(capsys, "aplus", ARG, "--feature-images", "--qa")
    assert _calls(plan)[:1] == [("teksty A+", "text", 1, 2)]
    columns = [c for c in _calls(plan) if c[0].startswith("kolumna")]
    assert len(columns) == 6  # 3 kolumny: grafika i kontrola
    assert columns[0][1:] == ("image_reference", 1, 3)
    assert columns[1][1:] == ("vision", 1, 3)
    assert not (BOOK_DIR / "aplus").exists()
    assert main(["aplus", ARG]) == ExitCode.OK
    _no_api(monkeypatch)
    plan = _plan(capsys, "aplus", ARG)
    assert plan["items"] == [] and "Teksty A+ aktualne: zostają." in plan["notes"]
