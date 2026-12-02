"""Personal Modal Manim renderer. Deploy: modal deploy manim_render_studio.py.
Create a Modal secret named manim-render-auth with RENDER_PASSWORD first.
Only upload your own trusted, self-contained Python scripts.
"""
import ast
import html
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import modal

app = modal.App("manim-render-studio")
volume = modal.Volume.from_name("manim-render-output", create_if_missing=True)
web_image = modal.Image.debian_slim(python_version="3.11").pip_install("fastapi", "python-multipart")
render_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install(
        "build-essential", "pkg-config", "libcairo2-dev", "libpango1.0-dev",
        "ffmpeg", "sox", "texlive-latex-base", "texlive-latex-extra",
        "texlive-fonts-recommended", "texlive-science", "texlive-fonts-extra",
        "dvisvgm", "libgl1", "libegl1", "libgl1-mesa-dri", "libglx-mesa0",
        "libglu1-mesa", "libx11-6", "libxi6", "libxrandr2", "libxcursor1",
        "libxinerama1", "xvfb", "xauth", "fonts-dejavu-core",
    )
    .pip_install("manim==0.19.0", "numpy<2.3", "scipy", "pydub", "soundfile", "pillow")
)
ROOT = Path("/outputs")


def detected_renderer(source):
    # Look for literal config.renderer assignments without executing the upload.
    try:
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                if node.value.value in ("opengl", "cairo") and any(
                    isinstance(t, ast.Attribute) and t.attr == "renderer" for t in node.targets
                ):
                    return node.value.value
    except (SyntaxError, ValueError):
        pass
    return "cairo"


@app.function(image=render_image, cpu=4, memory=8192, timeout=1800,
              max_containers=1, scaledown_window=5, volumes={"/outputs": volume})
def render_job(source: bytes, filename: str, scene: str, renderer: str, quality: str, job: str):
    volume.reload()
    output = ROOT / job
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="manim-") as temp:
        work = Path(temp)
        script = work / filename
        script.write_bytes(source)
        media = work / "media"
        selected = detected_renderer(source) if renderer == "auto" else renderer
        resolution, fps = ("1080,1920", "60") if quality == "final" else ("540,960", "30")
        cmd = [sys.executable, "-m", "manim", "render", "--renderer", selected,
               "--format", "mp4", "--media_dir", str(media), "--disable_caching",
               "-r", resolution, "--fps", fps]
        if selected == "opengl":
            cmd += ["--write_to_movie"]
            cmd = ["xvfb-run", "-a", "-s", "-screen 0 1920x1920x24"] + cmd
        if not scene:
            cmd += ["-a"]
        cmd += [str(script)] + ([scene] if scene else [])
        env = os.environ.copy()
        env.update({"LIBGL_ALWAYS_SOFTWARE": "1", "MPLBACKEND": "Agg", "PYTHONUNBUFFERED": "1"})
        logpath = work / "render.log"
        error = ""
        with logpath.open("wb") as log:
            try:
                result = subprocess.run(cmd, cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, timeout=1500, check=False)
                if result.returncode:
                    error = f"Manim exited with code {result.returncode}."
            except subprocess.TimeoutExpired:
                error = "Render exceeded the 25-minute limit."
            except OSError as exc:
                error = str(exc)
        # Keep only final MP4s, not partial clips or section movies.
        movies = sorted(p for p in work.rglob("*.mp4") if p.is_file() and
                        not any(x in ("partial_movie_files", "sections") for x in p.parts))
        files = []
        if not error:
            for i, movie in enumerate(movies):
                shutil.copyfile(movie, output / f"{i}.mp4")
                files.append({"index": i, "name": movie.name})
            if not files:
                error = "No final MP4 found. Check the render log."
        # Bound stored log size; preserve its last 256 KiB for debugging.
        with logpath.open("rb") as f:
            f.seek(max(0, logpath.stat().st_size - 262144))
            (output / "render.log").write_bytes(f.read())
        volume.commit()
        return {"job": job, "files": files, "error": error, "renderer": selected}


@app.function(image=web_image, cpu=0.25, memory=512, scaledown_window=5,
              secrets=[modal.Secret.from_name("manim-render-auth")],
              volumes={"/outputs": volume})
