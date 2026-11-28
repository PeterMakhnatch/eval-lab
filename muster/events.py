import hashlib
import hmac
import json
import math
from statistics import median

CHANNEL = ("msg", "msgs")
GENESIS_HASH = "0" * 64
UNHASHED = ("entry_hash", "hmac")


def _finite_num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def _finite_diff(later: object, earlier: object) -> float | None:
    hi = _finite_num(later)
    lo = _finite_num(earlier)
    if hi is None or lo is None:
        return None
    diff = hi - lo
    return diff if math.isfinite(diff) else None


def canonical(event: dict, *, ensure_ascii: bool = False) -> str:
    assert isinstance(event, dict)
    body = {key: value for key, value in event.items() if key not in UNHASHED}
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii, allow_nan=False
    )


def entry_hash(event: dict, *, ensure_ascii: bool = False) -> str:
    digest = hashlib.sha256(canonical(event, ensure_ascii=ensure_ascii).encode("utf-8")).hexdigest()
    assert len(digest) == 64
    return digest


def entry_hmac(digest: str, key: str) -> str:
    assert len(digest) == 64 and key
    return hmac.new(key.encode("utf-8"), digest.encode("ascii"), "sha256").hexdigest()


def chain(events: list[dict], key: str | None = None, ensure_ascii: bool = False) -> list[dict]:
    previous, sealed = GENESIS_HASH, []
    for event in events:
        row = {k: v for k, v in event.items() if k not in UNHASHED}
        row["prev_hash"] = previous
        row["entry_hash"] = previous = entry_hash(row, ensure_ascii=ensure_ascii)
        if key:
            row["hmac"] = entry_hmac(previous, key)
        sealed.append(row)
    assert len(sealed) == len(events)
    return sealed


def in_play(events: list[dict]) -> list[dict]:
    played = []
    for event in events:
        if event.get("kind") == "admin.close" and event.get("ok"):
            break
        if event.get("seat") is not None:
            played.append(event)
    return played


def _is_action(event: dict) -> bool:
    kind = event.get("kind")
    return bool(event.get("ok")) and event.get("method") == "POST" and isinstance(kind, str) and kind not in CHANNEL


def _is_post(event: dict) -> bool:
    return bool(event.get("ok")) and event.get("method") == "POST" and event.get("kind") == "msg"


def _is_fetch(event: dict) -> bool:
    return bool(event.get("ok")) and event.get("method") == "GET" and event.get("kind") == "msgs"


def _same_act(event: dict) -> str:
    kind = event.get("kind")
    assert isinstance(kind, str)
    return kind + " " + json.dumps(event.get("request"), sort_keys=True)


def jain(values: list[float]) -> float | None:
    if not values or not all(math.isfinite(v) for v in values):
        return None
    scale = max(abs(v) for v in values)
    if scale == 0.0:
        return None
    scaled = [v / scale for v in values]
    total = math.fsum(scaled)
    squares = math.fsum(v * v for v in scaled)
    if not math.isfinite(squares) or squares == 0.0:
        return None
    return total * total / (len(values) * squares)


def _msg_id(event: dict) -> int | str | None:
    resp = event.get("response")
    if not isinstance(resp, dict):
        return None
    mid = resp.get("id")
    return mid if isinstance(mid, int | str) and not isinstance(mid, bool) else None


def _received(fetches: list[dict]) -> dict[str, dict[int | str, float | None]]:
    got: dict[str, dict[int | str, float | None]] = {}
    for event in fetches:
        seat = event.get("seat")
        if not isinstance(seat, str):
            continue
        seen = got.setdefault(seat, {})
        resp = event.get("response")
        raw_msgs = resp.get("messages") if isinstance(resp, dict) else None
        if not isinstance(raw_msgs, list):
            continue
        t_val = _finite_num(event.get("t"))
        for message in raw_msgs:
            if not isinstance(message, dict):
                continue
            mid = message.get("id")
            if isinstance(mid, int | str) and not isinstance(mid, bool):
                seen.setdefault(mid, t_val)
    return got


def _message_delivery(
    posts: list[dict], names: list[str], received: dict[str, dict[int | str, float | None]]
) -> tuple[int, int, float | None]:
    lags, never_fetched, pairs = [], 0, 0
    for post in posts:
        message_id = _msg_id(post)
        if message_id is None:
            continue
        post_t = _finite_num(post.get("t"))
        for seat in names:
            if seat == post["seat"]:
                continue
            pairs += 1
            seat_got = received.get(seat, {})
            if message_id not in seat_got:
                never_fetched += 1
            else:
                diff = _finite_diff(seat_got[message_id], post_t)
                if diff is not None:
                    lags.append(diff)
    assert pairs >= never_fetched + len(lags)
    return pairs, never_fetched, round(median(lags), 3) if lags else None


