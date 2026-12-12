"""Adapter OpenAI dla ImageProvider: Image API (spec §8.3, FR-05).

Bez `reference_image` adapter woła `images.generate`. Z obrazem referencyjnym (FR-15, np.
kolorowanie szkicu okładki) woła `images.edit` z `input_fidelity="high"`, żeby model
trzymał się konturów referencji, a z `mask` dorysowuje przezroczyste miejsca płótna (tył
okładki jako ciąg dalszy przodu). Model, który któregoś z tych parametrów nie obsługuje
(HTTP 400, np. `gpt-image-2.6-flare` i `input_fidelity`), dostaje to samo zapytanie bez
niego, a adapter to zapamiętuje.
"""

from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Callable
from typing import Literal, cast

import openai
from openai.types import ImagesResponse

from kdp_studio.providers.base import (
    ImageRequest,
    ImageResult,
    ProviderError,
    Usage,
    png_dimensions,
)
from kdp_studio.providers.openai_common import (
    default_client,
    describe_openai_error,
    is_fatal,
    openai_retry_decision,
    rejects_parameter,
    usage_from,
)
from kdp_studio.providers.retry import RetryPolicy, call_with_retries

# Modele GPT Image przyjmują własne wymiary (wielokrotności 16, proporcje 1:3–3:1),
# więc zamiast przybliżenia 2:3 ze spec §8.3 dla 3:4 używamy dokładnych proporcji.
SIZES: dict[str, str] = {
    "1:1": "1024x1024",
    "3:4": "1152x1536",
    "17:24": "1088x1536",  # A4 (1:1,414)
    "4:3": "1536x1152",
    "2:3": "1024x1536",
    "3:2": "1536x1024",
}


_log = logging.getLogger(__name__)

OpenAIQuality = Literal["low", "medium", "high", "xhigh", "max", "auto"]
QUALITIES: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max", "auto")
OPTIONAL_PARAMS = ("input_fidelity", "mask")  # images.edit; model może ich nie obsługiwać


class OpenAIImageProvider:
    name = "openai"

    def __init__(
        self,
        model: str,
        client: openai.OpenAI | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self.model = model
        self._client = client or default_client()
        self._retry_policy = retry_policy or RetryPolicy()
        self._unsupported: set[str] = set()  # parametry odrzucone przez model (HTTP 400)

    def supported_aspects(self) -> list[str]:
        return list(SIZES)

    def _call(
        self, call: Callable[[], ImagesResponse], optional: Callable[[str], bool]
    ) -> ImagesResponse:
        """Wywołanie z ponowieniami; parametr odrzucony przez model (HTTP 400 przed
        generowaniem) adapter zapamiętuje i wysyła to samo zapytanie bez niego."""
        while True:
            try:
                return call_with_retries(
                    call, retry_after=openai_retry_decision, policy=self._retry_policy
                )
            except openai.BadRequestError as e:
                rejected = next(
                    (n for n in OPTIONAL_PARAMS if optional(n) and rejects_parameter(e, n)), None
                )
                if rejected is None:
                    raise
                self._unsupported.add(rejected)
                _log.info("model %s nie obsługuje %s; ponawiam bez niego", self.model, rejected)

    def generate(self, req: ImageRequest) -> ImageResult:
        size = SIZES.get(req.aspect)
        if size is None:
            raise ProviderError(f"OpenAI: brak rozmiaru dla proporcji {req.aspect}")
        if req.quality not in QUALITIES:
            raise ProviderError(f"OpenAI: nieobsługiwana jakość '{req.quality}'")
        quality = cast(OpenAIQuality, req.quality)
        reference = req.reference_image

        def optional(name: str) -> bool:
            if name == "mask" and req.mask is None:
                return False
            return reference is not None and name not in self._unsupported

        def call() -> ImagesResponse:
            if reference is not None:
                return self._client.images.edit(
                    model=self.model,
                    image=("reference.png", reference, "image/png"),
                    prompt=req.prompt,
                    size=size,
                    quality=quality,
                    n=1,
                    output_format="png",
                    background="opaque",
                    input_fidelity="high" if optional("input_fidelity") else openai.omit,
                    mask=("mask.png", req.mask, "image/png")
                    if req.mask is not None and optional("mask")
                    else openai.omit,
                )
            return self._client.images.generate(
                model=self.model,
                prompt=req.prompt,
                size=size,
                quality=quality,
                n=1,
                output_format="png",
                background="opaque",  # przezroczystość zamieniłaby tło w czerń w FR-06
            )

        try:
            response = self._call(call, optional)
        except openai.OpenAIError as e:
            raise ProviderError(describe_openai_error(e), fatal=is_fatal(e)) from e

        image = response.data[0] if response.data else None
        if image is None or not image.b64_json:
            raise ProviderError("OpenAI nie zwróciło obrazu", fatal=False)
        try:
            png = base64.b64decode(image.b64_json, validate=True)
            width, height = png_dimensions(png)
        except (binascii.Error, ValueError) as e:
            raise ProviderError(f"OpenAI zwróciło niepoprawny PNG: {e}", fatal=False) from e

        input_tokens, output_tokens = usage_from(response.usage)
        return ImageResult(
            png_bytes=png,
            width=width,
            height=height,
            usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
            meta={
                "size": response.size or size,
                "quality": response.quality or req.quality,
                "revised_prompt": image.revised_prompt,
            },
        )
