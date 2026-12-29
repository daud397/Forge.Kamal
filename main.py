"""HTTP layer. Thin on purpose - all the work is in pipeline.py."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import uuid

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

import agent, auth, budget, config, models, pipeline, store
from presets import PRESETS, SHOT_TEMPLATES

app = FastAPI(title="Listing Forge")
print(f"Kamal Forge build {config.BUILD} starting.", flush=True)
pool = ThreadPoolExecutor(max_workers=int(os.getenv("WORKERS", "2")))
store.init()
budget.init()

OPEN_PATHS = {"/login", "/favicon.ico"}


@app.middleware("http")
async def gate(request: Request, call_next):
    """Everything behind the password, if one is set."""
    path = request.url.path
    if path in OPEN_PATHS or auth.authorised(request):
        return await call_next(request)

    if path.startswith("/api/"):
        return JSONResponse({"error": "Not signed in."}, status_code=401)
    return auth.redirect_to_login()


@app.get("/login")
def login_form(request: Request):
    if auth.authorised(request):
        return RedirectResponse("/", status_code=303)
    return auth.login_page()


@app.post("/login")
def login_submit(request: Request, password: str = Form("")):
    ip = auth.client_ip(request)
    try:
        ok = auth.attempt(password, ip)
    except HTTPException as exc:
        return auth.login_page(exc.detail)

    if not ok:
        return auth.login_page("Wrong password.")

    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        auth.COOKIE, auth.issue(),
        max_age=auth.LIFETIME, httponly=True, samesite="lax",
        secure=os.getenv("HTTPS", "").lower() in ("1", "true", "yes"),
    )
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.COOKIE)
    return response


@app.get("/api/spend")
def spend():
    return budget.summary()



@app.get("/api/status")
def status():
    return {
        "build": config.BUILD,
        "mode": "live" if models.live() else "mock",
        "reasoning_model": config.REASONING_MODEL,
        "draft_model": config.DRAFT_MODEL,
        "final_model": config.FINAL_MODEL,
        "draft_size": f"{config.DRAFT_SIZE[0]}x{config.DRAFT_SIZE[1]}",
        "final_size": f"{config.FINAL_SIZE[0]}x{config.FINAL_SIZE[1]}",
        "tolerances": {"delta_e_pass": config.DELTA_E_PASS,
                       "delta_e_warn": config.DELTA_E_WARN,
                       "ssim_pass": config.SSIM_PASS},
        "auth": auth.required(),
        "templates": SHOT_TEMPLATES,
        "spend": budget.summary(),
        "presets": {k: {"label": v["label"],
                        "size": (f"{v['size'][0]}x{v['size'][1]}" if v["size"]
                                 else "original"),
                        "format": v["format"],
                        "generative": v["generative"],
                        "note": v["note"]} for k, v in PRESETS.items()},
    }


@app.post("/api/jobs")
async def create_job(files: list[UploadFile] = File(...), note: str = Form(""),
                     thread: str = Form("")):
    uploads = []
    if len(files) > 12:
        raise HTTPException(413, "Attach at most 12 files to one run.")
    for f in files:
        blob = await f.read(80 * 1024 * 1024 + 1)
        if len(blob) > 80 * 1024 * 1024:
            raise HTTPException(413, f"{f.filename} is over 80 MB.")
        uploads.append((f.filename or "upload", blob))

    if not uploads:
        raise HTTPException(400, "No files received.")

    # A thread is the chat the seller is in. Without one, every upload was an
    # island: "do the same with this one" had nothing to point at, and a
    # follow-up could pick up a stranger's last run instead of their own.
    thread = (thread or "").strip() or uuid.uuid4().hex[:12]

    job_id = store.create({"created_at": None, "thread": thread})
    pipeline.queue(job_id)
    pool.submit(pipeline.run_auto, job_id, uploads, note)
    return {"job_id": job_id, "thread": thread}


@app.post("/api/jobs/describe")
def describe_job(description: str = Form(...)):
    """Start a run with no upload - just a sentence about the product."""
    text = description.strip()
    if len(text) < 3:
        raise HTTPException(400, "Describe the product in a few words.")

    thread = uuid.uuid4().hex[:12]
    job_id = store.create({"created_at": None, "mode": "scratch", "thread": thread})
    pipeline.queue(job_id)
    pool.submit(pipeline.run_describe, job_id, text)
    return {"job_id": job_id, "thread": thread}


@app.get("/api/jobs")
def list_jobs(project: str | None = None):
    return {"jobs": store.recent(project=project)}


@app.post("/api/jobs/{job_id}/rating")
def set_verdict(job_id: str, rating: str = Form(...)):
    """Was this one usable? The only signal Forge has ever had is spend.

    Recording it does two things: the thread prefers an accepted run when it
    carries context forward, and over time these become the examples worth
    reusing rather than everyone re-deriving the same prompt.
    """
    if not store.get(job_id):
        raise HTTPException(404, "No such job.")
    if rating not in ("good", "bad", ""):
        raise HTTPException(400, "Rating must be good, bad or empty.")
    store.update(job_id, rating=rating or None)
    return {"ok": True, "rating": rating}


@app.get("/api/projects")
def list_projects():
    return {"projects": store.projects()}


@app.post("/api/jobs/{job_id}/project")
def set_project(job_id: str, name: str = Form("")):
    """File a run under a project, or clear it with an empty name."""
    if not store.get(job_id):
        raise HTTPException(404, "No such run.")
    store.update(job_id, project=name.strip()[:60])
    return {"ok": True}


@app.get("/api/usage")
def usage():
    return {"summary": budget.summary(), "days": budget.history()}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    state = store.get(job_id)
    if not state:
        raise HTTPException(404, "No such job.")
    state["busy"] = pipeline.busy(job_id)
    # The real pixel size of the finished image, shown on the download button
    # so nobody has to guess whether "full size" is actually full size.
    if state.get("final_file"):
        try:
            from PIL import Image
            with Image.open(pipeline.job_dir(job_id) / state["final_file"]) as im:
                w, h = im.size
            edge = max(w, h)
            if edge < config.DELIVER_EDGE:
                k = config.DELIVER_EDGE / edge
                w, h = round(w * k), round(h * k)
            state["final_px"] = f"{w}x{h}"
        except Exception:
            pass
    return state


MASK_LIMIT = 20 * 1024 * 1024


async def _small(upload: UploadFile | None) -> bytes | None:
    """A painted mask is a few hundred KB; anything near this is not a mask."""
    if not upload:
        return None
    blob = await upload.read(MASK_LIMIT + 1)
    if len(blob) > MASK_LIMIT:
        raise HTTPException(413, "That mask is too large.")
    return blob


@app.post("/api/jobs/{job_id}/finalise")
async def finalise(job_id: str,
                   draft_index: int = Form(...),
                   instruction: str = Form(""),
                   presets: str = Form(""),
                   mask: UploadFile | None = File(None)):
    if not store.get(job_id):
        raise HTTPException(404, "No such job.")

    painted = await _small(mask)
    wanted = [p.strip() for p in presets.split(",") if p.strip() in PRESETS]

    pipeline.queue(job_id)
    pool.submit(pipeline.run_finalise, job_id, draft_index, instruction, painted, wanted)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/enhance")
async def enhance(job_id: str,
                  instruction: str = Form(""),
                  action: str = Form("edit"),
                  scale: float = Form(2.0),
                  presets: str = Form(""),
                  detail: str = Form(""),
                  source: str = Form(""),
                  strength: float = Form(0.85),
                  region: UploadFile | None = File(None)):
    """Work on the image this run already has, with no drafting round."""
    if not store.get(job_id):
        raise HTTPException(404, "No such run.")
    if action not in ("edit", "upscale"):
        raise HTTPException(400, "action must be 'edit' or 'upscale'.")

    wanted = [p.strip() for p in presets.split(",") if p.strip() in PRESETS]
    painted = await _small(region)

    want_detail = None if detail == "" else detail.lower() in ("1", "true", "yes")
    pipeline.queue(job_id)
    pool.submit(pipeline.run_enhance, job_id, instruction, action,
                max(1.0, min(4.0, scale)), wanted, painted, want_detail,
                source.strip() or None, max(0.0, min(1.0, strength)))
    return {"ok": True}


@app.post("/api/jobs/{job_id}/rerun")
def rerun(job_id: str):
    """Repeat a run from its original inputs, leaving the first one intact."""
    old = store.get(job_id)
    if not old:
        raise HTTPException(404, "No such run.")

    new_id = store.create({"created_at": None, "mode": old.get("mode", "edit"),
                           "thread": old.get("thread") or job_id})
    pipeline.queue(new_id)
    pool.submit(pipeline.run_rerun, job_id, new_id)
    return {"job_id": new_id}


@app.post("/api/jobs/{job_id}/use-as-is")
def use_as_is(job_id: str, draft_index: int = Form(...), presets: str = Form("")):
    """Take a draft exactly as it is. No generation, no cost."""
    if not store.get(job_id):
        raise HTTPException(404, "No such run.")
    wanted = [p.strip() for p in presets.split(",") if p.strip() in PRESETS]
    pipeline.queue(job_id)
    pool.submit(pipeline.run_use_as_is, job_id, draft_index, wanted)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/redraft")
def redraft(job_id: str):
    """Another set of options from the same brief."""
    if not store.get(job_id):
        raise HTTPException(404, "No such run.")
    pipeline.queue(job_id)
    pool.submit(pipeline.run_redraft, job_id)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/export")
def export(job_id: str, presets: str = Form(...)):
    if not store.get(job_id):
        raise HTTPException(404, "No such run.")
    wanted = [p.strip() for p in presets.split(",") if p.strip() in PRESETS]
    if not wanted:
        raise HTTPException(400, "No valid presets named.")
    pipeline.queue(job_id)
    pool.submit(pipeline.run_export, job_id, wanted)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/chat")
def chat(job_id: str, message: str = Form(...)):
    if not store.get(job_id):
        raise HTTPException(404, "No such job.")
    if not message.strip():
        raise HTTPException(400, "Empty message.")
    try:
        return agent.respond(job_id, message.strip(), pool)
    except Exception as exc:
        return {"reply": f"That failed: {exc}", "actions": []}


@app.get("/api/jobs/{job_id}/file/{name}")
def job_file(job_id: str, name: str, full: int = 0, w: int = 0, fmt: str = "png"):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Bad filename.")
    if not pipeline.JOB_ID.match(job_id) or not store.get(job_id):
        raise HTTPException(404, "No such run.")
    path = pipeline.job_dir(job_id) / name
    if not path.exists():
        raise HTTPException(404, "No such file.")

    # full=1 is what the download button asks for. The image on screen is the
    # generator's own output; a listing wants a bigger file than that, and if
    # we do not enlarge it here the marketplace or the browser will, worse.
    # w=<px> is what the page asks for when it only needs to show the image.
    if w and not full and not name.startswith("export_") and name != "exports.zip":
        try:
            return FileResponse(pipeline.preview_copy(job_id, name, w))
        except Exception:
            pass

    if full and not name.startswith("export_"):
        try:
            out = pipeline.delivery_copy(job_id, name, "tiff" if fmt == "tiff" else "png")
            stem = name.rsplit(".", 1)[0]
            return FileResponse(out, filename=f"kamal-forge-{job_id}-{stem}{out.suffix}")
        except Exception:
            pass                       # a bad enlarge should never block a download
    return FileResponse(path)


@app.exception_handler(Exception)
def unhandled(request, exc):
    return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)


# The front-end files (and the self-hosted fonts) are served by name rather than by mounting this
# directory. A static mount here would sit on top of the source tree and hand
# out auth.py and config.py to anyone who guessed the filename.
FRONTEND = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "studio.js": "text/javascript; charset=utf-8",
    "fonts.css": "text/css; charset=utf-8",
    "archivo-latin-400-500-600-700.woff2": "font/woff2",
    "archivo-latin-ext-400-500-600-700.woff2": "font/woff2",
}


@app.get("/")
def index():
    return FileResponse(config.ROOT / "index.html", media_type=FRONTEND["index.html"])


@app.get("/{filename}")
def frontend(filename: str):
    media_type = FRONTEND.get(filename)
    if not media_type:
        raise HTTPException(404, "Not found.")
    return FileResponse(config.ROOT / filename, media_type=media_type)
