
import ast
import html
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import modal

app = modal.App("manim-render-studio")
volume = modal.Volume.from_name("manim-render-output", create_if_missing=True)
jobs = modal.Dict.from_name("manim-render-jobs-v2", create_if_missing=True)
ROOT = Path("/outputs")

web_image = modal.Image.debian_slim(python_version="3.11").pip_install(
    "fastapi", "python-multipart"
)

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
    .pip_install(
        "manim==0.19.0", "numpy<2.3", "scipy",
        "pydub", "soundfile", "pillow"
    )
)


def detected_renderer(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            if node.value.value in ("opengl", "cairo") and any(
                isinstance(t, ast.Attribute) and t.attr == "renderer"
                for t in node.targets
            ):
                return node.value.value
    return "cairo"


def safe_filename(name):
    name = Path((name or "animation.py").replace("\\", "/")).name
    if not re.fullmatch(r"[A-Za-z0-9_. -]+\.py", name, flags=re.I) or len(name) > 180:
        return "animation.py"
    return name[:-3] + ".py"


def tail(path, limit=16384):
    if not path.exists():
        return ""
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - limit))
        return re.sub(
            r"\x1b\[[0-?]*[ -/]*[@-~]",
            "",
            f.read().decode("utf-8", "replace"),
        )


def progress(text):
    matches = list(re.finditer(
        r"((?:Animation|Waiting)\s+\d+\b[^\r\n%]*?)\s+(\d{1,3})%\s*\|",
        text,
    ))
    if not matches:
        return "", None
    match = matches[-1]
    return match[1].strip()[:180], min(100, int(match[2]))


# ==========================================================
# CLOUD RENDERING ENGINE
# Maximum execution time: 24 hours.
# One rendering container to conserve compute credits.
# ==========================================================

@app.function(
    image=render_image,
    cpu=4,
    memory=8192,
    timeout=86400,
    max_containers=1,
    scaledown_window=5,
    volumes={"/outputs": volume},
)
def render_job(source: bytes, filename: str, scene: str,
               renderer: str, quality: str, job: str):

    started = time.time()

    state = {
        "status": "Rendering",
        "started": started,
        "stage": "Preparing environment",
        "percent": None,
        "log": "",
        "files": [],
        "error": "",
    }

    def publish(**changes):
        state.update(changes, updated=time.time())
        jobs.put("state:" + job, dict(state))

    publish()

    result = {
        "job": job,
        "files": [],
        "error": "",
        "renderer": renderer,
    }

    try:
        volume.reload()
        output = ROOT / job
        output.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="manim-") as temp:
            work = Path(temp)
            script = work / filename
            script.write_bytes(source)

            selected = (
                detected_renderer(source)
                if renderer == "auto"
                else renderer
            )

            result["renderer"] = selected

            resolution, fps = (
                ("1080,1920", "60")
                if quality == "final"
                else ("540,960", "30")
            )

            cmd = [
                sys.executable, "-m", "manim", "render",
                "--renderer", selected,
                "--format", "mp4",
                "--media_dir", str(work / "media"),
                "--disable_caching",
                "--progress_bar", "leave",
                "-r", resolution,
                "--fps", fps,
            ]

            if selected == "opengl":
                cmd += ["--write_to_movie"]
                cmd = [
                    "xvfb-run", "-a",
                    "-s", "-screen 0 1920x1920x24"
                ] + cmd

            if not scene:
                cmd += ["-a"]

            cmd += [str(script)] + ([scene] if scene else [])

            env = os.environ.copy()
            env.update({
                "LIBGL_ALWAYS_SOFTWARE": "1",
                "MPLBACKEND": "Agg",
                "PYTHONUNBUFFERED": "1",
            })

            logpath = work / "render.log"

            publish(stage="Starting Manim", renderer=selected)

            # No internal subprocess timeout.
            # Rendering continues until completion or Modal's limit.
            with logpath.open("wb") as log:
                proc = subprocess.Popen(
                    cmd,
                    cwd=work,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )

                try:
                    while proc.poll() is None:
                        text = tail(logpath)
                        label, percent = progress(text)

                        publish(
                            stage=label or "Manim running",
                            percent=percent,
                            log=text[-8000:],
                        )

                        time.sleep(3)

                finally:
                    if proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()

            (output / "render.log").write_text(
                tail(logpath, 262144),
                encoding="utf-8",
            )

            publish(
                stage="Saving output",
                percent=None,
                log=tail(logpath)[-8000:],
            )

            if proc.returncode:
                raise RuntimeError(
                    f"Manim exited with code {proc.returncode}. "
                    "See render log."
                )

            movies = sorted(
                p for p in work.rglob("*.mp4")
                if p.is_file()
                and not any(
                    x in ("partial_movie_files", "sections")
                    for x in p.parts
                )
            )

            if not movies:
                raise RuntimeError(
                    "No final MP4 found. See render log."
                )

            for i, movie in enumerate(movies):
                shutil.copyfile(movie, output / f"{i}.mp4")
                result["files"].append({
                    "index": i,
                    "name": movie.name,
                })

            volume.commit()

        publish(
            status="Completed",
            stage="MP4 ready",
            percent=None,
            files=result["files"],
            finished=time.time(),
        )

    except Exception as exc:
        result.update(error=str(exc), files=[])

        try:
            volume.commit()
        except Exception:
            pass

        publish(
            status="Failed",
            stage="Render failed",
            percent=None,
            error=str(exc),
            files=[],
            finished=time.time(),
        )

    return result


