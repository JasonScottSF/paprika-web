import re
import urllib.parse
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request, Query
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import db

app = FastAPI(title="Paprika Web")

STATIC_DIR = Path(__file__).parent / "static"
TEMPLATES_DIR = Path(__file__).parent / "templates"

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


# ── Jinja2 filters ────────────────────────────────────────────────────────────

def _stars_filter(rating):
    r = int(rating or 0)
    return "★" * r + "☆" * (5 - r)

templates.env.filters["stars"] = _stars_filter
templates.env.globals["urlencode"] = urllib.parse.quote


# ── Photo serving ─────────────────────────────────────────────────────────────

@app.get("/photos/{recipe_uid}/{filename}")
async def serve_photo(recipe_uid: str, filename: str):
    path = db.PHOTOS_DIR / recipe_uid / filename
    if not path.exists():
        path = db.PHOTOS_DIR / recipe_uid / (filename + ".jpg")
    if not path.exists():
        return RedirectResponse("/static/no-photo.svg")
    return FileResponse(path)


# ── Autocomplete API ─────────────────────────────────────────────────────────

@app.get("/api/autocomplete")
async def autocomplete(q: str = Query("")):
    results = db.autocomplete_ingredients(q)
    return JSONResponse([{"name": r} for r in results])


# ── Voice / automation API ───────────────────────────────────────────────────
# JSON for consumers that are not a browser. Built for a kitchen voice
# assistant: it needs a recipe as an ORDERED LIST OF STEPS it can walk through
# one at a time, not a page of HTML.
#
# Paprika stores ingredients and directions as newline-separated text, one item
# or one step per line, so the split is exact rather than a guess. No parsing
# heuristics and no language model in the path.


