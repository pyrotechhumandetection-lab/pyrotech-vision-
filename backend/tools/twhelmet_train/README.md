# Two-wheeler helmet model: fine-tuning for Indian roads

Why: the installed `rider_helmet.pt` was trained by a third party on a South-East-Asian (Cambodia) set, and the COCO detector that
finds two-wheelers was trained on COCO. Neither has seen enough Indian traffic: half-face and open helmets, non-ISI helmets, cloth head
covers, three or four people on one bike, dust, harsh shadows, vendors' bikes with loads. Nothing here replaces the installed model: you
train, measure, and copy `best.pt` over `backend/models/twhelmet/rider_helmet.pt` yourself.

## 1. Data (in this order of value)

| Source | What it gives | Check before use |
|---|---|---|
| **Your own cameras, live** (module setting "Save clean frames of every tracked two-wheeler", `captureDataset`) | the exact angle, light, distance, bikes and helmets of your sites, collected by the box itself while it runs: up to 4 clean 1080p frames per tracked two-wheeler (spaced as it approaches), each with a pre-filled YOLO `bike` label and a .json of linked riders, under `<snapshots>/twhelmet_dataset/<date>/` | correct the pre-labels and add the heads yourself (helmet / no-helmet); 500-1,500 labelled images per site is a realistic first target; ~300 KB per frame |
| | pack what was captured for transfer: `bash backend/tools/twhelmet_train/pack_dataset.sh [date | --since date | --new]` -> `~/twhelmet_dataset_<stamp>.zip` with a yield summary | |
| **Your own cameras, from a recording** (`harvest.py`) | the same, from a video file | label every box yourself |
| [IITH Helmet dataset](https://sites.google.com/site/dineshsinghindian/iith_helmet_1-dataset) (IIT Hyderabad surveillance videos, India) | Indian campus roads, sparse traffic | licence not stated: ask the authors (page asks for citation); annotation format not stated: convert |
| [Indian Helmet detection dataset (Kaggle)](https://www.kaggle.com/datasets/aryanvaid13/indian-helmet-detection-dataset) | Indian helmet photos | size, classes and licence not visible without logging in: read the page |
| [IDD India Driving Dataset](https://inai.iiit.ac.in/domains/idd.html) (IIIT Hyderabad) | Indian road scenes with vehicle annotations (for the two-wheeler/rider detector, not helmets) | terms not stated on the page; request via the site; class list: check for motorcycle/rider |
| Roboflow Universe sets ("Helmet and Number Plate Detection for Motorbike Safety", MotorcycleHelmets, two-wheeler sets) | many images, easy YOLO export | most are not Indian; licences differ per set (CC BY 4.0 needs attribution); inspect a sample before use |

Do not mix in construction-helmet sets as "helmet": they teach the model the wrong thing for motorcycle helmets.

## 2. Labelling rules (write them down; every labeller uses the same)

* `bike` - the whole two-wheeler (motorcycle, scooter, moped), also when partly cut by the picture edge.
* `helmet` - a helmet **on the head** (any type: full-face, open-face, half, with visor). Box = the helmet only.
* `no-helmet` - a head with no helmet: bare, cap, scarf / cloth, dupatta, turban, hood. Box = the head only.
* A helmet in the hand, on the mirror, on the arm or on the lap is **not** `helmet`. Label the head `no-helmet`.
* Unfastened helmet on the head: `helmet` (the model cannot see the strap; say so to clients).
* `number-plate` - the plate, front or rear.
* Do not label a head smaller than ~12 px or too blurred to decide: leave it out (it becomes an "unverified" case, honestly).
* Label every rider and pillion in the picture, not only the nearest.
* Keep hard pictures: night, rain, backlight, far, blurred, cut by the edge, crowded.

## 3. Steps

```
# 0. labelled folders in YOLO format, one data.yaml each (CVAT / Label Studio / Roboflow can export this)
#    a public HEAD-box set (helmet / no helmet only, mixed with bicycles) first goes through the curator:
python3 curate_heads_dataset.py <roboflow export> data/pub_curated ../../models/yolov8s.pt
# 1. harvest candidates from your cameras (pre-labelled by the current model; you correct them)
python3 harvest.py --source clip.mp4 --out to_label --stride 1 --per-track 6
# 2. merge (split by sequence, never by image; your own cameras = validation only)
python3 merge_datasets.py --out data/twhelmet_in  iith=/data/iith_yolo  rf1=/data/roboflow_a  site=/data/site_labelled
# 3. train on a GPU (Colab T4: ~1-3 h), starting from the shipped weights
python3 train.py --data data/twhelmet_in/data.yaml --base ../../models/twhelmet/rider_helmet.pt --name in_v1
# 3b. own-camera labels (images/ + labels/ from the box's dataset capture, labelled) -> crops the judge's size, split by day/track
python3 build_site_crops.py            # paths at the top of the file; then train on its data.yaml as in step 3
# 4. measure against the installed weights: box metrics on the held-out splits AND the project's own judgement on YOUR site
#    photos sorted into helmet_detected/ helmet_not_detected/ only_vehicle_detected/ (+ optional event_boxes.json)
python3 compare_models.py --data data/twhelmet_in/data.yaml --site site_test --json compare.json old=../../models/twhelmet/rider_helmet.pt new=runs/in_v1/weights/best.pt
python3 ../eval_twhelmet.py <folder with helmet/ and no_helmet/>          # older, rider-photo-only table
#    the number a client cares about: the shipped judge on every labelled own-camera head (right / wrong / unverified, by day and size)
AIV_TWHELMET_MODEL=runs/in_v1/weights/best.pt python3 judge_site.py --set <labelled dir> --raw <capture dir> --json judge.json
python3 zone_map.py --judge judge.json --frame <clean frame.jpg> --out zone.jpg   # where in the picture the verdicts are reliable
# 5. only if it beats the installed model on YOUR photos: copy best.pt to backend/models/twhelmet/rider_helmet.pt (keep the old file)
```

### Done so far: `in_v1` (2026-10-30)

* Data: Roboflow Universe "Motorcycle Helmet" v1 (gajanan-kalbande, CC BY 4.0), 629 web photos -> `curate_heads_dataset.py` kept 313
  (265 were bicycles, 43 had no two-wheeler, 8 had no head box): 340 helmet + 230 no-helmet heads, 597 pseudo-labelled bikes.
  Split 227 / 53 / 33 by the set's own split. The 50 site snapshots (CAM-02, 2026-10-29) were **not** trained on: they carry the
  drawn overlays, only 7 show a rider, and an own-camera set belongs in the measurement, not the training, at this size. 34 of them
  that a person could label (5 helmet, 2 no helmet, 27 vehicle only; 16 ambiguous ones left out) are the site test set.
* Run: `train_cpu` settings in `../../models/twhelmet/in_v1/args.yaml` - from the installed weights, backbone frozen (10 layers),
  640 px, batch 8, scale 0.6 / translate 0.15 / degrees 4 / shear 2, hsv 0.02 / 0.7 / 0.5, mosaic, mixup 0.1, cosine LR, 2 CPU
  cores, about 100 s per epoch; stopped by patience at epoch 27, best epoch 19.
* Result: see `../../models/twhelmet/README.md` (table) and `in_v1/compare_old_vs_new.json`. Short form: val mAP50 0.655 -> 0.817
  (no-helmet 0.47 -> 0.72), test mAP50 0.785 -> 0.858, confirmed-wrong site photos 4 -> 2 (with the new gates; no false
  helmet / no-helmet confirmation, most site riders left unverified). Not enough for an accuracy promise.
### Done so far: `in_v2` (2026-10-30, later the same day)

* Data: in_v1's 313 images + Kaggle "Helmet Detection" (andrewmvd) converted with `convert_kaggle_helmet.py`, 764 -> 432 images with a
  motorcycle (452 helmet + 315 no-helmet heads). Train 515 / val 153; the public test (33) and Kaggle test (44) splits stay held out.
* Run: same CPU settings, from in_v1, 24 epochs, best epoch 18. Result in `../../models/twhelmet/README.md`: public test mAP50
  0.858 -> 0.922 with no-helmet precision 0.62 -> 0.83; Kaggle test level; site snapshots unchanged (2 wrong, no false helmet).

### Done so far: `in_v3` (2026-11-04) - first round with the client's own camera

* Data: the in_v2 public training images + CAM-02's own captures (data-collection mode 2026-11-02..04; 903 frames received,
  labelled from contact sheets with the head detector placing the boxes: 215 heads, 52 helmet / 163 no-helmet; review groups
  confirmed by Pyrotech). 11-02 + 11-03 train, 11-04 held out (even tracks = val, odd tracks = test).
* **Lesson: feed own-camera frames as crops, not as whole frames.** The judge runs the model on one rider's crop at 640 px; a whole
  1080p frame at 640 px turns a 40 px head into 13 px. The full-frame run (`in_v3`, 16 epochs) looked fine on mAP and was *worse*
  with the real judge on the own-camera heads (19 right / 1 wrong vs in_v2's 39 / 4). `build_site_crops.py` cuts the labelled
  frames exactly the way the judge did then (`judge.head_crop`: person box + 50 % margin, or the bike area stretched upward) and
  drops "parked" crops in which the head detector still sees a person (166 of 333 - unlabelled bystanders would teach the model
  to ignore heads). Since 2026-12-18 the judge looks at the rider zone instead (`judge.make_view`: the bike joined with its
  riders + 60 % side margin, docs/line-crossing.md "Helmet decision"): cut the next round's crops that way.
* Run `in_v3b` on those crops (same CPU settings, from in_v2, 24 epochs, crops twice): installed as `rider_helmet.pt`. Numbers in
  `../../models/twhelmet/README.md`: own-camera heads confirmed right 39 -> 82 of 215 with 4 -> 1 wrong; untouched test day
  12 / 0 -> 14 / 0 of 33; public tests level.
* New tools: `judge_site.py` (the shipped judge, scored per labelled head, by day and head size), `zone_map.py` (camera-view map
  of where verdicts are reliable), `build_site_crops.py` (own-camera labels -> training crops + split).

### Snapshots of the module in one zip: `pack_snapshots.py` (2026-11-19)

`python3 backend/tools/twhelmet_train/pack_snapshots.py [day ... | --since day [--until day] | --new] [--label unverified]` on the box
packs every crossing snapshot of the two-wheeler helmet module (annotated picture + clean original frame, sorted into compliant /
missing / unverified / vehicle_only folders) with `events.csv` / `events.json` - per snapshot the verdict, reason, `decidedAfterSec`,
per-rider votes / confidences / head size, crossing box and line. Several days: `pack_snapshots.py 2026-12-17 2026-12-18` (or
`17-12-2026 18-12-2026`). Besides the backend's index (newest 5000 records of all modules) it reads the day folders, so pictures
that dropped out of the index are packed too (`source=folder` in events.csv). JPEGs are stored unchanged; the zip goes next to the
snapshot folder (`/userdata/pyrotech-vision/twhelmet_snapshots_<days>_packed_<time>.zip` on the box) or to `$OUT_DIR`. `pack_dataset.sh` is the other zip: the background capture frames
for labelling; this one is the events the operator saw.

### Recording test (2026-11-02): `run_recording.py`

Any weights or setting can be run through the real engine on a recording before deployment (`run_recording.py`, with `--screen`
for a screen capture of the operator page). On the 9-minute CAM-02 clip, v1 / v2 x zone off / on: zone on found 10 crossings
instead of 2 (same for both models); helmet verdicts 0 confirmed with either model - the readable bare heads (39-47 px, half-
resolution source) scored no-helmet 0.47-0.53, under the 0.6 bar; v2 scored them higher and gave no false-helmet vote where v1
did. Results and the crossing sheet: `../../models/twhelmet/in_v2/recording_test/`. Check the snapshots yourself; the JSON has
every vote.

* What is missing for a production number: the client's own labelled crossings (step 1, `harvest.py`), a night set, and a GPU run
  at 960 px with the shipped `train.py` settings once there are a few thousand labelled heads.

After the first site model is deployed, repeat steps 1-5 with the "hard" pictures it gets wrong (`manifest.csv` lists them first).
Final model: add `--site-to-train` in step 2 and keep a separate small set of unseen days for the last measurement.

## 3b. What to ask for before you promise a number to a client

Use at least 300 two-wheeler crossings per condition (day / night / rain), counted by a person watching the recording, and report for
each: crossings missed, helmet-present riders called "no helmet", bare-head riders called "helmet", and share left "unverified".
Fewer crossings give figures too uncertain to quote (30 crossings can hide a 10-point error).
