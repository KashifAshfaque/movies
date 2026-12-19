import os
import pickle
import requests
from threading import Lock
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, render_template, request, jsonify

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(BASE_DIR, "model")
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()
FALLBACK_POSTER = "/static/no-poster.svg"

models = {}
model_lock = Lock()
poster_cache = {}
trailer_cache = {}


# ================= MODEL LOADING =================

def load_models(*names):
    with model_lock:
        for name in names:
            if name not in models:
                path = os.path.join(MODEL_DIR, name + ".pkl")

                with open(path, "rb") as f:
                    model = pickle.load(f)

                if model is None:
                    raise ValueError(f"Invalid model: {name}")

                if name == "movie_list":
                    model = model.reset_index(drop=True)

                models[name] = model
                print(f"Successfully loaded: {name}.pkl")


@app.before_request
def ensure_models():
    required = {
        "home_feed_route": ("movie_meta",),
        "suggest_route": ("movie_list",),
        "recommend_route": (
            "movie_list", "recommendations"
        ),
        "movie_detail_route": (
            "movie_meta", "movie_list", "recommendations"
        )
    }.get(request.endpoint, ())

    try:
        load_models(*required)
    except Exception:
        app.logger.exception("Model loading failed")
        return jsonify({
            "error": "Model loading failed. Check Vercel logs."
        }), 503


# ================= POSTERS =================

def fetch_poster(movie_id):

    movie_id = int(movie_id)

    if movie_id in poster_cache:
        return poster_cache[movie_id]

    api_key = os.getenv("TMDB_API_KEY", "").strip()

    if not api_key:
        print("[TMDB] API KEY MISSING")
        return FALLBACK_POSTER

    url = f"https://api.themoviedb.org/3/movie/{movie_id}"

    for attempt in range(3):

        try:

            response = requests.get(
                url,
                params={
                    "api_key": api_key,
                    "language": "en-US"
                },
                timeout=(5, 10)
            )

            print(
                f"[TMDB] Movie: {movie_id} "
                f"Status: {response.status_code}"
            )

            if response.status_code == 200:

                poster_path = response.json().get(
                    "poster_path"
                )

                if poster_path:

                    poster_url = (
                        f"https://image.tmdb.org/t/p/w500"
                        f"{poster_path}"
                    )

                    poster_cache[movie_id] = poster_url

                    return poster_url

                return FALLBACK_POSTER

            if response.status_code in (401, 403, 404):

                return FALLBACK_POSTER

        except (requests.RequestException, ValueError) as e:

            print(
                f"[TMDB ERROR] {type(e).__name__}"
            )

        if attempt < 2:

            import time
            time.sleep(attempt + 1)

    return FALLBACK_POSTER


def fetch_posters(movie_ids):
    with ThreadPoolExecutor(max_workers=6) as executor:
        posters = list(executor.map(fetch_poster, movie_ids))

    return dict(zip(movie_ids, posters))


# ================= TRAILERS =================

def fetch_trailer(movie_id):
    movie_id = int(movie_id)

    if movie_id in trailer_cache:
        return trailer_cache[movie_id]

    if not TMDB_API_KEY:
        return None

    try:
        response = requests.get(
            f"https://api.themoviedb.org/3/movie/{movie_id}/videos",
            params={
                "api_key": TMDB_API_KEY,
                "language": "en-US"
            },
            timeout=(3, 5)
        )

        if response.status_code != 200:
            return None

        videos = [
            v for v in response.json().get("results", [])
            if v.get("site") == "YouTube"
        ]

        trailer = next(
            (v for v in videos
             if v.get("type") == "Trailer"
             and v.get("official")), None
        ) or next(
            (v for v in videos
             if v.get("type") == "Trailer"), None
        ) or (videos[0] if videos else None)

        key = trailer.get("key") if trailer else None
        trailer_cache[movie_id] = key

        return key

    except (requests.RequestException, ValueError):
        return None


# ================= FIND MOVIE =================

def find_title(typed):
    movies = models["movie_list"]
    typed = typed.strip()

    exact = movies[movies["title"] == typed]

    if not exact.empty:
        return exact.iloc[0]["title"]

    lower = typed.lower()

    matches = movies[
        movies["title"].str.lower() == lower
    ]

    if not matches.empty:
        return matches.iloc[0]["title"]

    partial = movies[
        movies["title"].str.lower().str.contains(
            lower, na=False, regex=False
        )
    ]

    if not partial.empty:
        return partial.iloc[0]["title"]

    return None