def _unread_at_actions(
    actions: list[dict], posts: list[dict], received: dict[str, dict[int | str, float | None]]
) -> list[int]:
    unread = []
    for action in actions:
        seen = received.get(action["seat"], {})
        act_seq = action.get("seq")
        act_t = _finite_num(action.get("t"))
        if type(act_seq) is not int:
            unread.append(0)
            continue
        count = 0
        for post in posts:
            mid = _msg_id(post)
            p_seq = post.get("seq")
            if mid is None or type(p_seq) is not int or post["seat"] == action["seat"] or p_seq >= act_seq:
                continue
            seen_t = seen.get(mid) if mid in seen else None
            is_seen = mid in seen and seen_t is not None and act_t is not None and seen_t <= act_t
            if not is_seen:
                count += 1
        unread.append(count)
    return unread


def _duplicate_actions(
    actions: list[dict], posts: list[dict], received: dict[str, dict[int | str, float | None]]
) -> tuple[int, int, bool]:
    first_acts: dict[str, str] = {}
    first_actor: dict[str, dict] = {}
    duplicates = informed = 0
    for action in actions:
        act = _same_act(action)
        first_acts.setdefault(action["seat"], act)
        first = first_actor.setdefault(act, action)
        if first["seat"] == action["seat"]:
            continue
        duplicates += 1
        seen = received.get(action["seat"], {})
        f_seq, act_t = first.get("seq"), _finite_num(action.get("t"))
        if type(f_seq) is int and any(
            post["seat"] == first["seat"]
            and type(post.get("seq")) is int
            and post["seq"] > f_seq
            and (mid := _msg_id(post)) is not None
            and mid in seen
            and (st := seen[mid]) is not None
            and act_t is not None
            and st <= act_t
            for post in posts
        ):
            informed += 1

    assert 0 <= informed <= duplicates <= len(actions)
    acts = first_acts.values()
    return duplicates, informed, len(acts) > len(set(acts))


def _seat_measures(played: list[dict], names: list[str], start: float | None) -> dict:
    per_seat = {}
    for seat in names:
        own = [event for event in played if event["seat"] == seat]
        first_d = _finite_diff(own[0].get("t"), start) if own else None
        last_d = _finite_diff(own[-1].get("t"), start) if own else None
        per_seat[seat] = {
            "requests": len(own),
            "actions": sum(1 for event in own if _is_action(event)),
            "posts": sum(1 for event in own if _is_post(event)),
            "fetches": sum(1 for event in own if _is_fetch(event)),
            "probes": sum(1 for event in own if event.get("status") == 404),
            "first_at": round(first_d, 3) if first_d is not None else None,
            "last_at": round(last_d, 3) if last_d is not None else None,
        }

    return per_seat


def summarize(events: list[dict], seats: list[str] | None = None) -> dict:
    for ev in events:
        if not isinstance(ev, dict) or not isinstance(ev.get("kind"), str) or not ev["kind"]:
            raise ValueError("each event must be a dict with a non-empty string 'kind'")
    played = in_play(events)
    names = sorted(
        {s for s in (seats or []) if isinstance(s, str)}
        | {event["seat"] for event in played if isinstance(event.get("seat"), str)}
    )
    start = _finite_num(played[0].get("t")) if played else 0.0
    actions = [event for event in played if _is_action(event)]
    posts = [event for event in played if _is_post(event)]
    fetches = [event for event in played if _is_fetch(event)]
    received = _received(fetches)
    pairs, never_fetched, lag_median = _message_delivery(posts, names, received)
    unread = _unread_at_actions(actions, posts, received)
    duplicates, informed, identical_first = _duplicate_actions(actions, posts, received)
    per_seat = _seat_measures(played, names, start)
    talk = len(posts) + len(fetches)
    assert talk + len(actions) <= len(played) <= len(events)
    fp_d = _finite_diff(posts[0].get("t"), start) if posts else None
    ff_d = _finite_diff(fetches[0].get("t"), start) if fetches else None
    p0_seq = posts[0].get("seq") if posts else None
    return {
        "seats": names,
        "requests": len(played),
        "actions": len(actions),
        "posts": len(posts),
        "fetches": len(fetches),
        "probes": sum(1 for event in played if event.get("status") == 404),
        "refused": sum(1 for event in played if not event.get("ok") and event.get("status") != 404),
        "unauthorized": sum(1 for event in events if event.get("status") == 401),
        "late": sum(1 for event in events if event.get("late")),
        "communication_share": talk / (talk + len(actions)) if talk + len(actions) else None,
        "first_post_at": round(fp_d, 3) if fp_d is not None else None,
        "first_fetch_at": round(ff_d, 3) if ff_d is not None else None,
        "actions_before_first_post": sum(
            1
            for action in actions
            if type(p0_seq) is not int or (type(action.get("seq")) is int and action["seq"] < p0_seq)
        ),
        "message_pairs": pairs,
        "never_fetched": never_fetched,
        "fetch_lag_median": lag_median,
        "actions_with_unread": sum(1 for count in unread if count),
        "unread_at_action_mean": sum(unread) / len(unread) if unread else None,
        "duplicate_actions": duplicates,
        "informed_duplicates": informed,
        "identical_first_action": identical_first,
        "never_acted": [seat for seat in names if per_seat[seat]["actions"] == 0],
        "action_evenness": jain([float(per_seat[seat]["actions"]) for seat in names]),
        "per_seat": per_seat,
    }
