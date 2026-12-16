"""So sánh end-to-end dbb7d4f với HEAD trên cùng dữ liệu synthetic và candidate gate."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE_COMMIT = "dbb7d4f5e9ff8cf708632c585ef952bb70ea1865"
CHILD = r'''
import json, sys, tempfile
from pathlib import Path
from elevator_pdm.anomaly.engine import AnomalyEngine
from elevator_pdm.features.schema import SensorMountEpoch, TripFeature, load_sensor_config
from elevator_pdm.store.sqlite_store import SqliteStore
root=Path(sys.argv[1]); cfg, epochs=load_sensor_config(root/'config'/'sensors.json')
def trip(i, current=200.0, speed=1500.0, duration=18.0, vib=0.3):
 day='2026-12-07'; hour, minute=divmod(i,60)
 return TripFeature(session_key=f'car1/{day}T{hour:02d}-{minute:02d}_{i}.json', car=1, session_id=f'{day}T{hour:02d}-{minute:02d}', run_number=900000+i, source_file=f'car1/{i}.json', day_local=day, start_ms=1800000000000+i*60000, end_ms=1800000000000+i*60000+int(duration*1000), start_local=f'{day}T{hour:02d}:{minute:02d}:00.000', duration_s=duration, direction='up', floor_from=1, floor_to=5, floors_traveled=4, height_from_cm=350, height_to_cm=1750, height_delta_cm=1400, traffic_flags=0, incomplete=False, is_baseline_eligible=True, sensor_epoch_id='car1_vs01_junction_box_v1', n_ctrl_run=8, speed_max=speed, speed_p90=speed*.95, current_max_abs=current, current_mean_abs=current*.7, current_rms_proxy=current*.75, current_signed_mean=current*.7, voltage_max=200.0, leveling_ratio=.1, current_speed_ratio=current/1500, temp_mean=39.5, temp_max=39.8, temp_delta_in_trip=.2, n_vib_total=8, n_vib_run=6, vib_v_max=vib, vib_v_p90=vib, vib_a_max=.4, vib_a_p90=.4, vib_p_max=1.0, vib_nonzero_ratio=.8, start_uncertainty_s=1.0, stop_uncertainty_s=1.0, run_counter_delta=1)
case=sys.argv[2]
with tempfile.TemporaryDirectory() as td:
 with SqliteStore(Path(td)/'pdm.db') as s:
  s.sync_mount_epochs([SensorMountEpoch('car1_vs01_junction_box_v1',1,'VS01','2026-11-17T00:00:00','Vỏ')])
  s.insert_trip_features([trip(i, current=195+(i%3)*3, speed=1500+(i%3)*2, duration=17.8+(i%3)*.2, vib=.3+(i%3)*.03) for i in range(24)])
  engine=AnomalyEngine(); engine.run(s, config=cfg, rebuild=True)
  sequences=[]
  for i in range(3):
   if case=='current': bad=trip(30+i,current=260+i)
   elif case=='duration': bad=trip(30+i,duration=22.0)
   elif case=='speed': bad=trip(30+i,speed=975.0)
   else: bad=trip(30+i,vib=1.5)
   s.insert_trip_features([bad]); engine.run(s,config=cfg)
   sequences.append(any(row['session_key']==bad.session_key for row in s.list_anomalies()))
 print(json.dumps({'sequence': ''.join('Y' if x else '.' for x in sequences)}))
'''


def archive_at(commit: str, destination: Path) -> None:
    git_root = Path(os.environ.get("ELE_VIBRATION_GIT_ROOT", ROOT))
    raw = subprocess.run(
        ["git", "-C", str(git_root), "archive", commit], check=True, stdout=subprocess.PIPE
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        archive.extractall(destination)


def run_version(source_root: Path, case: str) -> str:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(source_root / "src")
    output = subprocess.run(
        [sys.executable, "-c", CHILD, str(source_root), case],
        check=True, capture_output=True, text=True, env=env,
    ).stdout.strip()
    return json.loads(output)["sequence"]


def main() -> None:
    with tempfile.TemporaryDirectory() as temp:
        before = Path(temp) / "dbb7d4f"
        before.mkdir()
        archive_at(BASELINE_COMMIT, before)
        print("case | dbb7d4f | HEAD")
        for case in ("current", "duration", "speed", "vibration"):
            print(f"{case} | {run_version(before, case)} | {run_version(ROOT, case)}")


if __name__ == "__main__":
    main()
