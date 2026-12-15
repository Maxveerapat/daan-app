---
name: import-text-reports
description: Turn free-text checkpoint/incident sightings (a screenshot or pasted list from another app, LINE group, Facebook page, etc.) into clean GlubDD team reports — classify, drop junk, geocode, and produce an import file for the /stats bulk box. Use when the user shares checkpoint sightings to "import", "migrate", "seed" or "add" into GlubDD.
---

# Import free-text reports into GlubDD

> **Screenshots of a list?** The owner can do it themselves on `/stats` → **Import from screenshots**: the
> phone reads the text (Tesseract.js, Thai), skips questions / cleared / other-day / >12 h entries, maps the
> type, looks places up (`/api/admin/geocode`: OpenStreetMap, then TomTom) and only auto-ticks rows whose
> found place clearly matches (name + soi number, not a whole road). Use this skill for messy cases the
> screen can't pin (vague places, OCR errors) or when the owner asks you to do it.

The owner seeds real reports from outside sources through admin mode. **Never invent data**: every
row must come from a sighting in the source, at a place you can pin with confidence. When unsure,
leave it out and list it for the owner.

## 1. Read the source

For each entry capture: time seen (HH:MM, Bangkok), place text, detail text. Screenshots usually
show `HH.MM น. <weekday> <date>` then place, then detail.

- Check the date matches today (Thai year = AD + 543, e.g. 2569 = 2026). Reports older than **12 h**
  are hidden by the app — don't import them.
- Run `TZ=Asia/Bangkok date` to know "now".

## 2. Clean: keep or drop

Drop (and list under "Dropped" with the reason):
- Questions (มีด่านไหม, เส้นไหนมีด่านบ้าง, ไม่รู้, `?`).
- "Gone / cleared" messages (เลิกแล้ว, ไม่มีแล้ว) — unless it clearly says still there (ยังอยู่, ยังไม่เลิก).
- Chatter with no place, or a place too vague to pin within ~300 m (a whole road, "บางมด", "เลียบด่วน… หน้าสำนักสงฆ์").
- Things that aren't a checkpoint or incident (e.g. "ไม่ให้กลับรถ" lane rules).
- Cut-off / unreadable entries.

## 3. Map the type

| Text in the report | type |
|---|---|
| ตั้งแล้ว, ตรวจทุกคัน, เรียกหมด, ใบขับขี่, หมวก, ภาษี, พรบ, ป้าย, ขนส่ง (DLT officers) | `general` |
| เน้นมอไซค์, 2 ล้อ, จับมอไซค์ | `motorbike` |
| เป่า, แอลกอฮอล์, เช็คลมปาก | `alcohol` |
| ควันดำ | `black_smoke` |
| รถบรรทุก, ชั่งน้ำหนัก | `truck` |
| อุบัติเหตุ, รถชน | `accident` |
| ซ่อมถนน, ก่อสร้าง | `roadwork` |
| น้ำท่วม | `flood` |
| ปิดถนน, สิ่งกีดขวาง | `blocked` |

Several checks at once → `general`. Direction is optional; only add it when the text makes the
direction of travel unambiguous (0 = N, 90 = E, 180 = S, 270 = W). When in doubt leave it blank.

## 4. Geocode

```bash
python3 scripts/geocode_th.py "แยกบางนา" "แยกประเวศ"          # OSM: named intersections (แยก…)
python3 scripts/geocode_th.py --app "เซ็นทรัลเวิลด์" "เอเชียทีค" # + TomTom via the app: shops/landmarks
```

Accept a result only if its name/address clearly is the place in the report (right road, right
district). Rules learned:
- For `แยก…` intersections use OSM; TomTom tends to return a random soi with the same word.
- `แยกวิทยุ` = Witthayu × Rama 4 (Nominatim gets it right); don't confuse with "สาทร 1".
- A landmark ("หลังราม", "หน้าเขต", "ประตู 4") → use the landmark itself; note it in the label.
- Two reports of the same spot → keep both rows (the server merges the second as a confirmation).

## 5. Write the import file

`imports/<YYYY-MM-DD>-<area>-<source>.csv`, written as **UTF-8 with BOM** (`encoding="utf-8-sig"`) so
Excel shows Thai correctly, with a header row:

```
lat,lng,type,place,when,source,direction
13.67318,100.60674,motorbike,แยกบางนา,14:54,ผู้ขับขี่รายงาน (แหล่งภายนอก),
```

- Label: short Thai place name users recognise (≤ 80 chars), no chatter, no commas.
- Source label is shown publicly. Use `ผู้ขับขี่รายงาน (แหล่งภายนอก)` for other apps/groups — don't
  name another app or quote people.
- `when` as the Bangkok clock time keeps the real age even if the owner uploads it later.
- Same spot reported several times: rows within 3 h of each other merge as confirmations; older
  repeats would make a second pin, so collapse them into one row at the latest time.

## 6. Hand over

Commit the CSV, send it to the owner, and tell them:
1. Kept N of M entries, with a table of dropped ones + reason (they can send a Google Maps link to add one).
2. To import: `https://glubdd.com/stats?token=…` → **Add reports from sources** → **Upload file
   (.csv / .xlsx)** → check the rows → **Add reports**. (Excel edits are fine; save as .xlsx or CSV UTF-8.)
   Or in their own shell: `STATS_TOKEN=… python3 scripts/post_reports.py imports/<file>.csv`.
   Never ask the owner to paste the token into chat.
3. It's time-sensitive: rows older than 12 h are hidden.

## Legal note (keep in mind, mention once if relevant)

Copying another app's content may breach that app's terms. Only short factual sightings
(place, time, check type) are taken — no usernames, no wording copied verbatim beyond the place name.
