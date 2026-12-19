import os
import time
import pickle
import requests

from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from flask import Flask, render_template, request, jsonify
from dotenv import load_dotenv
from huggingface_hub import hf_hub_download

load_dotenv()

app = Flask(__name__)

# ==================== CONFIGURATION ====================import os
import time
import pickle
import requests

from threading import Lock
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, render_template, request, jsonify
from dotenv import load_dotenv

# ==================== CONFIGURATION ====================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

load_dotenv(os.path.join(BASE_DIR, ".env"))

app = Flask(__name__)

MODEL_DIR = os.path.join(BASE_DIR, "model")

TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()

FALLBACK_POSTER = "/static/no-poster.svg"

movie_list = None
movie_meta = None
recommendations = None

model_lock = Lock()

poster_cache = {}
trailer_cache = {}


# ==================== MODEL LOADING ====================

def load_models(*names):

    with model_lock:

        for name in names:

            if globals()[name] is not None:
                continue

            filename = name + ".pkl"

            path = os.path.join(
                MODEL_DIR,
                filename
            )

            try:

                print(f"[MODEL] Loading {filename}")

                with open(path, "rb") as f:

                    model = pickle.load(f)

                if model is None:

                    raise ValueError(
                        f"{filename} contains None"
                    )

                if name == "movie_list":

                    model = model.reset_index(drop=True)

                globals()[name] = model

                print(
                    f"[MODEL] Successfully loaded {filename}"
                )

            except Exception:

                app.logger.exception(
                    "Failed to load model: %s",
                    filename
                )

                raise


# ==================== AUTOMATIC MODEL LOADING ====================

@app.before_request
def ensure_required_models():

    required = {

        "home_feed_route": (
            "movie_meta",
        ),

        "suggest_route": (
            "movie_list",
        ),

        "movie_detail_route": (
            "movie_meta",
            "movie_list",
            "recommendations"
        ),

        "recommend_route": (
            "movie_list",
            "recommendations"
        )

    }.get(request.endpoint, ())

    if required:

        try:

            load_models(*required)

        except Exception:

            return jsonify({

                "error": "Movie model unavailable. Check Vercel logs."

            }), 503


# ==================== POSTER FETCHING ====================

def fetch_poster(movie_id):

    movie_id = int(movie_id)

    if movie_id in poster_cache:

        return poster_cache[movie_id]

    if not TMDB_API_KEY:

        return FALLBACK_POSTER

    url = (
        f"https://api.themoviedb.org/3/movie/{movie_id}"
    )

    for attempt in range(3):

        try:

            response = requests.get(

                url,

                params={
                    "api_key": TMDB_API_KEY,
                    "language": "en-US"
                },

                timeout=10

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
                f"Poster error: {movie_id}, "
                f"{type(e).__name__}"
            )

        if attempt < 2:

            time.sleep(2 ** attempt)

    return FALLBACK_POSTER


# ==================== PARALLEL POSTERS ====================

def fetch_posters_parallel(movie_ids):

    with ThreadPoolExecutor(max_workers=4) as executor:

        posters = list(
            executor.map(fetch_poster, movie_ids)
        )

    return dict(zip(movie_ids, posters))


# ==================== TRAILER FETCHING ====================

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

            timeout=10

        )

        if response.status_code != 200:

            return None

        videos = response.json().get("results", [])

        youtube_videos = [

            video for video in videos

            if video.get("site") == "YouTube"

        ]

        trailer = next(

            (
                video for video in youtube_videos

                if video.get("type") == "Trailer"

                and video.get("official")
            ),

            None

        ) or next(

            (
                video for video in youtube_videos

                if video.get("type") == "Trailer"
            ),

            None

        ) or (

            youtube_videos[0]

            if youtube_videos

            else None

        )

        key = trailer.get("key") if trailer else None

        trailer_cache[movie_id] = key

        return key

    except (requests.RequestException, ValueError) as e:

        print(
            f"Trailer error: {movie_id}, "
            f"{type(e).__name__}"
        )

        return None


# ==================== FIND MOVIE ====================

def find_title(typed):

    typed = typed.strip()

    exact = movie_list[
        movie_list["title"] == typed
    ]

    if not exact.empty:

        return exact.iloc[0]["title"]

    lower_typed = typed.lower()

    matches = movie_list[

        movie_list["title"].str.lower() == lower_typed

    ]

    if not matches.empty:

        return matches.iloc[0]["title"]

    partial = movie_list[

        movie_list["title"].str.lower().str.contains(
            lower_typed,
            na=False,
            regex=False
        )

    ]

    if not partial.empty:

        return partial.iloc[0]["title"]

    return None


# ==================== RECOMMEND MOVIES ====================