def _lines(text: Optional[str]) -> list[str]:
    """Newline-separated Paprika text to a clean list, blanks dropped."""
    if not text:
        return []
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def _norm(text: Optional[str]) -> str:
    """Lowercase, punctuation to spaces. "Chicken-Zucchini Meatballs" and
    "chicken zucchini meatballs" have to match, and a SQL LIKE on the raw
    phrase will not do it — the hyphen defeats it."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _rank(query: str, rows: list[dict]) -> list[dict]:
    """Rank by how much of the query the NAME accounts for.

    Someone asking for "chicken piccata" wants the dish, not every recipe that
    happens to contain chicken. Recipes matching every word of the query rank
    above partial matches, then by rating, then alphabetically for stability.
    """
    tokens = _norm(query).split()
    if not tokens:
        return []
    scored = []
    for r in rows:
        name = _norm(r.get("ZNAME"))
        hits = sum(1 for t in tokens if t in name)
        if hits:
            scored.append((-(hits == len(tokens)), -hits,
                           -(r.get("ZRATING") or 0), r.get("ZNAME") or "", r))
    scored.sort(key=lambda x: x[:4])
    return [x[4] for x in scored]


def _recipe_json(r: dict) -> dict:
    return {
        "uid": r.get("ZUID"),
        "name": r.get("ZNAME"),
        "servings": r.get("ZSERVINGS") or None,
        "prep_time": r.get("ZPREPTIME") or None,
        "cook_time": r.get("ZCOOKTIME") or None,
        "total_time": r.get("ZTOTALTIME") or None,
        "difficulty": r.get("ZDIFFICULTY") or None,
        "rating": r.get("ZRATING") or 0,
        "categories": r.get("categories_list") or [],
        "source": r.get("ZSOURCE") or r.get("source_domain") or None,
        "source_url": r.get("ZSOURCEURL") or None,
        "description": r.get("ZDESCRIPTIONTEXT") or None,
        "notes": r.get("ZNOTES") or None,
        "ingredients": _lines(r.get("ZINGREDIENTS")),
        "directions": _lines(r.get("ZDIRECTIONS")),
        "photo_url": r.get("photo_url"),
    }


@app.get("/api/search")
async def api_search(q: str = Query(""), limit: int = Query(10, ge=1, le=50)):
    if not q.strip():
        return JSONResponse([])
    ranked = _rank(q, db.get_recipes())[:limit]
    out = []
    for r in ranked:
        # The list query does not select ZDIRECTIONS, so a step count needs the
        # full row. Only fetched for the handful actually being returned.
        full = db.get_recipe(r.get("ZUID")) or {}
        out.append({"uid": r.get("ZUID"), "name": r.get("ZNAME"),
                    "rating": r.get("ZRATING") or 0,
                    "steps": len(_lines(full.get("ZDIRECTIONS")))})
    return JSONResponse(out)


@app.get("/api/recipe/{uid}")
async def api_recipe(uid: str):
    r = db.get_recipe(uid)
    if not r:
        return JSONResponse({"error": "not found", "uid": uid}, status_code=404)
    return JSONResponse(_recipe_json(r))


@app.get("/api/voice/lookup")
async def api_voice_lookup(q: str = Query(...)):
    """Search and return the best match in FULL, in one request.

    A voice assistant asking "start a recipe for chicken piccata" should not
    need two round trips and an intermediate id to hold onto. Returns the same
    shape as /api/recipe plus the runners-up, so a caller can offer them if it
    picked wrong.
    """
    ranked = _rank(q, db.get_recipes())
    if not ranked:
        return JSONResponse({"found": False, "query": q, "matches": []},
                            status_code=404)
    best = db.get_recipe(ranked[0].get("ZUID")) or ranked[0]
    payload = _recipe_json(best)
    payload["found"] = True
    payload["query"] = q
    payload["matches"] = [{"uid": r.get("ZUID"), "name": r.get("ZNAME")}
                          for r in ranked[1:6]]
    return JSONResponse(payload)


# ── Redirect root ─────────────────────────────────────────────────────────────

@app.get("/", response_class=RedirectResponse)
async def index():
    return RedirectResponse("/recipes")


# ── Recipes ───────────────────────────────────────────────────────────────────

@app.get("/recipes", response_class=HTMLResponse)
async def recipes(
    request: Request,
    q: Optional[str] = Query(None),
    cat: Optional[int] = Query(None),
    favorites: bool = Query(False),
    sort: str = Query("name"),
    view: str = Query("list"),
):
    categories = [dict(r) for r in db.get_categories()]
    recipe_list = db.get_recipes(category_pk=cat, favorites=favorites, search=q, sort=sort)

    ctx = {
        "request": request,
        "recipes": recipe_list,
        "categories": categories,
        "active_cat": cat,
        "favorites": favorites,
        "sort": sort,
        "view": view,
        "q": q or "",
        "count": len(recipe_list),
        "total": sum(c["count"] for c in categories),
    }

    if request.headers.get("HX-Request"):
        tmpl = "partials/recipe_list.html" if view == "list" else "partials/recipe_cards.html"
        return templates.TemplateResponse(tmpl, ctx)

    return templates.TemplateResponse("recipes.html", ctx)


@app.get("/recipes/{uid}", response_class=HTMLResponse)
async def recipe_detail(request: Request, uid: str):
    recipe = db.get_recipe(uid)
    if not recipe:
        return HTMLResponse("Recipe not found", status_code=404)

    recipe["ingredients_list"] = [
        line for line in (recipe.get("ZINGREDIENTS") or "").splitlines() if line.strip()
    ]
    recipe["directions_list"] = [
        p.strip() for p in (recipe.get("ZDIRECTIONS") or "").split("\n\n") if p.strip()
    ]

    return templates.TemplateResponse("recipe.html", {"request": request, "recipe": recipe})


# ── Ingredient browsing ──────────────────────────────────────────────────────

@app.get("/ingredient/{name}", response_class=HTMLResponse)
async def ingredient_detail(request: Request, name: str):
    decoded = urllib.parse.unquote(name)
    recipe_list = db.get_recipes(ingredient=decoded, sort="rating")
    categories = [dict(r) for r in db.get_categories()]
    return templates.TemplateResponse("ingredient.html", {
        "request": request,
        "ingredient": decoded,
        "recipes": recipe_list,
        "categories": categories,
        "count": len(recipe_list),
        "total": sum(c["count"] for c in categories),
    })


# ── Ingredient finder ─────────────────────────────────────────────────────────

@app.get("/suggest", response_class=HTMLResponse)
async def suggest(
    request: Request,
    ingredients: list[str] = Query(default=[]),
    mode: str = Query("best"),
):
    categories = [dict(r) for r in db.get_categories()]
    validation = db.validate_ingredients(ingredients) if ingredients else None
    results = []
    if ingredients and validation and validation["valid"]:
        results = db.suggest_recipes(ingredients, mode=mode)

    ctx = {
        "request": request,
        "ingredients": ingredients,
        "mode": mode,
        "validation": validation,
        "results": results,
        "categories": categories,
        "total": sum(c["count"] for c in categories),
    }

    if request.headers.get("HX-Request") and "HX-Target" in request.headers:
        return templates.TemplateResponse("partials/suggest_results.html", ctx)

    return templates.TemplateResponse("suggest.html", ctx)


