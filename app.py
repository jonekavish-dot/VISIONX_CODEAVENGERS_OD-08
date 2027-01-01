"""
Hugging Face Spaces (FREE Gradio SDK, 16 GB RAM) entrypoint for IVACS V-TRACE v2.0.
Mounts a lightweight Gradio status page at /gradio and runs the full FastAPI backend
(all /api/*, /health, /docs, /evidence/*, and /scenarios/* routes) on port 7860.
"""

import os
import uvicorn
from backend.app import app as fastapi_app

PORT = int(os.getenv("PORT", "7860"))

try:
    import gradio as gr

    with gr.Blocks(title="IVACS V-TRACE v2.0 Backend") as status_demo:
        gr.Markdown(
            """
            # IVACS V-TRACE v2.0 Backend API
            **Status:** Running on Hugging Face Spaces (Free CPU, 16 GB RAM)

            * **Health Check:** `/api/health`
            * **Interactive Swagger Docs:** `/docs`
            * **Vercel Frontend UI:** https://visionx-codeavengers-od-08.vercel.app/
            * **Watchlist:** `/api/watchlist`
            * **Audit Log Verify (SHA-256):** `/api/audit-log/verify`
            * **Parivahan / VAHAN Resources:** `/api/registry/parivahan/resources`
            """
        )

    app = gr.mount_gradio_app(fastapi_app, status_demo, path="/gradio")
except ImportError:
    app = fastapi_app


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT, timeout_keep_alive=65)