# ==========================================================
# PRIVATE WEB APPLICATION
# ==========================================================

@app.function(
    image=web_image,
    cpu=0.25,
    memory=512,
    scaledown_window=5,
    secrets=[modal.Secret.from_name("manim-render-auth")],
    volumes={"/outputs": volume},
)
@modal.asgi_app()
def web():

    from fastapi import (
        FastAPI, Depends, File, Form,
        HTTPException, Request, UploadFile
    )
    from fastapi.responses import (
        HTMLResponse, RedirectResponse, FileResponse
    )
    from fastapi.security import HTTPBasic, HTTPBasicCredentials

    api = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    basic = HTTPBasic()
    esc = html.escape

    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }

    def auth(c: HTTPBasicCredentials = Depends(basic)):
        password = os.environ.get("RENDER_PASSWORD", "")

        if (
            not password
            or not secrets.compare_digest(
                c.username.encode(), b"manim"
            )
            or not secrets.compare_digest(
                c.password.encode(), password.encode()
            )
        ):
            raise HTTPException(
                401,
                "Invalid login",
                headers={
                    "WWW-Authenticate":
                    'Basic realm="Manim Render Studio"'
                },
            )

    def check_post(request):
        if request.headers.get("sec-fetch-site") in (
            "cross-site", "same-site"
        ):
            raise HTTPException(
                403, "Open the studio directly in your browser."
            )

    def page(body):
        return HTMLResponse(
            '''<!doctype html>
            <html>
            <head>
            <meta charset="utf-8">
            <meta name="viewport"
                  content="width=device-width,initial-scale=1">
            <title>Manim Render Studio</title>
            <style>
            *{box-sizing:border-box}
            body{
                margin:0;
                background:#101114;
                color:#eee;
                font:16px system-ui,sans-serif;
            }
            main{
                max-width:760px;
                margin:auto;
                padding:24px;
            }
            h1{letter-spacing:-1px}
            p,small{color:#aaa}
            label{
                display:block;
                margin:15px 0 6px;
            }
            input,select,button,a.btn{
                display:block;
                width:100%;
                padding:12px;
                font:inherit;
                background:#1c1d21;
                color:#fff;
                border:1px solid #444;
                border-radius:8px;
            }
            button,a.btn{
                margin:12px 0;
                background:#eee;
                color:#111;
                font-weight:bold;
                text-align:center;
                text-decoration:none;
                cursor:pointer;
            }
            a{color:#ff9d8d}
            article{
                border-top:1px solid #444;
                padding:16px 0;
                overflow-wrap:anywhere;
            }
            .Queued{color:#fbbf24}
            .Rendering{color:#60a5fa}
            .Completed{color:#4ade80}
            .Failed{color:#f87171}
            progress{
                width:100%;
                height:14px;
                accent-color:#60a5fa;
            }
            pre{
                white-space:pre-wrap;
                overflow-wrap:anywhere;
                max-height:250px;
                overflow:auto;
                font-size:12px;
                background:#17181b;
                padding:10px;
            }
            summary{cursor:pointer}
            </style>
            </head>
            <body>
            <main>
            <h1>Manim Render Studio</h1>'''
            + body +
            '</main></body></html>',
            headers=headers,
        )

    def job_path(job):
        if not re.fullmatch(r"[a-f0-9]{32}", job):
            raise HTTPException(400, "Invalid job ID")
        return ROOT / job

    def get_state(job):
        state = jobs.get(
            "state:" + job,
            {
                "status": "Queued",
                "stage": "Waiting for cloud compute",
            },
        )

        if state["status"] in ("Completed", "Failed"):
            return state

        call_id = jobs.get("call:" + job)

        if not call_id:
            return state

        try:
            result = modal.FunctionCall.from_id(call_id).get(
                timeout=0
            )

        except modal.exception.FunctionTimeoutError:
            state = dict(
                state,
                status="Failed",
                error="Modal's 24-hour limit was reached.",
                finished=time.time(),
            )

        except modal.exception.RemoteError as exc:
            state = dict(
                state,
                status="Failed",
                error=str(exc),
                finished=time.time(),
            )

        except modal.exception.OutputExpiredError:
            return dict(
                state,
                lookup_error=(
                    "Modal result expired; check the Modal dashboard."
                ),
            )

        except TimeoutError:
            return state

        except Exception as exc:
            return dict(state, lookup_error=str(exc))

        else:
            state = dict(
                state,
                status="Failed" if result["error"] else "Completed",
                error=result["error"],
                files=result["files"],
                finished=time.time(),
            )

        jobs.put("state:" + job, state)
        return state

    def elapsed(seconds):
        seconds = max(0, int(seconds))
        h, r = divmod(seconds, 3600)
        m, s = divmod(r, 60)
        return f"{h}h {m:02d}m {s:02d}s"

    def result_links(job, files):
        return "".join(
            f'<a class="btn" href="/download/{job}/{int(f["index"])}">'
            f'Download {esc(f["name"])}</a>'
            for f in files
        )

    def job_html(job, meta, s):
        status = s["status"]

        body = (
            f'<article><strong>{esc(meta["name"])}</strong>'
            f' · <b class="{status}">{status}</b>'
        )

        start = s.get("started") or meta["created"]

        duration = elapsed(
            (s.get("finished") or time.time()) - start
        )

        body += (
            f'<p>{"Waiting" if status == "Queued" else "Elapsed"}'
            f': {duration}</p>'
        )

        if status == "Rendering":

            body += (
                f'<p>{esc(s.get("stage", "Manim running"))}</p>'
            )

            if s.get("percent") is not None:
                pct = int(s["percent"])

                body += (
                    f'<progress value="{pct}" max="100"></progress>'
                    f'<small>Last reported animation step: {pct}% '
                    f'(not whole video)</small>'
                )
            else:
                body += (
                    '<progress></progress>'
                    '<small>No frame percentage reported yet</small>'
                )

            body += (
                f'<p><small>Last update: '
                f'{elapsed(time.time() - s.get("updated", start))}'
                f' ago</small></p>'
            )

        if s.get("lookup_error"):
            body += (
                '<p>Last known status. Lookup unavailable: '
                + esc(s["lookup_error"]) + '</p>'
            )

        if s.get("error"):
            body += '<p>' + esc(s["error"]) + '</p>'

        if s.get("log"):
            body += (
                '<details open><summary>Latest render log</summary>'
                '<pre>' + esc(s["log"].replace("\r", "\n")) +
                '</pre></details>'
            )

        if status in ("Completed", "Failed"):

            body += result_links(job, s.get("files", []))

            body += (
                f'<p><a href="/log/{job}">Saved render log</a></p>'
                f'<form method="post" action="/delete/{job}" '
                'onsubmit="return confirm(\'Delete this job?\')">'
                '<button>Delete job</button></form>'
            )

        return body + '</article>'

    # ======================================================
    # MAIN DASHBOARD
    # ======================================================

    @api.get("/", dependencies=[Depends(auth)])
    def home():
        return page('''
        <p>Version 2.0 · Up to 24 hours per render</p>

        <form method="post" action="/render"
              enctype="multipart/form-data">

        <label>Python animation</label>
        <input type="file" name="file"
               accept=".py,text/x-python" required>

        <label>Renderer</label>
        <select name="renderer">
            <option value="auto">Auto</option>
            <option value="cairo">Cairo</option>
            <option value="opengl">OpenGL (CPU / Mesa)</option>
        </select>

        <label>Quality</label>
        <select name="quality">
            <option value="final">1080 × 1920 · 60 FPS</option>
            <option value="draft">540 × 960 · 30 FPS</option>
        </select>

        <label>Scene name (optional)</label>
        <input name="scene" maxlength="100"
               placeholder="All scenes">

        <button>Render video</button>
        </form>

        <small>Only upload trusted scripts.
        Source config may override CLI quality.</small>

        <h2>Render queue</h2>

        <small>Auto-refreshes every 8 seconds while visible.</small>

        <div id="jobs">Loading jobs…</div>

        <script>
        async function refresh(){
            if(!document.hidden){
                try{
                    const r = await fetch(
                        '/jobs', {cache:'no-store'}
                    );

                    if(!r.ok)
                        throw Error('Status unavailable');

                    document.getElementById('jobs').innerHTML
                        = await r.text();

                }catch(e){
                    console.warn(e);
                }
            }

            setTimeout(refresh,8000);
        }

        refresh();
        </script>
        ''')

    @api.get("/jobs", dependencies=[Depends(auth)])
    def dashboard():

        entries = [
            (k[5:], jobs.get(k))
            for k in jobs.keys()
            if k.startswith("meta:")
        ]

        entries = [
            (j, m) for j, m in entries
            if m is not None
        ]

        entries.sort(
            key=lambda item: item[1]["created"],
            reverse=True,
        )

        rows = [
            (j, m, get_state(j))
            for j, m in entries
        ]

        counts = " · ".join(
            f'{status}: '
            f'{sum(s["status"] == status for _, _, s in rows)}'
            for status in (
                "Rendering", "Queued", "Completed", "Failed"
            )
        )

        body = (
            f'<p>{counts}</p>' +
            (
                "".join(job_html(j, m, s) for j, m, s in rows)
                or '<p>No jobs submitted yet.</p>'
            )
        )

        return HTMLResponse(body, headers=headers)

    # ======================================================
    # UPLOAD AND SUBMIT JOB
    # ======================================================

    @api.post("/render", dependencies=[Depends(auth)])
    def start(
        request: Request,
        file: UploadFile = File(...),
        renderer: str = Form("auto"),
        quality: str = Form("final"),
        scene: str = Form(""),
    ):

        check_post(request)

        if (
            renderer not in ("auto", "cairo", "opengl")
            or quality not in ("final", "draft")
        ):
            raise HTTPException(400, "Invalid settings")

        scene = scene.strip()

        if scene and not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]{0,99}", scene
        ):
            raise HTTPException(400, "Invalid scene name")

        source = file.file.read(1024 * 1024 + 1)

        if not source or len(source) > 1024 * 1024:
            raise HTTPException(
                400, "Python file must be 1 MiB or smaller"
            )

        try:
            ast.parse(source)
        except (SyntaxError, ValueError) as exc:
            raise HTTPException(
                400, f"Invalid Python: {exc}"
            )

        job = uuid.uuid4().hex

        jobs.put(
            "meta:" + job,
            {
                "name": (file.filename or "animation.py")[:200],
                "created": time.time(),
            },
        )

        try:
            call = render_job.spawn(
                source,
                safe_filename(file.filename),
                scene,
                renderer,
                quality,
                job,
            )

        except Exception as exc:
            jobs.put(
                "state:" + job,
                {
                    "status": "Failed",
                    "error": str(exc),
                    "finished": time.time(),
                },
            )

        else:
            jobs.put("call:" + job, call.object_id)

        return RedirectResponse("/", status_code=303)

    # ======================================================
    # BACKWARD COMPATIBILITY WITH PREVIOUS JOB LINKS
    # ======================================================

    @api.get("/job/{call_id}", dependencies=[Depends(auth)])
    def old_status(call_id: str):

        if not re.fullmatch(r"fc-[A-Za-z0-9]+", call_id):
            raise HTTPException(400, "Invalid job ID")

        try:
            result = modal.FunctionCall.from_id(call_id).get(
                timeout=0
            )

        except modal.exception.FunctionTimeoutError:
            return page(
                '<p>Render timed out.</p>'
                '<a href="/">Dashboard</a>'
            )

        except TimeoutError:
            return page(
                '<p>Queued or rendering (legacy job).</p>'
                '<a href="">Refresh</a>'
            )

        except Exception as exc:
            return page(
                '<p>' + esc(str(exc)) + '</p>'
                '<a href="/">Dashboard</a>'
            )

        job = result["job"]

        return page(
            '<p>' + esc(result["error"] or "Completed") + '</p>'
            + result_links(job, result["files"])
            + f'<a href="/log/{job}">Saved render log</a>'
            + '<p><a href="/">Dashboard</a></p>'
        )

    # ======================================================
    # DOWNLOAD MP4
    # ======================================================

    @api.get(
        "/download/{job}/{index}",
        dependencies=[Depends(auth)],
    )
    def download(job: str, index: int):

        path = job_path(job) / f"{index}.mp4"

        volume.reload()

        if not path.is_file():
            raise HTTPException(
                404, "File no longer available"
            )

        return FileResponse(
            path,
            media_type="video/mp4",
            filename=f"manim-{job[:8]}-{index}.mp4",
        )

    # ======================================================
    # DOWNLOAD RENDER LOG
    # ======================================================

    @api.get("/log/{job}", dependencies=[Depends(auth)])
    def log(job: str):

        path = job_path(job) / "render.log"

        volume.reload()

        if not path.is_file():
            raise HTTPException(
                404, "No saved log available"
            )

        return FileResponse(
            path,
            media_type="text/plain",
            filename="render.log",
        )

    # ======================================================
    # DELETE COMPLETED OR FAILED JOBS
    # ======================================================

    @api.post("/delete/{job}", dependencies=[Depends(auth)])
    def delete(job: str, request: Request):

        check_post(request)

        path = job_path(job)

        if get_state(job)["status"] not in (
            "Completed", "Failed"
        ):
            raise HTTPException(
                409, "Job is still active"
            )

        volume.reload()

        if path.exists():
            shutil.rmtree(path)
            volume.commit()

        for prefix in ("meta:", "state:", "call:"):
            jobs.pop(prefix + job, None)

        return RedirectResponse("/", status_code=303)

    return api
