# main.py
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Literal, Optional, List, Dict, Any
from datetime import datetime
import httpx
import math

# -------------------------------------------------------------------
# App & CORS
# -------------------------------------------------------------------

app = FastAPI(title="Berlin Route Helper")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],           # for local testing with index.html
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BVGR_BASE_URL = "https://v6.bvg.transport.rest"  # BVG API base URL[web:5]
SESSION = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=20.0))

Mode = Literal["fastest", "cheapest", "least_walking"]


# -------------------------------------------------------------------
# Models
# -------------------------------------------------------------------

class LocationRequest(BaseModel):
    from_name: str
    to_name: str
    when: Optional[datetime] = None
    mode: Mode = "fastest"
    results: int = 3


# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------

async def resolve_location(name: str) -> str:
    """
    Resolve a user-given name to a stop/location id via /locations.[web:23]
    Returns the first matching id.
    """
    params = {
        "query": name,
        "results": 1,
        "stops": True,
        "addresses": True,
        "poi": False,
        "language": "en",
    }
    resp = await SESSION.get(f"{BVGR_BASE_URL}/locations", params=params)
    resp.raise_for_status()
    data = resp.json()
    if not data:
        raise ValueError(f"No location found for '{name}'")
    return data[0]["id"]


def safe_parse_time(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    # BVG timestamps are ISO strings; some may end with 'Z'[web:18]
    ts = ts.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def compute_journey_stats(journey: Dict[str, Any]) -> Dict[str, float]:
    """
    Extract total duration, walking duration, transfers from a journey.
    Robust against missing fields.
    """
    legs: List[Dict[str, Any]] = journey.get("legs", [])

    if not legs:
        return {
            "total_minutes": math.inf,
            "walking_minutes": 0.0,
            "transfers": 0,
        }

    # Total journey duration
    first_leg = legs[0]
    last_leg = legs[-1]
    t_dep = safe_parse_time(first_leg.get("departure"))
    t_arr = safe_parse_time(last_leg.get("arrival"))

    if t_dep is None or t_arr is None:
        total_minutes = math.inf
    else:
        total_minutes = (t_arr - t_dep).total_seconds() / 60.0

    # Walking duration and transfers
    walking_minutes = 0.0
    transfers = max(len(legs) - 1, 0)

    for leg in legs:
        if leg.get("walking", False):
            dep = safe_parse_time(leg.get("departure"))
            arr = safe_parse_time(leg.get("arrival"))
            if dep is not None and arr is not None:
                walking_minutes += (arr - dep).total_seconds() / 60.0
            else:
                # Fallback: assume short walk
                walking_minutes += 2.0

    return {
        "total_minutes": total_minutes,
        "walking_minutes": walking_minutes,
        "transfers": transfers,
    }


def estimate_ticket_price(journey: Dict[str, Any]) -> float:
    """
    Very naive fare model for demo:
    - Base AB single: 3.50
    - +0.50 per transfer
    - +0.20 per 10 min beyond first 30 min

    This is not official BVG pricing, just a heuristic.
    """
    stats = compute_journey_stats(journey)
    price = 3.5  # base AB
    price += 0.5 * stats["transfers"]
    extra = max(stats["total_minutes"] - 30.0, 0.0)
    price += 0.2 * (extra / 10.0)
    return round(price, 2)


def score_fastest(journey: Dict[str, Any]) -> float:
    stats = compute_journey_stats(journey)
    # Time dominates, small penalty for transfers
    return stats["total_minutes"] + stats["transfers"] * 3.0


def score_cheapest(journey: Dict[str, Any]) -> float:
    price = estimate_ticket_price(journey)
    stats = compute_journey_stats(journey)
    # Price dominates strongly; time only slightly matters
    return price * 100.0 + stats["total_minutes"] * 0.5


def score_least_walking(journey: Dict[str, Any]) -> float:
    stats = compute_journey_stats(journey)
    # Walking is heavily penalized, time secondary
    return stats["walking_minutes"] * 50.0 + stats["total_minutes"] * 1.0


# -------------------------------------------------------------------
# Main route endpoint
# -------------------------------------------------------------------

@app.post("/route")
async def get_route(req: LocationRequest):
    # 1) Resolve human names to BVG ids
    from_id = await resolve_location(req.from_name)
    to_id = await resolve_location(req.to_name)

    # 2) Ask BVG for more journeys than we finally return[web:18]
    max_results = max(req.results, 8)
    params = {
        "from": from_id,
        "to": to_id,
        "results": max_results,   # ask for many options
        "stopovers": "true",
        "language": "en",
        # we let HAFAS choose changes; we re-rank ourselves[web:93]
    }
    if req.when is not None:
        params["departure"] = req.when.isoformat()

    resp = await SESSION.get(f"{BVGR_BASE_URL}/journeys", params=params)
    resp.raise_for_status()
    data = resp.json()
    journeys: List[Dict[str, Any]] = data.get("journeys", [])

    if not journeys:
        return {"journeys": [], "message": "No journeys found"}

    # 3) Score journeys per mode
    def select_score(j: Dict[str, Any]) -> float:
        if req.mode == "cheapest":
            return score_cheapest(j)
        elif req.mode == "least_walking":
            return score_least_walking(j)
        else:
            return score_fastest(j)

    enriched: List[Dict[str, Any]] = []
    for j in journeys:
        stats = compute_journey_stats(j)
        enriched.append(
            {
                "raw": j,
                "stats": stats,
                "ticket_price_est": estimate_ticket_price(j),
                "score": select_score(j),
            }
        )

    # 4) Sort by chosen score, then keep only top N requested
    enriched.sort(key=lambda x: x["score"])
    top = enriched[: req.results]

    # 5) Build simplified response for frontend
    result_journeys = []
    for item in top:
        j = item["raw"]
        stats = item["stats"]
        legs_out = []
        for leg in j.get("legs", []):
            origin_name = leg.get("origin", {}).get("name")
            dest_name = leg.get("destination", {}).get("name")
            departure = leg.get("departure")
            arrival = leg.get("arrival")
            walking = leg.get("walking", False)
            line_name = None
            product = None
            if not walking:
                line = leg.get("line") or {}
                line_name = line.get("name")
                product = line.get("product")
            else:
                product = "walk"

            legs_out.append(
                {
                    "origin": origin_name,
                    "destination": dest_name,
                    "departure": departure,
                    "arrival": arrival,
                    "product": product,
                    "line": line_name,
                    "walking": walking,
                }
            )

        result_journeys.append(
            {
                "duration_minutes": (
                    None
                    if math.isinf(stats["total_minutes"])
                    else round(stats["total_minutes"], 1)
                ),
                "walking_minutes": round(stats["walking_minutes"], 1),
                "transfers": stats["transfers"],
                "ticket_price_est": item["ticket_price_est"],
                "score": round(item["score"], 3),
                "legs": legs_out,
            }
        )

    return {
        "mode": req.mode,
        "from_id": from_id,
        "to_id": to_id,
        "journeys": result_journeys,
    }


# -------------------------------------------------------------------
# Optional: debug endpoint to see raw scores per journey
# -------------------------------------------------------------------

@app.get("/debug-scores")
async def debug_scores(
    from_name: str = Query("Alexanderplatz"),
    to_name: str = Query("S Hermannstr."),
):
    from_id = await resolve_location(from_name)
    to_id = await resolve_location(to_name)

    resp = await SESSION.get(f"{BVGR_BASE_URL}/journeys", params={
        "from": from_id,
        "to": to_id,
        "results": 8,
        "stopovers": "true",
        "language": "en"
    })
    resp.raise_for_status()
    journeys = resp.json().get("journeys", [])

    out = []
    for i, j in enumerate(journeys):
        out.append(
            {
                "index": i,
                "fastest": score_fastest(j),
                "cheapest": score_cheapest(j),
                "least_walking": score_least_walking(j),
            }
        )
    return out