# ================= RECOMMENDATIONS =================

def recommend(title):
    movies = models["movie_list"]
    recommendations = models["recommendations"]

    matches = movies[movies["title"] == title]

    if matches.empty:
        return []

    index = matches.index[0]
    top_movies = recommendations[index]

    rows = [
        movies.iloc[int(i)] for i, score in top_movies
    ]

    ids = [int(row["movie_id"]) for row in rows]
    posters = fetch_posters(ids)

    results = []

    for (i, score), row in zip(top_movies, rows):
        mid = int(row["movie_id"])

        results.append({
            "title": row["title"],
            "movie_id": mid,
            "poster": posters.get(mid, FALLBACK_POSTER),
            "score": round(float(score), 3)
        })

    return results


# ================= HOME PAGE =================

@app.route("/")
def home():
    return render_template("index.html")


# ================= SEARCH SUGGESTIONS =================

@app.route("/suggest")
def suggest_route():
    q = (request.args.get("q") or "").strip().lower()

    if not q:
        return jsonify({"results": []})

    movies = models["movie_list"]

    matches = movies[
        movies["title"].str.lower().str.contains(
            q, na=False, regex=False
        )
    ]

    return jsonify({
        "results": matches["title"].tolist()[:8]
    })


# ================= HOME FEED =================

@app.route("/home-feed")
def home_feed_route():
    category = request.args.get("category", "trending")

    limit = request.args.get("limit", 18, type=int)
    limit = max(1, min(limit, 50))

    df = models["movie_meta"].copy()

    if category == "top_rated":
        df = df[df["vote_count"] >= 100].sort_values(
            "vote_average", ascending=False
        )

    elif category == "popular":
        df = df.sort_values(
            "popularity", ascending=False
        )

    else:
        df = df.sort_values(
            ["popularity", "vote_average"],
            ascending=False
        )

    df = df.head(limit)

    ids = df["movie_id"].astype(int).tolist()
    posters = fetch_posters(ids)

    results = []

    for _, row in df.iterrows():
        mid = int(row["movie_id"])

        results.append({
            "movie_id": mid,
            "title": row["title"],
            "poster": posters.get(mid, FALLBACK_POSTER),
            "vote_average": round(
                float(row["vote_average"]), 1
            )
        })

    return jsonify({
        "category": category,
        "results": results
    })


# ================= MOVIE DETAILS =================

@app.route("/movie/<int:movie_id>")
def movie_detail_route(movie_id):
    meta = models["movie_meta"]
    movies = models["movie_list"]

    matches = meta[meta["movie_id"] == movie_id]

    if matches.empty:
        return jsonify({
            "error": "Movie not found"
        }), 404

    row = matches.iloc[0]

    list_row = movies[
        movies["movie_id"] == movie_id
    ]

    recs = (
        recommend(list_row.iloc[0]["title"])
        if not list_row.empty else []
    )

    return jsonify({
        "movie_id": int(row["movie_id"]),
        "title": row["title"],
        "overview": row["overview"],
        "genres": row["genres"],
        "release_date": row["release_date"],
        "vote_average": round(
            float(row["vote_average"]), 1
        ),
        "poster": fetch_poster(movie_id),
        "trailer_key": fetch_trailer(movie_id),
        "recommendations": recs
    })


# ================= RECOMMEND API =================

@app.route("/recommend", methods=["POST"])
def recommend_route():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        data = {}

    typed = request.form.get("title") or data.get("title")

    if not isinstance(typed, str) or not typed.strip():
        return jsonify({
            "error": "Movie title required"
        }), 400

    title = find_title(typed)

    if not title:
        return jsonify({
            "error": "Movie not found"
        }), 404

    movies = models["movie_list"]

    matched_id = int(
        movies[movies["title"] == title].iloc[0]["movie_id"]
    )

    return jsonify({
        "matched_title": title,
        "matched_id": matched_id,
        "results": recommend(title)
    })


# ================= ERROR HANDLING =================

@app.errorhandler(404)
def not_found(error):
    return jsonify({
        "error": "Resource not found"
    }), 404


@app.errorhandler(500)
def internal_error(error):
    return jsonify({
        "error": "Server error. Check Vercel logs."
    }), 500


# ================= START SERVER =================

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        threaded=True
    )
