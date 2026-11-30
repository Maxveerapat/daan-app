# glubDD — Personal data breach plan (PDPA s.37(4))

A breach = personal data lost, leaked, accessed or changed without authority
(e.g. database password leaked, STATS_TOKEN leaked, Render/Neon account compromised, data exposed by a bug).

## Within the first hour
1. **Contain**: rotate the leaked secret (Neon password → update `DATABASE_URL` on Render; change `STATS_TOKEN`; reset account passwords and enable 2FA). Take the service down on Render if data is still leaking.
2. **Preserve evidence**: export Render logs and note what happened, when, and how you found out.
3. Start a log in this file's "Incidents" section: time found, what data, how many people (count devices in the affected tables).

## Within 72 hours of learning about it
4. **Assess risk**: which tables (see `data-processing-record.md`)? Device IDs + locations or IP addresses = risk to users.
   If there is *no* risk to rights and freedoms, record why and stop here.
5. **Notify the PDPC office** (สำนักงานคณะกรรมการคุ้มครองข้อมูลส่วนบุคคล) through its online breach notification form on pdpc.or.th:
   what happened, data types, number of people, likely consequences, what you did, contact glubDD.admin@gmail.com.
6. **If risk is high**: tell users too, with what they should do — in-app banner (the legal notice bar can be reused) and on `/privacy`.

## Afterwards
7. Fix the cause, then write a short post-mortem below.
8. Review the privacy notice if anything about data handling changed.

## Incidents
_None so far._
