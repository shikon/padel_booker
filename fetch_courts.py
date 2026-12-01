import json
import re
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright

DAYS_AHEAD = 21
TZ_NL = ZoneInfo("Europe/Amsterdam")

VENUE_MAX_COURTS = {
    "padellers_vhv": 6,
    "peakz_beurs": 8,
    "peakz_vijfkamp": 7,
    "david_lloyd_vhv": 4,
}

PEAKZ_FOYS_ORG_ID = "df82f4dd-fd87-4af5-9c2f-656fe1a44357"
PEAKZ_DEFAULT_LOCATION_IDS = {
    "peakz_beurs": "ca112570-7e24-49e5-9c89-9d1ad299f116",
    "peakz_vijfkamp": "e4b73983-6b0a-47cc-9223-2079519a4599",
}
PEAKZ_FOYS_HEADERS = {
    "x-organisationid": PEAKZ_FOYS_ORG_ID,
    "x-federationid": PEAKZ_FOYS_ORG_ID,
    "Accept": "application/json",
    "Referer": "https://www.peakzpadel.nl/reserveren/court-booking/reservation",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
}


def time_to_mins(t_str):
    try:
        parts = str(t_str)[:5].split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        return -1


def mins_to_time(mins):
    return f"{(mins // 60) % 24:02d}:{mins % 60:02d}"


def parse_price(val):
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        m = re.search(r"(\d+(?:[.,]\d+)?)", val)
        if m:
            return float(m.group(1).replace(",", "."))
    return 0.0


def parse_duration(val):
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        hm = re.match(r"^(\d{1,2}):(\d{2})(?::\d{2})?$", val.strip())
        if hm:
            return int(hm.group(1)) * 60 + int(hm.group(2))
        m = re.search(r"(\d+)", val)
        if m:
            return int(m.group(1))
    return 60


def _fetch_foys_json(url):
    """Fetch JSON from Peakz's public FOYS court-booking API with 1 retry."""
    last_err = None
    for _ in range(2):
        try:
            req = urllib.request.Request(url, headers=PEAKZ_FOYS_HEADERS)
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
    raise last_err


def resolve_peakz_locations(venue_id, location_label):
    """Resolve Peakz FOYS location UUID and reservationTypeId dynamically, with safe fallback."""
    fallback_id = PEAKZ_DEFAULT_LOCATION_IDS.get(venue_id)
    try:
        locs = _fetch_foys_json("https://api.foys.io/court-booking/public/api/v1/locations")
        if isinstance(locs, dict):
            locs = locs.get("data", [])
        if isinstance(locs, list):
            for loc in locs:
                display_name = (loc.get("displayName") or "").lower()
                if location_label.lower() in display_name:
                    res_types = [r.get("id") for r in loc.get("reservationTypes", []) if r.get("id") is not None]
                    res_type_id = 6 if 6 in res_types else (res_types[0] if res_types else 6)
                    loc_id = loc.get("id") or fallback_id
                    if loc_id:
                        return loc_id, res_type_id
    except Exception as exc:
        print(f"[Peakz] Location lookup fallback for {venue_id}: {exc}")
    return fallback_id, 6


