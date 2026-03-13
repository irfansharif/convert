"""Modal app for PDF → structured JSON via Marker + Surya OCR."""

from __future__ import annotations

import modal

app = modal.App("pdf-converter")

converter_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("libgl1-mesa-glx", "libglib2.0-0")
    .pip_install("marker-pdf")
)

model_cache = modal.Volume.from_name("marker-model-cache", create_if_missing=True)


@app.cls(
    image=converter_image,
    gpu="H100",
    volumes={"/cache": model_cache},
    timeout=3600,
    max_containers=5,
)
class PDFProcessor:
    @modal.enter()
    def load_models(self):
        import os

        os.environ["HF_HOME"] = "/cache/huggingface"
        os.environ["TORCH_HOME"] = "/cache/torch"
        os.environ["MODEL_CACHE_DIR"] = "/cache/datalab/models"

        from marker.models import create_model_dict

        self.artifact_dict = create_model_dict()
        model_cache.commit()

    @modal.method()
    def convert(
        self,
        pdf_bytes: bytes,
        force_ocr: bool = True,
        use_llm: bool = False,
        page_range: list[int] | None = None,
    ) -> dict:
        import io
        import json
        from marker.converters.pdf import PdfConverter

        config = {"force_ocr": force_ocr, "max_concurrency": 10}
        llm_service = None
        if use_llm:
            config["use_llm"] = True
            config["openai_api_key"] = "dummy"
            config["openai_base_url"] = "https://irfansharif--pdf-converter-llm-serve.modal.run/v1"
            config["openai_model"] = "Qwen/Qwen2.5-VL-7B-Instruct"
            llm_service = "marker.services.openai.OpenAIService"
        if page_range:
            config["page_range"] = page_range

        converter = PdfConverter(
            artifact_dict=self.artifact_dict,
            renderer="marker.renderers.json.JSONRenderer",
            llm_service=llm_service,
            config=config,
        )

        result = converter(io.BytesIO(pdf_bytes))
        # model_dump() can fail with unhashable dict; round-trip through JSON.
        return json.loads(result.model_dump_json())