def recommend(title):

    matches = movie_list[
        movie_list["title"] == title
    ]

    if matches.empty:

        return []

    index = matches.index[0]

    # Directly use optimized recommendation model

    movie_indices = recommendations[index]

    rows = [

        movie_list.iloc[int(i)]

        for i, _ in movie_indices

    ]

    movie_ids = [

        int(row["movie_id"])

        for row in rows

    ]

    posters = fetch_posters_parallel(movie_ids)

    results = []

    for (i, score), row in zip(movie_indices, rows):

        mid = int(row["movie_id"])

        results.append({

            "title": row["title"],

            "movie_id": mid,

            "poster": posters.get(
                mid,
                FALLBACK_POSTER
            ),

            "score": round(float(score), 3)

        })

    return results


# ==================== HOME PAGE ====================

@app.route("/")
def home():

    return render_template("index.html")


# ==================== SEARCH SUGGESTIONS ====================

@app.route("/suggest")
def suggest_route():

    q = (
        request.args.get("q") or ""
    ).strip().lower()

    if not q:

        return jsonify({
            "results": []
        })

    matches = movie_list[

        movie_list["title"].str.lower().str.contains(
            q,
            na=False,
            regex=False
        )

    ]

    return jsonify({

        "results": matches["title"].tolist()[:8]

    })


# ==================== HOME FEED ====================

@app.route("/home-feed")
def home_feed_route():

    category = request.args.get(
        "category",
        "trending"
    )

    limit = request.args.get(
        "limit",
        18,
        type=int
    )

    limit = max(1, min(limit, 50))

    df = movie_meta.copy()

    if category == "top_rated":

        df = df[
            df["vote_count"] >= 100
        ].sort_values(

            "vote_average",

            ascending=False

        )

    elif category == "popular":

        df = df.sort_values(

            "popularity",

            ascending=False

        )

    else:

        df = df.sort_values(

            ["popularity", "vote_average"],

            ascending=False

        )

    df = df.head(limit)

    movie_ids = df["movie_id"].astype(int).tolist()

    posters = fetch_posters_parallel(movie_ids)

    results = []

    for _, row in df.iterrows():

        mid = int(row["movie_id"])

        results.append({

            "movie_id": mid,

            "title": row["title"],

            "poster": posters.get(
                mid,
                FALLBACK_POSTER
            ),

            "vote_average": round(
                float(row["vote_average"]),
                1
            )

        })

    return jsonify({

        "category": category,

        "results": results

    })


# ==================== MOVIE DETAILS ====================

