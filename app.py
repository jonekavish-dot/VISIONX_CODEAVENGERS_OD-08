"""
Hugging Face Spaces (FREE Gradio / ZeroGPU SDK) entrypoint for IVACS V-TRACE v2.0.
Mounts a lightweight Gradio status UI (with a @spaces.GPU function for ZeroGPU compatibility)
at /gradio while serving the full FastAPI backend (/api/*, /health, /docs, /evidence/*, /scenarios/*)
on port 7860.
"""

import logging
import os
import socket

# Disable Gradio 6 Node SSR server so it does not grab port 7860 before Uvicorn binds it
os.environ["GRADIO_SSR_MODE"] = "false"
# Run FastAPI CV/OCR/Re-ID endpoints safely on CPU on ZeroGPU hosts (outside @spaces.GPU)
os.environ.setdefault("FORCE_CPU", "true")

import uvicorn

from backend.app import app as fastapi_app

logger = logging.getLogger("vtrace.hf_entry")
PORT = int(os.getenv("GRADIO_SERVER_PORT", os.getenv("PORT", "7860")))

# Optional Hugging Face ZeroGPU decorator (no-op outside ZeroGPU Spaces)
try:
    import spaces

    def gpu_task(fn):
        return spaces.GPU(fn)
except Exception:
    def gpu_task(fn):
        return fn


@gpu_task
def run_gpu_health_probe() -> str:
    """Satisfies Hugging Face ZeroGPU startup check and reports runtime status."""
    import torch
    device = "cuda" if torch.cuda.is_available() else "cpu"
    return f"IVACS V-TRACE v2.0 ready | active device: {device}"


def _build_app():
    try:
        import gradio as gr
    except ImportError:
        return fastapi_app

    with gr.Blocks(title="IVACS V-TRACE v2.0 Backend") as status_demo:
        gr.Markdown(
            """
            # IVACS V-TRACE v2.0 Backend API
            **Status:** Running on Hugging Face Spaces (ZeroGPU Free)

            * **Health Check:** `/api/health`
            * **Interactive Swagger Docs:** `/docs`
            * **Vercel Frontend UI:** https://visionx-codeavengers-od-08.vercel.app/
            * **Watchlist:** `/api/watchlist`
            * **Audit Log Verify (SHA-256):** `/api/audit-log/verify`
            * **Parivahan / VAHAN Resources:** `/api/registry/parivahan/resources`
            """
        )
        probe_btn = gr.Button("Check Compute Runtime")
        probe_out = gr.Textbox(label="Runtime Status", interactive=False)
        probe_btn.click(fn=run_gpu_health_probe, inputs=None, outputs=probe_out)

    # Temporarily pop the catch-all "/" static mount so /gradio matches before "/"
    frontend_mounts = [r for r in fastapi_app.routes if getattr(r, "name", None) == "frontend"]
    for route in frontend_mounts:
        fastapi_app.routes.remove(route)

    mounted = gr.mount_gradio_app(fastapi_app, status_demo, path="/gradio", ssr_mode=False)

    # Re-append catch-all "/" static mount at the very end
    for route in frontend_mounts:
        mounted.routes.append(route)

    return mounted


app = _build_app()


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


if __name__ == "__main__":
    print(f"[IVACS HF] Env PORT={os.getenv('PORT')} GRADIO_SERVER_PORT={os.getenv('GRADIO_SERVER_PORT')} -> target={PORT}", flush=True)
    if _port_in_use(PORT):
        print(f"[IVACS HF] WARNING: Port {PORT} is already in use; checking running processes...", flush=True)
        try:
            for pid in os.listdir("/proc"):
                if pid.isdigit():
                    try:
                        cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\x00", b" ").decode("utf-8", "ignore").strip()
                        if cmd:
                            print(f"  PID {pid}: {cmd[:140]}", flush=True)
                    except Exception:
                        pass
        except Exception:
            pass
    uvicorn.run(app, host="0.0.0.0", port=PORT, timeout_keep_alive=65)