def scrape_peakz_location(context, venue_id, location_label, expected_courts):
    """
    Queries Peakz FOYS public JSON API directly for the Eindhoven club
    (Beursgebouw or Vijfkamplaan) across DAYS_AHEAD.
    """
    blocks = []
    now_nl = datetime.now(TZ_NL)
    location_id, res_type_id = resolve_peakz_locations(venue_id, location_label)
    if not location_id:
        print(f"[Peakz] Missing locationId for {venue_id}")
        return []

    for day_offset in range(DAYS_AHEAD):
        target_dt = now_nl + timedelta(days=day_offset)
        date_iso = target_dt.strftime("%Y-%m-%d")
        query = urllib.parse.urlencode([
            ("reservationTypeId", res_type_id),
            ("locationId", location_id),
            ("playingTimes[]", 60),
            ("playingTimes[]", 90),
            ("playingTimes[]", 120),
            ("date", f"{date_iso}T00:00"),
        ])
        url = f"https://api.foys.io/court-booking/public/api/v1/locations/search?{query}"

        try:
            payload = _fetch_foys_json(url)
        except Exception as exc:
            print(f"[Peakz] Error fetching {venue_id} for {date_iso}: {exc}")
            continue

        loc_list = payload if isinstance(payload, list) else (payload.get("data", []) if isinstance(payload, dict) else [])
        for loc_obj in loc_list:
            if not isinstance(loc_obj, dict):
                continue
            display_name = (loc_obj.get("displayName") or "").lower()
            if location_label.lower() not in display_name:
                continue  # Safety guard against wrong club data

            for item in loc_obj.get("inventoryItemsTimeSlots", []) or []:
                if not isinstance(item, dict):
                    continue
                c_name = item.get("name") or "Indoor Baan"
                c_type = (item.get("type") or (item.get("inventoryItemType") or {}).get("name") or "").lower()
                if "single" in c_type or "pon centre" in str(c_name).lower():
                    continue

                for slot in item.get("timeSlots", []) or []:
                    if not isinstance(slot, dict) or slot.get("isAvailable") is not True:
                        continue
                    start_val = slot.get("startTime") or slot.get("start_time") or slot.get("start")
                    if not isinstance(start_val, str):
                        continue
                    iso_m = re.search(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", start_val)
                    if not iso_m:
                        continue
                    d_s, t_s = iso_m.group(1), iso_m.group(2)
                    try:
                        slot_dt = datetime.strptime(f"{d_s} {t_s}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ_NL)
                        if slot_dt <= now_nl:
                            continue
                    except Exception:
                        pass
                    dur = parse_duration(slot.get("duration") or 60)
                    if 420 <= time_to_mins(t_s) <= 1380 and dur in (30, 60, 90, 120):
                        blocks.append({
                            "venueId": venue_id,
                            "date": d_s,
                            "time": t_s,
                            "duration": dur,
                            "courtName": str(c_name),
                            "price": parse_price(slot.get("price") or slot.get("amount")),
                        })

    print(f"[Peakz] {venue_id}: extracted {len(blocks)} valid court blocks across {DAYS_AHEAD} days")
    return blocks


def scrape_padellers_veldhoven(context):
    """
    Scrapes The Padellers Veldhoven on Bookaball by selecting Veldhoven
    and reading actual open slots (never treating occupied bookings as free).
    """
    blocks = []
    now_nl = datetime.now(TZ_NL)
    page = context.new_page()

    try:
        page.goto(
            "https://thepadellers.bookaball.com/nl/bookings/create",
            wait_until="networkidle",
            timeout=35000,
        )
        page.wait_for_timeout(2000)

        # Ensure Veldhoven is selected in club selector
        vhv_opt = page.locator("text=/The Padellers Veldhoven|Veldhoven/i").first
        if vhv_opt.count() > 0:
            vhv_opt.scroll_into_view_if_needed(timeout=3000)
            vhv_opt.click(force=True, timeout=3000)
            page.wait_for_timeout(2500)

        for day_offset in range(DAYS_AHEAD):
            target_dt = now_nl + timedelta(days=day_offset)
            date_str = target_dt.strftime("%Y-%m-%d")
            if day_offset > 0:
                day_num = str(target_dt.day)
                for sel in [
                    f"[data-date='{date_str}']",
                    f"button:text-is('{day_num}')",
                    f"xpath=//*[normalize-space(text())='{day_num}']",
                ]:
                    try:
                        btn = page.locator(sel).first
                        if btn.count() > 0 and btn.is_visible():
                            btn.click(force=True, timeout=1500)
                            page.wait_for_timeout(1500)
                            break
                    except Exception:
                        continue

            # Scrape 60 min and 90 min; check 120 min if neither 60 nor 90 has slots
            for dur in (60, 90, 120):
                if dur == 120 and any(b["date"] == date_str for b in blocks):
                    break
                try:
                    dur_btn = page.locator(f"button:text-is('{dur} min'), [role='button']:text-is('{dur} min'), text=/^{dur}\\s*min$/i").first
                    if dur_btn.count() > 0 and dur_btn.is_visible():
                        dur_btn.click(force=True, timeout=1500)
                        page.wait_for_timeout(800)
                except Exception:
                    pass

                # Read clickable free time-slot buttons from the rendered Bookaball grid
                free_slots = page.evaluate("""() => {
                    const results = [];
                    const candidates = document.querySelectorAll('button, [role="button"], .slot, [data-time], div');
                    for (const el of candidates) {
                        if (el.tagName === 'DIV' && el.children.length > 3) continue;
                        if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
                        const cls = (el.className || '').toString().toLowerCase();
                        if (cls.includes('disabled') || cls.includes('booked') || cls.includes('occupied') || cls.includes('waitlist') || cls.includes('wachtlijst')) continue;
                        // Skip waitlist slots that show a clock/waitlist badge or dashed border
                        if (el.querySelector('svg, [class*="waitlist"], [class*="clock"]')) {
                            const style = window.getComputedStyle(el);
                            if (style.borderStyle === 'dashed' || cls.includes('wait')) continue;
                        }
                        const txt = (el.innerText || el.getAttribute('data-time') || '').trim();
                        const m = txt.match(/^([01]\\d|2[0-3]):(00|30)\\b/);
                        if (!m) continue;
                        const priceM = txt.match(/€\\s*(\\d+(?:[.,]\\d+)?)/);
                        const price = priceM ? parseFloat(priceM[1].replace(',', '.')) : 0;
                        if (price <= 0 && txt.includes('€')) continue; // Skip €0 unavailable slots
                        results.push({ time: m[0], price, court: el.getAttribute('data-court') || 'Baan' });
                    }
                    return results;
                }""")

                # Count occurrences of each open start time across courts on the grid
                by_time = {}
                for item in free_slots:
                    t_str = item["time"]
                    try:
                        slot_dt = datetime.strptime(f"{date_str} {t_str}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ_NL)
                        if slot_dt <= now_nl:
                            continue
                    except Exception:
                        pass
                    if t_str not in by_time:
                        by_time[t_str] = {"count": 0, "price": item.get("price") or 0}
                    by_time[t_str]["count"] += 1

                for t_str, info in by_time.items():
                    p_val = info["price"] if info["price"] > 0 else (32.0 if 17 <= int(t_str[:2]) <= 21 else 26.0)
                    for idx in range(min(info["count"], 6)):
                        blocks.append({
                            "venueId": "padellers_vhv",
                            "date": date_str,
                            "time": t_str,
                            "duration": dur,
                            "courtName": f"Indoor Baan {idx + 1}",
                            "price": p_val,
                        })

    except Exception as e:
        print(f"[Padellers] Error: {e}")
    finally:
        page.close()

    print(f"[Padellers] Extracted {len(blocks)} open court blocks")
    return blocks


def build_slot_map(raw_blocks):
    by_court = defaultdict(list)
    for b in raw_blocks:
        if time_to_mins(b["time"]) >= 0:
            by_court[(b["venueId"], b["date"], b["courtName"])].append(b)

    aggregated = defaultdict(lambda: {"courts": set(), "prices": []})
    for (venue_id, date_str, court_name), blocks in by_court.items():
        dur_map = {}
        for b in blocks:
            sm = time_to_mins(b["time"])
            d = parse_duration(b.get("duration"))
            p = float(b.get("price") or 0)
            if (sm, d) not in dur_map or p > 0:
                dur_map[(sm, d)] = p

        start_times = sorted({sm for (sm, _) in dur_map})
        for start_m in start_times:
            for target_dur in (60, 90, 120):
                if (start_m, target_dur) in dur_map:
                    key = (venue_id, date_str, mins_to_time(start_m), target_dur)
                    aggregated[key]["courts"].add(court_name)
                    p = dur_map[(start_m, target_dur)]
                    if p > 0:
                        aggregated[key]["prices"].append(p)
                    continue

                # Fallback 1: derive from a longer contiguous block (90 or 120)
                longer = next((ld for ld in (90, 120) if ld > target_dur and (start_m, ld) in dur_map), None)
                if longer is not None:
                    key = (venue_id, date_str, mins_to_time(start_m), target_dur)
                    aggregated[key]["courts"].add(court_name)
                    lp = dur_map[(start_m, longer)]
                    if lp > 0:
                        aggregated[key]["prices"].append(round(lp * (target_dur / longer), 2))
                    continue

                # Fallback 2: stitch contiguous 30-min blocks
                steps = target_dur // 30
                if all((start_m + s * 30, 30) in dur_map for s in range(steps)):
                    key = (venue_id, date_str, mins_to_time(start_m), target_dur)
                    aggregated[key]["courts"].add(court_name)
                    total_p = sum(dur_map[(start_m + s * 30, 30)] for s in range(steps))
                    if total_p > 0:
                        aggregated[key]["prices"].append(round(total_p, 2))

    slots_out = {}
    for (venue_id, date_str, time_str, dur), info in aggregated.items():
        courts = sorted(info["courts"])
        open_count = len(courts)
        if open_count == 0:
            continue
        max_c = max(VENUE_MAX_COURTS.get(venue_id, open_count), open_count)
        avg_price = (
            round(sum(info["prices"]) / len(info["prices"]), 2)
            if info["prices"]
            else round(30.0 * (dur / 60), 2)
        )
        slots_out[f"{venue_id}_{date_str}_{time_str}_{dur}"] = {
            "openCourts": open_count,
            "maxCourts": max_c,
            "totalPrice": avg_price,
            "perPlayerPrice": round(avg_price / 4, 2),
            "isPeak": 17 <= int(time_str[:2]) <= 21,
            "availableCourtNames": courts,
            "supported": True,
        }
    return slots_out


def main():
    all_blocks = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            ),
            locale="nl-NL",
            timezone_id="Europe/Amsterdam",
        )
        all_blocks.extend(scrape_padellers_veldhoven(context))
        all_blocks.extend(scrape_peakz_location(context, "peakz_beurs", "Beursgebouw", 8))
        all_blocks.extend(scrape_peakz_location(context, "peakz_vijfkamp", "Vijfkamplaan", 7))
        browser.close()

    slots_map = build_slot_map(all_blocks)
    club_status = {
        vid: ("live" if any(k.startswith(f"{vid}_") for k in slots_map) else "portal_only")
        for vid in VENUE_MAX_COURTS
    }
    for vid, st in club_status.items():
        count = sum(1 for k in slots_map if k.startswith(f"{vid}_"))
        print(f"[Summary] {vid}: {count} slots ({st})")

    output = {
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "source": "GitHub Actions Live Sync",
        "clubStatus": club_status,
        "slots": slots_map,
    }
    with open("availability.json", "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
    print(f"Wrote {len(slots_map)} slot keys to availability.json")


if __name__ == "__main__":
    main()