@app.route("/movie/<int:movie_id>")
def movie_detail_route(movie_id):

    meta_row = movie_meta[

        movie_meta["movie_id"] == movie_id

    ]

    if meta_row.empty:

        return jsonify({

            "error": "Movie not found"

        }), 404

    row = meta_row.iloc[0]

    list_row = movie_list[

        movie_list["movie_id"] == movie_id

    ]

    recs = (

        recommend(list_row.iloc[0]["title"])

        if not list_row.empty

        else []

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


# ==================== RECOMMEND API ====================

@app.route("/recommend", methods=["POST"])
def recommend_route():

    data = request.get_json(silent=True)

    if not isinstance(data, dict):

        data = {}

    typed = (

        request.form.get("title")

        or data.get("title")

    )

    if not isinstance(typed, str) or not typed.strip():

        return jsonify({

            "error": "Movie title required"

        }), 400

    matched_title = find_title(
        typed.strip()
    )

    if not matched_title:

        return jsonify({

            "error": "Movie not found in dataset"

        }), 404

    matched_id = int(

        movie_list[
            movie_list["title"] == matched_title
        ].iloc[0]["movie_id"]

    )

    return jsonify({

        "matched_title": matched_title,

        "matched_id": matched_id,

        "results": recommend(matched_title)

    })


# ==================== ERROR HANDLING ====================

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


# ==================== START SERVER ====================

if __name__ == "__main__":

    print("Movie Recommendation System")

    print("Using optimized recommendation model")

    app.run(

        host="127.0.0.1",

        port=5000,

        debug=False,

        threaded=True

    )

TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()

HF_TOKEN = os.getenv("HF_TOKEN")

HF_REPO_ID = (
    os.getenv("HF_REPO_ID", "Kasif91234/movie").strip()
    or "Kasif91234/movie"
)

HF_CACHE_DIR = "/tmp/movie-hf-cache"

FALLBACK_POSTER = "/static/no-poster.svg"

movie_list = None
similarity = None
movie_meta = None

model_lock = Lock()

poster_cache = {}
trailer_cache = {}


# ==================== LOAD MODELS ====================

def load_models(*names):

    with model_lock:

        for name in names:

            if globals()[name] is not None:
                continue

            filename = name + ".pkl"

            try:

                print(f"[MODEL] Downloading {filename}")

                path = hf_hub_download(
                    repo_id=HF_REPO_ID,
                    filename=filename,
                    cache_dir=HF_CACHE_DIR,
                    token=HF_TOKEN or None
                )

                with open(path, "rb") as f:
                    model = pickle.load(f)

                if model is None:
                    raise ValueError("Model file contains None")

                globals()[name] = model

                print(f"[MODEL] Successfully loaded {filename}")

            except Exception:

                app.logger.exception(
                    "Failed to load model: %s",
                    filename
                )

                raise


# ==================== AUTOMATIC MODEL LOADING ====================

@app.before_request
def ensure_required_models():

    required = {

        "home_feed_route": (
            "movie_meta",
        ),

        "suggest_route": (
            "movie_list",
        ),

        "movie_detail_route": (
            "movie_meta",
            "movie_list",
            "similarity"
        ),

        "recommend_route": (
            "movie_list",
            "similarity"
        )

    }.get(request.endpoint, ())

    if required:

        try:

            load_models(*required)

        except Exception:

            return jsonify({
                "error": "Movie model unavailable. Check Vercel runtime logs."
            }), 503


# ==================== POSTER FETCHING ====================

def fetch_poster(movie_id):

    movie_id = int(movie_id)

    if movie_id in poster_cache:
        return poster_cache[movie_id]

    if not TMDB_API_KEY:
        return FALLBACK_POSTER

    url = (
        f"https://api.themoviedb.org/3/movie/{movie_id}"
    )

    backoff = 0.5

    for attempt in range(3):

        try:

            response = requests.get(
                url,
                params={
                    "api_key": TMDB_API_KEY,
                    "language": "en-US"
                },
                timeout=10
            )

            if response.status_code == 429:

                time.sleep(backoff)
                backoff *= 2

                continue

            if response.status_code != 200:

                print(
                    f"[POSTER] Movie: {movie_id}, "
                    f"Status: {response.status_code}"
                )

                time.sleep(backoff)
                backoff *= 2

                continue

            data = response.json()

            poster_path = data.get("poster_path")

            if poster_path:

                poster_url = (
                    f"https://image.tmdb.org/t/p/w500"
                    f"{poster_path}"
                )

                poster_cache[movie_id] = poster_url

                return poster_url

            return FALLBACK_POSTER

        except Exception as e:

            print(
                f"[POSTER ERROR] Movie: {movie_id}, "
                f"Attempt: {attempt + 1}, "
                f"Error: {type(e).__name__}"
            )

            time.sleep(backoff)

            backoff *= 2

    return FALLBACK_POSTER


# ==================== PARALLEL POSTER LOADING ====================

def fetch_posters_parallel(movie_ids):

    with ThreadPoolExecutor(max_workers=4) as executor:

        posters = list(
            executor.map(fetch_poster, movie_ids)
        )

    return dict(zip(movie_ids, posters))


# ==================== TRAILER FETCHING ====================

def fetch_trailer(movie_id):

    movie_id = int(movie_id)

    if movie_id in trailer_cache:
        return trailer_cache[movie_id]

    if not TMDB_API_KEY:
        return None

    url = (
        f"https://api.themoviedb.org/3/movie/{movie_id}/videos"
    )

    try:

        response = requests.get(
            url,
            params={
                "api_key": TMDB_API_KEY,
                "language": "en-US"
            },
            timeout=10
        )

        if response.status_code != 200:

            print(
                f"[TRAILER] Movie: {movie_id}, "
                f"Status: {response.status_code}"
            )

            return None

        videos = response.json().get("results", [])

        youtube_videos = [
            video for video in videos
            if video.get("site") == "YouTube"
        ]

        trailer = next(
            (
                video for video in youtube_videos
                if video.get("type") == "Trailer"
                and video.get("official")
            ),
            None
        ) or next(
            (
                video for video in youtube_videos
                if video.get("type") == "Trailer"
            ),
            None
        ) or (
            youtube_videos[0]
            if youtube_videos
            else None
        )

        key = trailer["key"] if trailer else None

        trailer_cache[movie_id] = key

        return key

    except Exception as e:

        print(
            f"[TRAILER ERROR] Movie: {movie_id}, "
            f"Error: {type(e).__name__}"
        )

        return None


# ==================== FIND MOVIE ====================

def find_title(typed):

    typed = typed.strip()

    exact = movie_list[
        movie_list["title"] == typed
    ]

    if not exact.empty:

        return exact.iloc[0]["title"]

    lower_typed = typed.lower()

    matches = movie_list[
        movie_list["title"].str.lower() == lower_typed
    ]

    if not matches.empty:

        return matches.iloc[0]["title"]

    partial = movie_list[
        movie_list["title"].str.lower().str.contains(
            lower_typed,
            na=False,
            regex=False
        )
    ]

    if not partial.empty:

        return partial.iloc[0]["title"]

    return None


# ==================== RECOMMEND MOVIES ====================

def recommend(title):

    matches = movie_list[
        movie_list["title"] == title
    ]

    if matches.empty:

        return []

    index = matches.index[0]

    distances = similarity[index]

    movie_indices = sorted(
        list(enumerate(distances)),
        reverse=True,
        key=lambda x: x[1]
    )[1:6]

    rows = [
        movie_list.iloc[i]
        for i, _ in movie_indices
    ]

    movie_ids = [
        int(row["movie_id"])
        for row in rows
    ]

    posters = fetch_posters_parallel(movie_ids)

    results = []

    for (i, score), row in zip(movie_indices, rows):

        mid = int(row["movie_id"])

        results.append({

            "title": row["title"],

            "movie_id": mid,

            "poster": posters.get(
                mid,
                FALLBACK_POSTER
            ),

            "score": round(float(score), 3)

        })

    return results


# ==================== HOME PAGE ====================

@app.route("/")
def home():

    return render_template("index.html")


# ==================== SEARCH SUGGESTIONS ====================

@app.route("/suggest")
def suggest_route():

    q = (
        request.args.get("q") or ""
    ).strip().lower()

    if not q:

        return jsonify({
            "results": []
        })

    matches = movie_list[
        movie_list["title"].str.lower().str.contains(
            q,
            na=False,
            regex=False
        )
    ]

    titles = matches["title"].tolist()[:8]

    return jsonify({
        "results": titles
    })


# ==================== HOME FEED ====================

@app.route("/home-feed")
def home_feed_route():

    category = request.args.get(
        "category",
        "trending"
    )

    try:

        limit = int(
            request.args.get("limit", 18)
        )

    except (TypeError, ValueError):

        limit = 18

    limit = max(1, min(limit, 50))

    df = movie_meta.copy()

    if category == "top_rated":

        df = df[
            df["vote_count"] >= 100
        ].sort_values(
            "vote_average",
            ascending=False
        )

    elif category == "popular":

        df = df.sort_values(
            "popularity",
            ascending=False
        )

    else:

        df = df.sort_values(
            ["popularity", "vote_average"],
            ascending=False
        )

    df = df.head(limit)

    movie_ids = (
        df["movie_id"].astype(int).tolist()
    )

    posters = fetch_posters_parallel(movie_ids)

    results = []

    for _, row in df.iterrows():

        mid = int(row["movie_id"])

        results.append({

            "movie_id": mid,

            "title": row["title"],

            "poster": posters.get(
                mid,
                FALLBACK_POSTER
            ),

            "vote_average": round(
                float(row["vote_average"]),
                1
            )

        })

    return jsonify({

        "category": category,

        "results": results

    })


# ==================== MOVIE DETAILS ====================

@app.route("/movie/<int:movie_id>")
def movie_detail_route(movie_id):

    meta_row = movie_meta[
        movie_meta["movie_id"] == movie_id
    ]

    if meta_row.empty:

        return jsonify({
            "error": "Movie not found"
        }), 404

    row = meta_row.iloc[0]

    list_row = movie_list[
        movie_list["movie_id"] == movie_id
    ]

    recs = (
        recommend(list_row.iloc[0]["title"])
        if not list_row.empty
        else []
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


# ==================== RECOMMEND API ====================

@app.route("/recommend", methods=["POST"])
def recommend_route():

    data = request.get_json(silent=True)

    if not isinstance(data, dict):

        data = {}

    typed = (
        request.form.get("title")
        or data.get("title")
    )

    if not isinstance(typed, str) or not typed.strip():

        return jsonify({
            "error": "Movie title required"
        }), 400

    matched_title = find_title(
        typed.strip()
    )

    if not matched_title:

        return jsonify({
            "error": "Movie not found in dataset"
        }), 404

    matched_id = int(

        movie_list[
            movie_list["title"] == matched_title
        ].iloc[0]["movie_id"]

    )

    results = recommend(matched_title)

    return jsonify({

        "matched_title": matched_title,

        "matched_id": matched_id,

        "results": results

    })


# ==================== ERROR HANDLING ====================

@app.errorhandler(404)
def not_found(error):

    return jsonify({

        "error": "Resource not found"

    }), 404


@app.errorhandler(500)
def internal_error(error):

    return jsonify({

        "error": "Server error. Check Vercel runtime logs."

    }), 500


# ==================== START SERVER ====================

if __name__ == "__main__":

    print("=" * 50)

    print("Movie Recommendation System")

    print(f"Hugging Face Repository: {HF_REPO_ID}")

    print(
        "HF Token:",
        "Configured" if HF_TOKEN else "Missing"
    )

    print(
        "TMDB API:",
        "Configured" if TMDB_API_KEY else "Missing"
    )

    print("=" * 50)

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        threaded=True
    )
