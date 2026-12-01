# Animal Welfare Science – Conference Directory

A searchable list of conferences in animal welfare science, behaviour, ethics and the 3Rs, for the
"Connect" pillar of the AWS toolbox. It works like the job board (`sgoumon/welfare-jobs`): a weekly
GitHub Action updates the data, GitHub Pages shows the page, and Google Sites embeds it.

**What visitors get:** search; filters for topic, region and format; "abstract submission still open";
sorting by date or by abstract deadline; days left before each deadline; past conferences on request;
an "Add to calendar" button per conference; and a calendar feed of the whole list.

## How the list is built

1. **Starting list – `conferences.yaml`.** Conferences checked by hand. These are always public.
   Add new editions here when they are announced.
2. **Automatic sources – `sources.yaml`.** Each Monday the script reads event lists kept by others
   (the LIFT COST Action list, AWRN, Purdue CAWS, Norecopa, the Ethological Society) and adds conferences that aren't already in
   the starting list. They all start on the **review list**, because their readers were only tested on
   sample pages. Promote a source by deleting its `trial: true` line once its results look right.
3. **Suggestions – Google Form (optional).** Visitors' suggestions arrive on the review list. Type
   `yes` in the sheet's "Approved" column to make one public.

Events from automatic sources stay in the archive after they vanish from the source page. If a source
fails, last week's events from it are kept.

## Setup (about 15 minutes, on a computer)

1. On GitHub, create a new **public** repository named `welfare-conferences`.
2. **Add file → Upload files.** Drag in `README.md`, `conferences.yaml`, `sources.yaml`,
   `requirements.txt` and the folders `scripts` and `docs`. Commit.
   The upload page usually skips the `.github` folder, so:
3. **Add file → Create new file.** Name it `.github/workflows/update-conferences.yml`, paste in the
   contents of that file, and commit.
4. **Settings → Pages:** Source *Deploy from a branch*, branch `main`, folder `/docs`, Save.
5. **Actions → Update conferences → Run workflow** (once, to do the first update now).
   If GitHub asks you to enable workflows first, do so.
6. After a minute or two, open `https://sgoumon.github.io/welfare-conferences/`.
7. Review page: `https://sgoumon.github.io/welfare-conferences/?data=trial.json`. It shows the events
   from trial sources and a **Needs your attention** box (links that fail, deadlines in the next two
   weeks, conferences without dates, and series whose next edition isn't listed yet).

## Add it to Google Sites

On the Connect page choose **Insert → Embed → By URL**, paste the address from step 6, insert,
make the box tall, and publish.

Calendar feed for visitors: `https://sgoumon.github.io/welfare-conferences/conferences.ics`
(Outlook: *Add calendar → Subscribe from web*; Google Calendar: *Other calendars → From URL*).

## Everyday changes

- **New conference or edition:** copy an entry in `conferences.yaml`, change the fields, commit.
  The page shows it after the next Monday run, or straight away if you run the workflow by hand.
- **LIFT list:** LIFT publishes its list as a news post per period (now 2026–2027). When a new post appears, paste its address as the LIFT source `url` in `sources.yaml`.
- **Wrong automatic event:** add its id (in `docs/trial.json` or `docs/conferences.json`) or its exact
  title to `hide:` in `sources.yaml`.
- **Google Form:** create a form with questions named as in `sources.yaml → columns`, open its response
  sheet, add an "Approved" column, then **File → Share → Publish to web → CSV**. Paste the CSV link as
  the source `url`, set `enabled: true`, and paste the form's own link in `settings → submit_url` to show
  the "Suggest a conference" button. Dates in the sheet can be `2027-05-17`, `17.05.2027` or
  `17 May 2027`; avoid US-style `05/17/2027`.
- **Update day:** change the `cron` line in the workflow file; also change `update_frequency` in
  `sources.yaml` so the page says the same.

## Limits

- The readers for LIFT, AWRN, Purdue, Norecopa and the Ethological Society were tested on sample pages built
  to copy those sites, not on the live sites. The first run is the real test; the run log
  (Actions → latest run) shows how many events each source gave.
- Only dates written out in full are recognised (e.g. "8–10 December 2026", "June 10-11, 2027").
- Abstract deadlines come from the starting list only; automatic sources rarely state them.
- Some sites block automatic link checks, so a "link problem" on the review page may be a false alarm.

## Courtesy

The script identifies itself and pauses between requests. Every automatic event credits and links to
the list it came from. AWRN and Purdue CAWS curate their lists by hand, so it is polite to tell them
before the review sources go public.