@modal.asgi_app()
def web():
    from fastapi import FastAPI, Depends, File, Form, HTTPException, Request, UploadFile
    from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
    from fastapi.security import HTTPBasic, HTTPBasicCredentials
    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    basic = HTTPBasic()

    def auth(credentials: HTTPBasicCredentials = Depends(basic)):
        password = os.environ.get("RENDER_PASSWORD", "")
        if not password or not secrets.compare_digest(credentials.username.encode(), b"manim") or not secrets.compare_digest(credentials.password.encode(), password.encode()):
            raise HTTPException(401, "Invalid login", headers={"WWW-Authenticate": 'Basic realm="Manim Render Studio"'})

    def check_post(request):
        # Prevent ordinary cross-site form submissions using cached Basic auth.
        if request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
            raise HTTPException(403, "Open the studio directly in your browser.")

    def page(body):
        return HTMLResponse('''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Manim Render Studio</title><style>
        *{box-sizing:border-box}body{background:#101114;color:#f5f5f5;font:16px system-ui,sans-serif;margin:0}main{max-width:600px;margin:40px auto;padding:24px}h1{font-size:30px;letter-spacing:-1px;margin:0 0 10px}p{color:#bbb;line-height:1.5}label{display:block;margin:22px 0 8px}input,select,button,a.btn{font:inherit;width:100%;padding:13px;border-radius:9px;border:1px solid #444;background:#1c1d21;color:#fff;display:block}button,a.btn{background:#f5f5f5;color:#111;font-weight:700;border:0;margin:18px 0;text-align:center;text-decoration:none;cursor:pointer}a{color:#ff9d8d}small{color:#aaa}code{overflow-wrap:anywhere}hr{border:0;border-top:1px solid #333;margin:24px 0}.danger{background:#42282a;color:#fff} </style></head><body><main><h1>Manim Render Studio</h1>''' + body + '</main></body></html>', headers={"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff", "X-Frame-Options":"DENY", "Referrer-Policy":"no-referrer"})

    @api.get("/", dependencies=[Depends(auth)])
    def home():
        return page('''<p>Upload your Python animation. Render remotely. Download your video.</p>
        <form method="post" action="/render" enctype="multipart/form-data">
        <label>Python animation</label><input type="file" name="file" accept=".py" required>
        <label>Renderer</label><select name="renderer"><option value="auto">Auto (Cairo fallback)</option><option value="cairo">Cairo</option><option value="opengl">OpenGL (CPU / Mesa)</option></select>
        <label>Quality</label><select name="quality"><option value="final">1080 × 1920 · 60 FPS</option><option value="draft">540 × 960 · 30 FPS (test)</option></select>
        <label>Scene name (optional)</label><input name="scene" placeholder="Leave blank to render all scenes" maxlength="100">
        <button type="submit">Render video</button></form><small>Manim CE 0.19.0 · LaTeX · FFmpeg · procedural audio support. Only upload trusted scripts. Source-level config can override CLI quality settings.</small>''')

    @api.post("/render", dependencies=[Depends(auth)])
    async def start(request: Request, file: UploadFile = File(...), renderer: str = Form("auto"), quality: str = Form("final"), scene: str = Form("")):
        check_post(request)
        if renderer not in ("auto", "cairo", "opengl") or quality not in ("final", "draft"):
            raise HTTPException(400, "Invalid settings")
        filename = Path(file.filename or "animation.py").name
        if not filename.lower().endswith(".py") or not re.fullmatch(r"[A-Za-z0-9_. -]+\.py", filename):
            raise HTTPException(400, "Upload a .py file with a simple filename")
        scene = scene.strip()
        if scene and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", scene):
            raise HTTPException(400, "Invalid scene name")
        source = await file.read(1024 * 1024 + 1)
        if not source or len(source) > 1024 * 1024:
            raise HTTPException(400, "Python file must be 1 MiB or smaller")
        try:
            ast.parse(source)
        except (SyntaxError, ValueError) as exc:
            raise HTTPException(400, f"Invalid Python: {exc}")
        job = uuid.uuid4().hex
        call = await render_job.spawn.aio(source, filename, scene, renderer, quality, job)
        return RedirectResponse(f"/job/{call.object_id}", status_code=303)

    @api.get("/job/{call_id}", dependencies=[Depends(auth)])
    async def status(call_id: str):
        if not re.fullmatch(r"fc-[A-Za-z0-9]+", call_id):
            raise HTTPException(400, "Invalid job ID")
        try:
            result = await modal.FunctionCall.from_id(call_id).get.aio(timeout=0)
        except TimeoutError:
            return page('<p>Queued or rendering. You can close this page and reopen the same address later.</p><a class="btn" href="">Refresh status</a><p><a href="/">New upload</a></p>')
        except Exception as exc:
            return page('<p>Unable to retrieve job: ' + html.escape(str(exc)) + '</p><p><a href="/">New upload</a></p>')
        job = result["job"]
        body = '<p>' + html.escape(result["error"] or "Render complete.") + ' · ' + html.escape(result["renderer"]) + '</p>'
        for f in result["files"]:
            body += f'<a class="btn" href="/download/{job}/{f["index"]}">Download {html.escape(f["name"])}</a>'
        body += f'<p><a href="/log/{job}">Download render log</a></p><form method="post" action="/delete/{job}" onsubmit="return confirm(\'Delete this output permanently?\')"><button class="danger">Delete stored files</button></form><p><a href="/">Render another video</a></p>'
        return page(body)

    def job_path(job):
        if not re.fullmatch(r"[a-f0-9]{32}", job):
            raise HTTPException(400, "Invalid output ID")
        return ROOT / job

    @api.get("/download/{job}/{index}", dependencies=[Depends(auth)])
    def download(job: str, index: int):
        volume.reload()
        path = job_path(job) / f"{index}.mp4"
        if not path.is_file():
            raise HTTPException(404, "File no longer available")
        return FileResponse(path, media_type="video/mp4", filename=f"manim-{job[:8]}-{index}.mp4")

    @api.get("/log/{job}", dependencies=[Depends(auth)])
    def log(job: str):
        volume.reload()
        path = job_path(job) / "render.log"
        if not path.is_file():
            raise HTTPException(404, "Log no longer available")
        return FileResponse(path, media_type="text/plain", filename="render.log")

    @api.post("/delete/{job}", dependencies=[Depends(auth)])
    def delete(job: str, request: Request):
        check_post(request)
        volume.reload()
        path = job_path(job)
        if path.exists():
            shutil.rmtree(path)
            volume.commit()
        return RedirectResponse("/", status_code=303)

    return api
