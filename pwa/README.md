# index.life — PWA client

Phone-first Progressive Web App: capture + view your mood diary, local-first,
**no AI on-device** (the AI psychologist / neural map stay in the desktop app —
phones can't run the model; paid cloud compute may come much later).

Served as a static shell from GitHub Pages over HTTPS. Your data lives on your
device (IndexedDB, mirrored to localStorage) and syncs end-to-end-encrypted
through your own cloud. The cloud and GitHub Pages never see your data.

## Run

```bash
cd pwa
npm install
npm run dev        # local dev server
npm run build      # production build → dist/
npm run preview    # serve the built dist/
npm test           # unit tests (vitest)
npm run deploy     # build and publish dist/ to GitHub Pages
```

## What it does

- Installable PWA: web manifest + service worker (offline app shell), iOS
  "Add to Home Screen" meta.
- **Capture**: rate the day (1–10 cubes) and write a note. Unsaved text is kept
  as a local draft; a draft never overrides a newer synced version of the day.
- **Feed**: browse past days, tap to edit; deleting a day is a soft delete, so
  the deletion reaches the other devices.
- **Charts**: mood over time, distribution, months, weekdays, a rose, and the
  words that go with good and bad days. All computed locally, no AI.
- **Encrypted cloud sync** with the desktop through one shared folder: Google
  Drive (`drive.file` scope). Yandex.Disk is implemented but switched off in
  `src/lib/config.js` until its download host can be read from a browser.
  A device joins by passphrase, recovery key, or a QR pairing code.
- **Nothing is lost quietly**: a version of a day that a sync replaced is kept
  for 30 days and can be restored; the devices panel shows who is in the
  folder; a stale or broken link is said on the main screen.
- **Durability**: persistent storage request, a lossless backup file
  (export/import), and Markdown export.

## Layout

```
src/
  lib/
    db.js            IndexedDB store + the localStorage mirror
    snapshot.js      snapshot build + merge (twin of app/sync.py)
    crypto.js        libsodium envelope + vault (twin of app/sync_crypto.py)
    vault.js         device-local key state, pairing (twin of app/sync_vault.py)
    sync.js          pull peers → merge → push, over any transport
    app-sync.js      glue: storage + vault + engine, change marks, devices
    sync-state.svelte.js  status, auto-sync, cloud provider
    drive.js, yandex.js, transport.js   cloud transports
    conflicts.js, drafts.js, backup-file.js, markdown.js
    stats.js, words.js, mood.js, theme.js
  components/  CloudSync, PairScan, ReplacedLog, SyncBanner, Durability,
               charts (MoodChart, BarChart, Rose, Words), RatingCubes, MoodFace
  screens/     Capture, Feed, Chart, Settings
  App.svelte   shell + bottom-nav routing
test/          vitest suites, including the shared golden fixtures
```

The wire format, the merge rules and the crypto are specified in
`../docs/sync-spec/`; both this client and the desktop are tested against the
same fixtures there, so the two converge to the identical state.
