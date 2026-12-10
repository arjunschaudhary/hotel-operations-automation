# Hotel Operations Automation

A Python program that runs a simulated hotel day through an HTTP API. It manages room assignments, guest preferences, housekeeping, messages and repairs, and operational notices.

## Run the tests locally

```bash
python3 -m pip install -r requirements.txt
python3 -m unittest discover -v
```

Optional mock-day scenarios: `python3 run_adversarial.py`. The mock uses local data and does not require a live assessment key.

## Run against an authorized hotel API

```bash
python3 hotel_manager.py --prompt-key --check-api
python3 hotel_manager.py --prompt-key --state state/hotel-day.json
```

The first command is read-only. Start the second only when an authorized hotel day is active. To resume the same day, use the same state path. Use a fresh state path for a new day. Keep the API key, state files, and event logs out of Git.

## How it works

- Polls hotel status, live room inventory, and events. Reads each page of the booking report.
- Deduplicates repeated event IDs. Saves the seen IDs and event cursor with operational state so work can resume from a checkpoint.
- Filters rooms against capacity, accessibility, cleanliness, occupancy, reservations, and closures before ranking eligible rooms.
- Tracks cleaning, guest replies, and repair work. Distinguishes ambiguous responses from confirmed API results.
- Applies notice restrictions, relocates affected bookings through the normal room validator, and checks live occupancy to verify a floor closure.

## Final assessment

The official result was **89/100**: rooms 30/30, guest requests 15/15, cleaning 10/10, notice 25/25, and messages and repairs 9.3/20.

During the run, the notice parser was corrected to interpret a closure *above* a reference floor. The resumed program blocked the affected floor, relocated guests, and verified the rooms were empty before the deadline. A separate booking-comment correction revalidated future reservations without moving checked-in guests. Both changes resumed from saved state without restarting the simulated day.

The main limitation is rule-based message classification: indirectly worded or multi-topic complaints can receive a reply without triggering the correct repair action. The repository preserves the final tested program rather than changing its behavior after the assessment.
